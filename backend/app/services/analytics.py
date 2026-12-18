"""只读查询服务：仪表盘、会话、阻塞、等待事件、回放。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from app.core.timeutil import bucket_size_for_range


def _to_epoch_bucket_sql(bucket_seconds: int, column: str = "ts") -> str:
    return (
        f"to_timestamp(floor(extract(epoch from {column}) / {bucket_seconds}) * {bucket_seconds})"
    )


async def latest_snapshot_ts(pool: asyncpg.Pool, instance_id: int) -> datetime | None:
    return await pool.fetchval(
        "SELECT max(ts) FROM session_snapshots WHERE instance_id = $1", instance_id
    )


async def latest_metric_at(
    pool: asyncpg.Pool, instance_id: int, name: str
) -> tuple[datetime | None, float | None]:
    """返回指定指标最近一次采集时刻与数值。"""
    row = await pool.fetchrow(
        """
        SELECT ts, value FROM metrics
        WHERE instance_id = $1 AND metric_name = $2
        ORDER BY ts DESC LIMIT 1
        """,
        instance_id,
        name,
    )
    if row is None:
        return None, None
    return row["ts"], float(row["value"])


async def sql_source_limit(pool: asyncpg.Pool, instance_id: int) -> int | None:
    """源库对 SQL 文本的保留上限（字节），用于页面标注。"""
    _, value = await latest_metric_at(pool, instance_id, "sql_text_limit_bytes")
    return int(value) if value is not None else None


async def snapshot_at_or_before(
    pool: asyncpg.Pool, instance_id: int, ts: datetime
) -> datetime | None:
    return await pool.fetchval(
        "SELECT max(ts) FROM session_snapshots WHERE instance_id = $1 AND ts <= $2",
        instance_id,
        ts,
    )


async def exact_snapshot_ts(
    pool: asyncpg.Pool, instance_id: int, ts: datetime
) -> datetime | None:
    """精确命中某个采集时刻（v2.1 趋势图跳转：图点即快照时刻）。"""
    return await pool.fetchval(
        "SELECT max(ts) FROM session_snapshots WHERE instance_id = $1 AND ts = $2",
        instance_id,
        ts,
    )


async def snapshot_blocking_total(
    pool: asyncpg.Pool, instance_id: int, ts: datetime | None
) -> int:
    """指定快照内被阻塞会话数（blocking_session_id 非空），用于页面对照图上数值。"""
    if ts is None:
        return 0
    value = await pool.fetchval(
        "SELECT count(*) FROM session_snapshots "
        "WHERE instance_id = $1 AND ts = $2 AND blocking_session_id IS NOT NULL",
        instance_id,
        ts,
    )
    return int(value or 0)


async def fetch_sessions_at(pool: asyncpg.Pool, instance_id: int, ts: datetime) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT s.session_id, s.db_user, s.client_addr, s.status, s.wait_event, s.wait_class,
               s.wait_resource, s.wait_ms, s.blocking_session_id, s.run_time_s, t.text AS sql_text
        FROM session_snapshots s
        LEFT JOIN sql_text t ON t.hash = s.sql_hash
        WHERE s.instance_id = $1 AND s.ts = $2
        ORDER BY s.session_id
        """,
        instance_id,
        ts,
    )
    return [dict(r) for r in rows]


async def sessions_at_latest(
    pool: asyncpg.Pool,
    instance_id: int,
    db_user: str | None = None,
    client_addr: str | None = None,
    wait_class: str | None = None,
    wait_event: str | None = None,
    status: str | None = None,
    search: str | None = None,
    limit: int = 500,
) -> tuple[datetime | None, list[dict[str, Any]]]:
    ts = await latest_snapshot_ts(pool, instance_id)
    if ts is None:
        return None, []
    rows = await fetch_sessions_at(pool, instance_id, ts)
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if db_user and row["db_user"] != db_user:
            continue
        if client_addr and client_addr not in (row["client_addr"] or ""):
            continue
        if wait_class and (row["wait_class"] or "") != wait_class:
            continue
        if wait_event and (row["wait_event"] or "") != wait_event:
            continue
        if status and (row["status"] or "").upper() != status.upper():
            continue
        if search:
            needle = search.lower()
            haystack = f"{row['session_id']} {row['sql_text'] or ''} {row['db_user'] or ''}".lower()
            if needle not in haystack:
                continue
        filtered.append(row)
        if len(filtered) >= limit:
            break
    return ts, filtered


async def latest_snapshot_ts_in(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    wait_event: str | None = None,
) -> datetime | None:
    """返回时间窗口内最近一个快照时刻；指定 wait_event 时要求该快照包含该事件。"""
    if wait_event:
        return await pool.fetchval(
            """
            SELECT max(ts) FROM session_snapshots
            WHERE instance_id = $1 AND ts >= $2 AND ts <= $3 AND wait_event = $4
            """,
            instance_id,
            start,
            end,
            wait_event,
        )
    return await pool.fetchval(
        """
        SELECT max(ts) FROM session_snapshots
        WHERE instance_id = $1 AND ts >= $2 AND ts <= $3
        """,
        instance_id,
        start,
        end,
    )


WAIT_SESSION_SORT_COLUMNS = {"wait_ms": "s.wait_ms", "ts": "s.ts"}
async def wait_sessions_page(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    event: str | None = None,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = "wait_ms",
    sort_order: str = "desc",
) -> dict[str, Any]:
    """等待事件会话明细：服务端分页 + 排序，返回窗口内全部等待会话。"""
    sort_column = WAIT_SESSION_SORT_COLUMNS.get(sort_by, "s.wait_ms")
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"

    where = [
        "s.instance_id = $1",
        "s.ts >= $2",
        "s.ts <= $3",
        "s.wait_event IS NOT NULL",
        "s.wait_event <> ''",
    ]
    params: list[Any] = [instance_id, start, end]
    if event:
        params.append(event)
        where.append(f"s.wait_event = ${len(params)}")
    where_sql = " AND ".join(where)

    total = await pool.fetchval(
        f"SELECT count(*) FROM session_snapshots s WHERE {where_sql}", *params
    )

    params.append(page_size)
    limit_index = len(params)
    params.append((page - 1) * page_size)
    offset_index = len(params)
    rows = await pool.fetch(
        f"""
        SELECT s.ts, s.session_id, s.db_user, s.client_addr, s.wait_event, s.wait_class,
               s.wait_ms, t.text AS sql_text
        FROM session_snapshots s
        LEFT JOIN sql_text t ON t.hash = s.sql_hash
        WHERE {where_sql}
        ORDER BY {sort_column} {direction}, s.ts DESC, s.session_id
        LIMIT ${limit_index} OFFSET ${offset_index}
        """,
        *params,
    )
    return {"total": int(total or 0), "items": [dict(r) for r in rows]}


