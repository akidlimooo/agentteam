"""V1.5 筛选性能测试：按单实例 7 天数据规模验证接口耗时（<500ms）。

单独运行：pytest tests/test_filter_performance.py -q
全量运行：随 pytest 一起执行（数据量较大，耗时略长）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.perf

# 7 天 × 每天 24h × 3600s ÷ 5s = 120960 个采集点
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
        json={"name": "pg-perf", "db_type": "postgresql", "host": "127.0.0.1",
              "port": 55432, "database_name": "dbops_test", "username": "postgres",
              "password": "postgres"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _seed_seven_days(client, auth_headers, instance_id: int) -> tuple[datetime, datetime]:
    """直接 COPY 造 7 天数据：会话 2 条/采集点，等待事件与预聚合只覆盖所需窗口。"""
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(days=7)
    last_hour = end - timedelta(hours=1)

    batch: list[tuple] = []
    for i in range(TICKS):
        ts = start + timedelta(seconds=5 * i)
        batch.append((ts, instance_id, "s1", "app", "10.0.0.1", "active",
                      None, None, None, 0, None, None, 100.0))
        if i == TICKS - 1:
            # 最后一个采集点构造阻塞：s2 被 s1 阻塞
            batch.append((ts, instance_id, "s2", "app", "10.0.0.2", "active",
                          "enq: TX - row lock contention", "LOCK", "lock", 3000,
                          "s1", None, 10.0))
        else:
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

    # 最近 1 小时的等待事件明细
    wait_batch: list[tuple] = []
    ts = last_hour
    while ts <= end:
        wait_batch.append((ts, instance_id, "s2", "db file sequential read", "IO", "file", 12))
        wait_batch.append((ts, instance_id, "s2", "ClientRead", "NETWORK", "network", 3))
        ts += timedelta(seconds=5)
    await pool.copy_records_to_table(
        "wait_events", records=wait_batch,
        columns=["ts", "instance_id", "session_id", "event_name", "wait_class", "wait_resource", "wait_ms"],
    )

    # 7 天的分钟级预聚合（长区间查询走该表）
    summary: list[tuple] = []
    bucket = start.replace(second=0, microsecond=0)
    while bucket <= end:
        summary.append((bucket, instance_id, "IO", "db file sequential read", 10, 1200, 200))
        bucket += timedelta(minutes=1)
    await pool.copy_records_to_table(
        "wait_summary", records=summary,
        columns=["bucket_ts", "instance_id", "wait_class", "event_name",
                 "sample_count", "total_ms", "max_ms"],
    )

    await pool.execute("ANALYZE session_snapshots")
    await pool.execute("ANALYZE wait_events")
    await pool.execute("ANALYZE wait_summary")
    return start, end


async def _timed(client, url: str, headers) -> tuple[float, dict]:
    started = time.perf_counter()
    response = await client.get(url, headers=headers)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    return elapsed_ms, response.json()


async def test_filter_latency_under_500ms_at_seven_days(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    _, end = await _seed_seven_days(client, auth_headers, instance_id)
    window = f"start={_q(end - timedelta(hours=1))}&end={_q(end)}"

    results: dict[str, float] = {}
    results["sessions"], body = await _timed(
        client, f"/api/instances/{instance_id}/sessions?{window}", auth_headers
    )
    assert body["count"] == 2

    results["sessions_event"], body = await _timed(
        client,
        f"/api/instances/{instance_id}/sessions?{window}"
        "&wait_event=enq: TX - row lock contention",
        auth_headers,
    )
    assert body["count"] == 1

    results["waits_7d"], body = await _timed(
        client, f"/api/instances/{instance_id}/waits?range=7d", auth_headers
    )
    assert body["source"] == "summary"

    results["waits_event_7d"], body = await _timed(
        client,
        f"/api/instances/{instance_id}/waits?range=7d&event=db file sequential read",
        auth_headers,
    )
    assert body["source"] == "summary"

    results["wait_events_7d"], body = await _timed(
        client, f"/api/instances/{instance_id}/wait-events?range=7d", auth_headers
    )
    assert body["source"] == "summary"

    slow = {name: round(ms, 1) for name, ms in results.items() if ms >= 500}
    print("V1.5 筛选接口耗时(ms):", {name: round(ms, 1) for name, ms in results.items()})
    assert not slow, f"以下接口超过 500ms：{slow}（全部：{results}）"
