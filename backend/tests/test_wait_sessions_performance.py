"""E4：等待事件会话明细性能测试（7 天数据规模，接口耗时 < 500ms）。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.perf

# 7 天 × 每天 24h × 3600s ÷ 5s = 120960 个采集点，每个采集点 2 个会话
TICKS = 7 * 24 * 3600 // 5
SESSION_COLUMNS = [
    "ts", "instance_id", "session_id", "db_user", "client_addr", "status",
    "wait_event", "wait_class", "wait_resource", "wait_ms",
    "blocking_session_id", "sql_hash", "run_time_s",
]


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _create_instance(client, auth_headers) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": "wait-sessions-perf",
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


async def _seed_seven_days(client, instance_id: int) -> datetime:
    """7 天 × 5 秒 × 2 会话；仅最近 1 小时带等待事件。"""
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    end = datetime.now(timezone.utc).replace(microsecond=0)
    end = end - timedelta(seconds=end.second % 5)
    start = end - timedelta(days=7)
    last_hour = end - timedelta(hours=1)

    batch: list[tuple] = []
    for index in range(TICKS):
        ts = start + timedelta(seconds=5 * index)
        if ts >= last_hour:
            batch.append((ts, instance_id, "s1", "app", "10.0.0.1", "active",
                          "db file sequential read", "IO", "file", 1000 + index % 100,
                          None, None, 100.0))
            batch.append((ts, instance_id, "s2", "app", "10.0.0.2", "active",
                          "enq: TX - row lock contention", "LOCK", "lock", 5000,
                          None, None, 50.0))
        else:
            batch.append((ts, instance_id, "s1", "app", "10.0.0.1", "active",
                          None, None, None, 0, None, None, 100.0))
            batch.append((ts, instance_id, "s2", "app", "10.0.0.2", "idle",
                          None, None, None, 0, None, None, 5.0))
        if len(batch) >= 20000:
            await pool.copy_records_to_table(
                "session_snapshots", records=batch, columns=SESSION_COLUMNS
            )
            batch.clear()
    if batch:
        await pool.copy_records_to_table(
            "session_snapshots", records=batch, columns=SESSION_COLUMNS
        )
    await pool.execute("ANALYZE session_snapshots")
    return end


async def _timed(client, url: str, headers) -> tuple[float, dict]:
    started = time.perf_counter()
    response = await client.get(url, headers=headers)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    return elapsed_ms, response.json()


async def test_wait_sessions_latency_under_500ms(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    end = await _seed_seven_days(client, instance_id)
    window = f"start={_q(end - timedelta(hours=1))}&end={_q(end)}"
    base = f"/api/instances/{instance_id}/wait-sessions?{window}"

    results: dict[str, float] = {}
    results["all_wait_ms"], body = await _timed(
        client, f"{base}&sort_by=wait_ms&sort_order=desc", auth_headers
    )
    assert body["total"] == 1440  # 2 会话 × 720 个采集点

    results["event_wait_ms"], body = await _timed(
        client,
        f"{base}&event=db%20file%20sequential%20read&sort_by=wait_ms&sort_order=desc",
        auth_headers,
    )
    assert body["total"] == 720

    results["event_page50"], body = await _timed(
        client,
        f"{base}&event=db%20file%20sequential%20read&page=50&page_size=10",
        auth_headers,
    )
    assert len(body["items"]) == 10

    results["ts_desc"], body = await _timed(
        client, f"{base}&sort_by=ts&sort_order=desc", auth_headers
    )
    assert body["items"][0]["ts"] >= body["items"][-1]["ts"]

    slow = {name: round(ms, 1) for name, ms in results.items() if ms >= 500}
    print("V1.6 等待会话明细耗时(ms):", {name: round(ms, 1) for name, ms in results.items()})
    assert not slow, f"以下查询超过 500ms：{slow}（全部：{results}）"
