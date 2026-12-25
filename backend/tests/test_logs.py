"""日志采集：解析、错误分类、API 与保留策略测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import (
    LOG_READ_TIMEOUT_LONG_S,
    LOG_READ_TIMEOUT_S,
    BaseCollector,
    InstanceConn,
    LogFetchResult,
    classify_connection_error,
    classify_log_error,
    read_timeout_for,
)
from app.collectors.mysql import MySQLCollector
from app.collectors.oracle import OracleCollector
from app.collectors.postgresql import PostgreSQLCollector
from app.collectors.sqlserver import SQLServerCollector
from app.services import retention
from app.services.log_parser import parse_line

CONN = InstanceConn(
    host="127.0.0.1", port=5432, database="db", username="reader", password="secret"
)

INSTANCE_PAYLOAD = {
    "name": "log-probe",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "reader",
    "password": "secret",
    "environment": "test",
}


class FakeCollector:
    def __init__(self, result: LogFetchResult) -> None:
        self._result = result
        self.closed = False

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return self._result

    async def close(self) -> None:
        self.closed = True


# ---- 纯解析 / 错误分类 ----
def test_pg_parse_log_lines_keeps_tail_and_drops_blank():
    content = "l1\n\nl2\nl3\n"
    assert PostgreSQLCollector.parse_log_lines(content, 2) == ["l2", "l3"]


def test_mysql_format_row():
    line = MySQLCollector.format_log_row(
        {
            "logged": "2026-11-17 10:00:00",
            "PRIORITY": "ERROR",
            "ERROR_CODE": "MY-000113",
            "SUBSYSTEM": "InnoDB",
            "DATA": "deadlock detected",
        }
    )
    assert "[ERROR]" in line and "MY-000113" in line and "deadlock detected" in line


def test_mysql_format_row_converts_local_time_to_utc():
    """logged 是会话本地时间：必须按服务端与 UTC 的差值折算，否则时间整体偏移。"""
    line = MySQLCollector.format_log_row(
        {
            "logged": datetime(2026, 12, 21, 10, 0, 0),
            "PRIORITY": "ERROR",
            "ERROR_CODE": "MY-000113",
            "SUBSYSTEM": "InnoDB",
            "DATA": "deadlock detected",
        },
        utc_offset_s=8 * 3600,
    )

    parsed = parse_line("mysql", line)
    assert parsed["ts"] == datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
    assert parsed["level"] == "ERROR"


def test_sqlserver_format_row():
    line = SQLServerCollector.format_log_row(
        {"logdate": "2026-11-17 10:00:00", "processinfo": "spid51", "text": "login failed"}
    )
    assert "spid51" in line and "login failed" in line


async def test_oracle_log_lines_are_chronological(monkeypatch):
    collector = OracleCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str, **kwargs):
        assert "v$diag_alert_ext" in sql
        assert "ROWNUM <= 2" in sql
        return [
            {"log_ts": "t2", "alert_level": 1, "text": "ORA-00600"},
            {"log_ts": "t1", "alert_level": 1, "text": "ORA-01555"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(2)
    assert lines[0].startswith("t1") and lines[1].startswith("t2")


async def test_oracle_alert_log_sql_avoids_reserved_alias(monkeypatch):
    """回归 ORA-00923：LEVEL 是 Oracle 保留字，不能直接作为列别名。"""
    collector = OracleCollector(CONN, timeout_s=5.0)
    captured: dict[str, str] = {}

    async def fake_fetch(sql: str, **kwargs):
        captured["sql"] = sql
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    await collector._fetch_error_log_lines(5)

    assert " AS level" not in captured["sql"].lower()
    assert "alert_level" in captured["sql"]


def test_classify_sql_statement_error_is_not_reported_as_connection_failure():
    """语句错误（ORA-00923）应提示查询不受支持，而不是「连接失败」。"""
    kind, message = classify_log_error(
        "oracle", RuntimeError("ORA-00923: FROM keyword not found where expected")
    )
    assert kind == "unsupported"
    assert "ORA-00923" in message
    assert "连接失败" not in message


def test_classify_mysql_unknown_column_is_not_reported_as_connection_failure():
    """回归 MySQL 1054：列名不存在的语句错误同样不应提示「连接失败」。"""
    kind, message = classify_log_error(
        "mysql", RuntimeError("(1054, \"Unknown column 'PRIORITY' in 'field list'\")")
    )
    assert kind == "unsupported"
    assert "1054" in message
    assert "连接失败" not in message


async def test_mysql_log_lines_are_chronological(monkeypatch):
    collector = MySQLCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str, params=None):
        assert "performance_schema.error_log" in sql
        return [
            {"logged": "b", "PRIORITY": "ERROR", "ERROR_CODE": "1", "SUBSYSTEM": "s", "DATA": "x"},
            {"logged": "a", "PRIORITY": "WARNING", "ERROR_CODE": "2", "SUBSYSTEM": "s", "DATA": "y"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(10)
    assert lines[0].startswith("a")


async def test_mysql_error_log_sql_uses_real_column_names(monkeypatch):
    """回归 MySQL 1054：error_log 的级别列名是 PRIO，不是 PRIORITY。"""
    collector = MySQLCollector(CONN, timeout_s=5.0)
    captured: dict[str, str] = {}

    async def fake_fetch(sql: str, params=None):
        captured["sql"] = sql
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    await collector._fetch_error_log_lines(10)

    sql = captured["sql"]
    assert "PRIO AS PRIORITY" in sql
    assert "SELECT logged, PRIORITY" not in sql


async def test_sqlserver_log_lines_tail(monkeypatch):
    collector = SQLServerCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str):
        if "DATEDIFF" in sql:
            return []
        assert "sp_readerrorlog" in sql
        return [
            {"logdate": "t1", "processinfo": "p", "text": "one"},
            {"logdate": "t2", "processinfo": "p", "text": "two"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(1)
    assert len(lines) == 1 and "two" in lines[0]


async def test_sqlserver_log_lines_convert_server_time(monkeypatch):
    """错误日志 logdate 为服务器本地时间，应按 GETDATE/GETUTCDATE 差值折算到 UTC。"""
    collector = SQLServerCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str):
        if "DATEDIFF" in sql:
            return [{"utc_offset_s": 8 * 3600}]
        return [
            {
                "logdate": datetime(2026, 12, 21, 10, 0, 0),
                "processinfo": "spid51",
                "text": "Error: 1205, deadlock",
            }
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(10)

    parsed = parse_line("sqlserver", lines[0])
    assert parsed["ts"] == datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)



def test_sqlserver_error_log_sql_and_columns():
    """SQL Server：sp_readerrorlog 参数与结果列（LogDate/ProcessInfo/Text）核对。"""
    from app.collectors.sqlserver import ERROR_LOG_SQL

    assert ERROR_LOG_SQL == "EXEC sys.sp_readerrorlog 0, 1"
    line = SQLServerCollector.format_log_row(
        {"logdate": "2026-12-22 10:00:00", "processinfo": "spid51", "text": "Error: 18456"}
    )
    assert line.startswith("2026-12-22 10:00:00 spid51:") and "18456" in line


def test_classify_sqlserver_execute_permission_denied():
    """sp_readerrorlog 权限不足应提示授权，而不是「连接失败」。"""
    kind, message = classify_log_error(
        "sqlserver",
        RuntimeError("The EXECUTE permission was denied on the object 'sp_readerrorlog'"),
    )
    assert kind == "permission"
    assert "连接失败" not in message


async def test_pg_log_lines_convert_log_timezone(monkeypatch):
    """PG 日志只写 CST 之类缩写，采集时要换成数字偏移，否则整体偏移数小时。"""
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def fake_fetch_with_args(sql: str, *args):
        if "pg_current_logfile" in sql:
            return [{"path": "log/postgresql-2026-12-22.log"}]
        if "pg_stat_file" in sql:
            return [{"size": 120}]
        if "pg_read_file" in sql:
            return [{"content": "2026-12-22 17:15:01.263 CST [25424] ERROR:  division by zero\n"}]
        if "log_timezone" in sql:
            return [{"offset": timedelta(hours=8)}]
        raise AssertionError(f"未预期的查询：{sql}")

    monkeypatch.setattr(collector, "_fetch_with_args", fake_fetch_with_args)
    lines = await collector._fetch_error_log_lines(10)

    assert lines == ["2026-12-22 17:15:01.263+08:00 [25424] ERROR:  division by zero"]
    parsed = parse_line("postgresql", lines[0])
    assert parsed["ts"] == datetime(2026, 12, 22, 9, 15, 1, 263000, tzinfo=timezone.utc)
    assert parsed["level"] == "ERROR"


def test_pg_normalize_timestamps_keeps_explicit_offsets():
    lines = [
        "2026-12-22 17:15:01.263 +08:00 [1] ERROR: keep",
        "2026-12-22 17:15:01.263Z [1] ERROR: keep",
        "2026-12-22 17:15:01.263+00:00 [1] ERROR: keep",
        "no-timestamp line",
    ]
    assert PostgreSQLCollector.normalize_timestamps(lines, timedelta(hours=8)) == lines


@pytest.mark.parametrize(
    ("db_type", "message", "expected_kind"),
    [
        ("postgresql", "permission denied for function pg_read_file", "permission"),
        ("postgresql", "must be superuser or have privileges of pg_read_server_files", "permission"),
        ("oracle", "ORA-00942: table or view does not exist", "permission"),
        ("mysql", "SELECT command denied to user 'reader'@'%' for table 'error_log'", "permission"),
        ("sqlserver", "The SELECT permission was denied on the object 'errorlog'", "permission"),
        ("mysql", "Table 'performance_schema.error_log' doesn't exist", "version_unsupported"),
    ],
)
def test_classify_log_error(db_type: str, message: str, expected_kind: str):
    kind, text = classify_log_error(db_type, RuntimeError(message))
    assert kind == expected_kind
    assert text


async def test_pg_missing_logging_collector_is_actionable(monkeypatch):
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str, *args):
        return [{"path": None}]

    monkeypatch.setattr(collector, "_fetch_with_args", fake_fetch)
    result = await collector.fetch_error_logs(10)
    assert result.ok is False
    assert result.error_kind == "unsupported"
    assert "logging_collector" in result.message


async def test_fetch_error_logs_returns_structured_failure(monkeypatch):
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def boom(max_lines: int):
        raise RuntimeError("permission denied for function pg_read_file")

    monkeypatch.setattr(collector, "_fetch_error_log_lines", boom)
    result = await collector.fetch_error_logs(10)
    assert result.ok is False
    assert result.error_kind == "permission"
    assert "pg_read_server_files" in result.message


async def test_fetch_error_logs_strips_nul_bytes(monkeypatch):
    """1.3：采集结果中的 NUL 字节必须在源头清掉，否则入库/落采集记录都会失败。"""
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def fake_lines(max_lines: int):
        return ["2026-12-22 10:00:00 CST [1] ERROR:  含\x00不可见字符", "第二行"]

    monkeypatch.setattr(collector, "_fetch_error_log_lines", fake_lines)
    result = await collector.fetch_error_logs(10)

    assert result.ok is True
    assert "\x00" not in result.content
    assert result.lines == 2


def test_classify_connection_reset_is_network():
    """1.3：连接重置/中断必须归类为 network（原来落到 unknown）。"""
    for exc in (
        ConnectionResetError("Connection reset by peer"),
        ConnectionAbortedError("Connection aborted"),
        BrokenPipeError("Broken pipe"),
    ):
        kind, message = classify_connection_error("mysql", exc)
        assert kind == "network", exc
        assert message


# ---- 1.3 P0：采集 500 根因复现（修复前失败，P1 修复后转绿并保留为回归）----
class _BoomCollector(BaseCollector):
    """最小采集器：读取日志时抛出注入的异常，用于验证异常分类链路。"""

    def __init__(self, db_type: str, exc: BaseException) -> None:
        super().__init__(CONN, timeout_s=5.0)
        self.db_type = db_type
        self._exc = exc

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_version(self) -> str:
        return "x"

    async def fetch_sessions(self):
        return []

    async def fetch_metrics(self):
        return []

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        raise self._exc


class _RaisingCollector:
    """采集器自身抛出未知异常（驱动线程池、协议解析等），不属于可分类错误。"""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        raise self._exc


class _PoolProxy:
    """连接池代理：对指定 SQL 注入异常，模拟平台库写入/查询失败。"""

    def __init__(self, real, fail_when: str) -> None:
        self._real = real
        self._fail_when = fail_when

    def __getattr__(self, name: str):
        return getattr(self._real, name)

    async def fetchrow(self, query: str, *args):
        if self._fail_when in query:
            raise RuntimeError("模拟平台库写入失败")
        return await self._real.fetchrow(query, *args)


async def test_repro_collector_unexpected_error_is_structured(
    client, auth_headers, monkeypatch
):
    """采集器抛未知异常时接口必须返回可读失败（2xx），不能是「服务器内部错误」。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: _RaisingCollector(RuntimeError("驱动线程池内部错误")),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "unknown"
    assert "驱动线程池内部错误" in body["error_message"]


