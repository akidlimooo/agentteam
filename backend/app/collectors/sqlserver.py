"""SQL Server 采集器（pymssql，内置 FreeTDS，无需系统 ODBC 依赖）。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Sequence

import pymssql

from app.collectors.base import (
    BaseCollector,
    MetricSample,
    SessionSnapshot,
    log_timestamp_text,
    normalize_sql,
)
from app.collectors.waits import classify

logger = logging.getLogger(__name__)

# v2.8：执行时间低于该阈值且无等待/阻塞的系统语句会话视为无价值
IDLE_SYSTEM_MAX_RUN_S = 1.0
# 系统语句中出现这些关键字说明访问了业务对象，必须保留
_TABLE_ACCESS_WORDS = re.compile(
    r"\b(from|join|into|update|insert|delete|merge|exec|execute|where|group|order|union)\b",
    re.IGNORECASE,
)
_CONSTANT_FUNCTIONS = re.compile(
    r"\b(getdate|sysdatetime|current_timestamp|db_name|user_name|suser_sname|schema_name|"
    r"object_name|cast|convert|isnull|coalesce|null)\b|@@[a-z_]+",
    re.IGNORECASE,
)
_USE_STATEMENT = re.compile(r"^use\s+(?:\[[^\]]+\]|\"[^\"]+\"|[\w.$#@]+)$", re.IGNORECASE)
_SET_STATEMENT = re.compile(r"^set\s+[a-z_@][\w@]*", re.IGNORECASE)

SESSION_SQL = """
SELECT CAST(s.session_id AS VARCHAR(20)) AS session_id,
       s.login_name AS db_user,
       COALESCE(c.client_net_address, s.host_name, 'local') AS client_addr,
       COALESCE(r.status, s.status) AS status,
       DB_NAME(s.database_id) AS database_name,
       s.cpu_time AS cpu_time_ms,
       s.logical_reads AS logical_reads,
       s.reads AS physical_reads,
       s.writes AS physical_writes,
       r.wait_type AS wait_event,
       r.wait_time AS wait_ms,
       CAST(NULLIF(r.blocking_session_id, 0) AS VARCHAR(20)) AS blocking_session_id,
       CAST(r.total_elapsed_time / 1000.0 AS FLOAT) AS run_time_s,
       s.program_name AS program_name,
       t.text AS sql_text
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_requests r ON r.session_id = s.session_id
LEFT JOIN sys.dm_exec_connections c ON c.session_id = s.session_id
OUTER APPLY (
    SELECT COALESCE(
        (SELECT text FROM sys.dm_exec_sql_text(r.sql_handle)),
        (SELECT text FROM sys.dm_exec_sql_text(c.most_recent_sql_handle))
    ) AS text
) t
WHERE s.is_user_process = 1
"""

METRIC_SQL = """
SELECT
  (SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE is_user_process = 1) AS connections_total,
  (SELECT COUNT(*) FROM sys.dm_exec_requests WHERE status = 'running') AS sessions_active,
  (SELECT COUNT(*) FROM sys.dm_exec_requests WHERE blocking_session_id > 0) AS blocking_sessions,
  (SELECT COUNT(*) FROM sys.dm_exec_sessions s
       WHERE is_user_process = 1 AND s.total_elapsed_time > 5000) AS slow_queries,
  (SELECT TOP 1 cntr_value FROM sys.dm_os_performance_counters
       WHERE counter_name LIKE 'Batch Requests/sec%') AS batch_requests_per_sec,
  (SELECT TOP 1 cntr_value FROM sys.dm_os_performance_counters
       WHERE counter_name LIKE 'Buffer cache hit ratio%') AS buffer_hit,
  (SELECT TOP 1 cntr_value FROM sys.dm_os_performance_counters
       WHERE counter_name LIKE 'Buffer cache hit ratio base%') AS buffer_base,
  (SELECT COALESCE(SUM(CAST(size AS BIGINT)) * 8192, 0) FROM sys.database_files) AS database_size_bytes
"""

ERROR_LOG_SQL = "EXEC sys.sp_readerrorlog 0, 1"
# 错误日志时间列 logdate 为服务器本地时间，用它折算到 UTC
SERVER_UTC_OFFSET_SQL = "SELECT DATEDIFF(SECOND, GETUTCDATE(), GETDATE()) AS utc_offset_s"


def _to_int(value: Any) -> int | None:
    """累计计数器转整数；None/空值保持 None，避免把缺失值当成 0。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", text)


