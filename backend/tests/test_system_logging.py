"""v2.7：系统日志（syslog）与健康看护测试。"""

from __future__ import annotations

import logging
import socket
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core import logging as logging_module
from app.core.logging import configure_logging, stop_logging
from app.core.syslog import build_syslog_handler
from app.services.health_watch import HealthWatch

WATCH_LOGGER = "app.services.health_watch"


def _watch_records(caplog, level: int) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == WATCH_LOGGER and record.levelno == level
    ]


def test_syslog_handler_skipped_outside_linux() -> None:
    assert build_syslog_handler(platform="win32") is None
    assert build_syslog_handler(platform="darwin") is None


def test_syslog_handler_falls_back_when_address_unavailable(tmp_path) -> None:
    # Linux 但 /dev/log 不存在（用临时目录下不存在的路径模拟）：不挂 handler，保留控制台
    missing = tmp_path / "no-such.sock"
    assert build_syslog_handler(platform="linux", address=str(missing)) is None


def test_syslog_handler_delivers_warning_only() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(0.5)
    port = server.getsockname()[1]
    handler = build_syslog_handler(platform="linux", address=("127.0.0.1", port))
    assert handler is not None
    assert handler.level == logging.WARNING

    logger = logging.getLogger("dbops.syslog.test")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        logger.info("这条不应写系统日志")
        with pytest.raises(socket.timeout):
            server.recvfrom(65535)

        logger.warning("事件循环延迟过高，接口可能超时")
        data, _ = server.recvfrom(65535)
    finally:
        logger.handlers = []
        handler.close()
        server.close()

    assert b"dbops" in data
    assert "事件循环延迟过高".encode("utf-8") in data


def test_configure_logging_skips_syslog_under_systemd(monkeypatch) -> None:
    monkeypatch.setenv("INVOCATION_ID", "test-invocation")
    calls: list[int] = []
    monkeypatch.setattr(logging_module, "build_syslog_handler", lambda: calls.append(1))
    try:
        configure_logging()
        assert calls == []
    finally:
        stop_logging()


def test_configure_logging_attaches_syslog_without_systemd(monkeypatch) -> None:
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    handler = logging.NullHandler()
    calls: list[int] = []
    monkeypatch.setattr(
        logging_module, "build_syslog_handler", lambda: calls.append(1) or handler
    )
    try:
        configure_logging()
        assert calls == [1]
    finally:
        stop_logging()
        handler.close()


def test_queue_full_drops_without_blocking() -> None:
    configure_logging(queue_size=1)
    listener = logging_module._listener
    assert listener is not None
    listener.stop()  # 停止消费，让队列只能容纳 1 条
    try:
        root = logging.getLogger()
        root.warning("first")
        started = time.monotonic()
        root.warning("second")  # 队列满：只丢弃，不阻塞
        assert time.monotonic() - started < 0.2
    finally:
        stop_logging()


def test_listener_stops_cleanly() -> None:
    configure_logging()
    logging.getLogger("dbops.test").warning("before stop")
    stop_logging()
    assert logging_module._listener is None
    assert logging_module._queue is None


class _FakeResult:
    def __init__(self, row: dict) -> None:
        self._row = row

    def mappings(self) -> "_FakeResult":
        return self

    def first(self) -> dict:
        return self._row


class _FakeSession:
    def __init__(self, row: dict, statements: list[str]) -> None:
        self._row = row
        self._statements = statements

    async def execute(self, statement, params=None) -> _FakeResult:  # noqa: ANN001
        self._statements.append(str(statement))
        return _FakeResult(self._row)

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _FakeState:
    def __init__(self, row: dict | None = None, started_at: float | None = None) -> None:
        self.started_at = time.time() if started_at is None else started_at
        self.statements: list[str] = []
        self._row = row or {"total": 0, "last_success": None, "interval": 5}

    def session_factory(self) -> _FakeSession:
        return _FakeSession(self._row, self.statements)


def _metrics(lag_ms: float = 0.0, buffered: int = 0, write_errors: int = 0) -> dict:
    return {
        "event_loop_lag_ms": {"max_ms": lag_ms},
        "memory_rss_mb": None,
        "db_pool": {"asyncpg": {"size": 1, "max_size": 10}},
        "storage": {"buffered_rows": buffered, "write_errors": write_errors},
    }


