"""v2.1 趋势图快照点与会话明细一致性：同源指标、原始点、精确快照跳转。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import (
    CollectionResult,
    InstanceConn,
    MetricSample,
    SessionSnapshot,
)
from app.collectors.postgresql import PostgreSQLCollector
from app.collectors.registry import build_collector
from app.core.timeutil import align_to_interval
from app.services import analytics

pytestmark = pytest.mark.asyncio


def _conn() -> InstanceConn:
    return InstanceConn(host="127.0.0.1", port=5432, database="db", username="u", password="p")


def base_ts() -> datetime:
    return align_to_interval(datetime.now(timezone.utc), 5) - timedelta(seconds=30)


def _snapshot_sessions() -> list[SessionSnapshot]:
    """3 条会话：B 被 A 阻塞，C 空闲；共 1 条 blocking_session_id 非空。"""
    return [
        SessionSnapshot(session_id="A", db_user="app", status="active", sql_text="UPDATE t SET v=1"),
        SessionSnapshot(
            session_id="B",
            db_user="app",
            status="active",
            wait_event="Lock",
            wait_class="LOCK",
            wait_ms=3000,
            blocking_session_id="A",
            sql_text="SELECT 1",
        ),
        SessionSnapshot(session_id="C", db_user="report", status="idle", sql_text="SELECT 2"),
    ]


async def test_collector_overrides_session_metrics_with_snapshot(monkeypatch):
    """采集层：sessions_active/blocking_sessions 以本次会话快照为准，其余指标保留。"""
    collector = PostgreSQLCollector(_conn())
    sessions = _snapshot_sessions()

    async def fake_sessions():
        return sessions

    async def fake_metrics():
        # 源库口径可能包含后台会话/自连接，这里故意给出不一致的数值
        return [
            MetricSample("sessions_active", 99.0),
            MetricSample("blocking_sessions", 9.0),
            MetricSample("qps", 12.0),
        ]

    monkeypatch.setattr(collector, "fetch_sessions", fake_sessions)
    monkeypatch.setattr(collector, "fetch_metrics", fake_metrics)

    result = await collector.collect()
    values = {m.name: m.value for m in result.metrics}
    assert values["sessions_active"] == 3.0
    assert values["blocking_sessions"] == 1.0  # 仅 B 有 blocking_session_id
    assert values["qps"] == 12.0


async def test_metric_series_raw_keeps_original_values(pool):
    """原始点模式不取平均；抽稀后保留点仍为原始快照值。"""
    base = base_ts()
    async with pool.acquire() as conn:
        for index, value in enumerate([3.0, 5.0, 7.0, 9.0]):
            await conn.execute(
                "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,$2,$3,$4)",
                base + timedelta(seconds=index * 5),
                1,
                "sessions_active",
                value,
            )

    raw = await analytics.metric_series_raw(
        pool, 1, ["sessions_active"], base, base + timedelta(minutes=1)
    )
    assert [point["value"] for point in raw["sessions_active"]] == [3.0, 5.0, 7.0, 9.0]

    sampled = await analytics.metric_series_raw(
        pool, 1, ["sessions_active"], base, base + timedelta(minutes=1), max_points=2
    )
    values = [point["value"] for point in sampled["sessions_active"]]
    assert values == [3.0, 9.0]


async def test_metric_series_raw_sampling_shared_timestamps(pool):
    """多个指标抽稀后共用同一批时间点，且保留点仍为原始值。"""
    base = base_ts()
    async with pool.acquire() as conn:
        for index in range(9):
            for name, value in (
                ("sessions_active", 10.0 + index),
                ("blocking_sessions", 100.0 + index),
            ):
                await conn.execute(
                    "INSERT INTO metrics (ts, instance_id, metric_name, value) "
                    "VALUES ($1,$2,$3,$4)",
                    base + timedelta(seconds=index * 5),
                    1,
                    name,
                    value,
                )

    result = await analytics.metric_series_raw(
        pool,
        1,
        ["sessions_active", "blocking_sessions"],
        base,
        base + timedelta(minutes=1),
        max_points=3,
    )
    active = result["sessions_active"]
    blocking = result["blocking_sessions"]
    assert len(active) == 3
    assert [point["ts"] for point in active] == [point["ts"] for point in blocking]
    # 9 个点抽 3 个：保留首、中、尾，值不取平均
    assert [point["value"] for point in active] == [10.0, 14.0, 18.0]
    assert [point["value"] for point in blocking] == [100.0, 104.0, 108.0]


async def test_metric_series_raw_falls_back_without_reference_metric(pool):
    """v2.5：缺少时间点基准指标（sessions_active）时回退 DISTINCT ts，不丢点。"""
    base = base_ts()
    async with pool.acquire() as conn:
        for index in range(3):
            await conn.execute(
                "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,1,$2,$3)",
                base + timedelta(seconds=index * 5),
                "qps",
                100.0 + index,
            )

    result = await analytics.metric_series_raw(
        pool, 1, ["qps"], base, base + timedelta(minutes=1)
    )
    assert [point["value"] for point in result["qps"]] == [100.0, 101.0, 102.0]


async def _seed_snapshots(client, auth_headers, ticks: int = 2) -> tuple[int, list[datetime]]:
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-trend",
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
    instance_id = created.json()["id"]
    storage = client.app.state.storage  # type: ignore[attr-defined]
    start = base_ts()
    stamps: list[datetime] = []
    for tick in range(ticks):
        ts = start + timedelta(seconds=tick * 5)
        stamps.append(ts)
        sessions = _snapshot_sessions()
        storage.enqueue(
            instance_id,
            ts,
            CollectionResult(
                sessions=sessions,
                metrics=[
                    MetricSample("sessions_active", float(len(sessions))),
                    MetricSample(
                        "blocking_sessions",
                        float(sum(1 for s in sessions if s.blocking_session_id)),
                    ),
                    MetricSample("qps", 100.0 + tick),
                ],
            ),
        )
    await storage.flush()
    return instance_id, stamps


async def test_overview_raw_points_match_snapshot(client, auth_headers):
    instance_id, stamps = await _seed_snapshots(client, auth_headers)
    start = stamps[0] - timedelta(seconds=5)
    end = stamps[-1] + timedelta(seconds=5)

    response = await client.get(
        f"/api/instances/{instance_id}/overview",
        params={"start": start.isoformat(), "end": end.isoformat(), "points": "raw"},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bucket_seconds"] == 0
    active_points = body["series"]["sessions_active"]
    blocking_points = body["series"]["blocking_sessions"]
    assert len(active_points) == 2
    assert [point["value"] for point in active_points] == [3.0, 3.0]
    assert [point["value"] for point in blocking_points] == [1.0, 1.0]

    # 图上每个点 = 同一时刻快照明细条数
    for point in active_points:
        raw = await client.get(
            f"/api/instances/{instance_id}/session-raw",
            params={"at": point["ts"], "exact": "true", "page_size": 200},
            headers=auth_headers,
        )
        assert raw.status_code == 200, raw.text
        detail = raw.json()
        assert detail["snapshot_missing"] is False
        assert detail["total"] == int(point["value"])
        assert detail["blocking_total"] == 1


async def test_exact_session_queries_and_missing_snapshot(client, auth_headers):
    instance_id, stamps = await _seed_snapshots(client, auth_headers, ticks=1)
    ts = stamps[0].isoformat()

    sessions = await client.get(
        f"/api/instances/{instance_id}/sessions",
        params={"at": ts, "exact": "true"},
        headers=auth_headers,
    )
    assert sessions.status_code == 200, sessions.text
    assert sessions.json()["count"] == 3
    assert sessions.json()["blocking_total"] == 1
    assert sessions.json()["snapshot_missing"] is False

    missing_ts = (stamps[0] + timedelta(seconds=1)).isoformat()
    missing = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        params={"at": missing_ts, "exact": "true"},
        headers=auth_headers,
    )
    assert missing.status_code == 200, missing.text
    body = missing.json()
    assert body["snapshot_missing"] is True
    assert body["total"] == 0
    assert body["blocking_total"] == 0
    assert body["items"] == []


async def test_overview_overrides_stale_metric_counts(client, auth_headers):
    """v2.3：历史指标 5/0 与同 ts 快照 13 行（5 阻塞）不一致时，图点以快照为准。"""
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-trend-stale",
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
    instance_id = created.json()["id"]

    ts = base_ts()
    sessions = [
        SessionSnapshot(
            session_id=str(index),
            db_user="app",
            status="active" if index <= 5 else "idle",
            blocking_session_id="1" if 2 <= index <= 6 else None,
            sql_text=None if index > 10 else f"SELECT {index}",
        )
        for index in range(1, 14)
    ]
    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        ts,
        CollectionResult(
            sessions=sessions,
            # 模拟旧版本写入的源库口径指标
            metrics=[
                MetricSample("sessions_active", 5.0),
                MetricSample("blocking_sessions", 0.0),
            ],
        ),
    )
    await storage.flush()

    response = await client.get(
        f"/api/instances/{instance_id}/overview",
        params={
            "start": (ts - timedelta(seconds=5)).isoformat(),
            "end": (ts + timedelta(seconds=5)).isoformat(),
            "points": "raw",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    series = response.json()["series"]
    active_points = series["sessions_active"]
    blocking_points = series["blocking_sessions"]
    assert [point["value"] for point in active_points] == [13.0]
    assert [point["value"] for point in blocking_points] == [5.0]

    # 同 ts 下钻：快照不过滤，条数与图上一致
    raw = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        params={"at": active_points[0]["ts"], "exact": "true", "page_size": 200},
        headers=auth_headers,
    )
    assert raw.status_code == 200, raw.text
    detail = raw.json()
    assert detail["snapshot_missing"] is False
    assert detail["total"] == 13
    assert detail["blocking_total"] == 5


async def test_raw_sampling_points_use_snapshot_counts(pool):
    """抽稀后每个保留点仍按同 ts 快照计数覆盖。"""
    base = base_ts()
    async with pool.acquire() as conn:
        for index in range(9):
            ts = base + timedelta(seconds=index * 5)
            for session_no, blocking in ((1, None), (2, "1"), (3, None)):
                await conn.execute(
                    "INSERT INTO session_snapshots (ts, instance_id, session_id, "
                    "blocking_session_id) VALUES ($1,1,$2,$3)",
                    ts,
                    str(session_no),
                    blocking,
                )
            for name, value in (("sessions_active", 99.0), ("blocking_sessions", 88.0)):
                await conn.execute(
                    "INSERT INTO metrics (ts, instance_id, metric_name, value) "
                    "VALUES ($1,1,$2,$3)",
                    ts,
                    name,
                    value,
                )

    series = await analytics.metric_series_raw(
        pool,
        1,
        ["sessions_active", "blocking_sessions"],
        base,
        base + timedelta(minutes=1),
        max_points=3,
    )
    aligned = await analytics.align_raw_session_series(pool, 1, series)
    assert len(aligned["sessions_active"]) == 3
    assert [point["value"] for point in aligned["sessions_active"]] == [3.0, 3.0, 3.0]
    assert [point["value"] for point in aligned["blocking_sessions"]] == [1.0, 1.0, 1.0]


async def test_raw_point_without_snapshot_keeps_metric_value(pool):
    """无快照的时间点保留原始指标值，不伪造 0。"""
    base = base_ts()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,1,$2,$3)",
            base,
            "sessions_active",
            7.0,
        )

    series = await analytics.metric_series_raw(
        pool, 1, ["sessions_active"], base, base + timedelta(minutes=1)
    )
    aligned = await analytics.align_raw_session_series(pool, 1, series)
    assert [point["value"] for point in aligned["sessions_active"]] == [7.0]


@pytest.mark.parametrize("db_type", ["oracle", "mysql", "postgresql", "sqlserver"])
async def test_collector_alignment_all_db_types(monkeypatch, db_type):
    """v2.3：四库采集对齐后 sessions_active=过滤后会话数、blocking=阻塞行数。"""
    collector = build_collector(db_type, _conn())  # 监控账号为 "u"
    sessions = [
        SessionSnapshot(session_id="1", db_user="app", sql_text="SELECT 1"),
        SessionSnapshot(
            session_id="2", db_user="app", sql_text="SELECT 2", blocking_session_id="1"
        ),
        # 非阻塞空 SQL：过滤
        SessionSnapshot(session_id="3", db_user="app", sql_text=None),
        # 监控账号：过滤
        SessionSnapshot(session_id="4", db_user="u", sql_text="SELECT 4"),
    ]

    async def fake_sessions():
        return sessions

    async def fake_metrics():
        return [MetricSample("sessions_active", 99.0), MetricSample("blocking_sessions", 9.0)]

    monkeypatch.setattr(collector, "fetch_sessions", fake_sessions)
    monkeypatch.setattr(collector, "fetch_metrics", fake_metrics)

    result = await collector.collect()
    values = {m.name: m.value for m in result.metrics}
    assert values["sessions_active"] == 2.0
    assert values["blocking_sessions"] == 1.0
    assert result.blocking_captured == 1
