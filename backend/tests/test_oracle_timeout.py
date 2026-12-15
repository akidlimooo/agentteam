"""v2.7：Oracle 调用超时可中断、执行器隔离。"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from app.collectors import oracle as oracle_mod
from app.collectors import oracle_driver
from app.collectors.base import InstanceConn, classify_connection_error
from app.collectors.oracle import OracleCollector

pytestmark = pytest.mark.asyncio


def _conn() -> InstanceConn:
    return InstanceConn(
        host="10.0.0.1", port=1521, database="ORCL", username="monitor", password="secret"
    )


class _FakeConnection:
    """只记录 call_timeout 的假连接，用于验证连接成功后的超时设置。"""

    def __init__(self) -> None:
        self.call_timeout = 0
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_connect_kwargs_include_tcp_timeout_only() -> None:
    collector = OracleCollector(_conn(), timeout_s=3.0)
    kwargs = collector._connect_kwargs()
    assert kwargs["tcp_connect_timeout"] == 3.0
    # v2.9：call_timeout 不是 connect() 参数，传入会触发 TypeError
    assert "call_timeout" not in kwargs


async def test_open_sets_call_timeout_on_thin_connection(monkeypatch) -> None:
    created: list[tuple[dict[str, Any], _FakeConnection]] = []

    async def fake_connect(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection()
        created.append((kwargs, conn))
        return conn

    monkeypatch.setattr(oracle_mod.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)

    collector = OracleCollector(_conn(), timeout_s=3.0)
    await collector.open()

    kwargs, conn = created[0]
    assert "call_timeout" not in kwargs
    assert conn.call_timeout == 3000


async def test_open_sets_call_timeout_on_thick_connection(monkeypatch) -> None:
    conn = _FakeConnection()
    received: list[dict[str, Any]] = []

    def fake_connect(**kwargs: Any) -> _FakeConnection:
        received.append(kwargs)
        return conn

    async def run_inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(oracle_mod.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: True)

    collector = OracleCollector(_conn(), timeout_s=1.5)
    monkeypatch.setattr(collector, "_run_sync", run_inline)
    await collector.open()

    assert "call_timeout" not in received[0]
    assert conn.call_timeout == 1500
    assert collector._thick is True


def test_call_timeout_kwarg_type_error_classified_as_config() -> None:
    exc = TypeError("connect() got an unexpected keyword argument 'call_timeout'")
    kind, reason = classify_connection_error("oracle", exc)
    assert kind == "config"
    assert "timeout" in reason.lower()


class _FakeThinCursor:
    def __init__(self) -> None:
        self.description = [("banner",)]
        self.executed: list[str] = []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append(sql)

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return [("19c Enterprise Edition",)]


class _FakeThinConnection(_FakeConnection):
    """模拟薄模式异步连接：cursor 支持 async with / await。"""

    def __init__(self) -> None:
        super().__init__()
        self.cursor_obj = _FakeThinCursor()

    def cursor(self) -> Any:
        cursor = self.cursor_obj

        class _CursorContext:
            async def __aenter__(self) -> _FakeThinCursor:
                return cursor

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _CursorContext()

    async def close(self) -> None:
        self.closed = True


async def test_fake_driver_end_to_end_connect_query_close(monkeypatch) -> None:
    """v2.9：连接 → 设置 call_timeout → 查询 → 关闭 全链路可用。"""
    conn = _FakeThinConnection()

    async def fake_connect(**kwargs: Any) -> _FakeThinConnection:
        assert "call_timeout" not in kwargs
        return conn

    monkeypatch.setattr(oracle_mod.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)

    collector = OracleCollector(_conn(), timeout_s=2.5)
    version = await collector.fetch_version()

    assert version == "Oracle 19c Enterprise Edition"
    assert conn.call_timeout == 2500
    assert conn.cursor_obj.executed and "v$version" in conn.cursor_obj.executed[0]

    await collector.close()
    assert conn.closed is True
    assert collector._conn is None


async def test_collect_resets_executor_on_timeout(monkeypatch) -> None:
    collector = OracleCollector(_conn(), timeout_s=0.1)
    reset_calls: list[int] = []
    monkeypatch.setattr(collector, "reset_executor", lambda: reset_calls.append(1))

    async def slow_sessions():
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(collector, "fetch_sessions", slow_sessions)

    with pytest.raises(asyncio.TimeoutError):
        await collector.collect()
    assert reset_calls == [1]


async def test_executor_rebuilt_after_reset() -> None:
    collector = OracleCollector(_conn(), timeout_s=1.0)
    first = collector._get_executor()
    assert isinstance(first, ThreadPoolExecutor)

    collector.reset_executor()

    assert collector._executor is None
    second = collector._get_executor()
    assert second is not first


async def test_sync_call_runs_in_dedicated_thread() -> None:
    collector = OracleCollector(_conn(), timeout_s=1.0)
    name = await collector._run_sync(lambda: threading.current_thread().name)
    assert name.startswith("oracle-")
    collector.reset_executor()