def _is_constant_select(body: str) -> bool:
    """select 后只有常量/会话函数，视为系统探活语句。"""
    if not body.strip() or _TABLE_ACCESS_WORDS.search(body):
        return False
    stripped = re.sub(r"'(?:''|[^'])*'", " ", body)
    stripped = re.sub(r"\b\d+(?:\.\d+)?\b", " ", stripped)
    stripped = _CONSTANT_FUNCTIONS.sub(" ", stripped)
    stripped = re.sub(r"[\s,()+\-*/.]", "", stripped)
    return stripped == ""


def is_system_statement(text: str | None) -> bool:
    """判断整段语句是否为无业务价值系统语句（支持分号批次）。"""
    if not text:
        return False
    cleaned = _strip_comments(text).strip()
    parts = [part.strip() for part in cleaned.split(";") if part.strip()]
    if not parts:
        return False
    for part in parts:
        if part.lower().startswith("select "):
            if not _is_constant_select(part[len("select "):]):
                return False
        elif _USE_STATEMENT.match(part) or _SET_STATEMENT.match(part):
            continue
        else:
            return False
    return True


def is_valueless_session(session: SessionSnapshot) -> bool:
    """v2.8：语句命中系统语句，且无等待/无阻塞/非活跃执行，才判定为无价值。"""
    if not is_system_statement(session.sql_text):
        return False
    if session.wait_event or session.blocking_session_id:
        return False
    if (session.status or "").lower() in {"running", "runnable"}:
        return False
    return session.run_time_s is None or session.run_time_s < IDLE_SYSTEM_MAX_RUN_S


def filter_valueless_sessions(sessions: Sequence[SessionSnapshot]) -> list[SessionSnapshot]:
    return [session for session in sessions if not is_valueless_session(session)]


def connect_kwargs(conn, timeout_s: float) -> dict[str, Any]:
    """pymssql 连接参数（FreeTDS 内置，不依赖 unixODBC/ODBC Driver）。"""
    timeout = max(int(timeout_s), 2)
    return {
        "server": conn.host,
        "port": str(conn.port),
        "user": conn.username,
        "password": conn.password,
        "database": conn.database or "master",
        "login_timeout": timeout,
        "timeout": timeout,
        "autocommit": True,
        "charset": "UTF-8",
    }


