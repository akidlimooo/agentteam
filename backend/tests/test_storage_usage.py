"""1.1 T2：磁盘占用分项采集与失败隔离（不连库，fake pool + tmp_path）。

覆盖：
- 返回数据库表占用、备份目录占用、服务器磁盘容量、行数四部分；
- 备份目录不存在 → 该项 missing，其余正常；
- 备份目录不可读 → 仅该项 error，其余正常；
- 磁盘容量获取失败 → 仅该项 error，其余正常；
- 行数统计超时/失败不拖垮整块，可降级为估算值；
- 各分项数值相互一致（备份目录大小 = 文件实际大小之和）。
"""

from __future__ import annotations

import asyncio

import pytest

from app.services import disk_usage, retention

pytestmark = pytest.mark.asyncio


class FakePool:
    """按 SQL 特征返回固定结果；可注入 count(*) / 估算 / 表占用 的失败。"""

    def __init__(
        self,
        *,
        database_size: int = 4096,
        tables: list[dict] | None = None,
        counts: dict[str, int] | None = None,
        fail_counts: Exception | None = None,
        estimates: dict[str, int] | None = None,
        fail_estimates: Exception | None = None,
        fail_storage: Exception | None = None,
    ) -> None:
        self.database_size = database_size
        self.tables = tables if tables is not None else [
            {"table_name": "metrics", "size_bytes": 3000},
            {"table_name": "session_snapshots", "size_bytes": 1000},
        ]
        self.counts = counts if counts is not None else {name: 7 for name in retention.COUNT_TABLES}
        self.fail_counts = fail_counts
        self.estimates = estimates if estimates is not None else {
            name: 100 for name in retention.COUNT_TABLES
        }
        self.fail_estimates = fail_estimates
        self.fail_storage = fail_storage
        self.count_calls = 0

    async def fetchval(self, query: str, *args):
        if self.fail_storage is not None and "pg_database_size" in query:
            raise self.fail_storage
        if "pg_database_size" in query:
            return self.database_size
        if "count(*)" in query:
            self.count_calls += 1
            if self.fail_counts is not None:
                raise self.fail_counts
            table = query.split("FROM")[-1].strip()
            return self.counts.get(table, 0)
        raise AssertionError(f"未预期的 fetchval: {query}")

    async def fetch(self, query: str, *args):
        # 1.2：表占用查询改为 pg_class + pg_total_relation_size（含分区子表汇总）
        if self.fail_storage is not None and "pg_total_relation_size" in query:
            raise self.fail_storage
        if "pg_total_relation_size" in query:
            return self.tables
        if "pg_class" in query:
            if self.fail_estimates is not None:
                raise self.fail_estimates
            return [{"relname": name, "rows": rows} for name, rows in self.estimates.items()]
        raise AssertionError(f"未预期的 fetch: {query}")


async def _collect(pool, tmp_path, **kwargs) -> dict:
    return await disk_usage.collect_storage(
        pool,
        backup_path=tmp_path / "backups",
        disk_path=tmp_path,
        **kwargs,
    )


async def test_storage_returns_database_backup_disk_sections(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "a.tar.gz").write_bytes(b"x" * 100)
    (backups / "b.tar.gz").write_bytes(b"y" * 50)

    result = await _collect(FakePool(), tmp_path)

    assert set(result) >= {"database_size_bytes", "tables", "row_counts", "backup", "disk", "checks"}
    assert result["database_size_bytes"] == 4096
    assert [t["table"] for t in result["tables"]] == ["metrics", "session_snapshots"]
    assert result["row_counts"]["metrics"] == 7
    assert result["backup"]["status"] == "ok"
    assert result["backup"]["size_bytes"] == 150
    assert result["backup"]["files"] == 2
    assert result["disk"]["status"] == "ok"
    assert result["disk"]["total_bytes"] > 0
    assert result["disk"]["used_bytes"] >= 0
    assert result["disk"]["free_bytes"] >= 0
    assert result["checks"]["database"]["status"] == "ok"
    assert result["checks"]["row_counts"]["status"] == "ok"
    assert result["checks"]["row_counts"]["estimated"] is False


