"""MySQL 采集器：performance_schema 优先，缺失时降级到 information_schema。"""

from __future__ import annotations

import time
from typing import Any, Sequence

import aiomysql

from app.collectors.base import (
    BLOCKING_REASON_PERFORMANCE_SCHEMA,
    BLOCKING_REASON_PERMISSION,
    BLOCKING_REASON_VERSION,
    BaseCollector,
    MetricSample,
    SessionSnapshot,
    log_timestamp_text,
    normalize_sql,
)
from app.collectors.waits import classify

# 权限类错误：账号无法读取 performance_schema
_PERMISSION_MARKERS = ("access denied", "command denied", "1142", "1044")
# 性能库/视图缺失：performance_schema 未开启或版本没有对应视图
_PERF_SCHEMA_MARKERS = ("performance_schema", "unknown table", "doesn't exist", "1146")

SESSION_SQL = """
SELECT
  CAST(th.PROCESSLIST_ID AS CHAR) AS session_id,
  th.PROCESSLIST_USER AS db_user,
  th.PROCESSLIST_HOST AS client_addr,
  COALESCE(r.STATUS, th.PROCESSLIST_STATE, th.PROCESSLIST_COMMAND) AS status,
  COALESCE(th.PROCESSLIST_DB, r.DB) AS database_name,
  st.SQL_TEXT AS sql_text,
  th.PROCESSLIST_TIME AS run_time_s,
  w.EVENT_NAME AS wait_event,
  ROUND(w.TIMER_WAIT / 1000000, 3) AS wait_ms,
  CAST(blk.PROCESSLIST_ID AS CHAR) AS blocking_session_id
FROM performance_schema.threads th
LEFT JOIN performance_schema.events_statements_current st ON st.THREAD_ID = th.THREAD_ID
LEFT JOIN performance_schema.events_waits_current w ON w.THREAD_ID = th.THREAD_ID
LEFT JOIN performance_schema.data_lock_waits dlw ON dlw.REQUESTING_THREAD_ID = th.THREAD_ID
LEFT JOIN performance_schema.threads blk ON blk.THREAD_ID = dlw.BLOCKING_THREAD_ID
LEFT JOIN information_schema.processlist r ON r.ID = th.PROCESSLIST_ID
WHERE th.PROCESSLIST_ID IS NOT NULL
"""

SESSION_SQL_57 = """
SELECT
  CAST(th.PROCESSLIST_ID AS CHAR) AS session_id,
  th.PROCESSLIST_USER AS db_user,
  th.PROCESSLIST_HOST AS client_addr,
  COALESCE(r.STATUS, th.PROCESSLIST_STATE, th.PROCESSLIST_COMMAND) AS status,
  COALESCE(th.PROCESSLIST_DB, r.DB) AS database_name,
  st.SQL_TEXT AS sql_text,
  th.PROCESSLIST_TIME AS run_time_s,
  w.EVENT_NAME AS wait_event,
  ROUND(w.TIMER_WAIT / 1000000, 3) AS wait_ms,
  NULL AS blocking_session_id
FROM performance_schema.threads th
LEFT JOIN performance_schema.events_statements_current st ON st.THREAD_ID = th.THREAD_ID
LEFT JOIN performance_schema.events_waits_current w ON w.THREAD_ID = th.THREAD_ID
LEFT JOIN information_schema.processlist r ON r.ID = th.PROCESSLIST_ID
WHERE th.PROCESSLIST_ID IS NOT NULL
"""

# 探测 performance_schema 中可用的锁等待视图（结果按实例缓存，避免每次采集重复查询）
VIEW_PROBE_SQL = """
SELECT TABLE_NAME
FROM information_schema.tables
WHERE table_schema = 'performance_schema'
  AND TABLE_NAME IN ('data_lock_waits', 'events_waits_current')
"""

# MySQL 5.7 无 data_lock_waits，用 sys.innodb_lock_waits 回填阻塞关系
INNODB_LOCK_WAITS_SQL = "SELECT waiting_pid, blocking_pid FROM sys.innodb_lock_waits"

FALLBACK_SESSION_SQL = """
SELECT CAST(ID AS CHAR) AS session_id,
       USER AS db_user,
       HOST AS client_addr,
       COMMAND AS status,
       DB AS database_name,
       INFO AS sql_text,
       TIME AS run_time_s,
       NULL AS wait_event,
       NULL AS wait_ms,
       NULL AS blocking_session_id
FROM information_schema.processlist
"""

STATUS_SQL = """
SELECT VARIABLE_NAME, VARIABLE_VALUE
FROM performance_schema.global_status
WHERE VARIABLE_NAME IN (
  'Threads_connected', 'Threads_running', 'Questions', 'Com_commit', 'Com_rollback',
  'Slow_queries', 'Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads',
  'Innodb_row_lock_current_waits'
)
"""

VARIABLES_SQL = """
SELECT VARIABLE_NAME, VARIABLE_VALUE FROM performance_schema.global_variables
WHERE VARIABLE_NAME IN ('max_connections')
"""