async def top_waits(
    pool: asyncpg.Pool,
    start: datetime,
    end: datetime,
    limit: int = 10,
    instance_id: int | None = None,
    event: str | None = None,
) -> list[dict[str, Any]]:
    where = ["ts >= $1", "ts <= $2"]
    params: list[Any] = [start, end]
    if instance_id is not None:
        params.append(instance_id)
        where.append(f"instance_id = ${len(params)}")
    if event:
        params.append(event)
        where.append(f"event_name = ${len(params)}")
    params.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT event_name, wait_class, sum(wait_ms)::bigint AS total_ms,
               count(*)::bigint AS samples, count(DISTINCT session_id)::bigint AS sessions
        FROM wait_events WHERE {' AND '.join(where)}
        GROUP BY event_name, wait_class
        ORDER BY total_ms DESC LIMIT ${len(params)}
        """,
        *params,
    )
    return [dict(r) for r in rows]


async def wait_class_summary(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    event: str | None = None,
) -> list[dict[str, Any]]:
    where = ["instance_id = $1", "ts >= $2", "ts <= $3"]
    params: list[Any] = [instance_id, start, end]
    if event:
        params.append(event)
        where.append(f"event_name = ${len(params)}")
    rows = await pool.fetch(
        f"""
        SELECT wait_class, sum(wait_ms)::bigint AS total_ms, count(*)::bigint AS samples
        FROM wait_events WHERE {' AND '.join(where)}
        GROUP BY wait_class ORDER BY total_ms DESC
        """,
        *params,
    )
    return [dict(r) for r in rows]


async def wait_trend(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    bucket_seconds: int,
    event: str | None = None,
) -> list[dict[str, Any]]:
    bucket_sql = _to_epoch_bucket_sql(bucket_seconds)
    where = ["instance_id = $1", "ts >= $2", "ts <= $3"]
    params: list[Any] = [instance_id, start, end]
    if event:
        params.append(event)
        where.append(f"event_name = ${len(params)}")
    rows = await pool.fetch(
        f"""
        SELECT {bucket_sql} AS bucket, wait_class, sum(wait_ms)::bigint AS total_ms
        FROM wait_events WHERE {' AND '.join(where)}
        GROUP BY bucket, wait_class ORDER BY bucket
        """,
        *params,
    )
    return [dict(r) for r in rows]


async def wait_event_options(
    pool: asyncpg.Pool, instance_id: int, start: datetime, end: datetime, limit: int = 200
) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT event_name, wait_class, count(*)::bigint AS samples
        FROM wait_events
        WHERE instance_id = $1 AND ts >= $2 AND ts <= $3
        GROUP BY event_name, wait_class
        ORDER BY samples DESC, event_name
        LIMIT $4
        """,
        instance_id,
        start,
        end,
        limit,
    )
    return [dict(r) for r in rows]


async def session_trend(
    pool: asyncpg.Pool,
    start: datetime,
    end: datetime,
    bucket_seconds: int | None = None,
    instance_id: int | None = None,
) -> list[dict[str, Any]]:
    if bucket_seconds is None:
        bucket_seconds = bucket_size_for_range(int((end - start).total_seconds()))
    bucket_sql = _to_epoch_bucket_sql(bucket_seconds)
    if instance_id is None:
        rows = await pool.fetch(
            f"""
            SELECT {bucket_sql} AS bucket, sum(value) AS value
            FROM metrics
            WHERE metric_name = 'sessions_active' AND ts >= $1 AND ts <= $2
            GROUP BY bucket ORDER BY bucket
            """,
            start,
            end,
        )
    else:
        rows = await pool.fetch(
            f"""
            SELECT {bucket_sql} AS bucket, sum(value) AS value
            FROM metrics
            WHERE metric_name = 'sessions_active' AND instance_id = $1 AND ts >= $2 AND ts <= $3
            GROUP BY bucket ORDER BY bucket
            """,
            instance_id,
            start,
            end,
        )
    return [{"ts": r["bucket"], "value": float(r["value"] or 0)} for r in rows]


async def instance_trend_by_type(
    pool: asyncpg.Pool, start: datetime, end: datetime, bucket_seconds: int | None = None
) -> list[dict[str, Any]]:
    if bucket_seconds is None:
        bucket_seconds = bucket_size_for_range(int((end - start).total_seconds()))
    bucket_sql = _to_epoch_bucket_sql(bucket_seconds)
    rows = await pool.fetch(
        f"""
        SELECT {bucket_sql} AS bucket, i.db_type, sum(m.value) AS value
        FROM metrics m JOIN instances i ON i.id = m.instance_id
        WHERE m.metric_name = 'sessions_active' AND m.ts >= $1 AND m.ts <= $2
        GROUP BY bucket, i.db_type ORDER BY bucket
        """,
        start,
        end,
    )
    return [
        {"ts": r["bucket"], "db_type": r["db_type"], "value": float(r["value"] or 0)}
        for r in rows
    ]


