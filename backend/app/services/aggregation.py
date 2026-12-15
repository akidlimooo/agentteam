"""周期汇总（类 AWR）：等待事件与指标按固定桶聚合，供长时段查询与 AI 诊断使用。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg


def bucket_start(ts: datetime, minutes: int) -> datetime:
    """向下对齐到 minutes 分钟桶。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    epoch = int(ts.timestamp())
    size = minutes * 60
    return datetime.fromtimestamp(epoch - epoch % size, tz=timezone.utc)


async def aggregate_bucket(pool: asyncpg.Pool, start: datetime, minutes: int) -> dict[str, int]:
    end = start + timedelta(minutes=minutes)
    async with pool.acquire() as conn:
        async with conn.transaction():
            wait_result = await conn.execute(
                """
                INSERT INTO wait_summary
                    (bucket_ts, instance_id, wait_class, event_name, sample_count, total_ms, max_ms)
                SELECT $1, instance_id, wait_class, event_name,
                       count(*)::bigint, sum(wait_ms)::bigint, max(wait_ms)::bigint
                FROM wait_events
                WHERE ts >= $1 AND ts < $2
                GROUP BY instance_id, wait_class, event_name
                ON CONFLICT (bucket_ts, instance_id, wait_class, event_name) DO UPDATE
                SET sample_count = EXCLUDED.sample_count,
                    total_ms = EXCLUDED.total_ms,
                    max_ms = EXCLUDED.max_ms
                """,
                start,
                end,
            )
            metric_result = await conn.execute(
                """
                INSERT INTO metric_summary
                    (bucket_ts, instance_id, metric_name, avg_value, max_value, min_value, sample_count)
                SELECT $1, instance_id, metric_name,
                       avg(value), max(value), min(value), count(*)::bigint
                FROM metrics
                WHERE ts >= $1 AND ts < $2
                GROUP BY instance_id, metric_name
                ON CONFLICT (bucket_ts, instance_id, metric_name) DO UPDATE
                SET avg_value = EXCLUDED.avg_value,
                    max_value = EXCLUDED.max_value,
                    min_value = EXCLUDED.min_value,
                    sample_count = EXCLUDED.sample_count
                """,
                start,
                end,
            )
    return {
        "wait_rows": _affected(wait_result),
        "metric_rows": _affected(metric_result),
    }


def _affected(result: Any) -> int:
    try:
        return int(str(result).split()[-1])
    except (ValueError, IndexError):
        return 0


async def aggregate_range(
    pool: asyncpg.Pool, start: datetime, end: datetime, minutes: int
) -> dict[str, int]:
    """聚合 [start, end) 内的所有完整桶，返回处理统计。"""
    if minutes <= 0:
        raise ValueError("聚合桶必须大于 0 分钟")
    current = bucket_start(start, minutes)
    stats = {"buckets": 0, "wait_rows": 0, "metric_rows": 0}
    while current + timedelta(minutes=minutes) <= end:
        result = await aggregate_bucket(pool, current, minutes)
        stats["buckets"] += 1
        stats["wait_rows"] += result["wait_rows"]
        stats["metric_rows"] += result["metric_rows"]
        current += timedelta(minutes=minutes)
    return stats


async def aggregate_recent(pool: asyncpg.Pool, minutes: int, lookback_minutes: int | None = None) -> dict[str, int]:
    """聚合最近若干个完整桶（调度任务调用）。"""
    now = datetime.now(timezone.utc)
    end = bucket_start(now, minutes)
    start = end - timedelta(
        minutes=lookback_minutes if lookback_minutes is not None else minutes * 2
    )
    return await aggregate_range(pool, start, end, minutes)


async def summary_waits(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    limit: int = 10,
    event: str | None = None,
) -> list[dict[str, Any]]:
    where = ["instance_id = $1", "bucket_ts >= $2", "bucket_ts <= $3"]
    params: list[object] = [instance_id, start, end]
    if event:
        params.append(event)
        where.append(f"event_name = ${len(params)}")
    params.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT event_name, wait_class, sum(total_ms)::bigint AS total_ms,
               sum(sample_count)::bigint AS samples
        FROM wait_summary WHERE {' AND '.join(where)}
        GROUP BY event_name, wait_class ORDER BY total_ms DESC LIMIT ${len(params)}
        """,
        *params,
    )
    return [dict(r) for r in rows]


async def summary_wait_events(
    pool: asyncpg.Pool, instance_id: int, start: datetime, end: datetime, limit: int = 200
) -> list[dict[str, Any]]:
    """从预聚合表取窗口内出现过的等待事件（长区间使用）。"""
    rows = await pool.fetch(
        """
        SELECT event_name, wait_class, sum(sample_count)::bigint AS samples
        FROM wait_summary
        WHERE instance_id = $1 AND bucket_ts >= $2 AND bucket_ts <= $3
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