# 源库对 SQL 文本的保留上限（字节）；变量不存在时不写入
SQL_TEXT_LIMIT_SQL = """
SELECT VARIABLE_VALUE FROM performance_schema.global_variables
WHERE VARIABLE_NAME = 'performance_schema_max_sql_text'
"""

SIZE_SQL = """
SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) AS database_size_bytes
FROM information_schema.tables
WHERE TABLE_SCHEMA = %s
"""

ERROR_LOG_SQL = """
SELECT logged, PRIO AS PRIORITY, ERROR_CODE, SUBSYSTEM, DATA,
       TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(), NOW()) AS utc_offset_s
FROM performance_schema.error_log
ORDER BY logged DESC
LIMIT %s
"""


class MySQLCollector(BaseCollector):
    db_type = "mysql"

    def __init__(self, conn, timeout_s: float = 2.0) -> None:
        super().__init__(conn, timeout_s)
        self._conn: aiomysql.Connection | None = None
        self._last_ts: float | None = None
        self._last_counters: dict[str, float] = {}
        # 首次探测后缓存可用的会话查询语句（8.0 / 5.7 / 兜底）
        self._session_sql: str | None = None

    async def open(self) -> None:
        if self._conn is not None and not self._conn.closed:
            return
        self._conn = await aiomysql.connect(
            host=self.conn.host,
            port=self.conn.port,
            user=self.conn.username,
            password=self.conn.password,
            db=self.conn.database or None,
            connect_timeout=max(int(self.timeout_s), 2),
            autocommit=True,
            charset="utf8mb4",
        )

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    async def _fetch(self, sql: str, args: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        await self.open()
        assert self._conn is not None
        async with self._conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, args)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def fetch_version(self) -> str:
        rows = await self._fetch("SELECT VERSION() AS version")
        return f"MySQL {rows[0]['version']}"

    async def _choose_session_sql(self) -> str:
        """按 performance_schema 实际存在的视图选择语句，并按实例缓存结果。"""
        if self._session_sql is not None:
            return self._session_sql
        try:
            probe = await self._fetch(VIEW_PROBE_SQL)
            names = {str(self._row_value(row, "table_name") or "").lower() for row in probe}
        except Exception:  # noqa: BLE001 - 探测失败时走兜底语句
            names = set()
        if "data_lock_waits" in names:
            self._session_sql = SESSION_SQL
        elif "events_waits_current" in names:
            self._session_sql = SESSION_SQL_57
        else:
            self._session_sql = FALLBACK_SESSION_SQL
        return self._session_sql

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        sql = await self._choose_session_sql()
        if sql == FALLBACK_SESSION_SQL:
            self._blocking_reason = BLOCKING_REASON_PERFORMANCE_SCHEMA
            return self.parse_sessions(await self._fetch(FALLBACK_SESSION_SQL))
        try:
            rows = await self._fetch(sql)
        except Exception as exc:  # noqa: BLE001 - 权限或视图异常时降级
            lowered = str(exc).lower()
            if any(marker in lowered for marker in _PERMISSION_MARKERS):
                self._blocking_reason = BLOCKING_REASON_PERMISSION
            else:
                self._blocking_reason = BLOCKING_REASON_PERFORMANCE_SCHEMA
            rows = await self._fetch(FALLBACK_SESSION_SQL)
            self._session_sql = FALLBACK_SESSION_SQL
            return self.parse_sessions(rows)

        if sql == SESSION_SQL_57:
            await self._fill_blocking_from_innodb(rows)
        return self.parse_sessions(rows)

    @staticmethod
    def _row_value(row: dict[str, Any], name: str) -> Any:
        """兼容驱动返回大小写不一的列名。"""
        if name in row:
            return row[name]
        lowered = name.lower()
        for key, value in row.items():
            if str(key).lower() == lowered:
                return value
        return None

    async def _fill_blocking_from_innodb(self, rows: list[dict[str, Any]]) -> None:
        """5.7 场景：用 sys.innodb_lock_waits 回填 waiting_pid → blocking_pid。"""
        try:
            waits = await self._fetch(INNODB_LOCK_WAITS_SQL)
        except Exception:  # noqa: BLE001 - 视图不可用时保留空关系并记录版本原因
            self._blocking_reason = BLOCKING_REASON_VERSION
            return
        mapping: dict[str, str] = {}
        for row in waits:
            waiting = self._row_value(row, "waiting_pid")
            blocking = self._row_value(row, "blocking_pid")
            if waiting is not None and blocking is not None:
                mapping[str(waiting)] = str(blocking)
        for row in rows:
            if row.get("blocking_session_id"):
                continue
            target = mapping.get(str(row.get("session_id")))
            if target is not None:
                row["blocking_session_id"] = target

    async def fetch_metrics(self) -> list[MetricSample]:
        status = {r["VARIABLE_NAME"]: r["VARIABLE_VALUE"] for r in await self._fetch(STATUS_SQL)}
        variables = {
            r["VARIABLE_NAME"]: r["VARIABLE_VALUE"] for r in await self._fetch(VARIABLES_SQL)
        }
        size_row = await self._fetch(SIZE_SQL, (self.conn.database or "mysql",))
        try:
            limit_rows = await self._fetch(SQL_TEXT_LIMIT_SQL)
            sql_text_limit = limit_rows[0].get("VARIABLE_VALUE") if limit_rows else None
        except Exception:  # noqa: BLE001 - 变量不存在或权限不足时跳过
            sql_text_limit = None
        return self.parse_metrics(
            status, variables, size_row, time.monotonic(), sql_text_limit
        )

    # ---- 纯解析（可单测） ----
    @staticmethod
    def parse_sessions(rows: Sequence[dict[str, Any]]) -> list[SessionSnapshot]:
        sessions: list[SessionSnapshot] = []
        for row in rows:
            event = row.get("wait_event")
            cls = classify("mysql", event) if event else classify("mysql", None)
            wait_ms_raw = row.get("wait_ms")
            wait_ms = int(float(wait_ms_raw)) if wait_ms_raw is not None else 0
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
                    wait_ms=wait_ms,
                    blocking_session_id=(
                        str(row["blocking_session_id"]) if row.get("blocking_session_id") else None
                    ),
                    sql_text=normalize_sql(row.get("sql_text")),
                    run_time_s=float(run_time) if run_time is not None else None,
                    # v1.7：仅补充数据库名；MySQL 默认无按会话 CPU/读写统计
                    database_name=row.get("database_name"),
                )
            )
        return sessions

    def parse_metrics(
        self,
        status: dict[str, str],
        variables: dict[str, str],
        size_rows: Sequence[dict[str, Any]],
        now_monotonic: float,
        sql_text_limit: Any = None,
    ) -> list[MetricSample]:
        metrics: list[MetricSample] = []

        def to_float(name: str) -> float | None:
            raw = status.get(name)
            try:
                return float(raw) if raw is not None else None
            except (TypeError, ValueError):
                return None

        connections = to_float("Threads_connected")
        max_conn_raw = variables.get("max_connections")
        if connections is not None:
            metrics.append(MetricSample("connections_total", connections))
            if max_conn_raw:
                try:
                    metrics.append(
                        MetricSample(
                            "connections_used_pct",
                            connections / float(max_conn_raw) * 100.0,
                        )
                    )
                except (TypeError, ValueError):
                    pass

        active = to_float("Threads_running")
        if active is not None:
            metrics.append(MetricSample("sessions_active", active))

        slow = to_float("Slow_queries")
        if slow is not None:
            metrics.append(MetricSample("slow_queries", slow))

        lock_waits = to_float("Innodb_row_lock_current_waits")
        if lock_waits is not None:
            metrics.append(MetricSample("blocking_sessions", lock_waits))

        hit_req = to_float("Innodb_buffer_pool_read_requests")
        hits = to_float("Innodb_buffer_pool_reads")
        if hit_req and hit_req > 0:
            metrics.append(
                MetricSample("cache_hit_ratio", (hit_req - (hits or 0.0)) / hit_req * 100.0)
            )

        if size_rows:
            size = size_rows[0].get("database_size_bytes")
            if size is not None:
                metrics.append(MetricSample("database_size_bytes", float(size)))

        if sql_text_limit is not None:
            try:
                metrics.append(MetricSample("sql_text_limit_bytes", float(sql_text_limit)))
            except (TypeError, ValueError):
                pass

        counters = {
            "Questions": to_float("Questions") or 0.0,
            "commits": (to_float("Com_commit") or 0.0) + (to_float("Com_rollback") or 0.0),
        }
        if self._last_ts is not None:
            dt = now_monotonic - self._last_ts
            if dt > 0:
                q = counters["Questions"] - self._last_counters.get("Questions", 0.0)
                c = counters["commits"] - self._last_counters.get("commits", 0.0)
                if q >= 0:
                    metrics.append(MetricSample("qps", q / dt))
                if c >= 0:
                    metrics.append(MetricSample("tps", c / dt))
        self._last_ts = now_monotonic
        self._last_counters = counters
        return metrics

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        """读取 performance_schema.error_log（MySQL 8.0.22+）。"""
        rows = await self._fetch(ERROR_LOG_SQL, (max_lines,))
        # logged 是会话时区的本地时间，按服务端与 UTC 的差值折算，避免入库时间漂移
        offset_s = int(rows[0].get("utc_offset_s") or 0) if rows else 0
        return [self.format_log_row(row, offset_s) for row in reversed(rows)]

    @staticmethod
    def format_log_row(row: dict[str, Any], utc_offset_s: int = 0) -> str:
        return (
            f"{log_timestamp_text(row.get('logged'), utc_offset_s)} "
            f"[{row.get('PRIORITY')}] "
            f"{row.get('ERROR_CODE')} {row.get('SUBSYSTEM')}: {row.get('DATA')}"
        )