async def latest_metrics(
    pool: asyncpg.Pool,
    instance_id: int,
    metric_names: Sequence[str] | None = None,
) -> dict[str, float]:
    """返回每个指标的最新值。

    v2.3：传入指标清单时按 (instance_id, metric_name, ts) 逐项走索引取 LIMIT 1。
    v2.5：去掉整表 DISTINCT 预检查——不存在的指标由 LATERAL 自然丢弃，
    直接依赖 idx_metrics_inst_name_ts 反向扫描，避免 7 天以上数据量下的全表聚合。
    """
    if metric_names:
        rows = await pool.fetch(
            """
            SELECT name AS metric_name, m.value
            FROM unnest($2::text[]) AS name
            JOIN LATERAL (
                SELECT value FROM metrics
                WHERE instance_id = $1 AND metric_name = name
                ORDER BY ts DESC
                LIMIT 1
            ) m ON TRUE
            """,
            instance_id,
            list(metric_names),
        )
        return {r["metric_name"]: float(r["value"]) for r in rows}
    rows = await pool.fetch(
        """
        SELECT DISTINCT ON (metric_name) metric_name, value
        FROM metrics WHERE instance_id = $1
        ORDER BY metric_name, ts DESC
        """,
        instance_id,
    )
    return {r["metric_name"]: float(r["value"]) for r in rows}


