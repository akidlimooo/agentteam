"""调度器测试：200 实例并发模拟、失败退避、手动采集、最小间隔约束。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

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
from app.services.config_repo import InstanceRecord, SettingsRepository
from app.services.storage import StorageService

INSTANCE_COUNT = 200


class FakeCollector(BaseCollector):
    db_type = "postgresql"
    fail = False

    async def open(self) -> None:
        await asyncio.sleep(0.001)

    async def close(self) -> None:
        return None

    async def fetch_version(self) -> str:
        return "fake"

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        return [
            SessionSnapshot(session_id="1", db_user="app", status="active",
                            sql_text="SELECT 1", run_time_s=1.0),
            SessionSnapshot(session_id="2", db_user="app", status="active",
                            wait_event="ClientRead", wait_class="NETWORK",
                            wait_resource="network", wait_ms=10, sql_text="SELECT 2"),
        ]

    async def fetch_metrics(self) -> list[MetricSample]:
        return [MetricSample("sessions_active", 2.0), MetricSample("connections_total", 3.0)]

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        return ["ERROR: fake log line"][-max_lines:]

    async def collect(self) -> CollectionResult:
        await asyncio.sleep(0.002)
        if self.fail:
            raise ConnectionRefusedError("fake connection refused")
        return CollectionResult(
            sessions=await self.fetch_sessions(),
            waits=[WaitSample("2", "ClientRead", "NETWORK", "network", 10)],
            metrics=await self.fetch_metrics(),
        )


def fake_factory(fail: bool = False):
    def factory(db_type: str, conn: InstanceConn, timeout: float) -> FakeCollector:
        collector = FakeCollector(conn, timeout)
        collector.fail = fail
        return collector
    return factory


async def _seed_instances(session_factory, cipher: CredentialCipher, count: int) -> None:
    encrypted = cipher.encrypt("secret")
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO instances (name, db_type, host, port, database_name, username,
                                       password_enc, environment, enabled)
                SELECT 'inst-' || g, 'postgresql', '127.0.0.1', 55432, 'dbops', 'reader',
                       :enc, 'production', TRUE
                FROM generate_series(1, :count) AS g
                """
            ),
            {"enc": encrypted, "count": count},
        )
        await session.execute(
            text(
                """
                INSERT INTO instance_status (instance_id, current_interval_s)
                SELECT id, 1 FROM instances
                """
            )
        )
        await session.commit()


def _load_cipher(settings) -> CredentialCipher:
    path = settings.data_dir
    import pathlib
    pathlib.Path(path).mkdir(parents=True, exist_ok=True)
    return CredentialCipher(pathlib.Path(path) / "master.key")


@pytest.mark.integration
async def test_scheduler_200_instances_no_missing(settings, session_factory):
    fast = settings.model_copy(
        update={"min_sample_interval_s": 1, "default_sample_interval_s": 1,
                "collect_timeout_s": 1.0, "schedule_concurrency": 100}
    )
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, INSTANCE_COUNT)
    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    storage = StorageService(settings.async_dsn, batch_rows=20000, flush_interval=1.0)
    await storage.start()
    scheduler = CollectorScheduler(fast, storage, session_factory, cipher, fake_factory())
    started_at = asyncio.get_running_loop().time()
    await scheduler.start()
    assert scheduler.running_tasks() == INSTANCE_COUNT

    await asyncio.sleep(4.5)
    await scheduler.stop()
    await storage.flush()
    elapsed = asyncio.get_running_loop().time() - started_at

    async with session_factory() as session:
        result = await session.execute(
            text("SELECT total_collections, total_failures FROM instance_status")
        )
        rows = result.mappings().all()
    collections = [int(r["total_collections"]) for r in rows]
    expected_ticks = int(elapsed)  # 1 秒间隔
    missing = sum(1 for c in collections if c < expected_ticks - 1)
    missing_rate = missing / len(collections)
    assert missing_rate < 0.01, f"缺失率 {missing_rate:.2%} 超过 1%"
    assert all(int(r["total_failures"]) == 0 for r in rows)
    assert storage.write_errors == 0
    assert storage.rows_written >= INSTANCE_COUNT * (expected_ticks - 1) * 2
    await storage.stop()


@pytest.mark.integration
async def test_scheduler_records_failure_and_backoff(settings, session_factory):
    fast = settings.model_copy(
        update={"min_sample_interval_s": 1, "default_sample_interval_s": 1,
                "collect_timeout_s": 1.0, "failure_threshold": 3, "failure_backoff_s": 30}
    )
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, 2)
    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    storage = StorageService(settings.async_dsn, flush_interval=10.0)
    await storage.start()
    scheduler = CollectorScheduler(fast, storage, session_factory, cipher, fake_factory(fail=True))
    await scheduler.start()
    await asyncio.sleep(3.5)
    await scheduler.stop()
    await storage.stop()

    async with session_factory() as session:
        result = await session.execute(
            text("SELECT consecutive_failures, last_error FROM instance_status")
        )
        rows = result.mappings().all()
    assert all(int(r["consecutive_failures"]) >= 3 for r in rows)
    assert all(r["last_error"] for r in rows)
    assert all("network" in r["last_error"] for r in rows)


