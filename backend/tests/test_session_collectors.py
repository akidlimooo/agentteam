"""v1.7 会话扩展字段采集测试：数据库名、性能计数与能力矩阵。"""

from __future__ import annotations

import pytest

from app.collectors.base import InstanceConn
from app.collectors.mysql import MySQLCollector
from app.collectors.oracle import (
    SESSION_SQL as ORACLE_SESSION_SQL,
    SESSION_STATS_SQL,
    OracleCollector,
)
from app.collectors.postgresql import PostgreSQLCollector
from app.collectors.sqlserver import SQLServerCollector


def _conn() -> InstanceConn:
    return InstanceConn(host="127.0.0.1", port=5432, database="db", username="u", password="p")


def test_sqlserver_parse_session_perf_fields():
    rows = [
        {
            "session_id": "51",
            "db_user": "sa",
            "client_addr": "10.0.0.5",
            "status": "running",
            "database_name": "sales",
            "cpu_time_ms": 120,
            "logical_reads": 900,
            "physical_reads": 12,
            "physical_writes": 3,
            "wait_event": None,
            "wait_ms": None,
            "blocking_session_id": None,
            "run_time_s": 1.5,
            "sql_text": "SELECT 1",
        }
    ]
    session = SQLServerCollector.parse_sessions(rows)[0]
    assert session.database_name == "sales"
    assert session.cpu_time_ms == 120
    assert session.logical_reads == 900
    assert session.physical_reads == 12
    assert session.physical_writes == 3


def test_oracle_merge_stats_converts_centiseconds():
    rows = [
        {
            "session_id": "10,20",
            "db_user": "APP",
            "client_addr": "host:1",
            "status": "ACTIVE",
            "database_name": "ORCLPDB",
            "wait_event": None,
            "seconds_in_wait": None,
            "blocking_session_id": None,
            "run_time_s": 1,
            "sql_text": "select 1 from dual",
        }
    ]
    stats = [
        {
            "session_id": "10,20",
            "cpu_time_cs": 123,
            "logical_reads": 456,
            "physical_reads": 7,
            "physical_writes": 2,
        }
    ]
    OracleCollector.merge_session_stats(rows, stats)
    session = OracleCollector.parse_sessions(rows)[0]
    # CPU 统计单位为百分之一秒，转毫秒需乘 10
    assert session.cpu_time_ms == 1230
    assert session.logical_reads == 456
    assert session.physical_reads == 7
    assert session.physical_writes == 2
    assert session.database_name == "ORCLPDB"
    assert "CPU used by this session" in SESSION_STATS_SQL


async def test_oracle_stats_failure_keeps_sessions(monkeypatch):
    collector = OracleCollector(_conn())

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        if sql == SESSION_STATS_SQL:
            if tolerate_error:
                return []
            pytest.fail("统计查询失败时必须走容错分支")
        if sql == ORACLE_SESSION_SQL:
            return [
                {
                    "session_id": "1,2",
                    "db_user": "APP",
                    "client_addr": "host:1",
                    "status": "ACTIVE",
                    "database_name": "ORCL",
                    "wait_event": None,
                    "seconds_in_wait": None,
                    "blocking_session_id": None,
                    "run_time_s": 1,
                    "sql_text": "select 1 from dual",
                }
            ]
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    sessions = await collector.fetch_sessions()
    assert len(sessions) == 1
    assert sessions[0].cpu_time_ms is None
    assert sessions[0].logical_reads is None


def test_mysql_parse_session_database_only():
    rows = [
        {
            "session_id": "7",
            "db_user": "root",
            "client_addr": "localhost:3306",
            "status": "Query",
            "database_name": "shop",
            "sql_text": "SELECT 1",
            "run_time_s": 1,
            "wait_event": None,
            "wait_ms": None,
            "blocking_session_id": None,
        }
    ]
    session = MySQLCollector.parse_sessions(rows)[0]
    assert session.database_name == "shop"
    assert session.cpu_time_ms is None
    assert session.logical_reads is None
    assert session.physical_reads is None
    assert session.physical_writes is None


def test_postgres_parse_session_database_only():
    rows = [
        {
            "session_id": "100",
            "db_user": "app",
            "client_addr": "10.0.0.1",
            "status": "active",
            "database_name": "analytics",
            "wait_event": None,
            "wait_event_type": None,
            "query": "SELECT 1",
            "query_start": None,
            "blockers": [],
        }
    ]
    session = PostgreSQLCollector.parse_sessions(rows)[0]
    assert session.database_name == "analytics"
    assert session.cpu_time_ms is None
    assert session.logical_reads is None
    assert session.physical_reads is None
    assert session.physical_writes is None


def test_session_perf_capabilities_matrix():
    expected_true = {
        "cpu_ms": True,
        "logical_reads": True,
        "physical_reads": True,
        "physical_writes": True,
    }
    expected_false = {
        "cpu_ms": False,
        "logical_reads": False,
        "physical_reads": False,
        "physical_writes": False,
    }
    assert SQLServerCollector(_conn()).session_perf_capabilities() == expected_true
    assert OracleCollector(_conn()).session_perf_capabilities() == expected_true
    assert MySQLCollector(_conn()).session_perf_capabilities() == expected_false
    assert PostgreSQLCollector(_conn()).session_perf_capabilities() == expected_false
