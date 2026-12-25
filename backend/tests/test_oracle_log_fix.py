"""1.4.1：Oracle 日志采集失败修复（预算分离、ADR 时间窗、超时分类、资源清理）。"""

from __future__ import annotations

import asyncio
import time

import pytest

from app.collectors import oracle as oracle_module
from app.collectors.base import (
    BaseCollector,
    InstanceConn,
    LogFetchResult,
    classify_connection_error,
    classify_log_error,
)
from app.collectors.oracle import OracleCollector

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "oracle-log-fix",
    "db_type": "oracle",
    "host": "10.0.0.9",
    "port": 1521,
    "database_name": "ORCL",
    "username": "monitor",
    "password": "secret",
}


def _conn() -> InstanceConn:
    return InstanceConn("10.0.0.9", 1521, "ORCL", "monitor", "secret")


class _FakeConnection:
    def __init__(self) -> None:
        self.call_timeout = 0
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _LogCollectorStub:
    """日志接口用的最小采集器替身。"""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return LogFetchResult.success(self._lines)


class _TimeoutCollectorStub:
    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return LogFetchResult.failure(
            "timeout",
            "查询超时：日志量或实例负载较大（已自动收窄时间窗），可减小采集行数后重试",
            detail="DPI-1067: call timeout",
        )


class _SlowCloseCollector(BaseCollector):
    """关闭连接很慢的采集器桩：验证日志采集不被 close 卡住。"""

    db_type = "oracle"

    def __init__(self) -> None:
        super().__init__(_conn(), timeout_s=1.0)
        self.reset_calls = 0

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        await asyncio.sleep(5)

    async def fetch_version(self) -> str:
        return "Oracle"

    async def fetch_sessions(self):
        return []

    async def fetch_metrics(self):
        return []

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        return ["ORA-00600 内部错误"]

    def reset_executor(self) -> None:
        self.reset_calls += 1


# ---- P1：建连预算与单条 SQL 预算分离 ----
def test_oracle_query_timeout_is_independent_of_connect_timeout():
    collector = OracleCollector(_conn(), timeout_s=10.0, query_timeout_s=30.0)

    assert collector._connect_kwargs()["tcp_connect_timeout"] == 10.0
    conn = collector._apply_call_timeout(_FakeConnection())
    assert conn.call_timeout == 30000


async def test_logs_api_uses_separate_connect_and_query_budget(
    client, auth_headers, monkeypatch
):
    """日志采集不再用 5s 同时当建连和查询预算（Oracle ADR 查询需要更长）。"""
    captured: dict[str, float | None] = {}

    def _build(db_type, conn, timeout_s=2.0, query_timeout_s=None):
        captured["timeout_s"] = timeout_s
        captured["query_timeout_s"] = query_timeout_s
        return _LogCollectorStub(["2026-12-23 10:00:00 [1] ORA-00600 内部错误"])

    created = await client.post(
        "/api/instances", json=INSTANCE_PAYLOAD, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])
    monkeypatch.setattr("app.api.logs.build_collector", _build)

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    assert captured["timeout_s"] == 10.0
    assert captured["query_timeout_s"] == 30.0
    assert response.json()["lines"] == 1


# ---- P2：ADR 告警日志时间窗 ----
def test_alert_log_sql_uses_time_window():
    sql = oracle_module.ALERT_LOG_SQL.format(days=7, limit=500)

    assert "INTERVAL '7' DAY" in sql
    assert "ORIGINATING_TIMESTAMP" in sql.upper()
    assert "ROWNUM <= 500" in sql


async def test_alert_log_narrows_window_on_query_timeout(monkeypatch):
    collector = OracleCollector(_conn(), timeout_s=10.0, query_timeout_s=30.0)
    windows: list[int] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        days = 7 if "INTERVAL '7' DAY" in sql else 1
        windows.append(days)
        if days == 7:
            raise RuntimeError("DPI-1067: call timeout")
        return [
            {
                "log_ts": "2026-12-23 10:00:00",
                "alert_level": 1,
                "text": "ORA-00600 内部错误",
            }
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    lines = await collector._fetch_error_log_lines(500)

    assert windows == [7, 1]
    assert lines == ["2026-12-23 10:00:00 [1] ORA-00600 内部错误"]


async def test_alert_log_does_not_retry_on_non_timeout_error(monkeypatch):
    collector = OracleCollector(_conn(), timeout_s=10.0, query_timeout_s=30.0)
    calls: list[int] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(1)
        raise RuntimeError("ORA-00942: table or view does not exist")

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    with pytest.raises(RuntimeError):
        await collector._fetch_error_log_lines(500)
    assert len(calls) == 1


# ---- P3：超时分类细化 ----
async def test_classify_query_timeout_is_timeout_kind():
    kind, message = classify_log_error("oracle", RuntimeError("DPI-1067: call timeout"))

    assert kind == "timeout"
    assert "查询超时" in message
    assert "网络" not in message


async def test_classify_asyncio_timeout_is_timeout_kind():
    kind, message = classify_connection_error("oracle", asyncio.TimeoutError())

    assert kind == "timeout"
    assert "超时" in message
    assert "网络" not in message


async def test_collect_records_timeout_kind(client, auth_headers, monkeypatch):
    created = await client.post(
        "/api/instances", json=INSTANCE_PAYLOAD, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])
    monkeypatch.setattr(
        "app.api.logs.build_collector", lambda *args, **kwargs: _TimeoutCollectorStub()
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "timeout"
    assert "查询超时" in body["error_message"]
    assert "DPI-1067" in body["error_message"]


# ---- P4：关闭连接限时 + 执行器清理 ----
async def test_fetch_error_logs_not_blocked_by_slow_close():
    collector = _SlowCloseCollector()

    started = time.perf_counter()
    result = await collector.fetch_error_logs(500)
    elapsed = time.perf_counter() - started

    assert result.ok is True
    assert result.lines == 1
    assert elapsed < 3.0, f"关闭连接耗时 {elapsed:.2f}s，超过限时"
    assert collector.reset_calls >= 1
