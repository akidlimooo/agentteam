"""四库采集器解析逻辑测试（使用真实驱动返回形态的模拟行）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import (
    InstanceConn,
    MetricSample,
    SessionSnapshot,
    normalize_sql,
    stable_sql_hash,
)
from app.collectors.mysql import (
    INNODB_LOCK_WAITS_SQL,
    SESSION_SQL,
    SESSION_SQL_57,
    VIEW_PROBE_SQL,
    MySQLCollector,
)
from app.collectors.oracle import OracleCollector
from app.collectors.postgresql import DB_SIZE_SQL, PostgreSQLCollector
from app.collectors.registry import build_collector, DB_TYPES
from app.collectors.sqlserver import SQLServerCollector, connect_kwargs


def _conn() -> InstanceConn:
    return InstanceConn(host="127.0.0.1", port=5432, database="db", username="u", password="p")


def test_registry_all_types():
    for db_type in DB_TYPES:
        collector = build_collector(db_type, _conn())
        assert collector.db_type == db_type


def test_postgres_parse_sessions_and_blocking():
    now = datetime.now(timezone.utc)
    rows = [
        {
            "session_id": "100",
            "db_user": "app",
            "client_addr": "10.0.0.1",
            "status": "active",
            "wait_event": "ClientRead",
            "wait_event_type": "Client",
            "query": "SELECT 1",
            "query_start": now - timedelta(seconds=30),
            "state_change": now - timedelta(seconds=30),
            "blockers": [],
        },
        {
            "session_id": "101",
            "db_user": "app",
            "client_addr": "10.0.0.2",
            "status": "active",
            "wait_event": "relation",
            "wait_event_type": "Lock",
            "query": "UPDATE t SET x=1",
            "query_start": now - timedelta(seconds=10),
            "state_change": now - timedelta(seconds=10),
            "blockers": [100],
        },
    ]
    sessions = PostgreSQLCollector.parse_sessions(rows)
    assert len(sessions) == 2
    assert sessions[0].wait_class == "NETWORK"
    assert sessions[0].wait_ms == 0  # 客户端空闲等待不计入等待时长
    assert sessions[1].wait_class == "LOCK"
    assert sessions[1].blocking_session_id == "100"
    assert sessions[1].run_time_s is not None and sessions[1].run_time_s >= 9
    # PG 以 state_change 至今近似等待时长，随阻塞持续增长
    assert sessions[1].wait_ms >= 9000


def test_postgres_wait_ms_grows_with_blocking_duration():
    now = datetime.now(timezone.utc)
    base = {
        "session_id": "200",
        "db_user": "app",
        "client_addr": "10.0.0.3",
        "status": "active",
        "wait_event": "transactionid",
        "wait_event_type": "Lock",
        "query": "UPDATE t SET x=2",
        "query_start": now - timedelta(seconds=40),
        "blockers": [199],
    }
    short = PostgreSQLCollector.parse_sessions(
        [{**base, "state_change": now - timedelta(seconds=5)}]
    )[0]
    long = PostgreSQLCollector.parse_sessions(
        [{**base, "state_change": now - timedelta(seconds=35)}]
    )[0]
    assert long.wait_ms > short.wait_ms
    assert short.wait_ms >= 4000


async def test_postgres_connect_timeout_has_floor(monkeypatch):
    captured: dict = {}

    async def fake_connect(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("app.collectors.postgresql.asyncpg.connect", fake_connect)
    collector = PostgreSQLCollector(_conn(), timeout_s=2.0)
    await collector.open()
    assert captured["timeout"] >= 5.0  # 建连超时不与查询超时共用 2s


async def test_postgres_optional_metrics_db_size_cached(monkeypatch):
    collector = PostgreSQLCollector(_conn())
    calls: list[str] = []
    metric_row = {
        "connections_total": 5,
        "sessions_active": 2,
        "blocking_sessions": 0,
        "slow_queries": 0,
        "xact_commit": 100,
        "xact_rollback": 0,
        "blks_hit": 10,
        "blks_read": 0,
        "max_connections": 100,
    }

    async def fake_fetch(sql: str):
        calls.append(sql)
        if sql == DB_SIZE_SQL:
            return [{"database_size_bytes": 2048}]
        return [dict(metric_row)]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    # 容量指标已拆到可选指标，不再拖慢必采集指标
    required = await collector.fetch_metrics()
    assert {m.name: m.value for m in required}.get("database_size_bytes") is None
    assert calls.count(DB_SIZE_SQL) == 0

    first = await collector.fetch_optional_metrics()
    second = await collector.fetch_optional_metrics()
    assert calls.count(DB_SIZE_SQL) == 1  # TTL 内只查询一次库大小
    assert {m.name: m.value for m in first}["database_size_bytes"] == 2048
    assert {m.name: m.value for m in second}["database_size_bytes"] == 2048


async def test_collect_tolerates_optional_metrics_failure():
    """可选指标失败或超时不得导致整次采集失败（首次采集回归）。"""
    collector = PostgreSQLCollector(_conn())

    async def fake_sessions():
        return []

    async def fake_metrics():
        return [MetricSample("blocking_sessions", 0.0)]

    async def broken_optional():
        raise RuntimeError("db size unavailable")

    collector.fetch_sessions = fake_sessions  # type: ignore[method-assign]
    collector.fetch_metrics = fake_metrics  # type: ignore[method-assign]
    collector.fetch_optional_metrics = broken_optional  # type: ignore[method-assign]

    result = await collector.collect()
    assert result.sessions == []
    # v2.1：会话类指标按快照同源覆盖，空快照也会写入 0 值
    assert {m.name: m.value for m in result.metrics} == {
        "sessions_active": 0.0,
        "blocking_sessions": 0.0,
    }


async def test_collect_filters_monitor_and_idle_sessions():
    """v2.3：采集结果剔除监控账号与空 SQL 空闲会话，指标与会话条数同源。"""
    collector = PostgreSQLCollector(_conn())  # 监控账号为 "u"

    async def fake_sessions():
        return [
            SessionSnapshot(session_id="1", db_user="u", sql_text="select 1"),
            SessionSnapshot(session_id="2", db_user="biz", sql_text="SELECT 2"),
            SessionSnapshot(session_id="3", db_user="biz", sql_text=None),
            SessionSnapshot(
                session_id="4", db_user="biz", sql_text="  ", blocking_session_id="2"
            ),
        ]

    async def fake_metrics():
        return [MetricSample("connections_total", 20.0), MetricSample("blocking_sessions", 0.0)]

    collector.fetch_sessions = fake_sessions  # type: ignore[method-assign]
    collector.fetch_metrics = fake_metrics  # type: ignore[method-assign]

    result = await collector.collect()

    assert [s.session_id for s in result.sessions] == ["2", "4"]
    metrics = {m.name: m.value for m in result.metrics}
    assert metrics["sessions_active"] == 2.0
    assert metrics["blocking_sessions"] == 1.0
    assert metrics["connections_total"] == 20.0


def test_postgres_parse_metrics_deltas():
    collector = PostgreSQLCollector(_conn())
    base = {
        "connections_total": 20,
        "sessions_active": 5,
        "blocking_sessions": 1,
        "slow_queries": 2,
        "xact_commit": 1000,
        "xact_rollback": 10,
        "blks_hit": 900,
        "blks_read": 100,
        "max_connections": 100,
        "database_size_bytes": 1024,
    }
    first = collector.parse_metrics([base], 0.0)
    names = {m.name for m in first}
    assert "cache_hit_ratio" in names
    assert "connections_used_pct" in names
    assert "tps" not in names  # 首次无基线

    second_rows = dict(base)
    second_rows["xact_commit"] = 1500
    second = collector.parse_metrics([second_rows], 10.0)
    tps = {m.name: m.value for m in second}.get("tps")
    assert tps is not None and abs(tps - 50.0) < 1e-6


def test_mysql_parse_sessions():
    rows = [
        {
            "session_id": "7",
            "db_user": "root",
            "client_addr": "localhost:3306",
            "status": "Query",
            "sql_text": "SELECT * FROM t",
            "run_time_s": 12,
            "wait_event": "wait/io/file/innodb/innodb_data_file",
            "wait_ms": 34.5,
            "blocking_session_id": None,
        },
        {
            "session_id": "8",
            "db_user": "app",
            "client_addr": "10.1.1.1:5000",
            "status": "Locked",
            "sql_text": "UPDATE t SET a=1",
            "run_time_s": 3,
            "wait_event": "wait/lock/metadata/sql/mdl",
            "wait_ms": 120,
            "blocking_session_id": 7,
        },
    ]
    sessions = MySQLCollector.parse_sessions(rows)
    assert sessions[0].wait_class == "IO"
    assert sessions[1].wait_class == "LOCK"
    assert sessions[1].blocking_session_id == "7"
    assert sessions[0].wait_ms == 34


def test_mysql_parse_metrics_deltas():
    collector = MySQLCollector(_conn())
    status = {
        "Threads_connected": "30",
        "Threads_running": "4",
        "Slow_queries": "10",
        "Innodb_row_lock_current_waits": "2",
        "Innodb_buffer_pool_read_requests": "1000",
        "Innodb_buffer_pool_reads": "100",
        "Questions": "5000",
        "Com_commit": "800",
        "Com_rollback": "20",
    }
    variables = {"max_connections": "100"}
    sizes = [{"database_size_bytes": 4096}]
    first = collector.parse_metrics(status, variables, sizes, 0.0)
    names = {m.name for m in first}
    assert {"connections_total", "sessions_active", "blocking_sessions", "cache_hit_ratio",
            "database_size_bytes", "connections_used_pct"} <= names
    assert "qps" not in names

    status2 = dict(status)
    status2["Questions"] = "6000"
    status2["Com_commit"] = "900"
    second = collector.parse_metrics(status2, variables, sizes, 10.0)
    values = {m.name: m.value for m in second}
    assert abs(values["qps"] - 100.0) < 1e-6
    assert abs(values["tps"] - 10.0) < 1e-6


def test_oracle_parse_sessions():
    rows = [
        {
            "session_id": "10,20",
            "db_user": "APP",
            "client_addr": "host:1234",
            "status": "ACTIVE",
            "wait_event": "db file sequential read",
            "wait_class": "User I/O",
            "seconds_in_wait": 2,
            "blocking_session_id": None,
            "run_time_s": 15,
            "sql_text": "select * from dual",
        },
        {
            "session_id": "30,40",
            "db_user": "APP",
            "client_addr": "host:5678",
            "status": "ACTIVE",
            "wait_event": "enq: TX - row lock contention",
            "wait_class": "Application",
            "seconds_in_wait": 5,
            "blocking_session_id": 10,
            "run_time_s": 60,
            "sql_text": "update t set a=1",
        },
    ]
    sessions = OracleCollector.parse_sessions(rows)
    assert sessions[0].wait_class == "IO"
    assert sessions[0].wait_ms == 2000
    assert sessions[1].wait_class == "LOCK"
    assert sessions[1].blocking_session_id == "10"


def test_oracle_parse_metrics():
    collector = OracleCollector(_conn())
    stats = {
        "execute count": 100000,
        "user commits": 500,
        "user rollbacks": 20,
        "session logical reads": 10000,
        "physical reads": 1000,
    }
    counts = {
        "connections_total": 50,
        "sessions_active": 10,
        "blocking_sessions": 3,
        "slow_queries": 2,
    }
    capacity = [{"used_bytes": 512, "total_bytes": 1024}]
    first = collector.parse_metrics(stats, counts, capacity, 0.0)
    values = {m.name: m.value for m in first}
    assert abs(values["cache_hit_ratio"] - 90.0) < 1e-6
    assert abs(values["capacity_used_pct"] - 50.0) < 1e-6

    stats2 = dict(stats)
    stats2["execute count"] = 100400
    stats2["user commits"] = 600
    second = collector.parse_metrics(stats2, counts, capacity, 10.0)
    values2 = {m.name: m.value for m in second}
    assert abs(values2["qps"] - 40.0) < 1e-6


def test_sqlserver_parse_sessions_and_metrics():
    rows = [
        {
            "session_id": "51",
            "db_user": "sa",
            "client_addr": "10.0.0.5",
            "status": "running",
            "wait_event": "PAGEIOLATCH_SH",
            "wait_ms": 15,
            "blocking_session_id": None,
            "run_time_s": 2.5,
            "sql_text": "SELECT * FROM t",
        },
        {
            "session_id": "52",
            "db_user": "app",
            "client_addr": "10.0.0.6",
            "status": "suspended",
            "wait_event": "LCK_M_X",
            "wait_ms": 900,
            "blocking_session_id": 51,
            "run_time_s": 10,
            "sql_text": "UPDATE t SET a=1",
        },
    ]
    sessions = SQLServerCollector.parse_sessions(rows)
    assert sessions[0].wait_class == "IO"
    assert sessions[1].wait_class == "LOCK"
    assert sessions[1].blocking_session_id == "51"

    metrics = SQLServerCollector.parse_metrics(
        [
            {
                "connections_total": 40,
                "sessions_active": 6,
                "blocking_sessions": 1,
                "slow_queries": 2,
                "batch_requests_per_sec": 300,
                "buffer_hit": 950,
                "buffer_base": 1000,
                "database_size_bytes": 8192,
            }
        ],
        0.0,
    )
    values = {m.name: m.value for m in metrics}
    assert abs(values["cache_hit_ratio"] - 95.0) < 1e-6
    assert values["qps"] == 300.0


def test_mssql_connect_kwargs_contains_required_parts():
    kwargs = connect_kwargs(_conn(), 2)
    assert kwargs["server"] == "127.0.0.1"
    assert kwargs["port"] == "5432"
    assert kwargs["user"] == "u" and kwargs["password"] == "p"
    assert kwargs["database"] == "db"
    assert kwargs["login_timeout"] >= 2
    assert kwargs["autocommit"] is True


async def test_sqlserver_fetch_runs_sync_driver_in_thread(monkeypatch):
    """pymssql 为阻塞驱动：连接与查询都应放入线程池执行并正确解析结果。"""

    class _Cursor:
        description = [("version",)]

        def __init__(self) -> None:
            self.closed = False
            self.sql = ""

        def execute(self, sql: str) -> None:
            self.sql = sql

        def fetchall(self):
            return [("Microsoft SQL Server 2019",)]

        def close(self) -> None:
            self.closed = True

    class _SyncConn:
        def __init__(self) -> None:
            self.cursor_obj = _Cursor()
            self.closed = False

        def cursor(self) -> _Cursor:
            return self.cursor_obj

        def close(self) -> None:
            self.closed = True

    fake = _SyncConn()
    captured: dict = {}

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return fake

    monkeypatch.setattr("app.collectors.sqlserver.pymssql.connect", fake_connect)
    collector = SQLServerCollector(_conn(), timeout_s=3.0)
    version = await collector.fetch_version()

    assert version == "SQL Server Microsoft SQL Server 2019"
    assert captured["server"] == "127.0.0.1" and captured["port"] == "5432"
    assert fake.cursor_obj.sql == "SELECT @@VERSION AS version"
    assert fake.cursor_obj.closed is True

    await collector.close()
    assert fake.closed is True


async def test_sqlserver_open_captures_self_spid(monkeypatch):
    """v2.4：建连后读取 @@SPID，并用于过滤采集连接自身会话。"""

    class _Cursor:
        description = [("spid",)]

        def execute(self, sql: str) -> None:
            self.sql = sql

        def fetchall(self):
            return [(57,)]

        def close(self) -> None:
            pass

    class _SyncConn:
        def cursor(self):
            return _Cursor()

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "app.collectors.sqlserver.pymssql.connect", lambda **kwargs: _SyncConn()
    )
    collector = SQLServerCollector(_conn(), timeout_s=3.0)
    await collector.open()

    assert collector.self_session_id() == "57"

    await collector.close()
    assert collector.self_session_id() is None


def test_sqlserver_default_self_session_id_is_none():
    assert build_collector("postgresql", _conn()).self_session_id() is None


def test_derive_waits_only_with_event():
    collector = build_collector("postgresql", _conn())
    sessions = PostgreSQLCollector.parse_sessions(
        [
            {
                "session_id": "1", "db_user": "u", "client_addr": "a", "status": "active",
                "wait_event": "ClientRead", "wait_event_type": "Client",
                "query": "SELECT 1", "query_start": datetime.now(timezone.utc), "blockers": [],
            },
            {
                "session_id": "2", "db_user": "u", "client_addr": "b", "status": "idle",
                "wait_event": None, "wait_event_type": None,
                "query": "", "query_start": None, "blockers": [],
            },
        ]
    )
    waits = collector.derive_waits(sessions)
    assert len(waits) == 1
    assert waits[0].wait_class == "NETWORK"
    assert waits[0].wait_resource == "network"


def test_sql_hash_is_stable_and_deduplicating():
    sql = "SELECT * FROM t WHERE id = 1"
    assert stable_sql_hash(sql) == stable_sql_hash(sql)
    assert stable_sql_hash(sql) != stable_sql_hash(sql + "x")
    assert stable_sql_hash(sql).bit_length() <= 64
    # 仅去掉首尾空白，保留原始换行与缩进（平台不再截断/压行）
    assert normalize_sql("  SELECT   a,\n b  ") == "SELECT   a,\n b"
    assert normalize_sql("   ") is None
    assert normalize_sql(None) is None
    # 相同 SQL 仅空白不同时去重键一致
    assert stable_sql_hash("SELECT a,\n b") == stable_sql_hash("SELECT  a, b")


class _SyncCursor:
    def __init__(self, rows: list[tuple], columns: list[tuple]) -> None:
        self._rows = rows
        self.description = columns

    def execute(self, sql: str) -> None:
        self.executed = sql

    def fetchall(self) -> list[tuple]:
        return self._rows

    def __enter__(self) -> "_SyncCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _SyncConnection:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self.closed = False
        self._rows = rows or [(1, "ok")]

    def cursor(self) -> _SyncCursor:
        return _SyncCursor(self._rows, [("VALUE",), ("NAME",)])

    def close(self) -> None:
        self.closed = True


def _oracle_conn() -> InstanceConn:
    return InstanceConn(host="10.0.0.9", port=1521, database="XE", username="system", password="oracle")


def test_oracle_dsn_is_ezconnect():
    collector = OracleCollector(_oracle_conn())
    assert collector.dsn == "10.0.0.9:1521/XE"
    assert collector._connect_kwargs()["dsn"] == "10.0.0.9:1521/XE"


def test_oracle_session_sql_uses_sql_child_number():
    """v$session 无 child_number 列（11g/19c 均报 ORA-00904），必须用 sql_child_number 关联 v$sql。"""
    from app.collectors.oracle import SESSION_SQL

    normalized = " ".join(SESSION_SQL.lower().split())
    assert "s.sql_child_number" in normalized
    assert "s.child_number" not in normalized


async def test_oracle_thin_mode_kept_for_supported_version(monkeypatch):
    from app.collectors import oracle as oracle_module
    from app.collectors import oracle_driver

    conn = _SyncConnection()

    async def fake_connect(**kwargs):
        return conn

    monkeypatch.setattr(oracle_module.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)
    monkeypatch.setattr(
        oracle_driver, "enable_thick", lambda *a, **k: pytest.fail("12c+ 不应切换 thick")
    )
    collector = OracleCollector(_oracle_conn())
    await collector.open()
    assert collector._conn is conn
    assert collector._thick is False


async def test_oracle_11g_auto_falls_back_to_thick(monkeypatch):
    """thin 连接报 DPY-3010 时应自动切换 thick 并重连成功。"""
    from app.collectors import oracle as oracle_module
    from app.collectors import oracle_driver

    calls: list[str] = []
    thick_conn = _SyncConnection()

    def fake_connect(**kwargs):
        calls.append("connect")
        if len(calls) == 1:
            raise RuntimeError(
                "DPY-3010: connections to this database server version are not supported "
                "by python-oracledb in thin mode"
            )
        return thick_conn

    monkeypatch.setattr(oracle_module.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)
    monkeypatch.setattr(oracle_driver, "enable_thick", lambda *a, **k: True)

    collector = OracleCollector(_oracle_conn())
    await collector.open()
    assert collector._thick is True
    assert collector._conn is thick_conn
    assert len(calls) == 2

    rows = await collector._fetch("SELECT 1 FROM dual")
    assert rows == [{"value": 1, "name": "ok"}]
    await collector.close()
    assert thick_conn.closed is True


async def test_oracle_11g_without_instant_client_reports_actionable_error(monkeypatch):
    from app.collectors import oracle as oracle_module
    from app.collectors import oracle_driver

    def fake_connect(**kwargs):
        raise RuntimeError("DPY-3010: connections to this database server version are not supported")

    monkeypatch.setattr(oracle_module.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)
    monkeypatch.setattr(oracle_driver, "enable_thick", lambda *a, **k: False)
    monkeypatch.setattr(
        oracle_driver, "last_error", lambda: "DPI-1047: Cannot locate a 64-bit Oracle Client library"
    )

    collector = OracleCollector(_oracle_conn())
    with pytest.raises(RuntimeError) as excinfo:
        await collector.open()
    message = str(excinfo.value)
    assert "DPY-3010" in message
    assert "Instant Client" in message
    assert "DBOPS_ORACLE_CLIENT_LIB_DIR" in message
    assert "DPI-1047" in message
    assert "驱动返回" in message
    assert isinstance(excinfo.value.__cause__, RuntimeError)


async def test_oracle_thin_failure_includes_client_init_error(monkeypatch):
    """客户端库初始化失败后 thin 被服务器断开（DPY-6005），提示需带出真实初始化错误。"""
    from app.collectors import oracle as oracle_module
    from app.collectors import oracle_driver

    def fake_connect(**kwargs):
        raise RuntimeError(
            "DPY-6005: cannot connect to database\n"
            "DPY-4011: the database or network closed the connection"
        )

    monkeypatch.setattr(oracle_module.oracledb, "connect", fake_connect)
    monkeypatch.setattr(oracle_driver, "is_thick", lambda: False)
    monkeypatch.setattr(oracle_driver, "enable_thick", lambda *a, **k: False)
    monkeypatch.setattr(oracle_driver, "has_init_error", lambda: True)
    monkeypatch.setattr(
        oracle_driver, "last_error", lambda: "Error while trying to retrieve text for error ORA-01804"
    )

    collector = OracleCollector(_oracle_conn())
    with pytest.raises(RuntimeError) as excinfo:
        await collector.open()
    message = str(excinfo.value)
    assert "DPY-6005" in message
    assert "ORA-01804" in message
    assert "Instant Client" in message
    assert "DBOPS_ORACLE_CLIENT_LIB_DIR" in message


def test_classify_connection_error_keeps_actionable_oracle_detail():
    from app.collectors.base import classify_connection_error

    detail = (
        "Oracle Instant Client 初始化失败：DPI-1047。驱动返回：DPY-3010: not supported；"
        "需使用 thick 模式连接：请安装 Oracle Instant Client 19c 并设置 DBOPS_ORACLE_CLIENT_LIB_DIR"
    )
    kind, reason = classify_connection_error("oracle", RuntimeError(detail))
    assert kind == "driver"
    assert reason == detail


def test_oracle_driver_does_not_retry_failed_thick_init(monkeypatch):
    """thick 初始化失败后应保留首次原因，不重复初始化、不误判为 thick 可用。"""
    from app.collectors import oracle_driver

    calls: list[dict] = []
    monkeypatch.setattr(oracle_driver, "_thick", False)
    monkeypatch.setattr(
        oracle_driver, "_init_error", "DPI-1047: Cannot locate a 64-bit Oracle Client library"
    )
    monkeypatch.setattr(oracle_driver.oracledb, "init_oracle_client", lambda **kw: calls.append(kw))
    try:
        assert oracle_driver.is_thick() is False
        assert oracle_driver.enable_thick() is False
        assert calls == []
        assert "DPI-1047" in (oracle_driver.last_error() or "")
    finally:
        oracle_driver.reset()


def test_classify_connection_error_marks_oracle_driver_issue():
    from app.collectors.base import classify_connection_error

    kind, reason = classify_connection_error("oracle", RuntimeError("DPY-3010: not supported"))
    assert kind == "driver"
    assert "thick" in reason


def test_oracle_blocker_id_includes_serial():
    """Oracle 阻塞者编号必须带 serial#，才能与 sid,serial# 格式的会话编号关联。"""
    base = {
        "db_user": "APP",
        "client_addr": "host:1",
        "status": "ACTIVE",
        "wait_event": "enq: TX - row lock contention",
        "wait_class": "Application",
        "seconds_in_wait": 1,
        "run_time_s": 2,
        "sql_text": "update t set a=1",
    }
    rows = [
        {**base, "session_id": "30,40", "blocking_session_id": 42, "blocker_serial": 12345},
        {**base, "session_id": "31,41", "blocking_session_id": 42, "blocker_serial": None},
    ]
    sessions = OracleCollector.parse_sessions(rows)
    assert sessions[0].blocking_session_id == "42,12345"
    # 阻塞者已不存在时保留 SID，不丢关系编号
    assert sessions[1].blocking_session_id == "42"


