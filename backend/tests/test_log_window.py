"""1.3 P5：AI 诊断关联日志（实时拉取、脱敏去重、错误优先抽样、失败降级）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import LogFetchResult
from app.services import log_window

pytestmark = pytest.mark.asyncio


class FakeCollector:
    def __init__(self, lines: list[str] | None = None, failure: LogFetchResult | None = None) -> None:
        self.lines = lines or []
        self.failure = failure
        self.calls: list[int] = []

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        self.calls.append(max_lines)
        if self.failure is not None:
            return self.failure
        return LogFetchResult.success(self.lines)


async def _instance(pool, name: str = "log-window") -> dict:
    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'oracle', '127.0.0.1', 1521, 'system', 'enc') RETURNING id",
            name,
        )
    )
    return {"id": instance_id, "db_type": "oracle"}


def _oracle_line(ts: datetime, text: str = "ORA-00600 internal error") -> str:
    return f"{ts.strftime('%Y-%m-%d %H:%M:%S')} +00:00 {text}"


async def test_window_filters_by_time(pool):
    """跨 3 天的日志只保留诊断时间窗内的行。"""
    instance = await _instance(pool)
    day = datetime(2026, 12, 20, tzinfo=timezone.utc)
    lines = [
        _oracle_line(day - timedelta(days=1), "前一天 ORA-00600"),
        _oracle_line(day + timedelta(minutes=5), "窗内 ORA-00600"),
        _oracle_line(day + timedelta(days=1), "后一天 ORA-00600"),
    ]

    result = await log_window.fetch_log_window(
        pool,
        instance,
        FakeCollector(lines),
        start=day,
        end=day + timedelta(hours=1),
    )

    assert result["ok"] is True
    assert result["matched"] == 1
    assert [row["message"] for row in result["samples"]] == ["窗内 ORA-00600"]


async def test_window_masks_and_dedupes(pool):
    """同一行重复只算一次；IP 与账号在入库前脱敏。"""
    instance = await _instance(pool)
    day = datetime(2026, 12, 20, tzinfo=timezone.utc)
    line = f"{day.strftime('%Y-%m-%d %H:%M:%S')} +00:00 ORA-00600 connect from 10.20.30.40 user=scott"
    result = await log_window.fetch_log_window(
        pool,
        instance,
        FakeCollector([line, line]),
        start=day - timedelta(minutes=1),
        end=day + timedelta(minutes=1),
    )

    assert result["matched"] == 1
    text = result["samples"][0]["message"]
    assert "10.20.30.40" not in text
    assert "x.x.x.x" in text
    assert "scott" not in text
    assert "ORA-00600" in text


async def test_window_error_priority_sampling(pool):
    """1500 行（含 100 条 ERROR）→ 抽样 500 行且错误行全部优先纳入。"""
    instance = await _instance(pool)
    day = datetime(2026, 12, 20, tzinfo=timezone.utc)
    lines: list[str] = []
    for index in range(1500):
        level_text = "ERROR ORA-00600" if index < 100 else "LOG normal message"
        lines.append(_oracle_line(day + timedelta(seconds=index), level_text))

    result = await log_window.fetch_log_window(
        pool,
        instance,
        FakeCollector(lines),
        start=day - timedelta(minutes=1),
        end=day + timedelta(hours=2),
    )

    assert result["matched"] == 1500
    assert len(result["samples"]) == 500
    error_samples = [row for row in result["samples"] if row["level"] == "ERROR"]
    assert len(error_samples) == 100
    assert result["levels"]["ERROR"] == 100


async def test_window_failure_returns_error(pool):
    """采集器失败（鉴权/网络）返回 ok=False，不抛异常。"""
    instance = await _instance(pool)
    day = datetime(2026, 12, 20, tzinfo=timezone.utc)

    result = await log_window.fetch_log_window(
        pool,
        instance,
        FakeCollector(failure=LogFetchResult.failure("auth", "认证失败：用户名或密码错误")),
        start=day,
        end=day + timedelta(minutes=5),
    )

    assert result["ok"] is False
    assert result["error_kind"] == "auth"
    assert "认证失败" in result["error_message"]
    assert result["samples"] == []


async def test_window_does_not_write_log_entries(pool):
    """实时拉取不落库：log_entries 行数保持不变。"""
    instance = await _instance(pool)
    day = datetime(2026, 12, 20, tzinfo=timezone.utc)

    before = await pool.fetchval("SELECT count(*) FROM log_entries")
    await log_window.fetch_log_window(
        pool,
        instance,
        FakeCollector([_oracle_line(day, "窗内 ORA-00600")]),
        start=day - timedelta(minutes=1),
        end=day + timedelta(minutes=1),
    )
    after = await pool.fetchval("SELECT count(*) FROM log_entries")

    assert before == after == 0