async def metric_series(
    pool: asyncpg.Pool,
    instance_id: int,
    metric_names: list[str],
    start: datetime,
    end: datetime,
    bucket_seconds: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if bucket_seconds is None:
        bucket_seconds = bucket_size_for_range(int((end - start).total_seconds()))
    bucket_sql = _to_epoch_bucket_sql(bucket_seconds)
    rows = await pool.fetch(
        f"""
        SELECT {bucket_sql} AS bucket, metric_name, avg(value) AS value
        FROM metrics
        WHERE instance_id = $1 AND metric_name = ANY($2::text[]) AND ts >= $3 AND ts <= $4
        GROUP BY bucket, metric_name ORDER BY bucket
        """,
        instance_id,
        metric_names,
        start,
        end,
    )
    result: dict[str, list[dict[str, Any]]] = {name: [] for name in metric_names}
    for row in rows:
        result.setdefault(row["metric_name"], []).append(
            {"ts": row["bucket"], "value": float(row["value"] or 0)}
        )
    return result


# v2.5：原始趋势的时间点以该指标为准（每次采集必写），避免为取时间点集合
# 扫描窗口内全部指标行；该指标缺失时回退到原有 DISTINCT ts 逻辑。
RAW_TIMESTAMP_METRIC = "sessions_active"

# 1.1：抽稀取点与精确取数合并为一条 SQL（参数：实例、参考指标、起、止、最大点数、指标清单）
# 取数走 picked 时间点数组，避免规划器退化成扫描窗口内全部指标行（实测 413ms → 92ms）
_RAW_REF_SQL = """
WITH ref AS MATERIALIZED (
    SELECT ts FROM metrics
    WHERE instance_id = $1 AND metric_name = $2
      AND ts >= $3 AND ts <= $4
),
counted AS (SELECT count(*) AS total FROM ref),
targets AS (
    -- 等间隔保留首尾与均匀分布的点，最多 max_points 个
    SELECT DISTINCT
           round(i * (counted.total - 1)::numeric / GREATEST($5 - 1, 1))::bigint AS idx
    FROM counted CROSS JOIN generate_series(0, $5 - 1) AS i
),
ranked AS MATERIALIZED (
    SELECT ts, row_number() OVER (ORDER BY ts) - 1 AS rn FROM ref
),
picked AS MATERIALIZED (
    SELECT ranked.ts FROM ranked JOIN targets ON targets.idx = ranked.rn
),
picked_ts AS MATERIALIZED (SELECT array_agg(ts) AS ts FROM picked)
SELECT m.ts, m.metric_name, m.value
FROM picked_ts CROSS JOIN metrics m
WHERE m.instance_id = $1 AND m.metric_name = ANY($6::text[])
  AND m.ts = ANY(picked_ts.ts)
ORDER BY m.ts
"""

# 参考指标缺失时的兼容口径（参数：实例、指标清单、起、止、最大点数），与改造前一致
_RAW_FALLBACK_SQL = """
WITH ref AS MATERIALIZED (
    SELECT DISTINCT ts FROM metrics
    WHERE instance_id = $1 AND metric_name = ANY($2::text[])
      AND ts >= $3 AND ts <= $4
),
counted AS (SELECT count(*) AS total FROM ref),
targets AS (
    SELECT DISTINCT
           round(i * (counted.total - 1)::numeric / GREATEST($5 - 1, 1))::bigint AS idx
    FROM counted CROSS JOIN generate_series(0, $5 - 1) AS i
),
ranked AS MATERIALIZED (
    SELECT ts, row_number() OVER (ORDER BY ts) - 1 AS rn FROM ref
),
picked AS MATERIALIZED (
    SELECT ranked.ts FROM ranked JOIN targets ON targets.idx = ranked.rn
),
picked_ts AS MATERIALIZED (SELECT array_agg(ts) AS ts FROM picked)
SELECT m.ts, m.metric_name, m.value
FROM picked_ts CROSS JOIN metrics m
WHERE m.instance_id = $1 AND m.metric_name = ANY($2::text[])
  AND m.ts = ANY(picked_ts.ts)
ORDER BY m.ts
"""


async def metric_series_raw(
    pool: asyncpg.Pool,
    instance_id: int,
    metric_names: list[str],
    start: datetime,
    end: datetime,
    max_points: int = 500,
) -> dict[str, list[dict[str, Any]]]:
    """v2.1：按每次采集的原始点返回指标（不取时间桶平均）。

    点数超过 max_points 时按时间等间隔抽稀，抽稀只减少点、不改变保留点的原始值；
    各指标共享同一批时间点，保证图上任一点对应唯一一次采集快照。
    抽稀在数据库内完成，避免把 7 天原始点全部传输到应用层。

    1.1：把「EXISTS 探测 + 抽稀取点 + 精确取数」三次往返合并为一次；
    参考指标（sessions_active）在窗口内没有数据时，回退到 DISTINCT ts 口径，
    与改造前的语义保持一致（仅多一次往返，属低频分支）。
    """
    rows = await pool.fetch(
        _RAW_REF_SQL,
        instance_id,
        RAW_TIMESTAMP_METRIC,
        start,
        end,
        max_points,
        metric_names,
    )
    if not rows:
        rows = await pool.fetch(
            _RAW_FALLBACK_SQL,
            instance_id,
            metric_names,
            start,
            end,
            max_points,
        )

    result: dict[str, list[dict[str, Any]]] = {name: [] for name in metric_names}
    for row in rows:
        result.setdefault(row["metric_name"], []).append(
            {"ts": row["ts"], "value": float(row["value"] or 0)}
        )
    return result


async def align_raw_session_series(
    pool: asyncpg.Pool,
    instance_id: int,
    series: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """v2.3：概览原始点的活跃/阻塞会话按同一 ts 的快照行数覆盖。

    历史指标可能来自旧版本口径（含监控账号/空 SQL 会话），直接展示会与
    下钻明细不一致；这里一次性批量统计窗口内各图点时刻的快照行数，
    保证「图上数值 = 该时刻快照行数」，无快照的时间点保留原指标值。
    """
    timestamps = sorted(
        {
            point["ts"]
            for name in ("sessions_active", "blocking_sessions")
            for point in series.get(name) or []
        }
    )
    if not timestamps:
        return series
    rows = await pool.fetch(
        """
        SELECT ts,
               count(*) AS total,
               count(*) FILTER (WHERE blocking_session_id IS NOT NULL) AS blocking
        FROM session_snapshots
        WHERE instance_id = $1 AND ts = ANY($2::timestamptz[])
        GROUP BY ts
        """,
        instance_id,
        timestamps,
    )
    if not rows:
        return series
    counts = {
        row["ts"]: (int(row["total"]), int(row["blocking"])) for row in rows
    }
    for name, index in (("sessions_active", 0), ("blocking_sessions", 1)):
        for point in series.get(name) or []:
            hit = counts.get(point["ts"])
            if hit is not None:
                point["value"] = float(hit[index])
    return series


async def latest_status_values(pool: asyncpg.Pool, metric_name: str) -> dict[int, float]:
    """每个实例该指标的最新值。

    用 LATERAL + LIMIT 1 走 (instance_id, ts, metric_name) 主键反向扫描，
    避免 DISTINCT ON 对整张 metrics 表做全量排序。
    """
    rows = await pool.fetch(
        """
        SELECT i.id AS instance_id, m.value
        FROM instances i
        JOIN LATERAL (
            SELECT value FROM metrics
            WHERE instance_id = i.id AND metric_name = $1
            ORDER BY ts DESC
            LIMIT 1
        ) m ON TRUE
        """,
        metric_name,
    )
    return {int(r["instance_id"]): float(r["value"]) for r in rows}


async def instance_health(
    pool: asyncpg.Pool, abnormal_factor: int, now: datetime
) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT i.id, i.name, i.db_type, i.host, i.port, i.database_name, i.environment,
               i.enabled, i.username, i.business_system, i.remark, i.created_at,
               i.sample_interval_s,
               st.last_collect_at, st.last_success_at, st.last_error, st.consecutive_failures,
               st.current_interval_s, st.total_collections, st.total_failures,
               st.last_queue_ms, st.last_connect_ms, st.last_collect_ms,
               st.last_stage_timings, st.skipped_ticks
        FROM instances i LEFT JOIN instance_status st ON st.instance_id = i.id
        ORDER BY i.id
        """
    )
    latest_sessions = await latest_status_values(pool, "sessions_active")
    latest_blocking = await latest_status_values(pool, "blocking_sessions")
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        stage_timings = item.get("last_stage_timings")
        if isinstance(stage_timings, str):
            try:
                item["last_stage_timings"] = json.loads(stage_timings)
            except ValueError:
                item["last_stage_timings"] = None
        last_success = row["last_success_at"]
        interval = int(row["current_interval_s"] or 5)
        if last_success is None:
            # 新增实例尚未完成首次采集：在「创建时间 + 间隔 × 异常因子」宽限期内不判异常，
            # 避免把等待首次采集误报为采集失败；超过宽限仍无成功记录才判异常。
            created_at = row["created_at"]
            grace_deadline = (
                created_at + timedelta(seconds=interval * abnormal_factor)
                if created_at is not None
                else None
            )
            awaiting_first = row["last_collect_at"] is None
            stale = not (
                awaiting_first and grace_deadline is not None and now <= grace_deadline
            )
        else:
            stale = (now - last_success).total_seconds() > interval * abnormal_factor
        failures = int(row["consecutive_failures"] or 0)
        abnormal = bool(row["enabled"]) and (stale or failures >= 3)
        item["abnormal"] = abnormal
        item["stale"] = stale
        item["sessions_active"] = latest_sessions.get(int(row["id"]), 0.0)
        item["blocking_sessions"] = latest_blocking.get(int(row["id"]), 0.0)
        result.append(item)
    return result


# ===== v1.7 会话汇总数据 =====

# 按数据库说明性能字段不可采集的原因（空字符串表示可采集）
SESSION_PERF_REASONS: dict[str, str] = {
    "mysql": "当前数据库不支持按会话采集 CPU、逻辑读、物理读/写",
    "postgresql": (
        "当前数据库不支持按会话采集 CPU、逻辑读、物理读/写"
        "（需 pg_stat_statements，本版不开启）"
    ),
}

SESSION_SUMMARY_SORT_COLUMNS = {
    "wait_count": "wait_count",
    "avg_wait_ms": "avg_wait_ms",
    "max_wait_ms": "max_wait_ms",
    "min_wait_ms": "min_wait_ms",
    "avg_cpu_ms": "avg_cpu_ms",
    "avg_logical_reads": "avg_logical_reads",
    "avg_physical_reads": "avg_physical_reads",
    "avg_physical_writes": "avg_physical_writes",
}


async def instance_db_type(pool: asyncpg.Pool, instance_id: int) -> str | None:
    return await pool.fetchval("SELECT db_type FROM instances WHERE id = $1", instance_id)


def unsupported_session_fields(db_type: str | None) -> list[dict[str, str]]:
    """按数据库能力返回不可采集的性能字段与原因。"""
    reason = SESSION_PERF_REASONS.get(db_type or "")
    if not reason:
        return []
    return [
        {"field": field, "reason": reason}
        for field in ("cpu_ms", "logical_reads", "physical_reads", "physical_writes")
    ]


SESSION_FILTER_TEXT_FIELDS = ("db_user", "client_addr", "database_name", "status")
SESSION_FILTER_EXACT_FIELDS = ("wait_event", "wait_class")


def active_status_clause(alias: str, db_type: str | None) -> str:
    """v2.1：会话「是否活跃」按各数据库自身状态口径生成条件。

    - Oracle：ACTIVE；
    - PostgreSQL：active；
    - SQL Server：running；
    - MySQL：非空闲（Sleep/Daemon/Connect/未知空值之外视为活跃）。
    """
    if db_type == "oracle":
        return f"upper({alias}.status) = 'ACTIVE'"
    if db_type == "postgresql":
        return f"lower({alias}.status) = 'active'"
    if db_type == "sqlserver":
        return f"lower({alias}.status) = 'running'"
    return (
        f"coalesce(lower({alias}.status), '') NOT IN ('', 'sleep', 'daemon', 'connect')"
    )



def _escape_like(value: str) -> str:
    """转义 ILIKE 通配符，避免用户输入的 % / _ 扩大匹配范围。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _session_filter_clauses(
    alias: str, start_index: int, filters: dict[str, str | None]
) -> tuple[list[str], list[object], int]:
    """构造会话筛选 WHERE 子句（不含 SQL 关键字）。返回子句、参数与下一个占位符序号。"""
    clauses: list[str] = []
    params: list[object] = []
    index = start_index
    for field in SESSION_FILTER_TEXT_FIELDS:
        raw = filters.get(field)
        value = raw.strip() if isinstance(raw, str) else ""
        if not value:
            continue
        clauses.append(f"{alias}.{field} ILIKE ${index} ESCAPE '\\'")
        params.append(f"%{_escape_like(value)}%")
        index += 1
    for field in SESSION_FILTER_EXACT_FIELDS:
        raw = filters.get(field)
        value = raw.strip() if isinstance(raw, str) else ""
        if not value:
            continue
        clauses.append(f"{alias}.{field} = ${index}")
        params.append(value)
        index += 1
    return clauses, params, index


def _summary_grouped_sql(
    filters: dict[str, str | None],
    *,
    active_only: bool = False,
    db_type: str | None = None,
    parameterize_sql: bool = False,
    blocking_only: bool = False,
) -> tuple[str, list[object], int]:
    """汇总聚合 SQL。

    v2.4：默认按快照中的原样 SQL 文本分组（与原始数据页当前 SQL 一致）；
    开启 parameterize_sql 时按参数化模板分组。仅在有 SQL 关键字时连接必要表。
    1.2：blocking_only 时以阻塞键集合为候选行（不要求 wait_event 非空），
    保证「无等待事件的阻塞者」也进入汇总；每组附 first_ts/last_ts 供下钻收窄窗口。
    """
    clauses, params, index = _session_filter_clauses("s", 4, filters)
    # v2.3：汇总与原始列表统一固定过滤监控账号会话与非阻塞空 SQL 历史会话
    clauses.append(_exclude_monitor_user("s"))
    if not blocking_only:
        clauses.append(_hide_empty_idle_sessions("s"))
    if active_only:
        clauses.append(active_status_clause("s", db_type))
    joins = ""
    keyword = (filters.get("sql_keyword") or "").strip()
    if keyword:
        if parameterize_sql:
            joins = (
                "\n        LEFT JOIN sql_templates tpl"
                " ON tpl.hash = COALESCE(s.sql_template_hash, s.sql_hash)"
                "\n        LEFT JOIN sql_text sk ON sk.hash = s.sql_hash"
            )
            clauses.append(f"COALESCE(tpl.text, sk.text) ILIKE ${index} ESCAPE '\\'")
        else:
            joins = "\n        LEFT JOIN sql_text sk ON sk.hash = s.sql_hash"
            clauses.append(f"sk.text ILIKE ${index} ESCAPE '\\'")
        params.append(f"%{_escape_like(keyword)}%")
        index += 1
    extra = "".join(f"\n          AND {clause}" for clause in clauses)
    group_key = (
        "COALESCE(s.sql_template_hash, s.sql_hash)" if parameterize_sql else "s.sql_hash"
    )
    if blocking_only:
        cte = _BLOCKING_KEYS_CTE
        from_sql = (
            "session_snapshots s JOIN blocking_keys bk"
            " ON s.instance_id = $1 AND s.ts = bk.ts AND s.session_id = bk.session_id"
            f"{joins}"
        )
        wait_condition = ""
    else:
        cte = ""
        from_sql = f"session_snapshots s{joins}"
        wait_condition = "\n          AND s.wait_event IS NOT NULL AND s.wait_event <> ''"
    sql = f"""
        {cte}
        SELECT {group_key} AS template_key,
               s.database_name,
               count(*) AS wait_count,
               -- v2.2：组内出现次数最多的等待事件（并列时由数据库决定）
               mode() WITHIN GROUP (ORDER BY s.wait_event) AS wait_event,
               avg(s.wait_ms)::float8 AS avg_wait_ms,
               max(s.wait_ms) AS max_wait_ms,
               min(s.wait_ms) AS min_wait_ms,
               avg(s.cpu_delta_ms)::float8 AS avg_cpu_ms,
               max(s.cpu_delta_ms) AS max_cpu_ms,
               min(s.cpu_delta_ms) AS min_cpu_ms,
               avg(s.logical_reads_delta)::float8 AS avg_logical_reads,
               max(s.logical_reads_delta) AS max_logical_reads,
               min(s.logical_reads_delta) AS min_logical_reads,
               avg(s.physical_reads_delta)::float8 AS avg_physical_reads,
               max(s.physical_reads_delta) AS max_physical_reads,
               min(s.physical_reads_delta) AS min_physical_reads,
               avg(s.physical_writes_delta)::float8 AS avg_physical_writes,
               max(s.physical_writes_delta) AS max_physical_writes,
               min(s.physical_writes_delta) AS min_physical_writes,
               -- 1.2：该分组在窗口内的最早/最晚采样时刻（下钻用）
               min(s.ts) AS first_ts,
               max(s.ts) AS last_ts
        FROM {from_sql}
        WHERE s.instance_id = $1 AND s.ts >= $2 AND s.ts <= $3{wait_condition}{extra}
        GROUP BY 1, 2
    """
    return sql, params, index


async def session_summary_page(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    page: int = 1,
    page_size: int = 100,
    sort_by: str = "avg_wait_ms",
    sort_order: str = "desc",
    *,
    db_user: str | None = None,
    client_addr: str | None = None,
    database_name: str | None = None,
    status: str | None = None,
    wait_event: str | None = None,
    wait_class: str | None = None,
    sql_keyword: str | None = None,
    active_only: bool = False,
    db_type: str | None = None,
    parameterize_sql: bool = False,
    blocking_only: bool = False,
) -> dict[str, Any]:
    """会话汇总：默认按原样 SQL 文本 + 数据库聚合等待采样；

    parameterize_sql=True 时按参数化 SQL 模板归并；服务端筛选、排序分页。
    1.2：blocking_only=True 时只统计阻塞相关会话（含无等待事件的阻塞者），
    并返回可下钻的 sql_hash 与时间边界。
    """
    filters = {
        "db_user": db_user,
        "client_addr": client_addr,
        "database_name": database_name,
        "status": status,
        "wait_event": wait_event,
        "wait_class": wait_class,
        "sql_keyword": sql_keyword,
    }
    grouped_sql, filter_params, next_index = _summary_grouped_sql(
        filters, active_only=active_only, db_type=db_type,
        parameterize_sql=parameterize_sql, blocking_only=blocking_only,
    )
    sort_column = SESSION_SUMMARY_SORT_COLUMNS.get(sort_by, "avg_wait_ms")
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"
    # 1.2：参数化归并的分组可能覆盖多个原始 sql_hash，下钻键置空避免误筛选
    sql_hash_expr = "NULL::bigint" if parameterize_sql else "g.template_key"

    rows = await pool.fetch(
        f"""
        SELECT g.*, count(*) OVER () AS total_groups,
               {sql_hash_expr} AS sql_hash,
               COALESCE(t.text, st.text) AS sql_text
        FROM ({grouped_sql}) g
        LEFT JOIN sql_templates t ON t.hash = g.template_key
        LEFT JOIN sql_text st ON st.hash = g.template_key
        ORDER BY {sort_column} {direction} NULLS LAST, g.template_key
        LIMIT ${next_index} OFFSET ${next_index + 1}
        """,
        instance_id,
        start,
        end,
        *filter_params,
        page_size,
        max(page - 1, 0) * page_size,
    )
    if rows:
        # 窗口函数在 LIMIT 前计算，一次聚合即可得到分组总数
        total = int(rows[0]["total_groups"])
        items = [
            {key: value for key, value in dict(row).items() if key != "total_groups"}
            for row in rows
        ]
    elif page <= 1:
        # v2.5：首页无分组即窗口内无数据，无需再跑一次全量分组计数
        total = 0
        items = []
    else:
        # 仅页码越界时补一次计数（不返回明细）
        total = int(
            await pool.fetchval(
                f"SELECT count(*) FROM ({grouped_sql}) g",
                instance_id,
                start,
                end,
                *filter_params,
            )
            or 0
        )
        items = []
    return {"total": total, "items": items}


# ===== v1.7 会话原始明细 =====

SESSION_RAW_SORT_COLUMNS = {"ts": "s.ts", "wait_ms": "s.wait_ms"}

# v2.5：阻塞关系用一次非相关子查询取出（规划器会哈希为 SubPlan，只执行一次）；
# 曾尝试物化 CTE + EXISTS，在「每个时刻都有阻塞」的大区间下会退化为逐行探测。
_SESSION_RAW_BLOCKING_FILTER = """
          (
            s.blocking_session_id IS NOT NULL
            OR (s.ts, s.session_id) IN (
                SELECT bx.ts, bx.blocking_session_id
                FROM session_snapshots bx
                WHERE bx.instance_id = $1
                  AND bx.ts >= $2 AND bx.ts <= $3
                  AND bx.blocking_session_id IS NOT NULL
            )
          )
"""


def _exclude_monitor_user(alias: str) -> str:
    """过滤 db_user 等于实例监控账号的会话（大小写不敏感；账号未知时不过滤）。"""
    return (
        f"({alias}.db_user IS NULL OR lower({alias}.db_user) <> "
        f"COALESCE(lower((SELECT username FROM instances WHERE id = $1)), ''))"
    )


def _hide_empty_idle_sessions(alias: str) -> str:
    """隐藏无 SQL 且与阻塞无关的历史会话；被阻塞者与阻塞者始终保留。"""
    return f"({alias}.sql_hash IS NOT NULL OR 1 = 1 AND {_SESSION_RAW_BLOCKING_FILTER})"


# 1.2：只从阻塞行（blocking_session_id 非空）构造「被阻塞者 + 阻塞者」键集合。
# 1.1 的 (ts, session_id) IN (子查询) 在大区间会退化为 Materialize + 逐行线性探测
# （见 docs/开发计划1.2.md 的 P0 证据），这里改为键集合 UNION 后与快照表按主键连接，
# 既不依赖规划器是否能把行比较哈希化，也避免同一阻塞过滤被应用两次。
_BLOCKING_KEYS_CTE = """
        WITH blocking_keys AS (
            SELECT bx.ts, bx.session_id
            FROM session_snapshots bx
            WHERE bx.instance_id = $1 AND bx.ts >= $2 AND bx.ts <= $3
              AND bx.blocking_session_id IS NOT NULL
            UNION
            SELECT bx.ts, bx.blocking_session_id
            FROM session_snapshots bx
            WHERE bx.instance_id = $1 AND bx.ts >= $2 AND bx.ts <= $3
              AND bx.blocking_session_id IS NOT NULL
        )
"""

# 键集合只描述阻塞关系，筛选条件仍作用在快照行 s 上（与 1.1 语义一致：
# 例如「按 db_user 过滤」不能把被别人阻塞的 s1 排除掉）。
_SESSION_RAW_SELECT = """
        SELECT s.ts, s.session_id, s.database_name, s.status,
               s.wait_event, s.wait_resource, s.wait_ms,
               s.cpu_delta_ms, s.logical_reads_delta,
               s.blocking_session_id AS blocker_session_id,
               bt.text AS blocker_sql,
               bl.blocked AS blocked_sessions,
               st.text AS sql_text
        FROM {from_sql}
        LEFT JOIN sql_text st ON st.hash = s.sql_hash
        LEFT JOIN session_snapshots b
               ON b.instance_id = s.instance_id AND b.ts = s.ts
              AND b.session_id = s.blocking_session_id
        LEFT JOIN sql_text bt ON bt.hash = b.sql_hash
        LEFT JOIN LATERAL (
            SELECT string_agg(
                       w.session_id || '|' || COALESCE(left(wt.text, 120), ''),
                       '; ' ORDER BY w.session_id
                   ) AS blocked
            FROM session_snapshots w
            LEFT JOIN sql_text wt ON wt.hash = w.sql_hash
            WHERE w.instance_id = s.instance_id AND w.ts = s.ts
              AND w.blocking_session_id = s.session_id
        ) bl ON TRUE
"""


def _session_raw_where(
    *,
    db_user: str | None,
    client_addr: str | None,
    database_name: str | None,
    status: str | None,
    wait_event: str | None,
    wait_class: str | None,
    active_only: bool,
    db_type: str | None,
    exact_snapshot: bool,
    blocking_only: bool,
    sql_hash: int | None = None,
) -> tuple[str, list[object], int]:
    """构造原始明细的固定条件（实例/时间窗/七维筛选/监控账号/活跃/空 SQL 规则）。"""
    filters = {
        "db_user": db_user,
        "client_addr": client_addr,
        "database_name": database_name,
        "status": status,
        "wait_event": wait_event,
        "wait_class": wait_class,
    }
    clauses, filter_params, next_index = _session_filter_clauses("s", 4, filters)
    where = ["s.instance_id = $1", "s.ts >= $2", "s.ts <= $3", *clauses]
    if sql_hash is not None:
        # 1.2：汇总行下钻用精确 SQL 指纹，和七维筛选、阻塞开关可组合
        where.append(f"s.sql_hash = ${next_index}")
        filter_params.append(sql_hash)
        next_index += 1
    if active_only:
        where.append(active_status_clause("s", db_type))
    # v2.4：无论普通查询还是快照下钻都过滤监控账号会话（平台自身语句不进入记录）
    where.append(_exclude_monitor_user("s"))
    if not exact_snapshot and not blocking_only:
        # 1.2：仅阻塞查询的候选行全部来自阻塞键集合，该规则恒成立，不再重复应用阻塞过滤
        where.append(_hide_empty_idle_sessions("s"))
    return " AND ".join(where), filter_params, next_index


async def _session_raw_count(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    *,
    where_sql: str,
    filter_params: list[object],
    next_index: int,
    keyword: str,
    blocking_only: bool,
) -> int:
    """原始明细分页总数；仅阻塞查询先构造阻塞键集合再计数。"""
    params: list[object] = list(filter_params)
    where = where_sql
    join = ""
    if keyword:
        params.append(f"%{_escape_like(keyword)}%")
        join = " LEFT JOIN sql_text sk ON sk.hash = s.sql_hash"
        where += f" AND sk.text ILIKE ${next_index} ESCAPE '\\'"
    if blocking_only:
        # 1.2：以键集合驱动、主键半连接计数——小数据量走索引探测，
        # 大数据量由规划器改走哈希半连接；两种形态都不会退化为逐行线性探测。
        sql = f"""
            {_BLOCKING_KEYS_CTE}
            SELECT count(*) FROM blocking_keys bk
            WHERE EXISTS (
                SELECT 1 FROM session_snapshots s{join}
                WHERE {where}
                  AND s.ts = bk.ts AND s.session_id = bk.session_id
            )
        """
    else:
        sql = f"""SELECT count(*) FROM session_snapshots s{join} WHERE {where}"""
    return int(await pool.fetchval(sql, instance_id, start, end, *params) or 0)


async def session_raw_total(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    blocking_only: bool = False,
    *,
    db_user: str | None = None,
    client_addr: str | None = None,
    database_name: str | None = None,
    status: str | None = None,
    wait_event: str | None = None,
    wait_class: str | None = None,
    sql_keyword: str | None = None,
    active_only: bool = False,
    db_type: str | None = None,
    exact_snapshot: bool = False,
    sql_hash: int | None = None,
) -> int:
    """原始明细总数（与当页查询解耦，接口层可跨页码复用 TTL 内计数）。"""
    where_sql, filter_params, next_index = _session_raw_where(
        db_user=db_user,
        client_addr=client_addr,
        database_name=database_name,
        status=status,
        wait_event=wait_event,
        wait_class=wait_class,
        active_only=active_only,
        db_type=db_type,
        exact_snapshot=exact_snapshot,
        blocking_only=blocking_only,
        sql_hash=sql_hash,
    )
    return await _session_raw_count(
        pool,
        instance_id,
        start,
        end,
        where_sql=where_sql,
        filter_params=filter_params,
        next_index=next_index,
        keyword=(sql_keyword or "").strip(),
        blocking_only=blocking_only,
    )


async def session_raw_page(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    blocking_only: bool = False,
    page: int = 1,
    page_size: int = 100,
    sort_by: str = "ts",
    sort_order: str = "desc",
    *,
    db_user: str | None = None,
    client_addr: str | None = None,
    database_name: str | None = None,
    status: str | None = None,
    wait_event: str | None = None,
    wait_class: str | None = None,
    sql_keyword: str | None = None,
    active_only: bool = False,
    db_type: str | None = None,
    exact_snapshot: bool = False,
    known_total: int | None = None,
    sql_hash: int | None = None,
) -> dict[str, Any]:
    """会话原始明细：窗口内采样 + 阻塞者/被阻塞者关联，服务端筛选、排序分页。

    v2.3：普通查询固定过滤监控账号与非阻塞空 SQL 历史会话；
    v2.4：exact_snapshot（at + exact 快照下钻）也过滤监控账号，避免平台自身语句
    出现在历史记录中；空 SQL 非阻塞会话仍保留，保证快照展示完整；
    1.2：known_total 由接口层按「不含页码」的缓存键传入，翻页不重复执行全量计数；
    sql_hash 用于汇总行下钻的精确指纹筛选。
    """
    sort_column = SESSION_RAW_SORT_COLUMNS.get(sort_by, "s.ts")
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"
    where_sql, filter_params, next_index = _session_raw_where(
        db_user=db_user,
        client_addr=client_addr,
        database_name=database_name,
        status=status,
        wait_event=wait_event,
        wait_class=wait_class,
        active_only=active_only,
        db_type=db_type,
        exact_snapshot=exact_snapshot,
        blocking_only=blocking_only,
        sql_hash=sql_hash,
    )
    keyword = (sql_keyword or "").strip()
    limit_index = next_index + (1 if keyword else 0)

    # v2.5：实测（EXPLAIN）count(*) OVER () 会让按时间排序的首页查询失去
    # Index Scan + LIMIT 提前终止，大区间反而更慢；因此维持「先计数、后取当页」，
    # 当页查询依赖 (instance_id, ts DESC, session_id) 索引只读取所需行。
    total = (
        known_total
        if known_total is not None
        else await _session_raw_count(
            pool,
            instance_id,
            start,
            end,
            where_sql=where_sql,
            filter_params=filter_params,
            next_index=next_index,
            keyword=keyword,
            blocking_only=blocking_only,
        )
    )
    if total == 0:
        return {"total": 0, "items": []}

    rows_params: list[object] = list(filter_params)
    rows_where = where_sql
    extra_join = ""
    if keyword:
        rows_params.append(f"%{_escape_like(keyword)}%")
        if blocking_only:
            extra_join = " LEFT JOIN sql_text sk ON sk.hash = s.sql_hash"
            rows_where += f" AND sk.text ILIKE ${next_index} ESCAPE '\\'"
        else:
            rows_where += f" AND st.text ILIKE ${next_index} ESCAPE '\\'"

    if blocking_only:
        from_sql = (
            "blocking_keys bk JOIN session_snapshots s"
            " ON s.instance_id = $1 AND s.ts = bk.ts AND s.session_id = bk.session_id"
        )
        cte = _BLOCKING_KEYS_CTE
        # 1.2：先用键集合连接 + 排序 + LIMIT 得到当页，再补齐阻塞者 SQL 与被阻塞列表；
        # 否则 LATERAL/文本连接会对键集合里的每一行各执行一次（7 天可达数万次）。
        inner_keyword_join = extra_join
        rows = await pool.fetch(
            f"""
            {cte}
            , page_rows AS (
                SELECT s.ts, s.session_id, s.database_name, s.status,
                       s.wait_event, s.wait_resource, s.wait_ms,
                       s.cpu_delta_ms, s.logical_reads_delta, s.sql_hash,
                       s.blocking_session_id
                FROM {from_sql}{inner_keyword_join}
                WHERE {rows_where}
                ORDER BY {sort_column} {direction}, s.ts DESC, s.session_id
                LIMIT ${limit_index} OFFSET ${limit_index + 1}
            )
            SELECT p.ts, p.session_id, p.database_name, p.status,
                   p.wait_event, p.wait_resource, p.wait_ms,
                   p.cpu_delta_ms, p.logical_reads_delta,
                   p.blocking_session_id AS blocker_session_id,
                   bt.text AS blocker_sql,
                   bl.blocked AS blocked_sessions,
                   st.text AS sql_text
            FROM page_rows p
            LEFT JOIN sql_text st ON st.hash = p.sql_hash
            LEFT JOIN session_snapshots b
                   ON b.instance_id = $1 AND b.ts = p.ts
                  AND b.session_id = p.blocking_session_id
            LEFT JOIN sql_text bt ON bt.hash = b.sql_hash
            LEFT JOIN LATERAL (
                SELECT string_agg(
                           w.session_id || '|' || COALESCE(left(wt.text, 120), ''),
                           '; ' ORDER BY w.session_id
                       ) AS blocked
                FROM session_snapshots w
                LEFT JOIN sql_text wt ON wt.hash = w.sql_hash
                WHERE w.instance_id = $1 AND w.ts = p.ts
                  AND w.blocking_session_id = p.session_id
            ) bl ON TRUE
            ORDER BY p.{sort_column.split('.')[-1]} {direction}, p.ts DESC, p.session_id
            """,
            instance_id,
            start,
            end,
            *rows_params,
            page_size,
            max(page - 1, 0) * page_size,
        )
        return {"total": total, "items": [dict(row) for row in rows]}

    rows = await pool.fetch(
        f"""
        {_SESSION_RAW_SELECT.format(from_sql="session_snapshots s")}
        WHERE {rows_where}
        ORDER BY {sort_column} {direction}, s.ts DESC, s.session_id
        LIMIT ${limit_index} OFFSET ${limit_index + 1}
        """,
        instance_id,
        start,
        end,
        *rows_params,
        page_size,
        max(page - 1, 0) * page_size,
    )
    return {"total": total, "items": [dict(row) for row in rows]}