async def test_repro_build_collector_error_is_structured(client, auth_headers, monkeypatch):
    """构造采集器失败（不支持的类型/配置异常）同样返回可读失败，而不是 500。"""

    def boom(*args, **kwargs):
        raise ValueError("不支持的数据库类型: db2")

    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr("app.api.logs.build_collector", boom)

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "config"


async def test_repro_content_with_nul_byte_is_sanitized(client, auth_headers, monkeypatch):
    """日志原文含 NUL 字节（Oracle/MySQL 日志常见）时不能写库失败导致 500。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.success(
                [
                    "2026-12-22 10:00:00+00:00 ERROR ORA-00600 含不可见字符\x00的日志",
                    "2026-12-22 10:00:01+00:00 WARN 其它日志",
                ]
            )
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "done"
    detail = await client.get(f"/api/logs/{body['id']}", headers=auth_headers)
    assert "\x00" not in detail.json()["content"]


async def test_repro_platform_write_failure_is_structured(client, auth_headers, monkeypatch):
    """写采集记录（log_collects）失败时返回结构化失败，而不是 500。"""
    from app.api.deps import get_pool

    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(["ERROR: 普通错误"])),
    )
    pool = client.app.state.storage.pool
    client.app.dependency_overrides[get_pool] = lambda: _PoolProxy(pool, "INSERT INTO log_collects")
    try:
        response = await client.post(
            f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
        )
    finally:
        client.app.dependency_overrides.clear()

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "storage"


@pytest.mark.parametrize(
    ("db_type", "exc", "expected_kind"),
    [
        # 1.4.1：超时不再归类为网络问题（网络文案会把排查方向带偏）
        ("postgresql", TimeoutError("读取日志超时"), "timeout"),
        ("mysql", ConnectionResetError("Connection reset by peer"), "network"),
        ("oracle", RuntimeError("ORA-01017: invalid username/password; logon denied"), "auth"),
        ("oracle", RuntimeError("ORA-00942: table or view does not exist"), "permission"),
        (
            "mysql",
            RuntimeError("Table 'performance_schema.error_log' doesn't exist"),
            "version_unsupported",
        ),
    ],
)
async def test_collect_logs_never_returns_500_for_driver_errors(
    client, auth_headers, monkeypatch, db_type, exc, expected_kind
):
    """驱动/网络/鉴权/权限/版本类失败都必须映射为可读分类（2xx + failed）。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: _BoomCollector(db_type, exc),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == expected_kind, body
    assert body["error_message"]


