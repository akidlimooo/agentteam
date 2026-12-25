"""1.2 T10：会话快照按分区清理（过期分区整段删除、失败隔离）。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import partitions, retention  # noqa: E402
from scripts.migrate_session_snapshots import migrate  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _ensure_partitioned(pool) -> None:
    if not await partitions.is_partitioned(pool, "session_snapshots"):
        await migrate(pool, dry_run=False)


class FakePool:
    """分区表专用假连接：is_partitioned=True，分区列表可控，可按分区名注入 DROP 失败。"""

    def __init__(self, names: list[str], *, fail_on: str | None = None) -> None:
        self.names = names
        self.fail_on = fail_on

    async def fetchval(self, sql: str, *args):
        if "pg_partitioned_table" in sql:
            return 1
        if sql.strip().startswith("SELECT count(*) FROM"):
            return 2
        raise AssertionError(f"未预期的 fetchval: {sql}")

    async def fetch(self, sql: str, *args):
        if "pg_inherits" in sql:
            return [{"name": name, "size_bytes": 0, "bound": ""} for name in self.names]
        raise AssertionError(f"未预期的 fetch: {sql}")

    async def execute(self, sql: str, *args) -> str:
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("权限不足")
        return "DROP TABLE"


async def test_expired_partition_dropped(client):
    pool = client.app.state.storage.pool
    await _ensure_partitioned(pool)
    old = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=10)
    await partitions.ensure_partitions_for_range(pool, "session_snapshots", old, old)
    await pool.execute(
        "INSERT INTO session_snapshots (ts, instance_id, session_id) VALUES ($1, 1, 'old-1'), ($1, 1, 'old-2')",
        old,
    )

    deleted = await retention.purge_detail(pool, 7)

    assert deleted["session_snapshots"] == 2
    assert await pool.fetchval("SELECT count(*) FROM session_snapshots") == 0
    assert (
        await pool.fetchval(
            "SELECT to_regclass($1)", partitions.partition_name("session_snapshots", old.date())
        )
        is None
    )


async def test_retained_partition_untouched(client):
    pool = client.app.state.storage.pool
    await _ensure_partitioned(pool)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await pool.execute(
        "INSERT INTO session_snapshots (ts, instance_id, session_id) VALUES ($1, 1, 'keep')",
        now - timedelta(hours=1),
    )

    deleted = await retention.purge_detail(pool, 7)

    assert deleted["session_snapshots"] == 0
    assert await pool.fetchval("SELECT count(*) FROM session_snapshots") == 1


async def test_cleanup_result_reports_partitions():
    cutoff = datetime(2026, 12, 20, tzinfo=timezone.utc)
    pool = FakePool(["session_snapshots_p20261218", "session_snapshots_p20261219"])

    removed = await retention.purge_partitioned_table(pool, "session_snapshots", cutoff)

    assert removed == 4


async def test_drop_failure_isolated():
    cutoff = datetime(2026, 12, 20, tzinfo=timezone.utc)
    pool = FakePool(
        ["session_snapshots_p20261218", "session_snapshots_p20261219"],
        fail_on="session_snapshots_p20261218",
    )

    removed = await retention.purge_partitioned_table(pool, "session_snapshots", cutoff)

    # 失败分区不计入删除行数，另一分区照常统计，不抛异常
    assert removed == 2
