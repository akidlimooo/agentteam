"""Oracle 采集器（默认 python-oracledb thin 模式，11g 等旧版本自动切换 thick 模式）。"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Sequence

import oracledb

from app.collectors import oracle_driver
from app.collectors.base import BaseCollector, MetricSample, SessionSnapshot, normalize_sql
from app.collectors.waits import classify
from app.services import runtime_stats

logger = logging.getLogger(__name__)

SESSION_SQL = """
SELECT s.sid || ',' || s.serial# AS session_id,
       s.username AS db_user,
       s.machine || ':' || s.port AS client_addr,
       s.status AS status,
       s.service_name AS database_name,
       s.event AS wait_event,
       s.wait_class AS wait_class,
       s.seconds_in_wait AS seconds_in_wait,
       s.blocking_session AS blocking_session_id,
       b.serial# AS blocker_serial,
       s.last_call_et AS run_time_s,
       s.sql_id AS sql_id,
       s.sql_child_number AS sql_child_number
FROM v$session s
LEFT JOIN v$session b
       ON b.sid = s.blocking_session
WHERE s.type = 'USER'
  AND s.username IS NOT NULL
"""

# v1.7：按会话统计 CPU / 逻辑读 / 物理读 / 物理写（累计值）
# v$sesstat 的统计值以百分之一秒计，取回后乘 10 转毫秒
SESSION_STATS_SQL = """
SELECT s.sid || ',' || s.serial# AS session_id,
       MAX(CASE WHEN n.name = 'CPU used by this session' THEN st.value END) AS cpu_time_cs,
       MAX(CASE WHEN n.name = 'session logical reads' THEN st.value END) AS logical_reads,
       MAX(CASE WHEN n.name = 'physical reads' THEN st.value END) AS physical_reads,
       MAX(CASE WHEN n.name = 'physical writes' THEN st.value END) AS physical_writes
FROM v$session s
JOIN v$sesstat st ON st.sid = s.sid
JOIN v$statname n ON n.statistic# = st.statistic#
WHERE n.name IN ('CPU used by this session', 'session logical reads',
                 'physical reads', 'physical writes')
GROUP BY s.sid, s.serial#
"""

STAT_SQL = """
SELECT name, value FROM v$sysstat
WHERE name IN (
  'execute count', 'user commits', 'user rollbacks',
  'session logical reads', 'physical reads', 'parse count (total)'
)
"""

SESSION_COUNT_SQL = """
SELECT
  COUNT(*) AS connections_total,
  SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END) AS sessions_active,
  SUM(CASE WHEN blocking_session IS NOT NULL THEN 1 ELSE 0 END) AS blocking_sessions,
  SUM(CASE WHEN status = 'ACTIVE' AND last_call_et > 5 THEN 1 ELSE 0 END) AS slow_queries
FROM v$session
WHERE type = 'USER'
"""

CAPACITY_SQL = """
SELECT (SUM(df.bytes) - NVL(SUM(fs.bytes), 0)) AS used_bytes,
       SUM(df.bytes) AS total_bytes
FROM dba_data_files df
LEFT JOIN (SELECT file_id, SUM(bytes) AS bytes FROM dba_free_space GROUP BY file_id) fs
  ON fs.file_id = df.file_id