@pytest.mark.integration
async def test_manual_collect_and_interval_floor(settings, session_factory):
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, 1)
    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    scheduler = CollectorScheduler(settings, storage, session_factory, cipher, fake_factory())

    interval = await scheduler.base_interval()
    assert interval == settings.min_sample_interval_s == 5

    result = await scheduler.collect_now(1)
    assert result["sessions"] == 2
    assert result["metrics"] == 2

    async with session_factory() as session:
        row = (
            await session.execute(text("SELECT * FROM instance_status WHERE instance_id = 1"))
        ).mappings().first()
    assert row["total_collections"] == 1
    assert row["consecutive_failures"] == 0
    assert row["last_success_at"] is not None
    await storage.stop()


@pytest.mark.integration
async def test_scheduler_clears_stale_error_after_recovery(settings, session_factory):
    """采集由失败恢复成功后，应清空历史 last_error（避免健康实例仍展示旧错误）。"""
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, 1)
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE instance_status SET last_error = '[network] 连接超时', "
                "consecutive_failures = 3 WHERE instance_id = 1"
            )
        )
        await session.commit()

    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    scheduler = CollectorScheduler(settings, storage, session_factory, cipher, fake_factory())
    scheduler._record_status(1, datetime.now(timezone.utc), 5, success=True)
    await scheduler._flush_statuses()

    async with session_factory() as session:
        row = (
            await session.execute(text("SELECT * FROM instance_status WHERE instance_id = 1"))
        ).mappings().first()
    assert row["last_error"] is None
    assert row["consecutive_failures"] == 0
    assert row["last_success_at"] is not None
    assert row["total_collections"] == 1
    await storage.stop()


@pytest.mark.integration
async def test_scheduler_reload_uses_updated_credentials(settings, session_factory):
    """实例密码更新后 reload 应重启采集协程，不能继续用旧凭据重试。"""
    fast = settings.model_copy(
        update={"min_sample_interval_s": 1, "default_sample_interval_s": 1,
                "collect_timeout_s": 1.0}
    )
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, 1)
    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    seen: list[str] = []

    def factory(db_type: str, conn: InstanceConn, timeout: float) -> FakeCollector:
        seen.append(conn.password)
        return FakeCollector(conn, timeout)

    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    scheduler = CollectorScheduler(fast, storage, session_factory, cipher, factory)
    await scheduler.start()
    await asyncio.sleep(2.0)
    assert "secret" in seen

    async with session_factory() as session:
        await session.execute(
            text("UPDATE instances SET password_enc = :enc WHERE id = 1"),
            {"enc": cipher.encrypt("rotated")},
        )
        await session.commit()

    scheduler._failures[1] = 5  # 模拟旧凭据持续失败后的退避状态
    old_task = scheduler._tasks[1]
    await scheduler.reload()
    assert scheduler._tasks[1] is not old_task
    assert scheduler._failures[1] == 0  # 配置变更后立即重试，不留旧失败计数

    seen.clear()
    await asyncio.sleep(2.0)
    await scheduler.stop()
    await storage.stop()
    assert seen and set(seen) == {"rotated"}


async def test_align_to_interval():
    from app.core.timeutil import align_to_interval

    ts = datetime(2026, 1, 1, 10, 0, 7, 123456, tzinfo=timezone.utc)
    aligned = align_to_interval(ts, 5)
    assert aligned.second == 5
    assert aligned.microsecond == 0


class SlowOpenCollector(FakeCollector):
    """建连卡住的采集器，用于验证建连限时生效。"""

    async def open(self) -> None:
        await asyncio.sleep(5)


def _record(**overrides) -> InstanceRecord:
    base = dict(
        id=1,
        name="inst",
        db_type="postgresql",
        host="127.0.0.1",
        port=55432,
        database_name="dbops",
        username="reader",
        password="secret",
        environment="production",
        enabled=True,
        sample_interval_s=None,
    )
    base.update(overrides)
    return InstanceRecord(**base)


def test_effective_interval_prefers_instance_value():
    """实例级采样间隔优先，未配置回退全局默认，低于下限时收敛到最小间隔。"""
    from app.core.config import Settings as AppSettings

    scheduler = CollectorScheduler(
        AppSettings().model_copy(update={"min_sample_interval_s": 5}), None, None, None, fake_factory()
    )
    assert scheduler.effective_interval(_record(), 5) == 5
    assert scheduler.effective_interval(_record(sample_interval_s=30), 5) == 30
    assert scheduler.effective_interval(_record(sample_interval_s=1), 5) == 5