# ---- API ----
async def _create_instance(client, auth_headers) -> int:
    created = await client.post("/api/instances", json=INSTANCE_PAYLOAD, headers=auth_headers)
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_collect_logs_success_and_view(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.success(["ERROR: relation does not exist", "WARNING: slow query"])
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=100", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["lines"] == 2
    assert body["instance_name"] == "log-probe"
    assert body["db_type"] == "postgresql"
    collect_id = body["id"]

    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert "content" not in listed.json()[0]

    detail = await client.get(f"/api/logs/{collect_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert "relation does not exist" in detail.json()["content"]


async def test_collect_logs_with_older_timestamp_does_not_fail(client, auth_headers, monkeypatch):
    """回归生产 500：日志行时间在几天前、对应日分区缺失时，接口仍应成功入库。"""
    from app.services import log_collector

    instance_id = await _create_instance(client, auth_headers)
    pool = client.app.state.storage.pool
    day = (datetime.now(timezone.utc) - timedelta(days=2)).date()
    await pool.execute(f"DROP TABLE IF EXISTS log_entries_p{day.strftime('%Y%m%d')}")
    log_collector._covered_days.discard(day)
    ts = datetime(day.year, day.month, day.day, 6, 50, 47, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.success([f"{ts.isoformat()} ERROR ORA-00600: 历史错误"])
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    assert response.json()["status"] == "done"
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1


async def test_collect_logs_failure_recorded_with_hint(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.failure("permission", "权限不足：需授予 pg_read_server_files 角色")
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "permission"
    assert "pg_read_server_files" in body["error_message"]

    detail = await client.get(f"/api/logs/{body['id']}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["status"] == "failed"


async def test_collect_logs_requires_admin(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    blocked = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=viewer_headers
    )
    assert blocked.status_code == 403

    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(["x"])),
    )
    collect_id = (
        await client.post(f"/api/instances/{instance_id}/logs/collect", headers=auth_headers)
    ).json()["id"]

    assert (
        await client.get(f"/api/instances/{instance_id}/logs", headers=viewer_headers)
    ).status_code == 200
    assert (await client.get(f"/api/logs/{collect_id}", headers=viewer_headers)).status_code == 200


async def test_collect_logs_instance_not_found(client, auth_headers):
    response = await client.post("/api/instances/99999/logs/collect", headers=auth_headers)
    assert response.status_code == 404


async def test_collect_logs_disabled_instance(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    await client.put(
        f"/api/instances/{instance_id}/enabled", json={"enabled": False}, headers=auth_headers
    )
    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 400


async def test_get_log_detail_not_found(client, auth_headers):
    assert (await client.get("/api/logs/99999", headers=auth_headers)).status_code == 404


async def test_purge_logs_removes_expired(pool):
    instance = await pool.fetchrow(
        """
        INSERT INTO instances (name, db_type, host, port, database_name, username,
                               password_enc, environment, enabled)
        VALUES ('keep-me', 'postgresql', '127.0.0.1', 5432, 'postgres', 'u', 'x', 'test', TRUE)
        RETURNING id
        """
    )
    instance_id = int(instance["id"])
    old = datetime.now(timezone.utc) - timedelta(days=30)
    await pool.execute(
        "INSERT INTO log_collects (instance_id, status, lines, content, created_at) "
        "VALUES ($1, 'done', 1, 'old', $2)",
        instance_id,
        old,
    )
    await pool.execute(
        "INSERT INTO log_collects (instance_id, status, lines, content) "
        "VALUES ($1, 'done', 1, 'new')",
        instance_id,
    )

    deleted = await retention.purge_logs(pool, 7)
    assert deleted == 1
    remaining = await pool.fetchval("SELECT count(*) FROM log_collects")
    assert int(remaining) == 1


async def test_purge_log_entries_drops_expired_partitions(pool):
    """日志明细按保留期清理：过期日分区整段 DROP，保留期内的行不受影响。"""
    from app.services import partitions

    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ('log-retention', 'postgresql', '127.0.0.1', 5432, 'u', 'x') RETURNING id"
        )
    )
    old_day = (datetime.now(timezone.utc) - timedelta(days=30)).date()
    await partitions.ensure_partitions_for_days(pool, "log_entries", [old_day])
    old_ts = datetime(old_day.year, old_day.month, old_day.day, 3, 0, tzinfo=timezone.utc)
    await pool.execute(
        "INSERT INTO log_entries (instance_id, ts, level, source, message, raw, fingerprint) "
        "VALUES ($1, $2, 'ERROR', 'error', 'old', 'old', 'fp-old')",
        instance_id,
        old_ts,
    )
    await pool.execute(
        "INSERT INTO log_entries (instance_id, ts, level, source, message, raw, fingerprint) "
        "VALUES ($1, $2, 'ERROR', 'error', 'new', 'new', 'fp-new')",
        instance_id,
        datetime.now(timezone.utc),
    )

    removed = await retention.purge_log_entries(pool, 7)

    assert removed == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1
    assert await pool.fetchval("SELECT message FROM log_entries") == "new"
    assert (
        await pool.fetchval("SELECT to_regclass($1)", f"log_entries_p{old_day.strftime('%Y%m%d')}")
        is None
    )


async def test_purge_log_runs_removes_expired(pool):
    """采集运行记录同样按日志保留期清理，避免状态表无限增长。"""
    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ('log-runs', 'postgresql', '127.0.0.1', 5432, 'u', 'x') RETURNING id"
        )
    )
    old = datetime.now(timezone.utc) - timedelta(days=30)
    await pool.execute(
        "INSERT INTO log_collect_runs (instance_id, started_at, status) "
        "VALUES ($1, $2, 'done')",
        instance_id,
        old,
    )
    await pool.execute(
        "INSERT INTO log_collect_runs (instance_id, status) VALUES ($1, 'done')", instance_id
    )

    assert await retention.purge_log_runs(pool, 7) == 1
    assert await pool.fetchval("SELECT count(*) FROM log_collect_runs") == 1


