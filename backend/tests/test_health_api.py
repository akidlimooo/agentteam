"""v2.6：健康监控指标接口。"""

from __future__ import annotations

import asyncio

import pytest

from app.services.health import LoopLagSampler


async def test_health_keeps_compat_fields_and_adds_detail(client):
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()

    for key in ("status", "app", "version", "commit", "frontend", "time"):
        assert key in body
    assert body["status"] == "ok"

    detail = body["detail"]
    assert isinstance(detail["uptime_s"], (int, float))
    lag = detail["event_loop_lag_ms"]
    assert set(lag) == {"avg_ms", "max_ms", "samples"}
    assert lag["avg_ms"] >= 0
    assert "memory_rss_mb" in detail
    pool = detail["db_pool"]
    assert pool["asyncpg"]["max_size"] >= 0
    assert pool["sqlalchemy"]["checked_out"] >= 0
    assert isinstance(detail["storage"]["buffered_rows"], int)
    assert isinstance(detail["storage"]["write_errors"], int)
    assert isinstance(detail["scheduler"]["running_tasks"], int)
    assert isinstance(detail["errors"]["count"], int)
    # v2.7：执行器、日志队列、阶段耗时
    assert isinstance(detail["collectors"]["executors"], list)
    assert isinstance(detail["log_queue"]["size"], int)
    assert detail["log_queue"]["max_size"] >= 0
    assert isinstance(detail["last_stage_timings"], dict)


async def test_health_detail_requires_login(client, auth_headers):
    unauthorized = await client.get("/api/health/detail")
    assert unauthorized.status_code == 401

    response = await client.get("/api/health/detail", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    for key in (
        "uptime_s",
        "event_loop_lag_ms",
        "memory_rss_mb",
        "db_pool",
        "storage",
        "scheduler",
        "collectors",
        "log_queue",
        "last_stage_timings",
        "errors",
    ):
        assert key in body
    assert body["event_loop_lag_ms"]["samples"] <= 60


async def test_loop_lag_sampler_start_stop_is_safe():
    sampler = LoopLagSampler(interval=0.05)
    sampler.start()
    await asyncio.sleep(0.3)
    stats = sampler.stats()
    assert stats["samples"] >= 1
    assert stats["max_ms"] >= 0
    await sampler.stop()
    # 停止后不再采样
    samples = stats["samples"]
    await asyncio.sleep(0.15)
    assert sampler.stats()["samples"] == samples


@pytest.mark.parametrize("bad_key", ["missing"])
async def test_health_detail_rejects_bad_token(client, bad_key):
    response = await client.get(
        "/api/health/detail", headers={"Authorization": "Bearer invalid-token"}
    )
    assert response.status_code == 401
