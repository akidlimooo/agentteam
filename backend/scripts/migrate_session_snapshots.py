"""1.2 T9：session_snapshots 转原生按天分区（一次性迁移 / 收缩工具）。

用法（默认演练，不改数据）：
    python scripts/migrate_session_snapshots.py --dry-run
    python scripts/migrate_session_snapshots.py --apply [--keep-legacy]

流程：旧表改名 → 旧索引/主键改名让位 → 建分区父表 → 覆盖数据范围与当天/次日分区
→ 全量复制 → 校验行数 → 重建索引 → （默认）删除旧表回收空间。
校验不通过时保留旧表并抛错，可人工回退。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.schema import TIMESERIES_INDEXES  # noqa: E402
from app.services import partitions  # noqa: E402

logger = logging.getLogger("migrate_session_snapshots")

TABLE = "session_snapshots"
LEGACY = "session_snapshots_legacy"


async def table_stats(pool: asyncpg.Pool) -> dict[str, object]:
    row = await pool.fetchrow(
        "SELECT pg_total_relation_size($1::regclass) AS size_bytes, "
        "count(*) AS rows, min(ts) AS min_ts, max(ts) AS max_ts FROM session_snapshots",
        TABLE,
    )
    return {
        "size_bytes": int(row["size_bytes"] or 0),
        "rows": int(row["rows"] or 0),
        "min_ts": row["min_ts"],
        "max_ts": row["max_ts"],
    }


def _days_to_cover(stats: dict[str, object], now: datetime) -> list[date]:
    """需要建分区的日期：旧数据覆盖范围 ∪ 当天 ∪ 次日。"""
    today = now.astimezone(timezone.utc).date()
    days = {today, today + timedelta(days=1)}
    min_ts = stats.get("min_ts")
    max_ts = stats.get("max_ts")
    if isinstance(min_ts, datetime) and isinstance(max_ts, datetime):
        cursor = min_ts.astimezone(timezone.utc).date()
        last = max_ts.astimezone(timezone.utc).date()
        while cursor <= last:
            days.add(cursor)
            cursor += timedelta(days=1)
    return sorted(days)


async def _rename_legacy_objects(conn: asyncpg.Connection) -> None:
    """旧表改名后，把主键与索引名腾出来给新分区表使用。"""
    constraints = await conn.fetch(
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = $1::regclass AND contype = 'p'",
        LEGACY,
    )
    for row in constraints:
        name = row["conname"]
        await conn.execute(f"ALTER TABLE {LEGACY} RENAME CONSTRAINT {name} TO {name}_legacy")
    indexes = await conn.fetch(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        LEGACY,
    )
    for row in indexes:
        name = row["indexname"]
        if name.endswith("_legacy"):
            continue
        await conn.execute(f"ALTER INDEX {name} RENAME TO {name}_legacy")


async def migrate(
    pool: asyncpg.Pool,
    *,
    dry_run: bool = True,
    keep_legacy: bool = False,
    now: datetime | None = None,
) -> dict[str, object]:
    """执行迁移；dry_run 只返回统计与待建分区，不改动任何数据。"""
    moment = now or datetime.now(timezone.utc)
    if await partitions.is_partitioned(pool, TABLE):
        return {"status": "already_partitioned", **await table_stats(pool)}
    before = await table_stats(pool)
    days = _days_to_cover(before, moment)
    if dry_run:
        return {
            "status": "dry_run",
            "partitions": [partitions.partition_name(TABLE, day) for day in days],
            **before,
        }

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(f"ALTER TABLE {TABLE} RENAME TO {LEGACY}")
            await _rename_legacy_objects(conn)
            await conn.execute(
                f"CREATE TABLE {TABLE} "
                f"(LIKE {LEGACY} INCLUDING DEFAULTS INCLUDING CONSTRAINTS) "
                "PARTITION BY RANGE (ts)"
            )
            await conn.execute(
                f"ALTER TABLE {TABLE} ADD CONSTRAINT {TABLE}_pkey "
                "PRIMARY KEY (instance_id, ts, session_id)"
            )
            for day in days:
                name = partitions.partition_name(TABLE, day)
                start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                end = start + timedelta(days=1)
                await conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF {TABLE} "
                    f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
                )
            await conn.execute(f"INSERT INTO {TABLE} SELECT * FROM {LEGACY}")

    after = await table_stats(pool)
    if after["rows"] != before["rows"]:
        raise RuntimeError(
            f"迁移校验失败：迁移前 {before['rows']} 行，迁移后 {after['rows']} 行；"
            f"旧表 {LEGACY} 已保留，请人工核对"
        )

    async with pool.acquire() as conn:
        for statement in TIMESERIES_INDEXES.values():
            if TABLE in statement:
                await conn.execute(statement)
        await conn.execute(f"ANALYZE {TABLE}")

    if not keep_legacy:
        await pool.execute(f"DROP TABLE {LEGACY}")

    return {
        "status": "migrated",
        "before": before,
        "after": after,
        "partitions": len(days),
        "legacy_kept": keep_legacy,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="session_snapshots 分区迁移")
    parser.add_argument("--dsn", default="postgresql://postgres@127.0.0.1:55432/dbops")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="只统计，不改数据（默认）")
    group.add_argument("--apply", action="store_true", help="执行迁移")
    parser.add_argument("--keep-legacy", action="store_true", help="迁移后保留旧表")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    async def run() -> int:
        pool = await asyncpg.create_pool(dsn=args.dsn, min_size=1, max_size=4)
        try:
            result = await migrate(
                pool,
                dry_run=not args.apply,
                keep_legacy=args.keep_legacy,
            )
        finally:
            await pool.close()
        logger.info("迁移结果: %s", result)
        return 0

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