class SQLServerCollector(BaseCollector):
    db_type = "sqlserver"

    def __init__(self, conn, timeout_s: float = 2.0) -> None:
        super().__init__(conn, timeout_s)
        self._conn: Any = None
        self._last_ts: float | None = None
        # v2.4：采集连接自身会话 ID，用于在会话明细中排除平台连接
        self._self_spid: str | None = None

    def session_perf_capabilities(self) -> dict[str, bool]:
        return {
            "cpu_ms": True,
            "logical_reads": True,
            "physical_reads": True,
            "physical_writes": True,
        }

    def self_session_id(self) -> str | None:
        return self._self_spid

    async def open(self) -> None:
        if self._conn is not None:
            return
        self._conn = await asyncio.to_thread(
            pymssql.connect, **connect_kwargs(self.conn, self.timeout_s)
        )
        try:
            rows = await asyncio.to_thread(self._fetch_sync, "SELECT @@SPID AS spid")
            if rows and rows[0].get("spid") is not None:
                self._self_spid = str(rows[0]["spid"])
        except Exception:  # noqa: BLE001 - 取不到自身 SPID 不应阻断采集
            self._self_spid = None

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            self._self_spid = None
            await asyncio.to_thread(conn.close)

    def _fetch_sync(self, sql: str) -> list[dict[str, Any]]:
        cur = self._conn.cursor()
        try:
            cur.execute(sql)
            columns = [d[0].lower() for d in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]
        finally:
            cur.close()

    async def _fetch(self, sql: str) -> list[dict[str, Any]]:
        await self.open()
        # pymssql 为阻塞驱动，放入线程池避免阻塞事件循环
        return await asyncio.to_thread(self._fetch_sync, sql)

    async def fetch_version(self) -> str:
        rows = await self._fetch("SELECT @@VERSION AS version")
        return f"SQL Server {rows[0]['version']}"

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        sessions = self.parse_sessions(await self._fetch(SESSION_SQL))
        filtered = filter_valueless_sessions(sessions)
        if len(filtered) != len(sessions):
            logger.debug(
                "SQL Server 已过滤无价值会话 %d 条（剩余 %d 条）",
                len(sessions) - len(filtered),
                len(filtered),
            )
        return filtered

    def align_derived_metrics(
        self, metrics: list[MetricSample], sessions: Sequence[SessionSnapshot]
    ) -> list[MetricSample]:
        """连接数同样以过滤后的会话明细为准，避免与明细不一致。"""
        aligned = [m for m in metrics if m.name != "connections_total"]
        aligned.append(MetricSample(name="connections_total", value=float(len(sessions))))
        return aligned

    async def fetch_metrics(self) -> list[MetricSample]:
        rows = await self._fetch(METRIC_SQL)
        return self.parse_metrics(rows, time.monotonic())

    # ---- 纯解析（可单测） ----
    @staticmethod
    def parse_sessions(rows: Sequence[dict[str, Any]]) -> list[SessionSnapshot]:
        sessions: list[SessionSnapshot] = []
        for row in rows:
            event = row.get("wait_event")
            cls = classify("sqlserver", event) if event else classify("sqlserver", None)
            wait_ms_raw = row.get("wait_ms")
            run_time = row.get("run_time_s")
            sessions.append(
                SessionSnapshot(
                    session_id=str(row.get("session_id")),
                    db_user=row.get("db_user"),
                    client_addr=row.get("client_addr"),
                    status=row.get("status"),
                    wait_event=event,
                    wait_class=cls.wait_class if event else None,
                    wait_resource=cls.wait_resource if event else None,
                    wait_ms=int(wait_ms_raw) if wait_ms_raw is not None else 0,
                    blocking_session_id=(
                        str(row["blocking_session_id"]) if row.get("blocking_session_id") else None
                    ),
                    sql_text=normalize_sql(row.get("sql_text")),
                    run_time_s=float(run_time) if run_time is not None else None,
                    database_name=row.get("database_name"),
                    cpu_time_ms=_to_int(row.get("cpu_time_ms")),
                    logical_reads=_to_int(row.get("logical_reads")),
                    physical_reads=_to_int(row.get("physical_reads")),
                    physical_writes=_to_int(row.get("physical_writes")),
                )
            )
        return sessions

    @staticmethod
    def parse_metrics(rows: Sequence[dict[str, Any]], now_monotonic: float) -> list[MetricSample]:
        if not rows:
            return []
        row = rows[0]
        metrics: list[MetricSample] = []

        def add(name: str, value: Any) -> None:
            if value is None:
                return
            metrics.append(MetricSample(name=name, value=float(value)))

        add("connections_total", row.get("connections_total"))
        add("sessions_active", row.get("sessions_active"))
        add("blocking_sessions", row.get("blocking_sessions"))
        add("slow_queries", row.get("slow_queries"))
        add("database_size_bytes", row.get("database_size_bytes"))
        add("qps", row.get("batch_requests_per_sec"))

        hit = row.get("buffer_hit")
        base = row.get("buffer_base")
        if hit is not None and base:
            add("cache_hit_ratio", float(hit) / float(base) * 100.0)
        return metrics

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        """读取 SQL Server 错误日志（sp_readerrorlog，需相应权限）。"""
        offset_s = 0
        try:
            offset_rows = await self._fetch(SERVER_UTC_OFFSET_SQL)
            if offset_rows:
                offset_s = int(offset_rows[0].get("utc_offset_s") or 0)
        except Exception:  # noqa: BLE001 - 取不到时区只影响时间换算，不影响日志读取
            offset_s = 0
        rows = await self._fetch(ERROR_LOG_SQL)
        lines = [self.format_log_row(row, offset_s) for row in rows]
        return lines[-max_lines:]

    @staticmethod
    def format_log_row(row: dict[str, Any], utc_offset_s: int = 0) -> str:
        return (
            f"{log_timestamp_text(row.get('logdate'), utc_offset_s)} "
            f"{row.get('processinfo')}: {row.get('text')}"
        )