async def test_mysql_probe_prefers_data_lock_waits(monkeypatch):
    """8.0：探测到 data_lock_waits 时使用完整阻塞语句，并缓存结果。"""
    collector = MySQLCollector(_conn())
    calls: list[str] = []

    async def fake_fetch(sql: str, args=None):
        calls.append(sql)
        if sql == VIEW_PROBE_SQL:
            return [{"TABLE_NAME": "data_lock_waits"}, {"TABLE_NAME": "events_waits_current"}]
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    assert await collector._choose_session_sql() == SESSION_SQL
    assert await collector._choose_session_sql() == SESSION_SQL
    assert calls.count(VIEW_PROBE_SQL) == 1


async def test_mysql_57_fills_blocking_from_innodb_lock_waits(monkeypatch):
    """5.7：没有 data_lock_waits 时，用 sys.innodb_lock_waits 回填阻塞关系。"""
    collector = MySQLCollector(_conn())

    async def fake_fetch(sql: str, args=None):
        if sql == VIEW_PROBE_SQL:
            return [{"TABLE_NAME": "events_waits_current"}]
        if sql == SESSION_SQL_57:
            return [
                {
                    "session_id": "7", "db_user": "app", "client_addr": "h:1",
                    "status": "Query", "sql_text": "UPDATE t SET a=1", "run_time_s": 5,
                    "wait_event": None, "wait_ms": None, "blocking_session_id": None,
                },
                {
                    "session_id": "8", "db_user": "app", "client_addr": "h:2",
                    "status": "Locked", "sql_text": "UPDATE t SET a=2", "run_time_s": 3,
                    "wait_event": "wait/lock/metadata/sql/mdl", "wait_ms": 120,
                    "blocking_session_id": None,
                },
            ]
        if sql == INNODB_LOCK_WAITS_SQL:
            return [{"waiting_pid": 8, "blocking_pid": 7}]
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    sessions = await collector.fetch_sessions()
    by_id = {s.session_id: s for s in sessions}
    assert by_id["8"].blocking_session_id == "7"
    assert by_id["7"].blocking_session_id is None


