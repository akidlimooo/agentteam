"""数据保留策略：明细按期清理、汇总长期保留、磁盘占用统计。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from app.services import partitions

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

# 1.2：日志明细（log_entries）保留期默认 7 天，可配 1~30 天
LOG_RETENTION_DEFAULT_DAYS = 7
LOG_RETENTION_MAX_DAYS = 30


def clamp_days(days: int) -> int:
    """把保留天数限制在 1~7 天，防止配置被改大导致超期数据滞留。"""
    return max(1, min(int(days), MAX_RETENTION_DAYS))


def clamp_log_days(days: int) -> int:
    """日志保留天数限制在 1~30 天。"""
    return max(1, min(int(days), LOG_RETENTION_MAX_DAYS))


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


async def purge_partitioned_table(
    pool: asyncpg.Pool, table: str, cutoff: datetime
) -> int:
    """分区表按分区整段清理（秒级、无死元组）；未迁移的存量库退回批删。"""
    if not await partitions.is_partitioned(pool, table):
        return await purge_table(pool, table, cutoff)
    names = await partitions.expired_partitions(pool, table, cutoff)
    removed = 0
    for name in names:
        rows = int(await pool.fetchval(f"SELECT count(*) FROM {name}"))
        outcome = await partitions.drop_partitions(pool, [name])
        if outcome.get(name) == "dropped":
            removed += rows
        else:
            logger.warning("分区清理未完成 name=%s outcome=%s", name, outcome.get(name))
    if names:
        logger.info(
            "分区清理完成 table=%s partitions=%s rows=%s", table, names, removed
        )
    return removed


async def purge_detail(pool: asyncpg.Pool, retention_days: int) -> dict[str, int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result: dict[str, int] = {}
    for table in DETAIL_TABLES:
        if table == "session_snapshots":
            # 1.2：会话快照明细按天分区，过期分区整段删除
            result[table] = await purge_partitioned_table(pool, table, cutoff)
        else:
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


async def purge_log_entries(
    pool: asyncpg.Pool, retention_days: int | None = None
) -> int:
    """清理超期日志明细：分区表按过期日分区整段 DROP，未迁移库退回批删。"""
    days = clamp_log_days(
        LOG_RETENTION_DEFAULT_DAYS if retention_days is None else retention_days
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    removed = await purge_partitioned_table(pool, "log_entries", cutoff)
    if removed:
        logger.info(
            "日志明细清理完成 retention_days=%s cutoff=%s 删除=%s",
            days,
            cutoff.isoformat(),
            removed,
        )
    return removed


async def purge_log_runs(
    pool: asyncpg.Pool, retention_days: int | None = None
) -> int:
    """清理超期采集运行记录（状态页只需要最近若干次）。"""
    days = clamp_log_days(
        LOG_RETENTION_DEFAULT_DAYS if retention_days is None else retention_days
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    deleted = await pool.execute(
        "DELETE FROM log_collect_runs WHERE started_at < $1", cutoff
    )
    count = int(deleted.split()[-1]) if deleted else 0
    return count


async def partition_usage(pool: asyncpg.Pool, table: str = "session_snapshots") -> dict[str, Any]:
    """分区占用概况：各分区大小、总量与「最近一天分区」大小（日增近似）。"""
    if not await partitions.is_partitioned(pool, table):
        return {
            "table": table,
            "partitioned": False,
            "items": [],
            "total_bytes": 0,
            "latest_day_bytes": 0,
        }
    items = await partitions.list_partitions(pool, table)
    return {
        "table": table,
        "partitioned": True,
        "items": [{"name": item["name"], "size_bytes": item["size_bytes"]} for item in items],
        "total_bytes": sum(int(item["size_bytes"]) for item in items),
        "latest_day_bytes": int(items[-1]["size_bytes"]) if items else 0,
    }


async def storage_usage(pool: asyncpg.Pool) -> dict[str, Any]:
    database = await pool.fetchval("SELECT pg_database_size(current_database())")
    # 1.2：session_snapshots 等分区父表自身不占存储（数据在子分区），
    # 这里把子分区占用累加到父表，并隐藏子分区行，避免重复统计与列表噪声。
    rows = await pool.fetch(
        """
        SELECT c.relname AS table_name,
               pg_total_relation_size(c.oid)
               + COALESCE((
                   SELECT sum(pg_total_relation_size(i.inhrelid))
                   FROM pg_catalog.pg_inherits i WHERE i.inhparent = c.oid
                 ), 0) AS size_bytes
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'm')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND NOT EXISTS (
              SELECT 1 FROM pg_catalog.pg_inherits i WHERE i.inhrelid = c.oid
          )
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