async def test_settings_accepts_log_retention_days(client, auth_headers):
    """日志保留期可配 1~30 天（默认 7 天）。"""
    ok = await client.put(
        "/api/settings", json={"log_retention_days": 14}, headers=auth_headers
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["log_retention_days"] == 14

    too_large = await client.put(
        "/api/settings", json={"log_retention_days": 31}, headers=auth_headers
    )
    assert too_large.status_code == 422


# ---- 1.3 P2：边界加固（行数上限、动态超时）----
def test_read_timeout_scales_with_lines():
    """≤1000 行 15s，>1000 行 30s；非法入参回落默认值。"""
    assert read_timeout_for(1) == LOG_READ_TIMEOUT_S
    assert read_timeout_for(1000) == LOG_READ_TIMEOUT_S
    assert read_timeout_for(1001) == LOG_READ_TIMEOUT_LONG_S
    assert read_timeout_for(10000) == LOG_READ_TIMEOUT_LONG_S
    assert read_timeout_for(None) == LOG_READ_TIMEOUT_S  # type: ignore[arg-type]


async def test_fetch_error_logs_uses_dynamic_timeout(monkeypatch):
    """>1000 行时读取超时放宽：同样的耗时小行数超时失败、大行数成功。"""
    import asyncio

    # 1.4.1：整体预算 = 建连预算 + 读取预算，这里把建连预算置 0 以单独验证读取超时档位
    collector = PostgreSQLCollector(CONN, timeout_s=0.0)

    async def slow(max_lines: int):
        await asyncio.sleep(0.12)
        return ["2026-12-22 10:00:00 CST [1] ERROR:  slow"]

    monkeypatch.setattr(collector, "_fetch_error_log_lines", slow)
    monkeypatch.setattr("app.collectors.base.LOG_READ_TIMEOUT_S", 0.05)
    monkeypatch.setattr("app.collectors.base.LOG_READ_TIMEOUT_LONG_S", 5.0)

    small = await collector.fetch_error_logs(500)
    large = await collector.fetch_error_logs(1001)

    assert small.ok is False and small.error_kind == "timeout"
    assert large.ok is True and large.lines == 1


async def test_collect_logs_max_lines_upper_bound_10000(client, auth_headers, monkeypatch):
    """1.3：行数上限放宽到 10000（原 2000 会直接 422）。"""
    captured: dict[str, int] = {}

    class Recorder:
        async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
            captured["max_lines"] = max_lines
            return LogFetchResult.success(["ERROR: ordinary"])

    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr("app.api.logs.build_collector", lambda *args, **kwargs: Recorder())

    ok = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=10000", headers=auth_headers
    )
    assert ok.status_code == 201, ok.text
    assert captured["max_lines"] == 10000

    middle = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=5000", headers=auth_headers
    )
    assert middle.status_code == 201, middle.text
    assert captured["max_lines"] == 5000

    too_large = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=10001", headers=auth_headers
    )
    assert too_large.status_code == 422