def test_sqlserver_session_sql_falls_back_to_recent_handle():
    """阻塞者空闲时（无 sql_handle），应回退取最近一次执行的语句。"""
    from app.collectors.sqlserver import SESSION_SQL as MSSQL_SESSION_SQL

    normalized = " ".join(MSSQL_SESSION_SQL.lower().split())
    assert "most_recent_sql_handle" in normalized

    sessions = SQLServerCollector.parse_sessions(
        [
            {
                "session_id": "52", "db_user": "app", "client_addr": "h", "status": "suspended",
                "wait_event": "LCK_M_X", "wait_ms": 900, "blocking_session_id": 51,
                "run_time_s": 10, "sql_text": None,
            }
        ]
    )
    assert sessions[0].sql_text is None
    assert sessions[0].blocking_session_id == "51"


def test_postgres_takes_first_of_multiple_blockers():
    now = datetime.now(timezone.utc)
    base = {
        "db_user": "app", "client_addr": "h", "status": "active",
        "wait_event": "transactionid", "wait_event_type": "Lock",
        "query": "UPDATE t SET x=1", "query_start": now, "state_change": now,
    }
    many = PostgreSQLCollector.parse_sessions([{**base, "session_id": "1", "blockers": [10, 11]}])
    none = PostgreSQLCollector.parse_sessions([{**base, "session_id": "2", "blockers": []}])
    assert many[0].blocking_session_id == "10"
    assert none[0].blocking_session_id is None


