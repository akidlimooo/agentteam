"""极简配置 / 密钥自管理 / 启动自检测试。"""

from __future__ import annotations

import socket

import asyncpg
import pytest

from app.core.config import Settings
from app.core.config_file import ConfigError, build_database_url, load_settings
from app.core.preflight import PreflightError, check_database, describe_error, split_dsn
from app.core.secrets import ensure_jwt_secret, jwt_key_path

MINIMAL_YAML = """
database:
  host: 10.1.2.3
  port: 5433
  user: dbops_user
  password: "p@ss/w#rd"
"""


def _write(tmp_path, text: str):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_minimal_config_builds_database_url(tmp_path):
    cfg = load_settings(_write(tmp_path, MINIMAL_YAML))
    assert cfg.database_url.startswith("postgresql+asyncpg://")
    assert "/dbops" in cfg.database_url  # 未填 name 时默认 dbops
    assert cfg.listen_port == 8080  # 未填 server.port 时默认 8080
    assert cfg.listen_host == "0.0.0.0"


def test_config_special_chars_password_is_encoded(tmp_path):
    cfg = load_settings(_write(tmp_path, MINIMAL_YAML))
    assert "p%40ss%2Fw%23rd" in cfg.database_url
    host, port, user, password, database = split_dsn(cfg)
    assert (host, port, user, password, database) == (
        "10.1.2.3", 5433, "dbops_user", "p@ss/w#rd", "dbops",
    )


def test_config_custom_name_and_server_port(tmp_path):
    text = MINIMAL_YAML + """
  name: dbops_custom
server:
  host: 127.0.0.1
  port: 9090
"""
    cfg = load_settings(_write(tmp_path, text))
    assert cfg.database_url.endswith("/dbops_custom")
    assert cfg.listen_port == 9090 and cfg.listen_host == "127.0.0.1"


def test_config_allows_empty_password(tmp_path):
    text = """
database:
  host: 127.0.0.1
  port: 5432
  user: postgres
  password: ""
"""
    cfg = load_settings(_write(tmp_path, text))
    assert "postgres:@" in cfg.database_url


def test_config_missing_required_lists_keys(tmp_path):
    text = """
database:
  host: 10.1.2.3
  port: 5432
"""
    with pytest.raises(ConfigError) as excinfo:
        load_settings(_write(tmp_path, text))
    message = str(excinfo.value)
    assert "database.user" in message and "database.password" in message


def test_config_missing_file_reports_path(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "not-exists.yaml")


def test_build_database_url_quotes_credentials():
    url = build_database_url("h", 5432, "d", "u@x", "a:b")
    assert "u%40x" in url and "a%3Ab" in url


# --------------------------------------------------------------------------- #
# T8：运维开关（maintenance / watchdog / backup）
# --------------------------------------------------------------------------- #


def test_maintenance_block_mapped(tmp_path):
    text = MINIMAL_YAML + """
maintenance:
  enabled: false
  heartbeat_interval_s: 15
  startup_delay_s: 30
"""
    cfg = load_settings(_write(tmp_path, text))
    assert cfg.enable_maintenance is False
    assert cfg.maintenance_heartbeat_interval_s == 15
    assert cfg.maintenance_startup_delay_s == 30


def test_watchdog_block_mapped(tmp_path):
    text = MINIMAL_YAML + """
watchdog:
  heartbeat_timeout_s: 200
  miss_threshold: 3
"""
    cfg = load_settings(_write(tmp_path, text))
    assert cfg.watchdog_heartbeat_timeout_s == 200
    assert cfg.watchdog_miss_threshold == 3


def test_backup_startup_delay_mapped(tmp_path):
    text = MINIMAL_YAML + """
backup:
  startup_delay_s: 120
"""
    cfg = load_settings(_write(tmp_path, text))
    assert cfg.backup_startup_delay_s == 120


def test_optional_blocks_default_when_missing(tmp_path):
    cfg = load_settings(_write(tmp_path, MINIMAL_YAML))
    assert cfg.enable_maintenance is True
    assert cfg.maintenance_heartbeat_interval_s == 10.0
    assert cfg.maintenance_startup_delay_s == 600.0
    assert cfg.backup_startup_delay_s == 900.0
    assert cfg.watchdog_heartbeat_timeout_s == 150.0
    assert cfg.watchdog_miss_threshold == 2


def test_maintenance_enabled_accepts_string(tmp_path):
    text = MINIMAL_YAML + """
maintenance:
  enabled: "false"
"""
    cfg = load_settings(_write(tmp_path, text))
    assert cfg.enable_maintenance is False


