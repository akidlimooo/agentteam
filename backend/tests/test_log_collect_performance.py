"""1.3 P2：日志采集大日志量性能水位（5000/10000 行）。

口径：桩采集 → 解析 → 脱敏 → 指纹 → 分批入库（真实测试库），
单进程串行执行，只测“采集链路”耗时，不包含真实数据库读取。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import LogFetchResult
from app.services import log_collector

pytestmark = [pytest.mark.asyncio, pytest.mark.perf]

LIMIT_5000_S = 30.0
LIMIT_10000_S = 60.0


class FakeCollector:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return LogFetchResult.success(self.lines)


async def _instance(pool, name: str) -> dict:
    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'oracle', '127.0.0.1', 1521, 'system', 'enc') RETURNING id",
            name,
        )
    )
    return {"id": instance_id, "db_type": "oracle"}


def _lines(total: int) -> list[str]:
    base = datetime.now(timezone.utc).replace(microsecond=0)
    return [
        f"{(base - timedelta(seconds=total - i)).isoformat()} ERROR ORA-00600 "
        f"第{i}行 来自 10.0.1.{i % 250} user=u{i} 错误详情"
        for i in range(total)
    ]


async def test_collect_5000_lines_under_30s(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool, "perf-log-5000")

    started = time.monotonic()
    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(_lines(5000)), max_lines=5000
    )
    elapsed = time.monotonic() - started

    print(f"1.3 采集 5000 行耗时: {elapsed:.2f}s（上限 {LIMIT_5000_S}s）")
    assert result["status"] == "done"
    assert result["inserted"] == 5000
    assert elapsed <= LIMIT_5000_S, f"5000 行采集耗时 {elapsed:.2f}s 超过 {LIMIT_5000_S}s"


async def test_collect_10000_lines_under_60s(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool, "perf-log-10000")

    started = time.monotonic()
    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(_lines(10000)), max_lines=10000
    )
    elapsed = time.monotonic() - started

    print(f"1.3 采集 10000 行耗时: {elapsed:.2f}s（上限 {LIMIT_10000_S}s）")
    assert result["status"] == "done"
    assert result["inserted"] == 10000
    assert elapsed <= LIMIT_10000_S, f"10000 行采集耗时 {elapsed:.2f}s 超过 {LIMIT_10000_S}s"