@pytest.mark.asyncio
async def test_health_watch_warns_once_and_logs_recovery(caplog) -> None:
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    state = _FakeState()
    metrics = {"current": _metrics(lag_ms=2500.0)}
    watch = HealthWatch(state, metrics_provider=lambda: metrics["current"])

    # 连续 3 次命中才告警：前两次静默
    await watch.run_once()
    await watch.run_once()
    assert _watch_records(caplog, logging.WARNING) == []

    # 持续命中只记一条，不重复刷屏
    for _ in range(4):
        await watch.run_once()
    warnings = _watch_records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "事件循环延迟过高" in warnings[0].getMessage()

    # 恢复需连续 3 次正常
    metrics["current"] = _metrics()
    await watch.run_once()
    await watch.run_once()
    assert _watch_records(caplog, logging.INFO) == []
    await watch.run_once()
    infos = _watch_records(caplog, logging.INFO)
    assert len(infos) == 1
    assert "健康检查恢复" in infos[0].getMessage()

    # 只读库，不写站内告警表
    assert state.statements
    assert all("system_alerts" not in statement for statement in state.statements)


@pytest.mark.asyncio
async def test_health_watch_streak_two_for_buffer_backlog(caplog) -> None:
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    state = _FakeState()
    metrics = {"current": _metrics(buffered=80000)}
    watch = HealthWatch(state, metrics_provider=lambda: metrics["current"])

    await watch.run_once()
    assert _watch_records(caplog, logging.WARNING) == []
    await watch.run_once()
    warnings = _watch_records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "写入缓冲积压" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_health_watch_runs_against_real_database(session_factory) -> None:
    state = SimpleNamespace(started_at=time.time(), session_factory=session_factory)
    watch = HealthWatch(state)
    assert await watch.run_once() == []
    assert await watch.run_once() == []


def _stall_row(last_success) -> dict:  # noqa: ANN001
    return {"total": 3, "last_success": last_success, "interval": 5}


@pytest.mark.asyncio
async def test_stall_warming_up_after_restart(caplog) -> None:
    """重启后库中仍有历史成功时间，预热窗口内不得误报采集停滞。"""
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    old_success = datetime.now(timezone.utc) - timedelta(hours=1)
    state = _FakeState(row=_stall_row(old_success), started_at=time.time())
    watch = HealthWatch(state, metrics_provider=lambda: _metrics())

    await watch.run_once()
    assert [r for r in _watch_records(caplog, logging.WARNING) if "采集整体停滞" in r.getMessage()] == []


@pytest.mark.asyncio
async def test_stall_reported_without_success_after_warmup(caplog) -> None:
    """预热窗口结束后仍无成功采集（或成功时间早于进程启动）才报停滞。"""
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    old_success = datetime.now(timezone.utc) - timedelta(hours=1)
    state = _FakeState(row=_stall_row(old_success), started_at=time.time() - 300)
    watch = HealthWatch(state, metrics_provider=lambda: _metrics())

    await watch.run_once()
    warnings = [r for r in _watch_records(caplog, logging.WARNING) if "采集整体停滞" in r.getMessage()]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_memory_growth_message_uses_real_window(caplog) -> None:
    """内存增长文案按真实统计窗口输出，而不是固定的“10 分钟”。"""
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    clock = [1000.0]
    rss = [100.0]
    state = _FakeState()
    watch = HealthWatch(
        state,
        metrics_provider=lambda: {**_metrics(), "memory_rss_mb": rss[0]},
        clock=lambda: clock[0],
    )

    await watch.run_once()  # 首样本
    clock[0] += 30.0
    rss[0] = 140.0
    await watch.run_once()  # 30 秒内增长 40%

    warnings = [r for r in _watch_records(caplog, logging.WARNING) if "进程内存增长过快" in r.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "30 秒内" in message
    assert "10 分钟" not in message


@pytest.mark.asyncio
async def test_memory_growth_ignored_with_single_sample(caplog) -> None:
    """只有 1 个样本时无法计算增长，不得误报。"""
    caplog.set_level(logging.INFO, logger=WATCH_LOGGER)
    state = _FakeState()
    watch = HealthWatch(
        state,
        metrics_provider=lambda: {**_metrics(), "memory_rss_mb": 500.0},
        clock=lambda: 1000.0,
    )

    await watch.run_once()
    assert [r for r in _watch_records(caplog, logging.WARNING) if "进程内存增长过快" in r.getMessage()] == []