async def test_collect_open_timeout_is_bounded():
    """建连阶段必须受限，避免实例不可达时长期占用并发槽位。"""
    from app.core.config import Settings as AppSettings

    fast = AppSettings().model_copy(
        update={"collect_timeout_s": 0.05, "collect_connect_timeout_s": 0.05}
    )
    scheduler = CollectorScheduler(
        fast,
        None,
        None,
        None,
        lambda db_type, conn, timeout: SlowOpenCollector(conn, timeout),
    )
    started = asyncio.get_running_loop().time()
    result = await scheduler._collect(_record(), 5)
    elapsed = asyncio.get_running_loop().time() - started

    assert result is None
    assert elapsed < 1.0
    assert scheduler._failures[1] == 1


class _FakeStorage:
    """最小存储替身：仅记录入队，不落库。"""

    def __init__(self) -> None:
        self.enqueued: list[tuple] = []

    def enqueue(self, *args, **kwargs) -> None:
        self.enqueued.append(args)


class _TrackedCollector(FakeCollector):
    def __init__(self, conn: InstanceConn, timeout: float, closed: list) -> None:
        super().__init__(conn, timeout)
        self._closed = closed

    async def close(self) -> None:
        self._closed.append(self)


def _tracking_factory(created: list, closed: list, fail: bool = False):
    def factory(db_type: str, conn: InstanceConn, timeout: float) -> _TrackedCollector:
        collector = _TrackedCollector(conn, timeout, closed)
        collector.fail = fail
        created.append(collector)
        return collector

    return factory


async def test_collector_reused_across_ticks():
    """v2.4：同一实例跨 tick 复用采集器/连接，不每周期重建。"""
    from app.core.config import Settings as AppSettings

    created: list = []
    closed: list = []
    scheduler = CollectorScheduler(
        AppSettings().model_copy(update={"collect_timeout_s": 1.0}),
        _FakeStorage(),
        None,
        None,
        _tracking_factory(created, closed),
    )

    assert await scheduler._collect(_record(), 5) is not None
    assert await scheduler._collect(_record(), 5) is not None

    assert len(created) == 1
    assert closed == []
    await scheduler._close_collector(1)
    assert closed == [created[0]]
    assert scheduler._collectors == {}


async def test_collector_rebuilt_when_credentials_change():
    """实例凭据轮换后必须关闭旧连接并重建。"""
    from app.core.config import Settings as AppSettings

    created: list = []
    closed: list = []
    scheduler = CollectorScheduler(
        AppSettings().model_copy(update={"collect_timeout_s": 1.0}),
        _FakeStorage(),
        None,
        None,
        _tracking_factory(created, closed),
    )

    await scheduler._collect(_record(), 5)
    await scheduler._collect(_record(password="rotated"), 5)

    assert len(created) == 2
    assert created[0] in closed


async def test_collector_dropped_after_failure_and_recovers():
    """连接异常时自动关闭缓存，下个 tick 重建一次并恢复采集。"""
    from app.core.config import Settings as AppSettings

    created: list = []
    closed: list = []
    scheduler = CollectorScheduler(
        AppSettings().model_copy(update={"collect_timeout_s": 1.0}),
        _FakeStorage(),
        None,
        None,
        _tracking_factory(created, closed, fail=True),
    )

    assert await scheduler._collect(_record(), 5) is None
    assert scheduler._collectors == {}
    assert created[0] in closed

    scheduler.collector_factory = _tracking_factory(created, closed, fail=False)
    assert await scheduler._collect(_record(), 5) is not None
    assert len(created) == 2
    assert scheduler._failures[1] == 0


def test_stagger_offset_is_fixed_and_never_crosses_interval():
    """v2.4：实例级固定错峰，且偏移不超过采样间隔，避免跨过下一个采样点。"""
    from app.core.config import Settings as AppSettings

    scheduler = CollectorScheduler(AppSettings(), None, None, None, fake_factory)

    assert scheduler.stagger_offset(1, 5) == 0.2
    assert scheduler.stagger_offset(4, 5) == 0.8
    assert scheduler.stagger_offset(9, 5) == 1.8
    # 同一实例每次计算结果一致（重载后保持）
    assert scheduler.stagger_offset(9, 5) == scheduler.stagger_offset(9, 5)
    # 小间隔下不跨过采样点
    for instance_id in range(10):
        assert scheduler.stagger_offset(instance_id, 1) < 1