async def test_backup_dir_missing_marks_missing(tmp_path):
    result = await _collect(FakePool(), tmp_path)

    assert result["backup"]["status"] == "missing"
    assert result["backup"]["size_bytes"] == 0
    assert result["backup"]["files"] == 0
    # 其余分项不受影响
    assert result["database_size_bytes"] == 4096
    assert result["disk"]["status"] == "ok"
    assert result["tables"]


async def test_backup_dir_error_isolated(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()

    def _deny(path):
        raise PermissionError("拒绝访问")

    monkeypatch.setattr(disk_usage, "_scandir", _deny)

    result = await _collect(FakePool(), tmp_path)

    assert result["backup"]["status"] == "error"
    assert "拒绝访问" in (result["backup"]["error"] or "")
    # 其余分项正常
    assert result["database_size_bytes"] == 4096
    assert result["disk"]["status"] == "ok"
    assert result["row_counts"]


async def test_disk_usage_error_isolated(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()

    def _fail(path):
        raise OSError("磁盘信息不可用")

    monkeypatch.setattr(disk_usage, "_disk_usage", _fail)

    result = await _collect(FakePool(), tmp_path)

    assert result["disk"]["status"] == "error"
    assert "磁盘信息不可用" in (result["disk"]["error"] or "")
    assert result["disk"]["total_bytes"] == 0
    # 其余分项正常
    assert result["backup"]["status"] == "ok"
    assert result["database_size_bytes"] == 4096
    assert result["row_counts"]


async def test_counts_failure_does_not_break_storage(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    pool = FakePool(fail_counts=asyncio.TimeoutError(), fail_estimates=RuntimeError("catalog 不可用"))

    result = await _collect(pool, tmp_path)

    assert result["checks"]["row_counts"]["status"] == "error"
    assert result["row_counts"] == {}
    assert result["checks"]["row_counts"]["error"]
    # 数据库占用、备份、磁盘仍正常返回
    assert result["database_size_bytes"] == 4096
    assert result["backup"]["status"] == "ok"
    assert result["disk"]["status"] == "ok"


async def test_counts_timeout_degrades_to_estimate(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    pool = FakePool(fail_counts=asyncio.TimeoutError())

    result = await _collect(pool, tmp_path)

    assert result["checks"]["row_counts"]["status"] == "degraded"
    assert result["checks"]["row_counts"]["estimated"] is True
    assert result["row_counts"]["metrics"] == 100
    assert result["checks"]["row_counts"]["error"]


async def test_storage_totals_consistent(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "one.tar.gz").write_bytes(b"z" * 300)
    nested = backups / "old"
    nested.mkdir()
    (nested / "two.tar.gz").write_bytes(b"w" * 200)

    result = await _collect(FakePool(), tmp_path)

    table_sum = sum(item["size_bytes"] for item in result["tables"])
    assert table_sum <= result["database_size_bytes"]
    assert result["backup"]["size_bytes"] == 500
    assert result["backup"]["files"] == 2


async def test_counts_timeout_budget_respected(tmp_path, monkeypatch):
    """行数统计必须受超时保护：慢查询不能在预算之外一直等待。"""
    backups = tmp_path / "backups"
    backups.mkdir()

    class SlowPool(FakePool):
        async def fetchval(self, query: str, *args):
            if "count(*)" in query:
                await asyncio.sleep(5)
            return await super().fetchval(query, *args)

    started = asyncio.get_running_loop().time()
    result = await disk_usage.collect_storage(
        SlowPool(), backup_path=backups, disk_path=tmp_path, counts_timeout_s=0.2
    )
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 3
    assert result["checks"]["row_counts"]["status"] == "degraded"
