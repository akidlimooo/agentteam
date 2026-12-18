"""数据保留策略：明细按期清理、汇总长期保留、磁盘占用统计。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

DETAIL_TABLES = ("session_snapshots", "wait_events", "metrics")

# 1.1：磁盘占用接口展示行数的表清单（明细 + 汇总 + 配置）
COUNT_TABLES = DETAIL_TABLES + (
    "wait_summary",
    "metric_summary",
    "ai_reports",
    "instances",
    "log_collects",
)

# v2.7：监控数据（明细 + 汇总）统一最多保留 7 天
MAX_RETENTION_DAYS = 7


def clamp_days(days: int) -> int:
    """把保留天数限制在 1~7 天，防止配置被改大导致超期数据滞留。"""
    return max(1, min(int(days), MAX_RETENTION_DAYS))


async def purge_table(pool: asyncpg.Pool, table: str, cutoff: datetime, batch: int = 5000) -> int:
    total = 0
    while True:
        async with pool.acquire() as conn:
            deleted = await conn.execute(
                f"DELETE FROM {table} WHERE ctid IN "
                f"(SELECT ctid FROM {table} WHERE ts < $1 LIMIT {batch})",
                cutoff,
            )
        count = int(deleted.split()[-1]) if deleted else 0
        total += count
        if count < batch:
            break
        await asyncio.sleep(0)
    return total


async def purge_detail(pool: asyncpg.Pool, retention_days: int) -> dict[str, int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result: dict[str, int] = {}
    for table in DETAIL_TABLES:
        result[table] = await purge_table(pool, table, cutoff)
    logger.info("明细清理完成 cutoff=%s 结果=%s", cutoff.isoformat(), result)
    return result


async def purge_summary(pool: asyncpg.Pool, retention_days: int) -> dict[str, int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result: dict[str, int] = {}
    for table, column in (("wait_summary", "bucket_ts"), ("metric_summary", "bucket_ts")):
        deleted = await pool.execute(
            f"DELETE FROM {table} WHERE {column} < $1", cutoff
        )
        result[table] = int(deleted.split()[-1]) if deleted else 0
    return result


async def purge_logs(pool: asyncpg.Pool, retention_days: int) -> int:
    """日志采集记录按明细保留天数清理。"""
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    deleted = await pool.execute("DELETE FROM log_collects WHERE created_at < $1", cutoff)
    count = int(deleted.split()[-1]) if deleted else 0
    if count:
        logger.info("日志采集记录清理完成 cutoff=%s 删除=%s", cutoff.isoformat(), count)
    return count


async def storage_usage(pool: asyncpg.Pool) -> dict[str, Any]:
    database = await pool.fetchval("SELECT pg_database_size(current_database())")
    rows = await pool.fetch(
        """
        SELECT relname AS table_name, pg_total_relation_size(relid) AS size_bytes
        FROM pg_catalog.pg_statio_user_tables
        ORDER BY size_bytes DESC
        """
    )
    return {
        "database_size_bytes": int(database or 0),
        "tables": [{"table": r["table_name"], "size_bytes": int(r["size_bytes"])} for r in rows],
    }


async def counts(pool: asyncpg.Pool) -> dict[str, int]:
    result: dict[str, int] = {}
    for table in COUNT_TABLES:
        result[table] = int(await pool.fetchval(f"SELECT count(*) FROM {table}"))
    return result
