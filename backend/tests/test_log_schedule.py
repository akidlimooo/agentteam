"""1.2 T6：日志采集调度、实例开关与权限。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app.collectors.base import LogFetchResult
from app.services.maintenance import MaintenanceRunner, run_log_collection

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "log-sched",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "postgres",
    "password": "secret",
}

TIMESTAMPED_LINES = [
    "2026-12-21 10:00:00.000 +08:00 ORA-00600: internal error code",
    "2026-12-21 10:00:05.000 +08:00 ORA-00601: another error",
]


class FakeCollector:
    def __init__(self, lines: list[str] | None = None, failure: LogFetchResult | None = None) -> None:
        self.lines = lines or []
        self.failure = failure

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        if self.failure is not None:
            return self.failure
        return LogFetchResult.success(self.lines)


class FakeWatchdog:
    def __init__(self) -> None:
        self.beats: list[float] = []

    def beat(self, name: str) -> None:
        self.beats.append(asyncio.get_running_loop().time())


class FakeState:
    def __init__(self) -> None:
        self.watchdog = FakeWatchdog()


async def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等待条件超时")


def _runner(state, job, *, interval: float = 0.01, startup: float = 0.0) -> MaintenanceRunner:
    return MaintenanceRunner(
        state,
        aggregate_job=None,
        backup_job=None,
        log_job=job,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=60.0,
        backup_startup_delay_s=60.0,
        log_interval_s=interval,
        log_startup_delay_s=startup,
        log_timeout_s=5.0,
    )


async def test_log_worker_respects_interval() -> None:
    state = FakeState()
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)

    runner = _runner(state, job, interval=60.0)
    runner.start()
    try:
        await asyncio.sleep(0.15)
        assert len(calls) == 1, "未到采集间隔不应重复触发"
    finally:
        await runner.stop()


async def test_log_worker_runs_periodically() -> None:
    state = FakeState()
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)

    runner = _runner(state, job, interval=0.01)
    runner.start()
    try:
        await _wait_until(lambda: len(calls) >= 2)
    finally:
        await runner.stop()


async def test_log_worker_single_flight() -> None:
    state = FakeState()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)
        entered.set()
        await release.wait()

    runner = _runner(state, job, interval=60.0)
    first = asyncio.create_task(runner.log_once())
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    second = await runner.log_once()
    release.set()
    assert await first is True
    assert second is False
    assert len(calls) == 1


async def test_log_worker_failure_does_not_stop_loop() -> None:
    state = FakeState()
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)
        raise RuntimeError("采集失败")

    runner = _runner(state, job, interval=0.01)
    runner.start()
    try:
        await _wait_until(lambda: len(calls) >= 2)
        assert runner.running
        assert len(state.watchdog.beats) >= 2
    finally:
        await runner.stop()


async def _create_instance(client, auth_headers, name: str = "log-sched") -> int:
    payload = dict(INSTANCE_PAYLOAD, name=name)
    created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


async def _set_state(pool, instance_id: int, *, enabled: bool, interval: int = 300, last=None) -> None:
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id, enabled, interval_seconds, last_collected_at) "
        "VALUES ($1, $2, $3, $4) ON CONFLICT (instance_id) DO UPDATE "
        "SET enabled = EXCLUDED.enabled, interval_seconds = EXCLUDED.interval_seconds, "
        "last_collected_at = EXCLUDED.last_collected_at",
        instance_id,
        enabled,
        interval,
        last,
    )


async def test_run_log_collection_only_enabled(client, auth_headers):
    pool = client.app.state.storage.pool
    enabled_id = await _create_instance(client, auth_headers, "log-on")
    await _create_instance(client, auth_headers, "log-off")
    await _set_state(pool, enabled_id, enabled=True)

    summary = await run_log_collection(
        client.app.state,
        collector_factory=lambda row: FakeCollector(TIMESTAMPED_LINES),
    )

    assert summary["checked"] == 1
    assert summary["collected"] == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 2


async def test_run_log_collection_respects_interval(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(client, auth_headers)
    await _set_state(
        pool,
        instance_id,
        enabled=True,
        interval=300,
        last=datetime.now(timezone.utc),
    )

    summary = await run_log_collection(
        client.app.state,
        collector_factory=lambda row: FakeCollector(TIMESTAMPED_LINES),
    )

    assert summary["skipped"] == 1
    assert summary["collected"] == 0
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 0


async def test_run_log_collection_failure_isolated(client, auth_headers):
    pool = client.app.state.storage.pool
    bad_id = await _create_instance(client, auth_headers, "log-bad")
    good_id = await _create_instance(client, auth_headers, "log-good")
    await _set_state(pool, bad_id, enabled=True)
    await _set_state(pool, good_id, enabled=True)

    def factory(row):
        if row["id"] == bad_id:
            return FakeCollector(failure=LogFetchResult.failure("permission", "权限不足"))
        return FakeCollector(TIMESTAMPED_LINES)

    summary = await run_log_collection(client.app.state, collector_factory=factory)

    assert summary["failed"] == 1
    assert summary["collected"] == 1
    failed = await pool.fetchval(
        "SELECT count(*) FROM log_collect_runs WHERE instance_id = $1 AND status = 'failed'", bad_id
    )
    assert failed == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries WHERE instance_id = $1", good_id) == 2


async def test_run_log_collection_exception_isolated(client, auth_headers, monkeypatch):
    """单个实例采集抛异常时只记失败，不影响其它实例继续采集。"""
    from app.services import log_collector

    pool = client.app.state.storage.pool
    bad_id = await _create_instance(client, auth_headers, "log-raise")
    good_id = await _create_instance(client, auth_headers, "log-ok")
    await _set_state(pool, bad_id, enabled=True)
    await _set_state(pool, good_id, enabled=True)

    original = log_collector.collect_instance

    async def flaky(pool_, instance, collector, **kwargs):
        if instance["id"] == bad_id:
            raise RuntimeError("模拟数据库连接被重置")
        return await original(pool_, instance, collector, **kwargs)

    monkeypatch.setattr(log_collector, "collect_instance", flaky)
    summary = await run_log_collection(
        client.app.state, collector_factory=lambda row: FakeCollector(TIMESTAMPED_LINES)
    )

    assert summary["failed"] == 1
    assert summary["collected"] == 1
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM log_entries WHERE instance_id = $1", good_id
        )
        == 2
    )


async def test_log_settings_default_disabled(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)

    response = await client.get(
        f"/api/instances/{instance_id}/logs/settings", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is False
    assert body["interval_seconds"] == 300
    assert body["last_run"] is None


async def test_enable_and_disable_log_collect(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)

    enabled = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"enabled": True, "interval_seconds": 600},
        headers=auth_headers,
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    assert enabled.json()["interval_seconds"] == 600

    disabled = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"enabled": False},
        headers=auth_headers,
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert disabled.json()["interval_seconds"] == 600


async def test_non_admin_cannot_toggle(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"enabled": True},
        headers=viewer_headers,
    )

    assert response.status_code == 403


async def test_manual_collect_reuses_incremental_logic(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(TIMESTAMPED_LINES),
    )

    first = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    second = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["lines"] == 2
    pool = client.app.state.storage.pool
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 2
