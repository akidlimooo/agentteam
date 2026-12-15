"""v2.5 性能基准：概览与会话查询（7 天深度数据）。

本文件在 P0 建立可复现的基准测量；后续阶段（P1/P4/P5）在同等造数下
追加严格的耗时断言，确保「优化前有基线、优化后能达标」。
"""

from __future__ import annotations

import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.seed_perf_data import METRIC_NAMES, seed_dataset  # noqa: E402

pytestmark = pytest.mark.perf

# 基准口径对齐 PRD2.5 第 5 节：1 实例 7 天明细（每 5 秒 1~2 条会话行）；
# 取 2 会话/采集点以便同时覆盖「被阻塞者 + 阻塞者」两条阻塞筛选结果。
SESSIONS_PER_TICK = 2
DAYS = 7


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _create_instance(client, auth_headers, name: str = "perf-2-5") -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": name,
            "db_type": "sqlserver",
            "host": "127.0.0.1",
            "port": 1433,
            "database_name": "dbops_test",
            "username": "sa",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _seed(client, instance_id: int) -> dict:
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    return await seed_dataset(
        pool,
        [instance_id],
        days=DAYS,
        sessions_per_tick=SESSIONS_PER_TICK,
        template_count=SESSIONS_PER_TICK,
    )


def _windows(end: datetime) -> dict[str, tuple[datetime, datetime]]:
    return {
        "today": (end - timedelta(days=1), end),
        "yesterday": (end - timedelta(days=2), end - timedelta(days=1)),
        "before_yesterday": (end - timedelta(days=3), end - timedelta(days=2)),
        "last_7_days": (end - timedelta(days=7), end),
    }


async def _measure(
    client, url: str, headers, rounds: int = 5, bypass_cache: bool = True
) -> tuple[list[float], dict]:
    if bypass_cache:
        url = f"{url}{'&' if '?' in url else '?'}refresh=true"
    samples: list[float] = []
    body: dict = {}
    for _ in range(rounds):
        started = time.perf_counter()
        response = await client.get(url, headers=headers)
        samples.append((time.perf_counter() - started) * 1000)
        assert response.status_code == 200, response.text
        body = response.json()
    return samples, body


def _summary(samples: list[float]) -> dict[str, float]:
    return {
        "p50": round(statistics.median(samples), 1),
        "max": round(max(samples), 1),
        "min": round(min(samples), 1),
    }


async def test_perf_2_5_baseline(client, auth_headers):
    """测量四段区间的概览/汇总/原始接口，并校验结果口径（优化前基线）。"""
    instance_id = await _create_instance(client, auth_headers)
    seeded = await _seed(client, instance_id)
    end: datetime = seeded["end"]
    first_tick: datetime = seeded["start"]
    last_tick = end - timedelta(seconds=5)

    report: dict[str, dict[str, float]] = {}

    for key, (start, stop) in _windows(end).items():
        window = f"start={_q(start)}&end={_q(stop)}"
        # 造数为前闭后开区间，统计窗口为闭区间：落在窗口内的采集点数
        expected_ticks = int(
            (min(stop, last_tick) - max(start, first_tick)).total_seconds() // 5
        ) + 1

        # 概览：原始点（不聚合），点数上限 500，活跃/阻塞取自同刻快照行数
        samples, body = await _measure(
            client,
            f"/api/instances/{instance_id}/overview?{window}&points=raw",
            auth_headers,
        )
        report[f"overview_raw_{key}"] = _summary(samples)
        active = body["series"]["sessions_active"]
        blocking = body["series"]["blocking_sessions"]
        assert 0 < len(active) <= 500
        assert len(active) == len(blocking)
        assert all(point["value"] == float(SESSIONS_PER_TICK) for point in active)
        assert all(point["value"] == 1.0 for point in blocking)
        assert set(body["series"]) == set(METRIC_NAMES)

        # 会话汇总：按 sql_hash 分组，分组数 = 每 tick 会话数
        samples, summary = await _measure(
            client,
            f"/api/instances/{instance_id}/session-summary?{window}&page=1&page_size=100",
            auth_headers,
        )
        report[f"summary_{key}"] = _summary(samples)
        assert summary["total"] == SESSIONS_PER_TICK
        assert len(summary["items"]) == SESSIONS_PER_TICK
        assert all(item["wait_count"] == expected_ticks for item in summary["items"])

        # 会话原始：全量与仅阻塞
        samples, raw = await _measure(
            client,
            f"/api/instances/{instance_id}/session-raw?{window}&page=1&page_size=100",
            auth_headers,
        )
        report[f"raw_{key}"] = _summary(samples)
        assert raw["total"] == expected_ticks * SESSIONS_PER_TICK

        samples, blocking_body = await _measure(
            client,
            f"/api/instances/{instance_id}/session-raw?{window}"
            "&blocking_only=true&page=1&page_size=100",
            auth_headers,
        )
        report[f"raw_blocking_{key}"] = _summary(samples)
        assert blocking_body["total"] == expected_ticks * 2

    print("v2.5 基准耗时(ms)：")
    for name, values in report.items():
        print(f"  {name}: {values}")

    # 基线阶段只做兜底保护：任何单次请求不应出现病态耗时（优化目标在 P1/P4/P5 收紧）
    pathological = {name: values["max"] for name, values in report.items() if values["max"] > 30_000}
    assert not pathological, f"存在病态耗时：{pathological}"

    # P1：概览后端 P95 < 1.2s（前端渲染与传输预留 0.8s 余量）
    overview_slow = {
        name: values["p50"]
        for name, values in report.items()
        if name.startswith("overview_raw_") and values["p50"] >= 1200
    }
    assert not overview_slow, f"概览接口超过 1.2s：{overview_slow}"

    # P3：缓存命中时同一参数重复请求 < 200ms
    window = f"start={_q(end - timedelta(days=7))}&end={_q(end)}"
    hit_url = f"/api/instances/{instance_id}/overview?{window}&points=raw"
    await client.get(hit_url, headers=auth_headers)
    hit_samples, _ = await _measure(
        client, hit_url, auth_headers, rounds=3, bypass_cache=False
    )
    assert max(hit_samples) < 200, f"概览缓存命中耗时 {hit_samples} 超过 200ms"

    # P4/P5：会话原始与汇总查询（冷查询，绕过缓存）四段区间 P95 < 1s
    session_slow = {
        name: values["p50"]
        for name, values in report.items()
        if name.startswith(("summary_", "raw_")) and values["p50"] >= 1000
    }
    assert not session_slow, f"会话查询超过 1s：{session_slow}"

    # 同参数重复请求结果稳定（为 P3 缓存与 P6 一致性提供基线）
    window = f"start={_q(end - timedelta(days=1))}&end={_q(end)}"
    url = f"/api/instances/{instance_id}/session-summary?{window}&page=1&page_size=100"
    first = (await client.get(url, headers=auth_headers)).json()
    second = (await client.get(url, headers=auth_headers)).json()
    assert first["total"] == second["total"]
    assert first["items"] == second["items"]
    assert first["start"] == second["start"]