@pytest.mark.parametrize("db_type", ["oracle", "mysql", "postgresql", "sqlserver"])
async def test_collect_reports_blocking_captured(monkeypatch, db_type):
    """四类采集器都要产出本次快照实际捕获的阻塞关系数。"""
    collector = build_collector(db_type, _conn())
    sessions = [
        SessionSnapshot(session_id="1", db_user="app", sql_text="SELECT 1"),
        SessionSnapshot(
            session_id="2", db_user="app", sql_text="UPDATE t", blocking_session_id="1"
        ),
    ]

    async def fake_sessions():
        return sessions

    async def fake_metrics():
        return [MetricSample("blocking_sessions", 1.0)]

    monkeypatch.setattr(collector, "fetch_sessions", fake_sessions)
    monkeypatch.setattr(collector, "fetch_metrics", fake_metrics)

    result = await collector.collect()
    assert result.blocking_captured == 1
    assert result.blocking_reason is None


async def test_collect_marks_reason_when_relation_missing(monkeypatch):
    """首页有阻塞但快照无关系时，写入原因编码（PG 默认为阻塞已结束）。"""
    from app.collectors.base import BLOCKING_REASON_EXPIRED

    collector = build_collector("postgresql", _conn())

    async def fake_sessions():
        return [SessionSnapshot(session_id="1", db_user="app", sql_text="SELECT 1")]

    async def fake_metrics():
        return [MetricSample("blocking_sessions", 2.0)]

    monkeypatch.setattr(collector, "fetch_sessions", fake_sessions)
    monkeypatch.setattr(collector, "fetch_metrics", fake_metrics)

    result = await collector.collect()
    assert result.blocking_captured == 0
    assert result.blocking_reason == BLOCKING_REASON_EXPIRED


