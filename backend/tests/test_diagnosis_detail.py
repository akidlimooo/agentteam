"""1.4.1：失败诊断增强（保留驱动原始异常，避免「连接超时」掩盖真实原因）。"""

from __future__ import annotations

import logging

import pytest

from app.collectors import oracle as oracle_module
from app.collectors.base import BaseCollector, InstanceConn, LogFetchResult

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "diag-detail",
    "db_type": "oracle",
    "host": "10.0.0.9",
    "port": 1521,
    "database_name": "ORCL",
    "username": "monitor",
    "password": "secret",
}


class _FailingCollector(BaseCollector):
    """固定抛驱动异常的采集器桩：验证原始错误是否被保留。"""

    db_type = "oracle"

    def __init__(self, message: str, timeout_s: float = 5.0) -> None:
        super().__init__(InstanceConn("10.0.0.9", 1521, "ORCL", "monitor", "secret"), timeout_s)
        self._message = message

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_version(self) -> str:
        return "Oracle"

    async def fetch_sessions(self):
        return []

    async def fetch_metrics(self):
        return []

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        raise RuntimeError(self._message)


class _ConnectFailCollector(_FailingCollector):
    async def open(self) -> None:
        raise RuntimeError("DPY-1047: Cannot locate a 64-bit Oracle Client library")


async def test_fetch_error_logs_failure_carries_driver_detail():
    """日志读取失败时，结构化结果同时保留分类文案与驱动原文。"""
    result = await _FailingCollector("DPI-6005: timed out").fetch_error_logs(500)

    assert result.ok is False
    assert result.error_kind == "network"
    assert "连接超时" in result.message
    assert "DPI-6005" in result.detail


async def test_collect_failure_records_driver_detail(client, auth_headers, monkeypatch):
    """采集记录里的失败原因包含「原始错误：DPI-6005」，页面可直接看到真实原因。"""
    created = await client.post(
        "/api/instances", json=INSTANCE_PAYLOAD, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: _FailingCollector("DPI-6005: timed out"),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "network"
    assert "原始错误" in body["error_message"]
    assert "DPI-6005" in body["error_message"]

    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)
    assert "DPI-6005" in listed.json()[0]["error_message"]


async def test_test_connection_includes_driver_detail():
    """实例「测试连接」失败时同样给出驱动原文，便于区分网络/客户端库问题。"""
    info = await _ConnectFailCollector("ignored").test_connection()

    assert info.ok is False
    assert info.error_kind == "driver"
    assert "原始错误" in info.message
    assert "DPY-1047" in info.message


async def test_oracle_connect_failure_logs_connection_params(monkeypatch, caplog):
    """Oracle 建连失败时日志输出 host/port/dsn/thick/超时与驱动原文。"""
    monkeypatch.setattr(oracle_module.oracle_driver, "is_thick", lambda: True)

    def _boom(*args, **kwargs):
        raise RuntimeError("DPI-6005: timed out")

    monkeypatch.setattr(oracle_module.oracledb, "connect", _boom)
    collector = oracle_module.OracleCollector(
        InstanceConn("10.0.0.9", 1521, "ORCL", "monitor", "secret"), timeout_s=5.0
    )

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError):
            await collector.open()
    collector.reset_executor()

    text = caplog.text
    assert "Oracle 建连失败" in text
    assert "10.0.0.9" in text
    assert "1521" in text
    assert "10.0.0.9:1521/ORCL" in text
    assert "DPI-6005" in text