def test_status_records_stage_timings_and_skipped_ticks():
    """v2.4：状态写入分阶段耗时、阶段明细与跳 tick 计数。"""
    from datetime import datetime, timezone

    from app.core.config import Settings as AppSettings

    scheduler = CollectorScheduler(AppSettings(), _FakeStorage(), None, None, fake_factory)
    ts = datetime.now(timezone.utc)

    scheduler._record_status(
        1,
        ts,
        5,
        success=True,
        queue_s=0.012,
        connect_s=0.05,
        collect_s=1.2,
        timings={"sessions": 0.8, "capacity": 0.1},
        skipped=True,
    )

    entry = scheduler._status_pending[1]
    assert entry["last_queue_ms"] == 12
    assert entry["last_connect_ms"] == 50
    assert entry["last_collect_ms"] == 1200
    assert entry["last_stage_timings"] == {"sessions": 0.8, "capacity": 0.1}
    assert entry["skipped"] == 1


async def test_optional_metrics_follow_tick_frequency():
    """v2.4：可选指标按 N 个周期执行，其余周期跳过。"""
    from app.collectors.base import BaseCollector
    from app.collectors.base import InstanceConn as _Conn
    from app.collectors.base import MetricSample, SessionSnapshot

    class _OptionalCollector(BaseCollector):
        def __init__(self) -> None:
            super().__init__(_Conn("h", 1, None, "u", "p"), 5.0)
            self.optional_calls = 0

        async def open(self) -> None:  # pragma: no cover - 无需真实连接
            pass

        async def close(self) -> None:  # pragma: no cover
            pass

        async def fetch_version(self) -> str:
            return "stub"

        async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
            return []

        async def fetch_sessions(self) -> list[SessionSnapshot]:
            return [SessionSnapshot(session_id="1", db_user="app", sql_text="SELECT 1")]

        async def fetch_metrics(self) -> list[MetricSample]:
            return [MetricSample(name="m", value=1)]

        async def fetch_optional_metrics(self) -> list[MetricSample]:
            self.optional_calls += 1
            return [MetricSample(name="capacity", value=1)]

    collector = _OptionalCollector()
    collector.optional_metrics_every_n = 5

    for _ in range(10):
        await collector.collect()

    assert collector.optional_calls == 2


# ---- v2.6：队列超时、协程兜底与资源回收 ----

async def test_collect_queue_timeout_skips_without_query():
    """并发槽位被占满时，排队超时直接跳过本次采集并记录失败原因。"""
    from app.core.config import Settings as AppSettings

    fast = AppSettings().model_copy(
        update={"collect_queue_timeout_s": 0.05, "collect_timeout_s": 0.5}
    )
    scheduler = CollectorScheduler(fast, _FakeStorage(), None, None, fake_factory())
    scheduler._semaphore = asyncio.Semaphore(1)
    await scheduler._semaphore.acquire()  # 占满唯一槽位
    try:
        result = await scheduler._collect(_record(), 5)
    finally:
        scheduler._semaphore.release()

    assert result is None
    assert scheduler.queue_timeouts == 1
    assert scheduler._failures[1] == 1
    assert "排队" in scheduler._status_pending[1]["last_error"]


async def test_run_instance_recovers_from_unexpected_exception(monkeypatch):
    """单次 tick 抛出非采集类异常时，协程记录后继续运行，不静默退出。"""
    from app.core.config import Settings as AppSettings

    scheduler = CollectorScheduler(AppSettings(), _FakeStorage(), None, None, fake_factory())
    scheduler._running = True
    calls = {"count": 0}

    async def flaky(inst: InstanceRecord) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("unexpected boom")
        scheduler._running = False

    monkeypatch.setattr(scheduler, "_tick", flaky)
    await asyncio.wait_for(scheduler._run_instance(_record()), timeout=5)
    assert calls["count"] == 2


@pytest.mark.integration
async def test_reload_removes_deleted_instance_task_and_collector(settings, session_factory):
    """实例删除后 reload 必须清理其采集任务与缓存的采集器/连接。"""
    fast = settings.model_copy(
        update={"min_sample_interval_s": 1, "default_sample_interval_s": 1,
                "collect_timeout_s": 1.0}
    )
    cipher = _load_cipher(settings)
    await _seed_instances(session_factory, cipher, 2)
    async with session_factory() as session:
        await SettingsRepository(session).set_many({"sample_interval_s": 1})

    created: list = []
    closed: list = []
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    scheduler = CollectorScheduler(
        fast, storage, session_factory, cipher, _tracking_factory(created, closed)
    )
    await scheduler.start()
    await asyncio.sleep(2.0)
    assert len(scheduler._collectors) == 2

    async with session_factory() as session:
        await session.execute(text("DELETE FROM instances WHERE id = 2"))
        await session.commit()

    await scheduler.reload()
    assert 2 not in scheduler._tasks
    assert 2 not in scheduler._collectors
    assert len(scheduler._collectors) == 1
    assert len(closed) >= 1

    await scheduler.stop()
    await storage.stop()
