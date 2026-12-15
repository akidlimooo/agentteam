"""M2/M3 监控展示与历史回放接口测试（对应验收标准 5、6、7、14）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import CollectionResult, MetricSample, SessionSnapshot, WaitSample
from app.core.timeutil import align_to_interval


def base_ts() -> datetime:
    """以当前时间对齐到 5s 的 30 秒前作为首帧，确保落在默认查询范围内。"""
    return align_to_interval(datetime.now(timezone.utc), 5) - timedelta(seconds=30)


def _chain(ts_offset: int) -> CollectionResult:
    """三层阻塞链 A←B←C，加一个正常会话 D。"""
    sessions = [
        SessionSnapshot(session_id="A", db_user="app", client_addr="10.0.0.1",
                        status="active", run_time_s=120, sql_text="UPDATE t SET v=1"),
        SessionSnapshot(session_id="B", db_user="app", client_addr="10.0.0.2",
                        status="active", wait_event="enq: TX - row lock contention",
                        wait_class="LOCK", wait_resource="lock", wait_ms=5000 + ts_offset * 1000,
                        blocking_session_id="A", run_time_s=60, sql_text="UPDATE t SET v=2"),
        SessionSnapshot(session_id="C", db_user="report", client_addr="10.0.0.3",
                        status="active", wait_event="enq: TX - row lock contention",
                        wait_class="LOCK", wait_resource="lock", wait_ms=1000 + ts_offset * 1000,
                        blocking_session_id="B", run_time_s=30, sql_text="UPDATE t SET v=3"),
        SessionSnapshot(session_id="D", db_user="app", client_addr="10.0.0.4",
                        status="idle", wait_event="ClientRead", wait_class="NETWORK",
                        wait_resource="network", wait_ms=10, sql_text="SELECT 1"),
    ]
    waits = [
        WaitSample("B", "enq: TX - row lock contention", "LOCK", "lock", 5000 + ts_offset * 1000),
        WaitSample("C", "enq: TX - row lock contention", "LOCK", "lock", 1000 + ts_offset * 1000),
        WaitSample("D", "ClientRead", "NETWORK", "network", 10),
    ]
    metrics = [
        MetricSample("sessions_active", 4.0),
        MetricSample("connections_total", 10.0),
        MetricSample("blocking_sessions", 2.0),
        MetricSample("qps", 100.0 + ts_offset),
        MetricSample("cache_hit_ratio", 98.5),
    ]
    return CollectionResult(sessions=sessions, waits=waits, metrics=metrics)


async def _seed(client, auth_headers, name="pg-monitor", db_type="postgresql", ticks=6):
    created = await client.post(
        "/api/instances",
        json={
            "name": name,
            "db_type": db_type,
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]
    app = client.app  # type: ignore[attr-defined]
    storage = app.state.storage
    start = base_ts()
    for tick in range(ticks):
        storage.enqueue(instance_id, start + timedelta(seconds=tick * 5), _chain(tick))
    await storage.flush()
    return instance_id, start


async def test_dashboard_kpi(client, auth_headers):
    await _seed(client, auth_headers)
    response = await client.get("/api/dashboard/kpi", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["instances_total"] == 1
    assert body["sessions_active"] == 4
    assert body["blocking_total"] == 2


async def test_dashboard_kpi_counts_abnormal_instance(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "never-collected",
            "db_type": "mysql",
            "host": "127.0.0.1",
            "port": 3306,
            "database_name": "never_db",
            "username": "u",
            "password": "p",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201
    instance_id = created.json()["id"]
    # v2.0：新增实例在首次采集宽限期内不判异常；把创建时间回拨到宽限期外，
    # 以保留「超过宽限仍无成功采集 → 计为异常」的原有覆盖。
    app = client.app  # type: ignore[attr-defined]
    await app.state.storage.pool.execute(
        "UPDATE instances SET created_at = now() - interval '1 hour' WHERE id = $1",
        instance_id,
    )
    body = (await client.get("/api/dashboard/kpi", headers=auth_headers)).json()
    assert body["abnormal_instances"] == 1
    assert body["instances_normal"] == 0


async def test_dashboard_session_trend_and_grouping(client, auth_headers):
    await _seed(client, auth_headers)
    single = await client.get("/api/dashboard/session-trend?range=24h", headers=auth_headers)
    assert single.status_code == 200
    assert single.json()["points"]

    grouped = await client.get(
        "/api/dashboard/session-trend?range=24h&group_by_type=true", headers=auth_headers
    )
    assert grouped.status_code == 200
    series = grouped.json()["series"]
    assert series and series[0]["db_type"] == "postgresql"


async def test_dashboard_top_waits_and_health(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    waits = await client.get("/api/dashboard/top-waits?range=24h&limit=5", headers=auth_headers)
    assert waits.status_code == 200
    items = waits.json()["items"]
    assert items[0]["event_name"] == "enq: TX - row lock contention"
    assert items[0]["total_ms"] > 0

    health = await client.get("/api/dashboard/instance-health", headers=auth_headers)
    assert health.status_code == 200
    row = health.json()["items"][0]
    assert row["id"] == instance_id
    assert row["blocking_sessions"] == 2
    # 非新增实例（创建时间早于首次采集宽限期）且 last_success_at 为空 → 视为异常
    app = client.app  # type: ignore[attr-defined]
    await app.state.storage.pool.execute(
        "UPDATE instances SET created_at = now() - interval '1 hour' WHERE id = $1",
        instance_id,
    )
    health = await client.get("/api/dashboard/instance-health", headers=auth_headers)
    row = health.json()["items"][0]
    assert row["abnormal"] is True


async def test_overview_metrics_and_series(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    response = await client.get(
        f"/api/instances/{instance_id}/overview?range=24h", headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["latest"]["qps"] == pytest.approx(105.0)
    assert body["latest"]["cache_hit_ratio"] == pytest.approx(98.5)
    assert body["series"]["qps"]
    assert body["series"]["blocking_sessions"][0]["value"] == pytest.approx(2.0)


async def test_sessions_latest_and_filters(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    response = await client.get(f"/api/instances/{instance_id}/sessions", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["count"] == 4

    filtered = await client.get(
        f"/api/instances/{instance_id}/sessions?db_user=report", headers=auth_headers
    )
    items = filtered.json()["items"]
    assert len(items) == 1 and items[0]["session_id"] == "C"

    by_class = await client.get(
        f"/api/instances/{instance_id}/sessions?wait_class=LOCK", headers=auth_headers
    )
    assert {i["session_id"] for i in by_class.json()["items"]} == {"B", "C"}

    search = await client.get(
        f"/api/instances/{instance_id}/sessions?search=SELECT", headers=auth_headers
    )
    assert [i["session_id"] for i in search.json()["items"]] == ["D"]

    by_status = await client.get(
        f"/api/instances/{instance_id}/sessions?status=idle", headers=auth_headers
    )
    assert [i["session_id"] for i in by_status.json()["items"]] == ["D"]


async def test_sessions_on_empty_instance(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={"name": "empty", "db_type": "mysql", "host": "h", "port": 3306,
              "database_name": "empty_db", "username": "u", "password": "p"},
        headers=auth_headers,
    )
    instance_id = created.json()["id"]
    response = await client.get(f"/api/instances/{instance_id}/sessions", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["ts"] is None
    assert response.json()["items"] == []


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def test_sessions_window_filter(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    # 窗口只覆盖第一个 tick
    response = await client.get(
        f"/api/instances/{instance_id}/sessions?start={_q(start)}&end={_q(start)}",
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 4
    assert datetime.fromisoformat(body["ts"].replace("Z", "+00:00")) == start

    # 窗口内无快照 → 200 + 空结果
    empty = await client.get(
        f"/api/instances/{instance_id}/sessions"
        f"?start={_q(start + timedelta(hours=1))}&end={_q(start + timedelta(hours=2))}",
        headers=auth_headers,
    )
    assert empty.status_code == 200
    assert empty.json()["ts"] is None
    assert empty.json()["items"] == []


async def test_sessions_window_with_wait_event(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    window = f"start={_q(start + timedelta(seconds=25))}&end={_q(start + timedelta(seconds=25))}"

    by_event = await client.get(
        f"/api/instances/{instance_id}/sessions?{window}&wait_event=ClientRead",
        headers=auth_headers,
    )
    assert [i["session_id"] for i in by_event.json()["items"]] == ["D"]

    combined = await client.get(
        f"/api/instances/{instance_id}/sessions?{window}"
        "&wait_class=LOCK&wait_event=enq: TX - row lock contention",
        headers=auth_headers,
    )
    assert {i["session_id"] for i in combined.json()["items"]} == {"B", "C"}


async def test_waits_event_filter(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    response = await client.get(
        f"/api/instances/{instance_id}/waits"
        f"?start={_q(start)}&end={_q(start + timedelta(seconds=25))}&event=ClientRead",
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert [row["event_name"] for row in body["top"]] == ["ClientRead"]
    assert [row["wait_class"] for row in body["by_class"]] == ["NETWORK"]
    assert {row["wait_class"] for row in body["trend"]} == {"NETWORK"}


async def test_waits_event_filter_on_summary(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    await pool.execute(
        """
        INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name,
                                  sample_count, total_ms, max_ms)
        VALUES (now() - interval '2 days', $1, 'IO', 'db file sequential read', 10, 900, 100)
        """,
        instance_id,
    )
    response = await client.get(
        f"/api/instances/{instance_id}/waits?range=7d&event=db file sequential read",
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "summary"
    assert [row["event_name"] for row in body["top"]] == ["db file sequential read"]


async def test_wait_events_options(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    response = await client.get(
        f"/api/instances/{instance_id}/wait-events"
        f"?start={_q(start)}&end={_q(start + timedelta(seconds=25))}",
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "detail"
    assert body["items"][0]["event_name"] == "enq: TX - row lock contention"
    assert {item["event_name"] for item in body["items"]} == {
        "enq: TX - row lock contention", "ClientRead"
    }

    limited = await client.get(
        f"/api/instances/{instance_id}/wait-events"
        f"?start={_q(start)}&end={_q(start + timedelta(seconds=25))}&limit=1",
        headers=auth_headers,
    )
    assert len(limited.json()["items"]) == 1


async def test_wait_events_options_from_summary(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    await pool.execute(
        """
        INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name,
                                  sample_count, total_ms, max_ms)
        VALUES (now() - interval '3 days', $1, 'IO', 'db file scattered read', 5, 500, 90)
        """,
        instance_id,
    )
    response = await client.get(
        f"/api/instances/{instance_id}/wait-events?range=7d", headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "summary"
    assert body["items"][0]["event_name"] == "db file scattered read"


async def test_window_validation(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    bad = f"start={_q(start + timedelta(seconds=10))}&end={_q(start)}"
    for path in ("sessions", "waits", "wait-events"):
        response = await client.get(
            f"/api/instances/{instance_id}/{path}?{bad}", headers=auth_headers
        )
        assert response.status_code == 422, (path, response.text)


async def test_waits_detail_top_class_trend(client, auth_headers):
    """标准 6：Top N 与分类汇总、趋势。"""
    instance_id, _ = await _seed(client, auth_headers)
    response = await client.get(
        f"/api/instances/{instance_id}/waits?range=1h&limit=5", headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "detail"
    assert body["top"][0]["event_name"] == "enq: TX - row lock contention"
    assert body["top"][0]["wait_class"] == "LOCK"
    classes = {row["wait_class"]: row for row in body["by_class"]}
    assert classes["LOCK"]["total_ms"] > classes["NETWORK"]["total_ms"]
    assert body["trend"]


async def test_waits_uses_summary_for_long_range(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    app = client.app  # type: ignore[attr-defined]
    await app.state.storage.pool.execute(
        """
        INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name,
                                  sample_count, total_ms, max_ms)
        VALUES ($1, $2, 'IO', 'db file sequential read', 10, 999999, 5000)
        """,
        start,
        instance_id,
    )
    response = await client.get(
        f"/api/instances/{instance_id}/waits?range=24h", headers=auth_headers
    )
    body = response.json()
    assert body["source"] == "summary"
    assert body["top"][0]["event_name"] == "db file sequential read"


async def test_retention_setting_and_purge_endpoint(client, auth_headers):
    """标准 8：保留策略可配置 + 立即清理生效。"""
    instance_id, _ = await _seed(client, auth_headers)
    app = client.app  # type: ignore[attr-defined]
    old_ts = datetime.now(timezone.utc) - timedelta(days=10)
    storage = app.state.storage
    storage.enqueue(instance_id, old_ts, _chain(0))
    await storage.flush()

    settings_update = await client.put(
        "/api/settings", json={"detail_retention_days": 7}, headers=auth_headers
    )
    assert settings_update.status_code == 200
    assert settings_update.json()["detail_retention_days"] == 7

    purge = await client.post("/api/settings/purge", headers=auth_headers)
    assert purge.status_code == 200
    assert purge.json()["session_snapshots"] == 4

    remaining = await app.state.storage.pool.fetchval(
        "SELECT count(*) FROM session_snapshots WHERE instance_id = $1", instance_id
    )
    assert remaining == 24  # 6 帧 × 4 会话


async def test_settings_interval_floor_enforced(client, auth_headers):
    response = await client.put("/api/settings", json={"sample_interval_s": 2}, headers=auth_headers)
    assert response.status_code == 422

    ok = await client.put("/api/settings", json={"sample_interval_s": 10}, headers=auth_headers)
    assert ok.status_code == 200
    assert ok.json()["sample_interval_s"] == 10


async def test_settings_api_key_masked(client, auth_headers):
    await client.put(
        "/api/settings", json={"ai_api_key": "sk-real-key", "ai_provider": "cloud"}, headers=auth_headers
    )
    response = await client.get("/api/settings", headers=auth_headers)
    assert response.json()["ai_api_key"] == "******"


async def test_storage_usage_endpoint(client, auth_headers):
    await _seed(client, auth_headers)
    response = await client.get("/api/settings/storage", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["database_size_bytes"] > 0
    assert body["row_counts"]["session_snapshots"] == 24


async def test_unknown_setting_key_rejected(client, auth_headers):
    response = await client.put("/api/settings", json={"unknown_key": 1}, headers=auth_headers)
    assert response.status_code == 422
