"""1.2 T11：删除与其它索引重叠的冗余索引（存量库执行一次）。

- `idx_session_snapshots_blocking`：被 `idx_session_snapshots_blocking_keys`
  （同键 + INCLUDE session_id）完全覆盖；
- `idx_session_snapshots_inst_ts_id`：与主键 (instance_id, ts, session_id) 仅逆序，
  PostgreSQL 可直接反向扫描，无需单独建。

本脚本同时输出各索引的 `idx_scan`，便于评估 `wait_window`/`template` 是否可删。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import partitions  # noqa: E402

logger = logging.getLogger("drop_redundant_indexes")

REDUNDANT_INDEXES = (
    "idx_session_snapshots_blocking",
    "idx_session_snapshots_inst_ts_id",
)


async def drop_redundant_indexes(
    pool: Any, *, dry_run: bool = False
) -> dict[str, str]:
    """删除冗余索引；分区表不支持 CONCURRENTLY，按表类型选择语句。"""
    partitioned = await partitions.is_partitioned(pool, "session_snapshots")
    result: dict[str, str] = {}
    for name in REDUNDANT_INDEXES:
        exists = await pool.fetchval("SELECT to_regclass($1)", name)
        if exists is None:
            result[name] = "absent"
            continue
        if dry_run:
            result[name] = "would_drop"
            continue
        if partitioned:
            await pool.execute(f"DROP INDEX IF EXISTS {name}")
        else:
            await pool.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        result[name] = "dropped"
        logger.info("已删除冗余索引: %s", name)
    return result


async def index_scan_stats(pool: Any) -> list[dict[str, Any]]:
    """输出各索引扫描次数，供人工评估是否继续瘦身。"""
    rows = await pool.fetch(
        "SELECT indexrelname AS name, idx_scan FROM pg_stat_user_indexes "
        "WHERE relname = 'session_snapshots' ORDER BY idx_scan, indexrelname"
    )
    return [{"name": row["name"], "idx_scan": int(row["idx_scan"])} for row in rows]


async def main_async(dsn: str, *, dry_run: bool) -> int:
    pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=2)
    try:
        result = await drop_redundant_indexes(pool, dry_run=dry_run)
        stats = await index_scan_stats(pool)
    finally:
        await pool.close()
    logger.info("删除结果: %s", result)
    for item in stats:
        logger.info("索引扫描次数: %s -> %s", item["name"], item["idx_scan"])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="删除 session_snapshots 冗余索引")
    parser.add_argument("--dsn", default="postgresql://postgres@127.0.0.1:55432/dbops")
    parser.add_argument("--apply", action="store_true", help="实际删除（默认只演练）")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return asyncio.run(main_async(args.dsn, dry_run=not args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
