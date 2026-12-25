"""1.2 T2：通用分区基础设施（按天 RANGE 分区，不连库，fake pool 记录 SQL）。"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.services import partitions

pytestmark = pytest.mark.asyncio


class FakePool:
    """记录 execute/fetch 调用；可按分区名注入 DROP 失败。"""

    def __init__(self, partitions: list[dict] | None = None, fail_on: str | None = None) -> None:
        self.partitions = partitions or []
        self.fail_on = fail_on
        self.executes: list[tuple[str, tuple]] = []
        self.fetches: list[tuple[str, tuple]] = []

    async def execute(self, sql: str, *args) -> str:
        self.executes.append((sql, args))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("权限不足")
        return "CREATE TABLE" if sql.lstrip().upper().startswith("CREATE") else "DROP TABLE"

    async def fetch(self, sql: str, *args):
        self.fetches.append((sql, args))
        return self.partitions


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def test_partition_name_format():
    assert partitions.partition_name("log_entries", date(2026, 12, 21)) == "log_entries_p20261221"
    assert partitions.partition_name("session_snapshots", date(2027, 1, 1)) == "session_snapshots_p20270101"


async def test_ensure_creates_today_and_tomorrow():
    pool = FakePool()
    now = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)

    created = await partitions.ensure_daily_partitions(pool, "log_entries", now=now)

    assert created == ["log_entries_p20261221", "log_entries_p20261222"]
    assert len(pool.executes) == 2
    sql, _ = pool.executes[0]
    assert "PARTITION OF log_entries" in sql
    assert "FOR VALUES FROM" in sql and "TO" in sql
    # DDL 无法使用绑定参数，日期必须以字面量安全写入
    assert "'2026-12-21" in sql and "'2026-12-22" in sql
    # 幂等：必须带 IF NOT EXISTS，重复调用不会报错
    assert all("IF NOT EXISTS" in sql for sql, _ in pool.executes)


async def test_ensure_is_idempotent():
    pool = FakePool()
    now = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)

    first = await partitions.ensure_daily_partitions(pool, "log_entries", now=now)
    second = await partitions.ensure_daily_partitions(pool, "log_entries", now=now)

    assert first == second
    assert len(pool.executes) == 4


async def test_ensure_rejects_unknown_table():
    with pytest.raises(ValueError):
        await partitions.ensure_daily_partitions(FakePool(), "users; DROP TABLE x", now=None)


async def test_expired_partitions_only_before_cutoff():
    pool = FakePool(
        partitions=[
            {"name": "log_entries_p20261218", "size_bytes": 10, "bound": ""},
            {"name": "log_entries_p20261219", "size_bytes": 10, "bound": ""},
            {"name": "log_entries_p20261220", "size_bytes": 10, "bound": ""},
        ]
    )
    cutoff = datetime(2026, 12, 20, tzinfo=timezone.utc)

    expired = await partitions.expired_partitions(pool, "log_entries", cutoff)

    # 18 与 19 两个日分区已被 cutoff 完全覆盖；20 号分区仍有有效数据
    assert expired == ["log_entries_p20261218", "log_entries_p20261219"]


async def test_list_partitions_returns_name_and_size():
    pool = FakePool(
        partitions=[{"name": "log_entries_p20261221", "size_bytes": 4096, "bound": "FOR VALUES FROM ..."}]
    )

    result = await partitions.list_partitions(pool, "log_entries")

    assert result == [
        {"name": "log_entries_p20261221", "size_bytes": 4096, "bound": "FOR VALUES FROM ..."}
    ]
    sql, args = pool.fetches[0]
    assert "pg_inherits" in sql
    assert args == ("log_entries",)


async def test_drop_partitions_uses_drop_table_if_exists():
    pool = FakePool()

    result = await partitions.drop_partitions(pool, ["log_entries_p20261218"])

    assert result == {"log_entries_p20261218": "dropped"}
    sql, _ = pool.executes[0]
    assert sql.strip().upper() == "DROP TABLE IF EXISTS LOG_ENTRIES_P20261218"


async def test_drop_partitions_failure_isolated():
    pool = FakePool(fail_on="log_entries_p20261218")

    result = await partitions.drop_partitions(
        pool, ["log_entries_p20261218", "log_entries_p20261219"]
    )

    assert result["log_entries_p20261218"].startswith("error:")
    assert result["log_entries_p20261219"] == "dropped"


async def test_drop_partitions_dry_run_executes_nothing():
    pool = FakePool()

    result = await partitions.drop_partitions(pool, ["log_entries_p20261218"], dry_run=True)

    assert result == {"log_entries_p20261218": "dry_run"}
    assert pool.executes == []


async def test_drop_partitions_rejects_unsafe_name():
    pool = FakePool()

    result = await partitions.drop_partitions(pool, ["log_entries_p20261218; DROP TABLE users"])

    assert result["log_entries_p20261218; DROP TABLE users"].startswith("error:")
    assert pool.executes == []


async def test_ensure_table_partitions_skips_unpartitioned():
    class NotPartitionedPool(FakePool):
        async def fetchval(self, sql: str, *args):
            return None

    pool = NotPartitionedPool()

    created = await partitions.ensure_table_partitions(
        pool, "session_snapshots", now=datetime(2026, 12, 21, tzinfo=timezone.utc)
    )

    assert created == []
    assert pool.executes == []


async def test_ensure_table_partitions_creates_when_partitioned():
    class PartitionedPool(FakePool):
        async def fetchval(self, sql: str, *args):
            return 1

    pool = PartitionedPool()

    created = await partitions.ensure_table_partitions(
        pool, "session_snapshots", now=datetime(2026, 12, 21, tzinfo=timezone.utc)
    )

    assert created == ["session_snapshots_p20261221", "session_snapshots_p20261222"]
