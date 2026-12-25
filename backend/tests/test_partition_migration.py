"""1.2 T9：session_snapshots 分区迁移（演练、行数/范围保持、查询等价、分区裁剪）。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import partitions  # noqa: E402
from scripts.migrate_session_snapshots import migrate  # noqa: E402

pytestmark = pytest.mark.asyncio

TABLE = "session_snapshots"

LEGACY_DDL = """
CREATE TABLE session_snapshots (
    ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    session_id TEXT NOT NULL,
    db_user TEXT,
    client_addr TEXT,
    status TEXT,
    wait_event TEXT,
    wait_class TEXT,
    wait_resource TEXT,
    wait_ms BIGINT,
    blocking_session_id TEXT,
    sql_hash BIGINT,
    run_time_s DOUBLE PRECISION,
    database_name TEXT,
    cpu_time_ms BIGINT,
    logical_reads BIGINT,
    physical_reads BIGINT,
    physical_writes BIGINT,
    cpu_delta_ms BIGINT,
    logical_reads_delta BIGINT,
    physical_reads_delta BIGINT,
    physical_writes_delta BIGINT,
    sql_template_hash BIGINT,
    PRIMARY KEY (instance_id, ts, session_id)
)
"""


async def _reset_to_legacy(pool) -> None:
    """把测试库还原成「未迁移的普通表」，模拟存量库升级场景。"""
    await pool.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    await pool.execute(LEGACY_DDL)


async def _insert(pool, rows: list[tuple[datetime, int, str]]) -> None:
    await pool.executemany(
        "INSERT INTO session_snapshots (ts, instance_id, session_id) VALUES ($1, $2, $3)",
        rows,
    )


@pytest.fixture(autouse=True)
async def _restore_legacy_table_after_test(client):
    """用例结束后还原为普通表。

    1.4.1：迁移用例会把 session_snapshots 变成「只有当天分区」的分区表；
    后续用固定日期（2026-01-01）写数据的会话用例会因缺少对应分区而失败。
    这里在每条用例后还原为普通表，保证用例之间互不影响。
    """
    yield
    await _reset_to_legacy(client.app.state.storage.pool)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


async def test_dry_run_reports_without_change(client):
    pool = client.app.state.storage.pool
    await _reset_to_legacy(pool)
    base = _now()
    await _insert(pool, [(base - timedelta(minutes=5), 1, "s1"), (base, 1, "s2")])

    result = await migrate(pool, dry_run=True)

    assert result["status"] == "dry_run"
    assert result["rows"] == 2
    assert result["partitions"], "演练应列出待建分区"
    assert await partitions.is_partitioned(pool, TABLE) is False
    assert await pool.fetchval(f"SELECT count(*) FROM {TABLE}") == 2


async def test_migration_preserves_rows_and_range(client):
    pool = client.app.state.storage.pool
    await _reset_to_legacy(pool)
    base = _now()
    await _insert(
        pool,
        [
            (base - timedelta(hours=2), 1, "s1"),
            (base - timedelta(minutes=30), 1, "s2"),
            (base, 1, "s3"),
        ],
    )
    before = await pool.fetchrow(f"SELECT count(*) AS rows, min(ts) AS lo, max(ts) AS hi FROM {TABLE}")

    result = await migrate(pool, dry_run=False)

    assert result["status"] == "migrated", result
    assert await partitions.is_partitioned(pool, TABLE) is True
    after = await pool.fetchrow(f"SELECT count(*) AS rows, min(ts) AS lo, max(ts) AS hi FROM {TABLE}")
    assert after["rows"] == before["rows"] == 3
    assert after["lo"] == before["lo"]
    assert after["hi"] == before["hi"]
    assert await pool.fetchval("SELECT to_regclass('session_snapshots_legacy')") is None, "旧表应已删除"


async def test_queries_after_migration_equivalent(client):
    pool = client.app.state.storage.pool
    await _reset_to_legacy(pool)
    base = _now()
    await _insert(
        pool,
        [
            (base - timedelta(hours=1), 7, "a"),
            (base - timedelta(minutes=20), 7, "b"),
            (base - timedelta(minutes=10), 8, "c"),
        ],
    )
    query = (
        f"SELECT session_id FROM {TABLE} WHERE instance_id = $1 AND ts >= $2 "
        "ORDER BY ts, session_id"
    )
    window = (7, base - timedelta(hours=2))
    before = [row["session_id"] for row in await pool.fetch(query, *window)]

    await migrate(pool, dry_run=False)

    after = [row["session_id"] for row in await pool.fetch(query, *window)]
    assert after == before == ["a", "b"]


async def test_partition_pruning_used(client):
    pool = client.app.state.storage.pool
    await _reset_to_legacy(pool)
    base = _now()
    await _insert(pool, [(base - timedelta(minutes=1), 3, "p1")])

    await migrate(pool, dry_run=False)

    day_start = base.replace(hour=0, minute=0, second=0)
    async with pool.acquire() as conn:
        await conn.execute("SET enable_seqscan = off")
        plan_rows = await conn.fetch(
            "EXPLAIN SELECT count(*) FROM session_snapshots "
            "WHERE instance_id = $1 AND ts >= $2 AND ts < $3",
            3,
            day_start,
            day_start + timedelta(days=1),
        )
    plan = "\n".join(str(row["QUERY PLAN"]) for row in plan_rows)
    expected = partitions.partition_name(TABLE, base.date())
    assert expected in plan, f"未命中当天分区，执行计划：{plan}"
