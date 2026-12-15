"""Oracle 采集分阶段计时与慢查询专项测试（P3）。

覆盖：
- 各 SQL 阶段耗时被记录（sessions/sesstat/sql_fulltext/sysstat/session_count/capacity）；
- 容量查询失败不影响主链路（可选指标静默降级）；
- sql_fulltext 超量时限制补全数量且不报错；
- Oracle thick 初始化只执行一次。
"""

from __future__ import annotations

import pytest

from app.collectors import oracle_driver
from app.collectors.base import InstanceConn
from app.collectors.oracle import MAX_SQL_TEXT_PER_CYCLE, OracleCollector

pytestmark = pytest.mark.asyncio

CONN = InstanceConn(host="127.0.0.1", port=1521, database="ORCL", username="monitor", password="p")


def _session_row() -> dict:
    return {
        "session_id": "10,20",
        "db_user": "app",
        "client_addr": "host:1234",
        "status": "ACTIVE",
        "database_name": "ORCL",
        "wait_event": None,
        "wait_class": None,
        "seconds_in_wait": 0,
        "blocking_session_id": None,
        "blocker_serial": None,
        "run_time_s": 1.5,
        "sql_id": "abc123",
        "sql_child_number": 0,
        "sql_text": "SELECT 1 FROM dual",
    }


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self._conn = conn
        self._columns: list[str] = []
        self._rows: list[dict] = []

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    @property
    def description(self):
        return [(name,) for name in self._columns]

    async def execute(self, sql: str, params=None) -> None:
        self._columns, self._rows = self._conn.resolve(sql)

    async def fetchall(self):
        return [tuple(row.get(column) for column in self._columns) for row in self._rows]


class _FakeConn:
    def __init__(self, *, fail_capacity: bool = False) -> None:
        self.fail_capacity = fail_capacity

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def resolve(self, sql: str) -> tuple[list[str], list[dict]]:
        if "v$sesstat" in sql:
            return ["session_id", "cpu_time_cs", "logical_reads", "physical_reads",
                    "physical_writes"], []
        if "LEFT JOIN v$session b" in sql:
            row = _session_row()
            return list(row.keys()), [row]
        if "FROM v$sqlarea WHERE sql_id IN" in sql:
            return ["sql_id", "sql_text"], [
                {"sql_id": "abc123", "sql_text": "SELECT 1 FROM dual /* full */"}
            ]
        if "v$sysstat" in sql:
            return ["name", "value"], [
                {"name": "execute count", "value": 100},
                {"name": "user commits", "value": 10},
                {"name": "user rollbacks", "value": 0},
                {"name": "session logical reads", "value": 1000},
                {"name": "physical reads", "value": 100},
            ]
        if "connections_total" in sql:
            return ["connections_total", "sessions_active", "blocking_sessions", "slow_queries"], [
                {"connections_total": 1, "sessions_active": 1, "blocking_sessions": 0,
                 "slow_queries": 0}
            ]
        if "dba_data_files" in sql:
            if self.fail_capacity:
                raise RuntimeError("ORA-00942: table or view does not exist")
            return ["used_bytes", "total_bytes"], [{"used_bytes": 25, "total_bytes": 100}]
        raise AssertionError(f"未预期的 SQL: {sql}")


async def test_collect_records_all_sql_stage_timings():
    collector = OracleCollector(CONN, timeout_s=5.0)
    collector._conn = _FakeConn()

    result = await collector.collect()

    stages = set(result.timings)
    assert {"sessions", "sesstat", "sql_text", "sysstat", "session_count", "capacity"} <= stages
    assert all(value >= 0 for value in result.timings.values())
    # 完整 SQL 被补全，容量指标由可选指标提供
    assert result.sessions[0].sql_text == "SELECT 1 FROM dual /* full */"
    metric_names = {metric.name for metric in result.metrics}
    assert "capacity_used_pct" in metric_names


async def test_capacity_failure_does_not_break_collection():
    collector = OracleCollector(CONN, timeout_s=5.0)
    collector._conn = _FakeConn(fail_capacity=True)

    result = await collector.collect()

    assert "capacity" in result.timings
    metric_names = {metric.name for metric in result.metrics}
    assert "capacity_used_pct" not in metric_names
    assert "connections_total" in metric_names


async def test_full_sql_lookup_is_capped(monkeypatch):
    collector = OracleCollector(CONN, timeout_s=5.0)
    calls: list[list] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(list(params or []))
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    await collector._fetch_sql_texts([f"sql{i}" for i in range(MAX_SQL_TEXT_PER_CYCLE + 50)])

    assert len(calls) == 1
    assert len(calls[0]) == MAX_SQL_TEXT_PER_CYCLE


def test_thick_initialization_runs_once(monkeypatch):
    oracle_driver.reset()
    calls: list[object] = []

    def fake_init(lib_dir=None):
        calls.append(lib_dir)

    monkeypatch.setattr(oracle_driver.oracledb, "init_oracle_client", fake_init)
    monkeypatch.setattr(oracle_driver, "resolve_lib_dir", lambda explicit=None: "client")
    try:
        assert oracle_driver.enable_thick("client") is True
        assert oracle_driver.enable_thick("client") is True
        assert len(calls) == 1
    finally:
        oracle_driver.reset()
