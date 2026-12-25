"""1.2 T11：冗余索引瘦身与执行计划验证（索引数由 7 降到 5）。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import schema  # noqa: E402
from app.services import partitions  # noqa: E402
from scripts.drop_redundant_indexes import drop_redundant_indexes  # noqa: E402
from scripts.migrate_session_snapshots import migrate  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _prepare(pool) -> None:
    if not await partitions.is_partitioned(pool, "session_snapshots"):
        await migrate(pool, dry_run=False)
    await partitions.ensure_daily_partitions(pool, "session_snapshots")
    for name, statement in schema.TIMESERIES_INDEXES.items():
        if "session_snapshots" in statement:
            await pool.execute(statement)


async def _index_names(pool) -> set[str]:
    rows = await pool.fetch(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'session_snapshots'"
    )
    return {row["indexname"] for row in rows}


async def _explain(pool, sql: str, *args) -> str:
    async with pool.acquire() as conn:
        await conn.execute("SET enable_seqscan = off")
        rows = await conn.fetch(f"EXPLAIN {sql}", *args)
    return "\n".join(str(row["QUERY PLAN"]) for row in rows)


async def test_redundant_indexes_removed(client):
    pool = client.app.state.storage.pool
    await _prepare(pool)

    # schema 定义里也不应再出现两条冗余索引
    assert "idx_session_snapshots_blocking" not in schema.TIMESERIES_INDEXES
    assert "idx_session_snapshots_inst_ts_id" not in schema.TIMESERIES_INDEXES

    await drop_redundant_indexes(pool)

    names = await _index_names(pool)
    assert "idx_session_snapshots_blocking" not in names
    assert "idx_session_snapshots_inst_ts_id" not in names


async def test_blocking_covering_index_exists(client):
    pool = client.app.state.storage.pool
    await _prepare(pool)

    indexdef = await pool.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'session_snapshots' "
        "AND indexname = 'idx_session_snapshots_blocking_keys'"
    )

    assert indexdef is not None
    assert "INCLUDE (session_id)" in indexdef
    assert "blocking_session_id IS NOT NULL" in indexdef


async def test_blocking_query_uses_covering_index(client):
    pool = client.app.state.storage.pool
    await _prepare(pool)
    now = datetime.now(timezone.utc)

    plan = await _explain(
        pool,
        "SELECT session_id FROM session_snapshots "
        "WHERE instance_id = $1 AND blocking_session_id IS NOT NULL AND ts >= $2",
        1,
        now - timedelta(hours=1),
    )

    # 分区子索引名会被 PostgreSQL 截断（63 字符），断言索引键特征而非完整名称
    lowered = plan.lower()
    assert "index only scan" in lowered or "index scan" in lowered, plan
    assert "blocking" in lowered, plan


async def test_partition_queries_still_indexed(client):
    pool = client.app.state.storage.pool
    await _prepare(pool)
    now = datetime.now(timezone.utc)

    plan = await _explain(
        pool,
        "SELECT count(*) FROM session_snapshots WHERE instance_id = $1 AND ts >= $2 AND ts <= $3",
        1,
        now - timedelta(hours=1),
        now,
    )

    assert "Index" in plan or "Bitmap Index" in plan, plan
    assert "Seq Scan" not in plan, plan
