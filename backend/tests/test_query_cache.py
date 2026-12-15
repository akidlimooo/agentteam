"""v2.5：进程内查询缓存（TTL / LRU / 并发合并 / 失效）与接口接入。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.services import query_cache


@pytest.mark.asyncio
async def test_ttl_hit_and_expiry():
    calls = 0

    async def loader() -> dict:
        nonlocal calls
        calls += 1
        return {"value": calls}

    first = await query_cache.get_or_load("k", loader, ttl_s=0.01)
    second = await query_cache.get_or_load("k", loader, ttl_s=0.01)
    assert first == second == {"value": 1}
    assert calls == 1

    await asyncio.sleep(0.03)
    third = await query_cache.get_or_load("k", loader, ttl_s=0.01)
    assert third == {"value": 2}
    assert calls == 2


@pytest.mark.asyncio
async def test_error_not_cached():
    calls = 0

    async def loader() -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return {"ok": True}

    with pytest.raises(RuntimeError):
        await query_cache.get_or_load("err", loader, ttl_s=5)
    assert await query_cache.get_or_load("err", loader, ttl_s=5) == {"ok": True}
    assert calls == 2


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_load():
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return "value"

    results = await asyncio.gather(
        query_cache.get_or_load("same", loader, ttl_s=5),
        query_cache.get_or_load("same", loader, ttl_s=5),
        query_cache.get_or_load("same", loader, ttl_s=5),
    )
    assert results == ["value", "value", "value"]
    assert calls == 1


@pytest.mark.asyncio
async def test_lru_eviction_and_capacity():
    query_cache.configure(max_entries=2)
    for key in ("a", "b", "c"):
        await query_cache.get_or_load(key, lambda key=key: _value(key), ttl_s=5)
    assert query_cache.stats()["entries"] == 2

    calls = 0

    async def loader() -> dict:
        nonlocal calls
        calls += 1
        return {"a": True}

    # a 已被淘汰，必须重新加载
    await query_cache.get_or_load("a", loader, ttl_s=5)
    assert calls == 1


async def _value(key: str) -> dict:
    return {"key": key}


@pytest.mark.asyncio
async def test_oversized_value_not_cached():
    query_cache.configure(max_entries=16, max_bytes=10)
    calls = 0

    async def loader() -> dict:
        nonlocal calls
        calls += 1
        return {"payload": "x" * 100}

    await query_cache.get_or_load("big", loader, ttl_s=5)
    await query_cache.get_or_load("big", loader, ttl_s=5)
    assert calls == 2
    assert query_cache.stats()["entries"] == 0


@pytest.mark.asyncio
async def test_invalidate_prefix_only_clears_matching():
    await query_cache.get_or_load("instance:1:x", lambda: _value("1"), ttl_s=5)
    await query_cache.get_or_load("instance:2:x", lambda: _value("2"), ttl_s=5)
    query_cache.invalidate("instance:1:")

    hits = {"1": 0, "2": 0}

    async def loader_one() -> dict:
        hits["1"] += 1
        return _value("1")

    async def loader_two() -> dict:
        hits["2"] += 1
        return _value("2")

    await query_cache.get_or_load("instance:1:x", loader_one, ttl_s=5)
    await query_cache.get_or_load("instance:2:x", loader_two, ttl_s=5)
    assert hits == {"1": 1, "2": 0}


async def _create_instance(client, auth_headers) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": "cache-api",
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _aligned() -> datetime:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return now - timedelta(seconds=now.second % 5)


@pytest.mark.asyncio
async def test_overview_cache_hit_and_refresh(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    ts = _aligned()
    await pool.execute(
        "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,$2,$3,$4)",
        ts,
        instance_id,
        "qps",
        10.0,
    )
    params = {
        "start": (ts - timedelta(seconds=5)).isoformat(),
        "end": (ts + timedelta(seconds=5)).isoformat(),
        "points": "raw",
    }
    url = f"/api/instances/{instance_id}/overview"

    first = (await client.get(url, params=params, headers=auth_headers)).json()
    assert first["latest"]["qps"] == 10.0

    # 直接写入新指标：缓存期内仍返回旧结果
    await pool.execute(
        "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,$2,$3,$4)",
        ts + timedelta(seconds=5),
        instance_id,
        "qps",
        20.0,
    )
    cached = (await client.get(url, params=params, headers=auth_headers)).json()
    assert cached["latest"]["qps"] == 10.0

    # refresh=true 跳过缓存，立即看到新值
    refreshed = (
        await client.get(url, params={**params, "refresh": "true"}, headers=auth_headers)
    ).json()
    assert refreshed["latest"]["qps"] == 20.0


@pytest.mark.asyncio
async def test_session_raw_cache_hit_and_refresh(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    ts = _aligned()
    from app.collectors.base import CollectionResult, SessionSnapshot

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        ts,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="s1", db_user="app", status="active", sql_text="SELECT 1"),
                SessionSnapshot(session_id="s2", db_user="app", status="active", sql_text="SELECT 2"),
            ],
            metrics=[],
        ),
    )
    await storage.flush()

    params = {
        "start": (ts - timedelta(seconds=5)).isoformat(),
        "end": (ts + timedelta(seconds=5)).isoformat(),
        "page": 1,
        "page_size": 100,
    }
    url = f"/api/instances/{instance_id}/session-raw"
    first = (await client.get(url, params=params, headers=auth_headers)).json()
    assert first["total"] == 2

    pool = storage.pool
    await pool.execute(
        "INSERT INTO session_snapshots (ts, instance_id, session_id, sql_hash, wait_event) "
        "VALUES ($1,$2,'s3',1,'CXPACKET')",
        ts,
        instance_id,
    )
    cached = (await client.get(url, params=params, headers=auth_headers)).json()
    assert cached["total"] == 2

    refreshed = (
        await client.get(url, params={**params, "refresh": "true"}, headers=auth_headers)
    ).json()
    assert refreshed["total"] == 3
    assert len(refreshed["items"]) == 3


@pytest.mark.asyncio
async def test_flush_invalidates_instance_cache(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    ts = _aligned()
    params = {
        "start": (ts - timedelta(seconds=5)).isoformat(),
        "end": (ts + timedelta(minutes=1)).isoformat(),
        "points": "raw",
    }
    url = f"/api/instances/{instance_id}/overview"

    empty = (await client.get(url, params=params, headers=auth_headers)).json()
    assert empty["latest"] == {}

    # 通过采集写入：flush 后缓存应失效，无需 refresh 即可看到新值
    from app.collectors.base import CollectionResult, MetricSample

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        ts,
        CollectionResult(sessions=[], waits=[], metrics=[MetricSample("qps", 33.0)]),
    )
    await storage.flush()

    fresh = (await client.get(url, params=params, headers=auth_headers)).json()
    assert fresh["latest"]["qps"] == 33.0
