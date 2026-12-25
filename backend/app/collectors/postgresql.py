"""PostgreSQL 采集器（免 Agent，仅只读系统视图）。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import asyncpg

from app.collectors.base import (
    BaseCollector,
    MetricSample,
    SessionSnapshot,
    normalize_sql,
)
from app.collectors.waits import classify

SESSION_SQL = """
SELECT pid::text AS session_id,
       usename AS db_user,
       COALESCE(client_addr::text, 'local') AS client_addr,
       COALESCE(state, 'unknown') AS status,
       datname AS database_name,
       wait_event,
       wait_event_type,
       query,
       query_start,
       state_change,
       pg_blocking_pids(pid) AS blockers
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND pid <> pg_backend_pid()
"""

METRIC_SQL = """
SELECT a.connections_total,
       a.sessions_active,
       a.blocking_sessions,
       a.slow_queries,
       d.xact_commit,
       d.xact_rollback,
       d.blks_hit,
       d.blks_read,
       current_setting('max_connections')::int AS max_connections,
       pg_size_bytes(current_setting('track_activity_query_size'))::int AS track_activity_query_size
FROM (
    SELECT count(*) FILTER (WHERE backend_type = 'client backend') AS connections_total,
           count(*) FILTER (WHERE backend_type = 'client backend' AND state = 'active') AS sessions_active,
           count(*) FILTER (WHERE backend_type = 'client backend'
                              AND cardinality(pg_blocking_pids(pid)) > 0) AS blocking_sessions,
           count(*) FILTER (WHERE state = 'active'
                              AND now() - query_start > interval '5 seconds') AS slow_queries
    FROM pg_stat_activity
) a
CROSS JOIN (
    SELECT COALESCE(xact_commit, 0) AS xact_commit,
           COALESCE(xact_rollback, 0) AS xact_rollback,
           COALESCE(blks_hit, 0) AS blks_hit,
           COALESCE(blks_read, 0) AS blks_read
    FROM pg_stat_database WHERE datname = current_database()
) d
"""

DB_SIZE_SQL = "SELECT pg_database_size(current_database()) AS database_size_bytes"
# pg_database_size 在部分环境接近 100ms，容量指标变化慢，按 TTL 缓存避免拖慢 5s 采集
DB_SIZE_TTL_S = 60.0
# 连接建立（TCP/认证）与查询超时分开：Windows 等环境下建连偶发秒级抖动，2s 过于激进
CONNECT_TIMEOUT_S = 5.0

# 错误日志读取：定位当前日志文件 → 取文件大小 → 只读末尾一段，避免整文件读入
LOG_CURRENT_FILE_SQL = "SELECT pg_current_logfile() AS path"
LOG_SIZE_SQL = "SELECT (pg_stat_file($1)).size AS size"
LOG_READ_SQL = "SELECT pg_read_file($1, $2, $3) AS content"
LOG_TAIL_BYTES = 400_000
# 日志行首时间用的是 log_timezone（不是会话 TimeZone），据此换算 UTC 偏移
LOG_TZ_SQL = (
    "SELECT (now() AT TIME ZONE current_setting('log_timezone')) "
    "- (now() AT TIME ZONE 'UTC') AS offset"
)

# 行首时间：2026-12-22 17:15:01.263（后面可能跟 CST 之类缩写或 +08:00）
_LOG_HEAD_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
)
# 已带数字偏移/Z 的时间不再改写
_TS_OFFSET_RE = re.compile(r"^(?:Z|[+-]\d{2}:?\d{2})(?=\s|$)")
# 需要替换成数字偏移的时区标记：CST / UTC / +08 等（必须紧跟空白，避免误吃 ERROR: 之类前缀）
_TZ_TOKEN_RE = re.compile(r"^(?:[A-Za-z]{2,6}|[+-]\d{2})(?=\s)")


class PostgreSQLCollector(BaseCollector):
    db_type = "postgresql"

    def __init__(self, conn, timeout_s: float = 2.0) -> None:
        super().__init__(conn, timeout_s)
        self._conn: asyncpg.Connection | None = None
        self._last_ts: float | None = None
        self._last_counters: dict[str, float] = {}
        self._db_size: float | None = None
        self._db_size_ts: float | None = None
        # 日志时间换算：log_timezone 偏移（首次读取后缓存）
        self._log_tz_offset: timedelta | None = None
        self._log_tz_loaded = False

    async def open(self) -> None:
        if self._conn is not None:
            return
        self._conn = await asyncpg.connect(
            host=self.conn.host,
            port=self.conn.port,
            user=self.conn.username,
            password=self.conn.password,
            database=self.conn.database or "postgres",
            timeout=max(self.timeout_s, CONNECT_TIMEOUT_S),
            server_settings={"application_name": "dbops"},
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _fetch(self, sql: str) -> list[dict[str, Any]]:
        await self.open()
        assert self._conn is not None
        rows = await self._conn.fetch(sql)
        return [dict(r) for r in rows]

    async def fetch_version(self) -> str:
        rows = await self._fetch("SELECT version() AS version")
        return str(rows[0]["version"])

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        return self.parse_sessions(await self._fetch(SESSION_SQL))

    async def fetch_metrics(self) -> list[MetricSample]:
        rows = await self._fetch(METRIC_SQL)
        now_monotonic = time.monotonic()
        return self.parse_metrics(rows, now_monotonic)

    async def fetch_optional_metrics(self) -> list[MetricSample]:
        """数据库容量单独采集：pg_database_size 在冷缓存/大库上可能超过采集超时。"""
        now_monotonic = time.monotonic()
        if (
            self._db_size is None
            or self._db_size_ts is None
            or now_monotonic - self._db_size_ts >= DB_SIZE_TTL_S
        ):
            size_rows = await self._fetch(DB_SIZE_SQL)
            self._db_size = float(size_rows[0]["database_size_bytes"])
            self._db_size_ts = now_monotonic
        return [MetricSample(name="database_size_bytes", value=self._db_size)]

    # ---- 纯解析（可单测） ----
    @staticmethod
    def parse_sessions(rows: Sequence[dict[str, Any]]) -> list[SessionSnapshot]:
        sessions: list[SessionSnapshot] = []
        now_utc = None
        for row in rows:
            blockers = row.get("blockers") or []
            if isinstance(blockers, (list, tuple)):
                blocker = str(blockers[0]) if blockers else None
            else:
                blocker = str(blockers) if blockers else None
            wait_event = row.get("wait_event")
            wait_event_type = row.get("wait_event_type")
            cls = (
                classify("postgresql", wait_event, wait_event_type)
                if wait_event
                else classify("postgresql", None)
            )
            query_start = row.get("query_start")
            run_time = None
            now_utc = now_utc or datetime.now(timezone.utc)
            if query_start is not None:
                run_time = max((now_utc - query_start).total_seconds(), 0.0)
            # PG 无直接等待时长：以 state_change 至今近似当前等待时长；
            # 客户端空闲等待（Client*）不计入，避免长连接空闲放大等待统计。
            wait_ms = 0
            state_change = row.get("state_change")
            if wait_event and wait_event_type != "Client" and state_change is not None:
                wait_ms = max(int((now_utc - state_change).total_seconds() * 1000), 0)
            sessions.append(
                SessionSnapshot(
                    session_id=str(row.get("session_id")),
                    db_user=row.get("db_user"),
                    client_addr=row.get("client_addr"),
                    status=row.get("status"),
                    wait_event=wait_event,
                    wait_class=cls.wait_class if wait_event else None,
                    wait_resource=cls.wait_resource if wait_event else None,
                    wait_ms=wait_ms,
                    blocking_session_id=blocker,
                    sql_text=normalize_sql(row.get("query")),
                    run_time_s=run_time,
                    # v1.7：仅补充数据库名；PG 默认无按会话 CPU/读写统计
                    database_name=row.get("database_name"),
                )
            )
        return sessions

    def parse_metrics(self, rows: Sequence[dict[str, Any]], now_monotonic: float) -> list[MetricSample]:
        if not rows:
            return []
        row = rows[0]
        metrics: list[MetricSample] = []

        def add(name: str, value: Any) -> None:
            if value is None:
                return
            metrics.append(MetricSample(name=name, value=float(value)))

        connections = row.get("connections_total")
        max_conn = row.get("max_connections")
        add("connections_total", connections)
        add("sessions_active", row.get("sessions_active"))
        add("blocking_sessions", row.get("blocking_sessions"))
        add("slow_queries", row.get("slow_queries"))
        add("database_size_bytes", row.get("database_size_bytes"))
        add("sql_text_limit_bytes", row.get("track_activity_query_size"))
        if connections is not None and max_conn:
            add("connections_used_pct", float(connections) / float(max_conn) * 100.0)

        hit = row.get("blks_hit") or 0
        read = row.get("blks_read") or 0
        if hit + read > 0:
            add("cache_hit_ratio", float(hit) / float(hit + read) * 100.0)

        counters = {
            "xact_commit": float(row.get("xact_commit") or 0),
            "xact_rollback": float(row.get("xact_rollback") or 0),
        }
        if self._last_ts is not None:
            dt = now_monotonic - self._last_ts
            if dt > 0:
                commits = counters["xact_commit"] - self._last_counters.get("xact_commit", 0)
                rollbacks = counters["xact_rollback"] - self._last_counters.get("xact_rollback", 0)
                if commits >= 0 and rollbacks >= 0:
                    add("tps", (commits + rollbacks) / dt)
        self._last_ts = now_monotonic
        self._last_counters = counters
        return metrics

    async def _fetch_with_args(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        await self.open()
        assert self._conn is not None
        rows = await self._conn.fetch(sql, *args)
        return [dict(r) for r in rows]

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        """读取 logging_collector 当前日志文件末尾（需 pg_read_server_files）。"""
        current = await self._fetch_with_args(LOG_CURRENT_FILE_SQL)
        path = current[0]["path"] if current else None
        if not path:
            raise RuntimeError(
                "logging_collector 未开启：pg_current_logfile() 返回空；"
                "请在 postgresql.conf 设置 logging_collector=on 后重启数据库"
            )
        size_rows = await self._fetch_with_args(LOG_SIZE_SQL, path)
        size = int(size_rows[0]["size"] or 0)
        if size <= 0:
            return []
        length = min(size, LOG_TAIL_BYTES)
        offset = size - length
        content_rows = await self._fetch_with_args(LOG_READ_SQL, path, offset, length)
        content = str(content_rows[0]["content"] or "")
        lines = self.parse_log_lines(content, max_lines)
        tz_offset = await self.log_timezone_offset()
        if tz_offset is None:
            return lines
        return self.normalize_timestamps(lines, tz_offset)

    async def log_timezone_offset(self) -> timedelta | None:
        """log_timezone 相对 UTC 的偏移（首次读取后缓存；取不到返回 None）。"""
        if self._log_tz_loaded:
            return self._log_tz_offset
        self._log_tz_loaded = True
        try:
            rows = await self._fetch_with_args(LOG_TZ_SQL)
        except Exception:  # noqa: BLE001 - 时区取不到只影响时间换算，不影响采集
            self._log_tz_offset = None
            return None
        value = rows[0]["offset"] if rows else None
        self._log_tz_offset = value if isinstance(value, timedelta) else None
        return self._log_tz_offset

    @staticmethod
    def normalize_timestamps(lines: list[str], offset: timedelta) -> list[str]:
        """把行首时间补成带数字偏移的形式（PG 日志只写 CST 之类缩写）。

        `parse_line` 对无时区标记的时间按 UTC 处理，若不补偏移，
        非 UTC 时区的库日志会整体偏移若干小时；已带 Z/±HH:MM 的行保持原样。
        """
        total_minutes = int(offset.total_seconds() // 60)
        sign = "+" if total_minutes >= 0 else "-"
        hours, minutes = divmod(abs(total_minutes), 60)
        suffix = f"{sign}{hours:02d}:{minutes:02d}"
        normalized: list[str] = []
        for line in lines:
            match = _LOG_HEAD_RE.match(line)
            if not match:
                normalized.append(line)
                continue
            rest = line[match.end():].lstrip()
            if _TS_OFFSET_RE.match(rest):
                normalized.append(line)
                continue
            token = _TZ_TOKEN_RE.match(rest)
            tail = rest[token.end():].lstrip() if token else rest
            normalized.append(f"{match.group('date')} {match.group('time')}{suffix} {tail}")
        return normalized

    @staticmethod
    def parse_log_lines(content: str, max_lines: int) -> list[str]:
        lines = [line for line in content.splitlines() if line.strip()]
        return lines[-max_lines:]