# ---- 1.3 P3：接口按实例筛选口径采集 ----
async def test_collect_logs_uses_instance_filter(client, auth_headers, monkeypatch):
    """配置 1000 行后点采集（不传 max_lines）：实际拉取与入库都不超过 1000 行。"""
    from app.services import log_collector

    captured: dict[str, int] = {}

    class Recorder:
        async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
            captured["max_lines"] = max_lines
            return LogFetchResult.success(_recent_lines(2000))

    instance_id = await _create_instance(client, auth_headers)
    pool = client.app.state.storage.pool
    await log_collector.save_filter_config(pool, instance_id, lines=1000)
    monkeypatch.setattr("app.api.logs.build_collector", lambda *args, **kwargs: Recorder())

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert captured["max_lines"] == 1000
    assert body["lines"] == 1000
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1000


# ---- 1.4 P1：三档行数生效与历史配置归一 ----
@pytest.mark.parametrize("lines", [500, 1000, 5000])
async def test_collect_uses_each_selected_line_option(
    client, auth_headers, monkeypatch, lines: int
):
    """选 500/1000/5000：接口返回、log_collect_runs.lines、入库行数三者一致。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(_recent_lines(8000))),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines={lines}",
        headers=auth_headers,
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["lines"] == lines
    pool = client.app.state.storage.pool
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == lines
    assert int(
        await pool.fetchval("SELECT lines FROM log_collect_runs ORDER BY id DESC LIMIT 1")
    ) == lines


async def test_legacy_filter_lines_normalized_to_500(client, auth_headers, monkeypatch):
    """库里残留 1.3 的非三档值（如 2000）时，采集按 500 执行且不报错。"""
    captured: dict[str, int] = {}

    class Recorder:
        async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
            captured["max_lines"] = max_lines
            return LogFetchResult.success(_recent_lines(2000))

    instance_id = await _create_instance(client, auth_headers)
    pool = client.app.state.storage.pool
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id, filter_lines) VALUES ($1, 2000) "
        "ON CONFLICT (instance_id) DO UPDATE SET filter_lines = 2000",
        instance_id,
    )
    monkeypatch.setattr("app.api.logs.build_collector", lambda *args, **kwargs: Recorder())

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    assert captured["max_lines"] == 500
    assert response.json()["lines"] == 500
    settings = await client.get(
        f"/api/instances/{instance_id}/logs/settings", headers=auth_headers
    )
    assert settings.json()["filter_lines"] == 500


# ---- 1.4 P0：R1/R2 复现（先证明后端链路是否正常，修复后保留为回归）----
def _recent_lines(count: int) -> list[str]:
    """生成 count 行时间递增、内容互不相同的近期日志行。"""
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
    return [
        f"{(base + timedelta(milliseconds=index)).isoformat()} ERROR ORA-00600 第{index}行"
        for index in range(count)
    ]


def _recent_mysql_lines(count: int) -> list[str]:
    """MySQL 错误日志格式行（performance_schema.error_log 风格），时间在保留期内。"""
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
    return [
        f"{(base + timedelta(seconds=index)).strftime('%Y-%m-%dT%H:%M:%S')}.123456Z "
        f"[ERROR] [MY-000113] [InnoDB] deadlock detected {index}"
        for index in range(count)
    ]


async def test_repro_manual_max_lines_returns_selected_lines(
    client, auth_headers, monkeypatch
):
    """手动 max_lines=1000 时拉取/入库都应是 1000 行（排除后端截断问题）。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(_recent_lines(3000))),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=1000", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["lines"] == 1000
    pool = client.app.state.storage.pool
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 1000
    assert int(
        await pool.fetchval("SELECT lines FROM log_collect_runs ORDER BY id DESC LIMIT 1")
    ) == 1000