"""

# 1.4.1：ADR 告警日志必须带时间窗，否则 v$diag_alert_ext 会扫描整个 ADR 目录
# （生产上 ADR 动辄数 GB，全量 LIKE + 全量排序必然超时，表现为「连接超时」）。
# 先按 7 天读取，驱动/语句超时后自动收窄到 1 天重试。
ALERT_LOG_WINDOW_DAYS: tuple[int, ...] = (7, 1)
ALERT_LOG_SQL = """
SELECT * FROM (
    SELECT originating_timestamp AS log_ts,
           message_level AS alert_level,
           message_text AS text
    FROM v$diag_alert_ext
    WHERE originating_timestamp >= SYSTIMESTAMP - INTERVAL '{days}' DAY
      AND (message_text LIKE '%ORA-%' OR message_level IN (1, 2, 16, 17))
    ORDER BY originating_timestamp DESC
) WHERE ROWNUM <= {limit}
"""

# 判定「查询超时」的驱动/语句错误特征（用于自动收窄时间窗）
QUERY_TIMEOUT_MARKERS = (
    "dpi-1067",
    "call timeout",
    "ora-01013",
    "ora-03136",
    "query timeout",
    "timed out",
)


def is_query_timeout(exc: BaseException) -> bool:
    """是否为 SQL 执行超时（而非连接/权限问题）。"""
    text = str(exc).lower()
    return any(marker in text for marker in QUERY_TIMEOUT_MARKERS)

# v2.7：单轮最多补取 10 个新 sql_id 的文本，其余沿用进程内缓存
MAX_SQL_TEXT_PER_CYCLE = 10
SQL_TEXT_CACHE_TTL_S = 600.0
# v2.7：会话数超过该阈值时，v$sesstat 聚合降频为每 2 轮一次
SESSION_STATS_DEGRADE_THRESHOLD = 300
# v2.7：容量查询（dba_data_files + dba_free_space）降频到 5 分钟
CAPACITY_INTERVAL_S = 300.0


def _to_int(value: Any) -> int | None:
    """累计计数器转整数；None/空值保持 None。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class OracleCollector(BaseCollector):
    db_type = "oracle"

    def __init__(
        self,
        conn,
        timeout_s: float = 2.0,
        query_timeout_s: float | None = None,
    ) -> None:
        super().__init__(conn, timeout_s)
        # 1.4.1：建连预算与单条 SQL 预算分离。
        # 原先 call_timeout 直接等于 timeout_s（日志采集只有 5s），ADR 告警日志扫描
        # 一慢就被驱动掐断，表现为「连接超时」；日志采集会显式传入更大的查询预算。
        self.query_timeout_s = float(query_timeout_s) if query_timeout_s else float(timeout_s)
        self._conn: Any = None
        self._thick = False
        self._last_ts: float | None = None
        self._last_counters: dict[str, float] = {}
        # v2.7：厚模式同步调用使用实例独享执行器，避免挂死线程占满公共线程池
        self._executor: ThreadPoolExecutor | None = None
        # v2.7：sql_id 文本缓存（TTL），避免每轮重复扫共享池
        self._sql_text_cache: dict[str, tuple[str, float]] = {}
        self._last_capacity_ts: float = float("-inf")

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"oracle-{self.conn.host}"
            )
            runtime_stats.register_executor(f"oracle-{self.conn.host}", self._executor)
        return self._executor

    async def _run_sync(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        call = functools.partial(func, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(self._get_executor(), call)

    def reset_executor(self) -> None:
        """超时/失败后丢弃执行器与连接，下一轮重新建立，避免线程堆积。"""
        executor, self._executor = self._executor, None
        self._conn = None
        runtime_stats.unregister_executor(f"oracle-{self.conn.host}")
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def session_perf_capabilities(self) -> dict[str, bool]:
        return {
            "cpu_ms": True,
            "logical_reads": True,
            "physical_reads": True,
            "physical_writes": True,
        }

    @property
    def dsn(self) -> str:
        """EZ Connect 连接串：host:port/service_name。"""
        return f"{self.conn.host}:{self.conn.port}/{self.conn.database or 'ORCL'}"

    def _connect_kwargs(self) -> dict[str, Any]:
        return {
            "user": self.conn.username,
            "password": self.conn.password,
            "dsn": self.dsn,
            "tcp_connect_timeout": self.timeout_s,
        }

    def _apply_call_timeout(self, conn: Any) -> Any:
        """v2.9：call_timeout 不是 connect() 参数，须在连接成功后按毫秒设置。

        1.4.1：改用 ``query_timeout_s``（单条 SQL 预算），与建连/整体预算解耦。
        """
        conn.call_timeout = max(int(self.query_timeout_s * 1000), 1)
        return conn

    def _log_connect_failure(self, exc: BaseException) -> None:
        """建连失败时输出连接参数与驱动原文，便于定位网络/监听/客户端库问题。"""
        try:
            raw_version = oracledb.clientversion()
            client = ".".join(str(part) for part in raw_version) if raw_version else "thin"
        except Exception:  # noqa: BLE001 - 取版本失败不影响日志
            client = "unknown"
        logger.warning(
            "Oracle 建连失败 host=%s port=%s dsn=%s thick=%s timeout=%.1fs client=%s 原文=%s: %s",
            self.conn.host,
            self.conn.port,
            self.dsn,
            self._thick,
            self.timeout_s,
            client,
            type(exc).__name__,
            exc,
        )

    async def open(self) -> None:
        if self._conn is not None:
            return
        if oracle_driver.is_thick():
            self._thick = True
            try:
                self._conn = self._apply_call_timeout(
                    await self._run_sync(oracledb.connect, **self._connect_kwargs())
                )
            except Exception as exc:  # noqa: BLE001 - 记录原文后按统一分类上抛
                self._log_connect_failure(exc)
                raise
            return
        try:
            self._conn = self._apply_call_timeout(await oracledb.connect(**self._connect_kwargs()))
        except Exception as exc:  # noqa: BLE001 - 需要识别版本不支持的驱动错误
            text = str(exc).upper()
            # DPY-3010：服务器版本不支持 thin；已配置但初始化失败时，thin 也可能被服务器断开
            legacy = "DPY-3010" in text or oracle_driver.has_init_error()
            if not legacy:
                self._log_connect_failure(exc)
                raise
            # 旧版本服务器 thin 不支持，或客户端库不可用：切换 thick 后重试
            if not oracle_driver.enable_thick():
                raise RuntimeError(oracle_driver.unsupported_version_message(str(exc))) from exc
            self._thick = True
            try:
                self._conn = self._apply_call_timeout(
                    await self._run_sync(oracledb.connect, **self._connect_kwargs())
                )
            except Exception as thick_exc:  # noqa: BLE001 - 记录原文后按统一分类上抛
                self._log_connect_failure(thick_exc)
                raise

    async def close(self) -> None:
        if self._conn is not None:
            if self._thick:
                await self._run_sync(self._conn.close)
            else:
                await self._conn.close()
            self._conn = None

    def _fetch_sync(self, sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
        """thick 模式下 OCI 调用是阻塞的，放到线程池执行避免卡住事件循环。"""
        with self._conn.cursor() as cur:
            if params:
                cur.execute(sql, list(params))
            else:
                cur.execute(sql)
            columns = [d[0].lower() for d in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    async def _fetch(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        tolerate_error: bool = False,
        label: str | None = None,
    ) -> list[dict[str, Any]]:
        await self.open()
        started = time.monotonic()
        try:
            if self._thick:
                return await self._run_sync(self._fetch_sync, sql, params)
            async with self._conn.cursor() as cur:
                if params:
                    await cur.execute(sql, list(params))
                else:
                    await cur.execute(sql)
                columns = [d[0].lower() for d in cur.description]
                return [dict(zip(columns, row)) for row in await cur.fetchall()]
        except Exception:  # noqa: BLE001
            if tolerate_error:
                return []
            raise
        finally:
            self.record_timing(label, time.monotonic() - started)

    async def fetch_version(self) -> str:
        rows = await self._fetch("SELECT banner FROM v$version WHERE ROWNUM = 1")
        return f"Oracle {rows[0]['banner']}"

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        rows = await self._fetch(SESSION_SQL, label="sessions")
        # v2.7：会话数超过阈值时，v$sesstat 聚合降频为每 2 轮一次
        if len(rows) <= SESSION_STATS_DEGRADE_THRESHOLD or self._collect_ticks % 2 == 0:
            stats = await self._fetch(SESSION_STATS_SQL, tolerate_error=True, label="sesstat")
            self.merge_session_stats(rows, stats)
        sql_ids = [str(row.get("sql_id")) for row in rows if row.get("sql_id")]
        texts = await self._fetch_sql_texts(sql_ids)
        for row in rows:
            sql_text = texts.get(str(row.get("sql_id") or ""))
            if sql_text:
                row["sql_text"] = sql_text
        return self.parse_sessions(rows)

    @staticmethod
    def merge_session_stats(
        rows: Sequence[dict[str, Any]], stats: Sequence[dict[str, Any]]
    ) -> None:
        """把 v$sesstat 统计按 session_id 合并到会话行；CPU 百分之一秒转毫秒。"""
        by_id = {str(r.get("session_id")): r for r in stats}
        for row in rows:
            stat = by_id.get(str(row.get("session_id")))
            if not stat:
                continue
            cpu_cs = stat.get("cpu_time_cs")
            row["cpu_time_ms"] = int(float(cpu_cs) * 10) if cpu_cs is not None else None
            for field in ("logical_reads", "physical_reads", "physical_writes"):
                value = stat.get(field)
                row[field] = int(value) if value is not None else None

    async def _fetch_sql_texts(self, sql_ids: Sequence[str]) -> dict[str, str]:
        """按 sql_id 补取语句文本：查 v$sqlarea（一 sql 一行、VARCHAR2）+ 进程内缓存。

        v2.7：不再每轮全量扫 v$sql 的 CLOB；命中缓存的 id 不重复查询，
        每轮最多补取 MAX_SQL_TEXT_PER_CYCLE 个新 id。
        """
        now = time.monotonic()
        cached = {
            sid: text
            for sid, (text, ts) in self._sql_text_cache.items()
            if now - ts < SQL_TEXT_CACHE_TTL_S
        }
        missing = [sid for sid in dict.fromkeys(sql_ids) if sid and sid not in cached]
        missing = missing[:MAX_SQL_TEXT_PER_CYCLE]
        if not missing:
            return cached
        placeholders = ",".join(f":{i + 1}" for i in range(len(missing)))
        rows = await self._fetch(
            f"SELECT sql_id, sql_text FROM v$sqlarea WHERE sql_id IN ({placeholders})",
            missing,
            tolerate_error=True,
            label="sql_text",
        )
        for row in rows:
            value = row.get("sql_text")
            if value is None:
                continue
            text = str(value)
            cached[str(row["sql_id"])] = text
            self._sql_text_cache[str(row["sql_id"])] = (text, now)
        return cached

    async def fetch_metrics(self) -> list[MetricSample]:
        stats = {
            r["name"].lower(): float(r["value"])
            for r in await self._fetch(STAT_SQL, label="sysstat")
        }
        counts = (await self._fetch(SESSION_COUNT_SQL, label="session_count"))[0]
        return self.parse_metrics(stats, counts, [], time.monotonic())

    async def fetch_optional_metrics(self) -> list[MetricSample]:
        """可选指标：数据库容量，降频到 5 分钟一次（失败由基类静默降级）。"""
        now = time.monotonic()
        if now - self._last_capacity_ts < CAPACITY_INTERVAL_S:
            return []
        self._last_capacity_ts = now
        capacity = await self._fetch(CAPACITY_SQL, tolerate_error=True, label="capacity")
        return self.parse_capacity_metrics(capacity)

    async def fetch_sql_text(self, sql_id: str) -> str | None:
        rows = await self._fetch(
            "SELECT DBMS_LOB.SUBSTR(sql_fulltext, 4000, 1) AS sql_fulltext "
            "FROM v$sqlarea WHERE sql_id = :1 AND ROWNUM = 1",
            [sql_id],
            tolerate_error=True,
        )
        return str(rows[0]["sql_fulltext"]) if rows else None

    # ---- 纯解析（可单测） ----
    @staticmethod
    def parse_sessions(rows: Sequence[dict[str, Any]]) -> list[SessionSnapshot]:
        sessions: list[SessionSnapshot] = []
        for row in rows:
            event = row.get("wait_event")
            cls = classify("oracle", event, row.get("wait_class")) if event else classify("oracle", None)
            seconds = row.get("seconds_in_wait")
            wait_ms = int(float(seconds) * 1000) if seconds is not None else 0
            run_time = row.get("run_time_s")
            blocker = row.get("blocking_session_id")
            if blocker is not None and row.get("blocker_serial") is not None:
                # 与会话编号格式（sid,serial#）保持一致，阻塞链才能关联
                blocker = f"{blocker},{row.get('blocker_serial')}"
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
                    blocking_session_id=str(blocker) if blocker is not None else None,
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

    def parse_metrics(
        self,
        stats: dict[str, float],
        counts: dict[str, Any],
        capacity: Sequence[dict[str, Any]],
        now_monotonic: float,
    ) -> list[MetricSample]:
        metrics: list[MetricSample] = []

        def add(name: str, value: Any) -> None:
            if value is None:
                return
            metrics.append(MetricSample(name=name, value=float(value)))

        add("connections_total", counts.get("connections_total"))
        add("sessions_active", counts.get("sessions_active"))
        add("blocking_sessions", counts.get("blocking_sessions"))
        add("slow_queries", counts.get("slow_queries"))

        metrics.extend(self.parse_capacity_metrics(capacity))

        logical = stats.get("session logical reads")
        physical = stats.get("physical reads")
        if logical and logical > 0:
            add("cache_hit_ratio", (logical - (physical or 0.0)) / logical * 100.0)

        counters = {
            "execute_count": stats.get("execute count", 0.0),
            "transactions": stats.get("user commits", 0.0) + stats.get("user rollbacks", 0.0),
        }
        if self._last_ts is not None:
            dt = now_monotonic - self._last_ts
            if dt > 0:
                delta_q = counters["execute_count"] - self._last_counters.get("execute_count", 0.0)
                delta_t = counters["transactions"] - self._last_counters.get("transactions", 0.0)
                if delta_q >= 0:
                    add("qps", delta_q / dt)
                if delta_t >= 0:
                    add("tps", delta_t / dt)
        self._last_ts = now_monotonic
        self._last_counters = counters
        return metrics

    @staticmethod
    def parse_capacity_metrics(
        capacity: Sequence[dict[str, Any]],
    ) -> list[MetricSample]:
        """数据库容量指标（可选指标，失败时返回空列表）。"""
        if not capacity:
            return []
        used = capacity[0].get("used_bytes")
        total = capacity[0].get("total_bytes")
        if used is None or not total:
            return []
        return [
            MetricSample(name="capacity_used_pct", value=float(used) / float(total) * 100.0),
            MetricSample(name="database_size_bytes", value=float(total)),
        ]

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        """读取 ADR 告警日志（V$DIAG_ALERT_EXT），过滤告警与 ORA- 错误。

        1.4.1：按时间窗读取（7 天 → 超时后收窄到 1 天），避免 ADR 目录过大时
        全量扫描导致驱动级查询超时。
        """
        rows: list[dict[str, Any]] | None = None
        last_exc: BaseException | None = None
        for days in ALERT_LOG_WINDOW_DAYS:
            try:
                rows = await self._fetch(
                    ALERT_LOG_SQL.format(days=days, limit=int(max_lines)),
                    label="alert_log",
                )
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 - 仅超时才收窄窗口重试
                if not is_query_timeout(exc):
                    raise
                last_exc = exc
                logger.warning(
                    "Oracle 告警日志读取超时（时间窗 %s 天），尝试收窄时间窗重试: %s",
                    days,
                    exc,
                )
        if rows is None:
            raise last_exc if last_exc is not None else RuntimeError("告警日志读取失败")
        lines = [
            f"{row.get('log_ts')} [{row.get('alert_level')}] {row.get('text')}"
            for row in reversed(rows)
        ]
        return lines
