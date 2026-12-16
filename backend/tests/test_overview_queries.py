"""1.1 T4：概览查询并发、数据库往返次数与响应结构（fake pool，不连库）。

基线（T1 实测，优化前）：`points=raw` 一次概览共 5 次数据库往返
（latest 1 次 + 原始序列 EXISTS 探测 1 次 + 抽稀取点 1 次 + 精确取数 1 次 + 对齐 1 次），
且 latest 与 series 串行执行。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.api.instance_detail import OVERVIEW_METRICS, _load_overview, _overview_ttl
from app.services import analytics

pytestmark = pytest.mark.asyncio

START = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=7)


class RecordingPool:
    """记录每次查询的起止时间与次数；按 SQL 特征返回固定结果。"""

    def __init__(self, *, latest_rows=None, series_rows=None, align_rows=None) -> None:
        self.calls: list[dict] = []
        self.roundtrips = 0
        self.latest_rows = latest_rows
        self.series_rows = series_rows
        self.align_rows = align_rows if align_rows is not None else []

    async def _call(self, kind: str, sql: str):
        started = time.perf_counter()
        self.roundtrips += 1
        await asyncio.sleep(0.02)
        finished = time.perf_counter()
        self.calls.append({"kind": kind, "sql": sql, "start": started, "end": finished})

    async def fetchval(self, sql: str, *args):
        await self._call("fetchval", sql)
        raise AssertionError(f"1.1 改造后不应再有独立探测查询: {sql}")

    async def fetch(self, sql: str, *args):
        await self._call("fetch", sql)
        if "unnest($2::text[])" in sql:
            names = self.latest_rows or list(OVERVIEW_METRICS)
            return [{"metric_name": name, "value": 1.0} for name in names]
        if "WITH ref AS MATERIALIZED" in sql:
            if self.series_rows is not None:
                return self.series_rows
            ts = START + timedelta(seconds=5)
            return [
                {"ts": ts, "metric_name": name, "value": float(index)}
                for index, name in enumerate(OVERVIEW_METRICS)
            ]
        if "FROM session_snapshots" in sql:
            return self.align_rows
        raise AssertionError(f"未预期的查询: {sql[:200]}")


def _call_of(pool: RecordingPool, keyword: str) -> dict:
    matched = [call for call in pool.calls if keyword in call["sql"]]
    assert matched, f"未找到包含 {keyword} 的查询"
    return matched[0]


async def test_latest_and_series_run_concurrently():
    pool = RecordingPool()

    await _load_overview(pool, 1, START, END, "raw")

    latest = _call_of(pool, "unnest($2::text[])")
    series = _call_of(pool, "WITH ref AS MATERIALIZED")
    # 两个查询的执行区间必须重叠（串行执行时不会重叠）
    assert latest["start"] < series["end"] and series["start"] < latest["end"], pool.calls


async def test_raw_overview_db_roundtrips_reduced():
    pool = RecordingPool()

    await _load_overview(pool, 1, START, END, "raw")

    # 优化前 5 次往返（latest / EXISTS 探测 / 抽稀取点 / 精确取数 / 对齐）
    assert pool.roundtrips == 3, [
        call["sql"][:60] for call in pool.calls
    ]


async def test_overview_response_shape_unchanged():
    pool = RecordingPool()

    result = await _load_overview(pool, 7, START, END, "raw")

    assert set(result) == {
        "instance_id",
        "latest",
        "series",
        "bucket_seconds",
        "start",
        "end",
    }
    assert result["instance_id"] == 7
    assert result["bucket_seconds"] == 0
    assert result["start"] == START.isoformat()
    assert result["end"] == END.isoformat()
    assert set(result["series"]) == set(OVERVIEW_METRICS)
    point = result["series"]["qps"][0]
    assert set(point) == {"ts", "value"}
    assert isinstance(point["ts"], str) and point["ts"].endswith("+00:00")


async def test_bucket_mode_response_still_supported():
    pool = RecordingPool()

    class BucketPool(RecordingPool):
        async def fetch(self, sql: str, *args):
            await self._call("fetch", sql)
            if "unnest($2::text[])" in sql:
                return [{"metric_name": name, "value": 1.0} for name in OVERVIEW_METRICS]
            return [{"bucket": START, "metric_name": "qps", "value": 3.0}]

    bucket_pool = BucketPool()
    result = await _load_overview(bucket_pool, 1, START, END, "bucket")

    assert result["bucket_seconds"] > 0
    assert result["series"]["qps"][0]["value"] == 3.0


async def test_closed_window_uses_long_ttl():
    closed = datetime.now(timezone.utc) - timedelta(minutes=10)

    assert _overview_ttl(closed) == pytest.approx(60.0)


async def test_realtime_window_uses_short_ttl():
    now = datetime.now(timezone.utc)

    assert _overview_ttl(now) == pytest.approx(5.0)


async def test_align_series_called_after_raw_series():
    pool = RecordingPool()

    await _load_overview(pool, 1, START, END, "raw")

    series = _call_of(pool, "WITH ref AS MATERIALIZED")
    align = _call_of(pool, "FROM session_snapshots")
    # 对齐依赖序列结果，必须在其之后执行
    assert align["start"] >= series["end"]
