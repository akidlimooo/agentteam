"""E3 回归：新增实例首次采集与首次采集前健康判定。

覆盖：
- 四库（oracle/mysql/postgresql/sqlserver）新增实例首次采集即成功，数据落库；
- 四库后续连续 3 个周期均成功，失败计数保持 0；
- 新增实例在首次采集宽限期内不判异常，超过宽限期仍无成功才判异常；
- 已有实例连续失败达到阈值仍判异常（防止修复放宽过度）。

首次采集失败的真实根因（PostgreSQL 容量查询超出采集超时）已在
38b335d 中修复：容量查询拆分为可选指标并单独限时，失败静默降级。
本用例通过调度器注入假采集器，验证「新增实例 → reload → 首次采集」走
与周期采集完全相同的成功路径，而非依赖失败重试。
"""

from __future__ import annotations

import asyncio
import pathlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pytest
from sqlalchemy import text

from app.collectors.base import (
    BaseCollector,
    CollectionResult,
    InstanceConn,
    MetricSample,
    SessionSnapshot,
    WaitSample,
)
from app.core.crypto import CredentialCipher
from app.scheduler.engine import CollectorScheduler
from app.services import analytics
from app.services.config_repo import InstanceRepository, SettingsRepository
from app.services.storage import StorageService

DB_TYPES = ["oracle", "mysql", "postgresql", "sqlserver"]


class RecordingCollector(BaseCollector):
    """记录调用次数的假采集器，成功返回会话/等待/指标数据。"""

    def __init__(self, conn: InstanceConn, timeout_s: float, db_type: str, calls: list[str]) -> None:
        super().__init__(conn, timeout_s)
        self.db_type = db_type
        self.calls = calls

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_version(self) -> str:
        return "fake"

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        return [
            SessionSnapshot(
                session_id="1", db_user="app", status="active",
                sql_text="SELECT 1", run_time_s=1.0,
            ),
            SessionSnapshot(
                session_id="2", db_user="app", status="active",
                wait_event="ClientRead", wait_class="NETWORK",
                wait_resource="network", wait_ms=12, sql_text="SELECT 2",
            ),
        ]

    async def fetch_metrics(self) -> list[MetricSample]:
        return [MetricSample("sessions_active", 2.0), MetricSample("connections_total", 3.0)]

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        return []

    async def collect(self) -> CollectionResult:
        self.calls.append(self.db_type)
        sessions = await self.fetch_sessions()
        return CollectionResult(
            sessions=sessions,
            waits=[WaitSample("2", "ClientRead", "NETWORK", "network", 12)],
            metrics=await self.fetch_metrics(),
        )


def recording_factory(calls: list[str]) -> Callable[[str, InstanceConn, float], BaseCollector]:
    def factory(db_type: str, conn: InstanceConn, timeout: float) -> BaseCollector:
        return RecordingCollector(conn, timeout, db_type, calls)

    return factory


def _load_cipher(settings) -> CredentialCipher:
    path = pathlib.Path(settings.data_dir)
    path.mkdir(parents=True, exist_ok=True)
    return CredentialCipher(path / "master.key")


async def _create_instance(settings, session_factory, cipher: CredentialCipher, db_type: str) -> int:
    async with session_factory() as session:
        repo = InstanceRepository(session, cipher, settings)
        row = await repo.create(
            {
                "name": f"first-{db_type}",
                "db_type": db_type,
                "host": "127.0.0.1",
                "port": 5432,
                "database_name": "demo",
                "username": "reader",
                "password": "secret",
                "environment": "production",
                "enabled": True,
            }
        )
        return int(row["id"])


async def _status_row(session_factory, instance_id: int) -> Any:
    async with session_factory() as session:
        return (
            await session.execute(
                text("SELECT * FROM instance_status WHERE instance_id = :id"),
                {"id": instance_id},
            )
        ).mappings().first()


async def _wait_until(
    predicate: Callable[[], Any], timeout: float = 15.0, interval: float = 0.1
) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    return None


def _fast_settings(settings):
    return settings.model_copy(
        update={
            "min_sample_interval_s": 1,
            "default_sample_interval_s": 1,
            "collect_timeout_s": 1.0,
            "schedule_concurrency": 5,
        }
    )