async def test_repro_config_lines_5000_used_without_param(
    client, auth_headers, monkeypatch
):
    """配置 5000 行后不带 max_lines 采集：实际按 5000 行拉取并入库（排除配置读取问题）。"""
    captured: dict[str, int] = {}

    class Recorder:
        async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
            captured["max_lines"] = max_lines
            return LogFetchResult.success(_recent_lines(8000))

    instance_id = await _create_instance(client, auth_headers)
    saved = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"filter_lines": 5000},
        headers=auth_headers,
    )
    assert saved.status_code == 200, saved.text
    monkeypatch.setattr("app.api.logs.build_collector", lambda *args, **kwargs: Recorder())

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert captured["max_lines"] == 5000
    assert body["lines"] == 5000
    pool = client.app.state.storage.pool
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 5000


async def test_repro_log_list_shows_record_after_mysql_collect(
    client, auth_headers, monkeypatch
):
    """MySQL 桩采集 10 行后，采集记录列表应返回 1 条、行数 10（排除落库/列表接口问题）。"""
    created = await client.post(
        "/api/instances",
        json={**INSTANCE_PAYLOAD, "name": "log-probe-mysql", "db_type": "mysql", "port": 3306},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.success(_recent_mysql_lines(10))
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "done"
    assert response.json()["lines"] == 10

    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    records = listed.json()
    assert len(records) == 1, records
    assert records[0]["status"] == "done"
    assert records[0]["lines"] == 10
    assert records[0]["db_type"] == "mysql"


# ---- 1.4 P2：采集记录列表（R2）----
async def test_log_list_returns_latest_first(client, auth_headers, monkeypatch):
    """两次采集后列表按时间倒序，首条是最新一次。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(_recent_lines(2))),
    )

    first = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    second = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)

    assert listed.status_code == 200, listed.text
    ids = [record["id"] for record in listed.json()]
    assert ids == [second.json()["id"], first.json()["id"]], ids


async def test_log_list_includes_failed_collect(client, auth_headers, monkeypatch):
    """失败的采集同样出现在列表，并带 error_kind / error_message。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.failure("permission", "权限不足：需授予 pg_read_server_files 角色")
        ),
    )

    failed = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert failed.status_code == 201, failed.text
    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)

    records = listed.json()
    assert len(records) == 1, records
    assert records[0]["status"] == "failed"
    assert records[0]["lines"] == 0
    assert records[0]["error_kind"] == "permission"
    assert "pg_read_server_files" in records[0]["error_message"]


async def test_log_list_unknown_instance_returns_404(client, auth_headers):
    """实例不存在返回 404，而不是空数组（避免前端把错误当「无记录」）。"""
    response = await client.get("/api/instances/99999/logs", headers=auth_headers)
    assert response.status_code == 404


async def test_collect_logs_response_has_no_range_fields(client, auth_headers, monkeypatch):
    """1.4：采集响应不再带时段口径字段（时段模式已下线）。"""
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(_recent_lines(3))),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["lines"] == 3
    assert "filter_mode" not in body
    assert "filter_note" not in body

