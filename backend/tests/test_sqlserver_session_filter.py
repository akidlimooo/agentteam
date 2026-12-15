"""v2.8：SQL Server 无价值系统会话过滤。"""

from __future__ import annotations

import pytest

from app.collectors.base import InstanceConn, MetricSample, SessionSnapshot
from app.collectors.sqlserver import (
    SESSION_SQL,
    SQLServerCollector,
    filter_valueless_sessions,
    is_system_statement,
    is_valueless_session,
)


def _session(**kwargs) -> SessionSnapshot:
    data = {
        "session_id": "1",
        "status": "sleeping",
        "sql_text": "select 1",
        "run_time_s": 0.01,
    }
    data.update(kwargs)
    return SessionSnapshot(**data)


def _conn() -> InstanceConn:
    return InstanceConn(
        host="10.0.0.2", port=1433, database="app", username="monitor", password="secret"
    )


@pytest.mark.parametrize(
    "text",
    [
        "select 1",
        "SELECT 1",
        "select 1.5",
        "select 'x'",
        "select @@version",
        "select db_name()",
        "select getdate()",
        "use master",
        "USE [master]",
        "set nocount on",
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
        "set nocount on; select 1",
        "-- probe\nselect 1",
    ],
)
def test_system_statement_positive(text: str) -> None:
    assert is_system_statement(text)


@pytest.mark.parametrize(
    "text",
    [
        "select * from orders",
        "select count(*) from orders",
        "use master; select * from orders",
        "set nocount on; select count(*) from t",
        "exec sp_who",
        "insert into t values (1)",
        "",
    ],
)
def test_system_statement_negative(text: str) -> None:
    assert not is_system_statement(text)


def test_waiting_session_is_kept() -> None:
    assert is_valueless_session(_session(wait_event="LCK_M_X")) is False


def test_blocking_session_is_kept() -> None:
    assert is_valueless_session(_session(blocking_session_id="12")) is False


def test_running_session_is_kept() -> None:
    assert is_valueless_session(_session(status="running")) is False


def test_long_running_session_is_kept() -> None:
    assert is_valueless_session(_session(run_time_s=5.0)) is False


def test_run_time_boundary() -> None:
    assert is_valueless_session(_session(run_time_s=0.9)) is True
    assert is_valueless_session(_session(run_time_s=1.1)) is False


def test_filter_keeps_business_sessions() -> None:
    sessions = [
        _session(session_id="1", sql_text="select 1"),
        _session(session_id="2", sql_text="use master"),
        _session(session_id="3", sql_text="set nocount on"),
        _session(session_id="4", sql_text="select * from orders", status="running"),
        _session(session_id="5", sql_text="select 1", wait_event="LCK_M_X"),
    ]

    kept = filter_valueless_sessions(sessions)

    assert [item.session_id for item in kept] == ["4", "5"]


def test_session_sql_selects_program_name() -> None:
    assert "program_name" in SESSION_SQL


async def test_fetch_sessions_filters_before_return(monkeypatch) -> None:
    collector = SQLServerCollector(_conn())
    rows = [
        {
            "session_id": "1",
            "status": "sleeping",
            "sql_text": "select 1",
            "run_time_s": 0.01,
            "db_user": "app",
            "client_addr": "h:1",
            "database_name": "app",
        },
        {
            "session_id": "2",
            "status": "sleeping",
            "sql_text": "select * from orders",
            "run_time_s": 0.01,
            "db_user": "app",
            "client_addr": "h:1",
            "database_name": "app",
        },
    ]

    async def fake_fetch(sql: str):
        assert "program_name" in sql
        return rows

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    sessions = await collector.fetch_sessions()
    assert [item.session_id for item in sessions] == ["2"]


def test_derived_metrics_follow_filtered_sessions() -> None:
    collector = SQLServerCollector(_conn())
    sessions = [_session(session_id=str(i)) for i in range(7)]

    aligned = collector.align_derived_metrics(
        [
            MetricSample(name="connections_total", value=10.0),
            MetricSample(name="sessions_active", value=7.0),
        ],
        sessions,
    )
    values = {item.name: item.value for item in aligned}
    assert values["connections_total"] == 7.0
    assert values["sessions_active"] == 7.0