@pytest.mark.integration
@pytest.mark.parametrize("db_type", DB_TYPES)
async def test_first_collection_succeeds_for_all_db_types(
    db_type: str, settings, session_factory, pool
):
    """新增实例后第一次采集即成功：状态正确且会话/指标数据落库。"""
    fast = _fast_settings(settings)
    cipher = _load_cipher(settings)
    instance_id = await _create_instance(settings, session_factory, cipher, db_type)

    before = await _status_row(session_factory, instance_id)
    assert before["last_success_at"] is None
    assert before["last_collect_at"] is None

    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    calls: list[str] = []
    storage = StorageService(settings.async_dsn, batch_rows=1000, flush_interval=0.2)
    await storage.start()
    scheduler = CollectorScheduler(
        fast, storage, session_factory, cipher, recording_factory(calls)
    )
    await scheduler.start()
    try:
        row = await _wait_until(
            lambda: _status_row_with_success(session_factory, instance_id)
        )
    finally:
        await scheduler.stop()
        await storage.flush()
        await storage.stop()

    assert row is not None, f"{db_type} 首次采集未在超时内成功"
    # 状态每 2 秒批量落库，等待期间可能已完成多次采集；这里只要求首次成功路径被走到
    assert calls and set(calls) == {db_type}
    assert row["last_success_at"] is not None
    assert row["last_collect_at"] is not None
    assert int(row["consecutive_failures"]) == 0
    assert int(row["total_collections"]) >= 1
    assert int(row["total_failures"]) == 0
    assert row["last_error"] is None

    snapshots = await pool.fetchval(
        "SELECT count(*) FROM session_snapshots WHERE instance_id = $1", instance_id
    )
    metrics = await pool.fetchval(
        "SELECT count(*) FROM metrics WHERE instance_id = $1", instance_id
    )
    assert snapshots > 0, "首次采集应写入会话快照"
    assert metrics > 0, "首次采集应写入指标"


async def _status_row_with_success(session_factory, instance_id: int) -> Any:
    row = await _status_row(session_factory, instance_id)
    if row is not None and row["last_success_at"] is not None:
        return row
    return None


@pytest.mark.integration
@pytest.mark.parametrize("db_type", DB_TYPES)
async def test_following_cycles_keep_succeeding(db_type: str, settings, session_factory):
    """首次成功后连续 3 个周期均成功，采集总数递增且无失败。"""
    fast = _fast_settings(settings)
    cipher = _load_cipher(settings)
    instance_id = await _create_instance(settings, session_factory, cipher, db_type)

    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    calls: list[str] = []
    storage = StorageService(settings.async_dsn, batch_rows=1000, flush_interval=0.2)
    await storage.start()
    scheduler = CollectorScheduler(
        fast, storage, session_factory, cipher, recording_factory(calls)
    )
    await scheduler.start()
    try:
        row = await _wait_until(
            lambda: _status_row_at_least(session_factory, instance_id, 4), timeout=20.0
        )
    finally:
        await scheduler.stop()
        await storage.flush()
        await storage.stop()

    assert row is not None, f"{db_type} 连续周期采集未达到 4 次"
    assert len(calls) >= 4
    assert int(row["total_collections"]) >= 4
    assert int(row["total_failures"]) == 0
    assert int(row["consecutive_failures"]) == 0
    assert row["last_error"] is None


async def _status_row_at_least(session_factory, instance_id: int, count: int) -> Any:
    row = await _status_row(session_factory, instance_id)
    if row is not None and int(row["total_collections"]) >= count:
        return row
    return None


@pytest.mark.integration
async def test_new_instance_within_grace_not_abnormal(settings, session_factory, pool):
    """创建后立即判定：宽限期内不异常；超过宽限期仍无成功才异常。"""
    cipher = _load_cipher(settings)
    instance_id = await _create_instance(settings, session_factory, cipher, "postgresql")
    factor = settings.abnormal_interval_factor

    now = datetime.now(timezone.utc)
    health = await analytics.instance_health(pool, factor, now)
    item = next(h for h in health if int(h["id"]) == instance_id)
    assert item["last_success_at"] is None
    assert item["stale"] is False
    assert item["abnormal"] is False

    created_at = await pool.fetchval(
        "SELECT created_at FROM instances WHERE id = $1", instance_id
    )
    interval = int(item["current_interval_s"] or settings.default_sample_interval_s)
    beyond = created_at + timedelta(seconds=interval * factor + 30)
    health = await analytics.instance_health(pool, factor, beyond)
    item = next(h for h in health if int(h["id"]) == instance_id)
    assert item["stale"] is True
    assert item["abnormal"] is True


@pytest.mark.integration
async def test_existing_instance_failure_judgement_not_relaxed(settings, session_factory, pool):
    """已有成功记录但连续失败达到阈值，仍判定异常。"""
    cipher = _load_cipher(settings)
    instance_id = await _create_instance(settings, session_factory, cipher, "mysql")
    now = datetime.now(timezone.utc)

    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE instance_status SET last_collect_at = :now, last_success_at = :now, "
                "consecutive_failures = 3, last_error = '[network] 连接超时' "
                "WHERE instance_id = :id"
            ),
            {"now": now, "id": instance_id},
        )
        await session.commit()

    health = await analytics.instance_health(pool, settings.abnormal_interval_factor, now)
    item = next(h for h in health if int(h["id"]) == instance_id)
    assert item["stale"] is False
    assert item["abnormal"] is True

    async with session_factory() as session:
        await session.execute(
            text("UPDATE instance_status SET consecutive_failures = 0 WHERE instance_id = :id"),
            {"id": instance_id},
        )
        await session.commit()

    health = await analytics.instance_health(pool, settings.abnormal_interval_factor, now)
    item = next(h for h in health if int(h["id"]) == instance_id)
    assert item["abnormal"] is False