def test_invalid_maintenance_block_reports_key(tmp_path):
    text = MINIMAL_YAML + """
maintenance:
  enabled: maybe
"""
    with pytest.raises(ConfigError) as excinfo:
        load_settings(_write(tmp_path, text))
    assert "maintenance.enabled" in str(excinfo.value)


def test_ensure_jwt_secret_generated_and_reused(tmp_path):
    cfg = Settings(data_dir=str(tmp_path / "data"))
    first = ensure_jwt_secret(cfg)
    assert len(first) >= 32
    assert jwt_key_path(cfg).is_file()

    second = ensure_jwt_secret(Settings(data_dir=str(tmp_path / "data")))
    assert second == first  # 重启后复用，登录态不失效


def test_ensure_jwt_secret_keeps_explicit_value(tmp_path):
    cfg = Settings(data_dir=str(tmp_path / "data"), jwt_secret="test-secret")
    assert ensure_jwt_secret(cfg) == "test-secret"
    assert not jwt_key_path(cfg).exists()


class _FakeConn:
    def __init__(self, record: list[str]) -> None:
        self.record = record

    async def fetchval(self, sql: str):
        self.record.append(sql)
        return "16.4"

    async def execute(self, sql: str):
        self.record.append(sql)
        return "CREATE DATABASE"

    async def close(self) -> None:
        self.record.append("close")


async def test_preflight_creates_missing_database(monkeypatch):
    calls: list[dict] = []

    async def fake_connect(**kwargs):
        calls.append(kwargs)
        if kwargs["database"] == "dbops_missing":
            raise asyncpg.InvalidCatalogNameError('database "dbops_missing" does not exist')
        return _FakeConn([])

    monkeypatch.setattr("app.core.preflight.asyncpg.connect", fake_connect)
    cfg = Settings(database_url="postgresql+asyncpg://postgres@127.0.0.1:5432/dbops_missing")

    report = await check_database(cfg)

    assert "已自动创建" in report
    assert calls[1]["database"] == "postgres"  # 通过 postgres 库建新库


async def test_preflight_ok_reports_server_version(monkeypatch):
    record: list[str] = []

    async def fake_connect(**kwargs):
        return _FakeConn(record)

    monkeypatch.setattr("app.core.preflight.asyncpg.connect", fake_connect)
    cfg = Settings(database_url="postgresql+asyncpg://postgres@127.0.0.1:5432/dbops")

    report = await check_database(cfg)
    assert "连接正常" in report and "16.4" in report
    assert "close" in record


def test_preflight_error_messages_are_readable():
    cfg = Settings(database_url="postgresql+asyncpg://app_user@127.0.0.1:5432/dbops")

    assert "认证失败" in describe_error(cfg, asyncpg.InvalidPasswordError("password authentication failed"))
    assert "连接被拒绝" in describe_error(cfg, ConnectionRefusedError(111, "Connection refused"))
    assert "无法解析" in describe_error(cfg, socket.gaierror(-2, "Name or service not known"))
    assert "权限不足" in describe_error(cfg, asyncpg.InsufficientPrivilegeError("permission denied"))
    assert "app_user" in describe_error(cfg, asyncpg.InvalidPasswordError("x"))


async def test_check_database_raises_preflight_error(monkeypatch):
    async def fake_connect(**kwargs):
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr("app.core.preflight.asyncpg.connect", fake_connect)
    cfg = Settings(database_url="postgresql+asyncpg://postgres@127.0.0.1:1/dbops")

    with pytest.raises(PreflightError) as excinfo:
        await check_database(cfg)
    assert "127.0.0.1:1" in str(excinfo.value)


def test_serve_entry_returns_2_on_bad_config(monkeypatch, capsys):
    from scripts import serve

    def fake_load_settings():
        raise ConfigError("配置文件缺少必填项：database.password")

    monkeypatch.setattr(serve, "load_settings", fake_load_settings)
    assert serve.main() == 2
    out = capsys.readouterr().out
    assert "[启动失败]" in out and "database.password" in out


def test_serve_entry_returns_2_on_preflight_failure(monkeypatch, capsys):
    from scripts import serve

    monkeypatch.setattr(serve, "load_settings", lambda: Settings())
    monkeypatch.setattr(serve, "find_config_path", lambda: None)

    async def fake_check(cfg):
        raise PreflightError("数据库认证失败：账号或密码错误")

    monkeypatch.setattr(serve, "check_database", fake_check)
    assert serve.main() == 2
    assert "数据库认证失败" in capsys.readouterr().out