async def test_mysql_fallback_records_reason(monkeypatch):
    """MySQL 降级到 information_schema 时记录 performance_schema 原因。"""
    from app.collectors.base import BLOCKING_REASON_PERFORMANCE_SCHEMA
    from app.collectors.mysql import FALLBACK_SESSION_SQL, SESSION_SQL

    collector = MySQLCollector(_conn())

    async def fake_fetch(sql: str, args=None):
        if sql == SESSION_SQL:
            raise RuntimeError("Table 'performance_schema.data_lock_waits' doesn't exist")
        if sql == FALLBACK_SESSION_SQL:
            return [
                {
                    "session_id": "7",
                    "db_user": "root",
                    "client_addr": "localhost",
                    "status": "Query",
                    "sql_text": "SELECT 1",
                    "run_time_s": 1,
                }
            ]
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    sessions = await collector.fetch_sessions()
    assert len(sessions) == 1
    assert collector._blocking_reason == BLOCKING_REASON_PERFORMANCE_SCHEMA


def test_classify_connection_error_marks_freetds_network_issue():
    """pymssql/FreeTDS 连不上时给出网络类可读原因，而非 unknown 原始报错。"""
    from app.collectors.base import classify_connection_error

    exc = RuntimeError(
        "DB-Lib error message 20009, severity 9:\n"
        "Unable to connect: Adaptive Server is unavailable or does not exist"
    )
    kind, reason = classify_connection_error("sqlserver", exc)
    assert kind == "network"
    assert "主机" in reason or "端口" in reason
