"""E7：会话汇总/原始明细性能测试（7 天数据规模，接口耗时 < 500ms）。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

pytestmark = pytest.mark.perf

# 7 天 × 每天 24h × 3600s ÷ 5s = 120960 个采集点，每个采集点 2 个会话
TICKS = 7 * 24 * 3600 // 5
TEMPLATE_COUNT = 200
SESSION_COLUMNS = [
    "ts", "instance_id", "session_id", "db_user", "client_addr", "status",
    "wait_event", "wait_class", "wait_resource", "wait_ms",
    "blocking_session_id", "sql_hash", "run_time_s",
    "database_name", "cpu_delta_ms", "logical_reads_delta",
    "sql_template_hash",
]


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _create_instance(client, auth_headers) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": "session-perf",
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


async def _seed_seven_days(client, instance_id: int) -> datetime:
    """7 天 × 5 秒 × 2 会话，全部处于等待；最近 1 小时补阻塞关系。"""
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    end = datetime.now(timezone.utc).replace(microsecond=0)
    end = end - timedelta(seconds=end.second % 5)
    start = end - timedelta(days=7)
    blocking_from = end - timedelta(hours=1)

    templates = [(index, "SELECT * FROM t WHERE id = ?") for index in range(TEMPLATE_COUNT)]
    await pool.executemany(
        "INSERT INTO sql_templates (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
        templates,
    )
    await pool.executemany(
        "INSERT INTO sql_text (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
        templates,
    )

    batch: list[tuple] = []
    metric_batch: list[tuple] = []
    for index in range(TICKS):
        ts = start + timedelta(seconds=5 * index)
        template_hash = index % TEMPLATE_COUNT
        blocking = "s1" if ts >= blocking_from else None
        batch.append((ts, instance_id, "s1", "app", "10.0.0.1", "active",
                      "db file sequential read", "IO", "file", 1000 + index % 100,
                      None, template_hash, 100.0,
                      "db1", 12, 900, template_hash))
        batch.append((ts, instance_id, "s2", "app", "10.0.0.2", "active",
                      "enq: TX - row lock contention", "LOCK", "lock", 5000,
                      blocking, template_hash, 50.0,
                      "db1", 8, 600, template_hash))
        # v2.3：概览原始点按同 ts 快照计数覆盖，需要对应指标点
        metric_batch.append((ts, instance_id, "sessions_active", 2.0))
        metric_batch.append((ts, instance_id, "blocking_sessions", 1.0 if blocking else 0.0))
        if len(batch) >= 20000:
            await pool.copy_records_to_table(
                "session_snapshots", records=batch, columns=SESSION_COLUMNS
            )
            batch.clear()
        if len(metric_batch) >= 20000:
            await pool.copy_records_to_table(
                "metrics", records=metric_batch, columns=["ts", "instance_id", "metric_name", "value"]
            )
            metric_batch.clear()
    if batch:
        await pool.copy_records_to_table(
            "session_snapshots", records=batch, columns=SESSION_COLUMNS
        )
    if metric_batch:
        await pool.copy_records_to_table(
            "metrics", records=metric_batch, columns=["ts", "instance_id", "metric_name", "value"]
        )
    await pool.execute("ANALYZE session_snapshots")
    await pool.execute("ANALYZE metrics")
    return end


async def _timed(client, url: str, headers) -> tuple[float, dict]:
    started = time.perf_counter()
    response = await client.get(url, headers=headers)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    return elapsed_ms, response.json()


async def test_session_queries_latency_under_500ms(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    end = await _seed_seven_days(client, instance_id)

    seven_days = f"start={_q(end - timedelta(days=7))}&end={_q(end)}"
    last_hour = f"start={_q(end - timedelta(hours=1))}&end={_q(end)}"
    summary = f"/api/instances/{instance_id}/session-summary"
    raw = f"/api/instances/{instance_id}/session-raw"

    results: dict[str, float] = {}
    results["summary_15m"], body = await _timed(
        client, f"{summary}?{last_hour}&page=1&page_size=100", auth_headers
    )
    assert body["total"] == TEMPLATE_COUNT

    results["summary_7d"], body = await _timed(
        client, f"{summary}?{seven_days}&page=1&page_size=100", auth_headers
    )
    assert body["total"] == TEMPLATE_COUNT

    results["summary_page2"], body = await _timed(
        client,
        f"{summary}?{seven_days}&sort_by=wait_count&sort_order=desc&page=2&page_size=50",
        auth_headers,
    )
    assert len(body["items"]) == 50

    results["raw_all_7d"], body = await _timed(
        client, f"{raw}?{seven_days}&page=1&page_size=100", auth_headers
    )
    assert body["total"] == TICKS * 2

    results["raw_wait_sort"], body = await _timed(
        client,
        f"{raw}?{seven_days}&sort_by=wait_ms&sort_order=desc&page=1&page_size=100",
        auth_headers,
    )
    assert body["items"][0]["wait_ms"] >= body["items"][-1]["wait_ms"]

    results["raw_blocking_1h"], body = await _timed(
        client,
        f"{raw}?{last_hour}&blocking_only=true&page=1&page_size=100",
        auth_headers,
    )
    assert body["total"] == 720 * 2

    # 大时间范围下的阻塞筛选：验证非相关子查询不会退化为逐行 EXISTS
    results["raw_blocking_7d"], body = await _timed(
        client,
        f"{raw}?{seven_days}&blocking_only=true&page=1&page_size=100",
        auth_headers,
    )
    assert body["total"] == 720 * 2

    filtered_query = urlencode(
        {
            "db_user": "app",
            "wait_event": "enq: TX - row lock contention",
            "page": 1,
            "page_size": 100,
        }
    )
    results["summary_filtered"], body = await _timed(
        client, f"{summary}?{seven_days}&{filtered_query}", auth_headers
    )
    assert body["total"] == TEMPLATE_COUNT

    keyword_query = urlencode({"sql_keyword": "FROM t", "page": 1, "page_size": 100})
    results["raw_keyword"], body = await _timed(
        client, f"{raw}?{seven_days}&{keyword_query}", auth_headers
    )
    assert body["total"] == TICKS * 2

    # v2.3：概览原始点的活跃/阻塞按同 ts 快照覆盖（一次批量查询）
    overview = f"/api/instances/{instance_id}/overview"
    results["overview_raw_7d"], body = await _timed(
        client, f"{overview}?{seven_days}&points=raw", auth_headers
    )
    active_points = body["series"]["sessions_active"]
    blocking_points = body["series"]["blocking_sessions"]
    assert active_points and len(active_points) <= 500
    assert all(point["value"] == 2.0 for point in active_points)
    assert all(point["value"] in (0.0, 1.0) for point in blocking_points)
    assert blocking_points[-1]["value"] == 1.0

    slow = {name: round(ms, 1) for name, ms in results.items() if ms >= 500}
    print("V1.7 会话查询耗时(ms):", {name: round(ms, 1) for name, ms in results.items()})
    assert not slow, f"以下查询超过 500ms：{slow}（全部：{results}）"


async def test_session_summary_and_raw_concurrent(client, auth_headers):
    """1.2：模拟前端进入会话页（汇总 + 原始并发），两者均 200 且不超时。

    单请求 500ms 预算由上面的用例覆盖；并发场景按「两次请求并发后总耗时不超过
    单请求预算的 2 倍」判定不劣化，避免机器 I/O 抖动造成单请求误判。
    """
    instance_id = await _create_instance(client, auth_headers)
    end = await _seed_seven_days(client, instance_id)
    seven_days = f"start={_q(end - timedelta(days=7))}&end={_q(end)}"
    summary = f"/api/instances/{instance_id}/session-summary?{seven_days}&page=1&page_size=100"
    raw = (
        f"/api/instances/{instance_id}/session-raw?{seven_days}"
        "&blocking_only=true&page=1&page_size=100"
    )

    started = time.perf_counter()
    summary_response, raw_response = await asyncio.gather(
        client.get(summary, headers=auth_headers),
        client.get(raw, headers=auth_headers),
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    print("1.2 汇总+原始并发耗时(ms):", round(elapsed_ms, 1))
    assert summary_response.status_code == 200, summary_response.text
    assert raw_response.status_code == 200, raw_response.text
    assert summary_response.json()["total"] == TEMPLATE_COUNT
    assert raw_response.json()["total"] == 720 * 2
    assert elapsed_ms < 1000, f"汇总+原始并发耗时 {elapsed_ms:.0f}ms 超过 1000ms"
