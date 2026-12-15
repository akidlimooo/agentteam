"""极简 YAML 配置：用户只需填写数据库连接 4 项即可启动。

配置文件示例（随包分发）::

    database:
      host: 127.0.0.1
      port: 5432
      name: dbops          # 可选，默认 dbops（不存在时自动创建）
      user: postgres
      password: "your-password"

    server:
      host: 0.0.0.0        # 可选
      port: 8080           # 可选

    data_dir: ./data       # 可选：密钥/备份存放目录

    maintenance:           # 可选：维护任务（聚合清理/自动备份）
      enabled: true
      heartbeat_interval_s: 10
      startup_delay_s: 600

    watchdog:              # 可选：看门狗心跳阈值
      heartbeat_timeout_s: 150
      miss_threshold: 2

    backup:                # 可选：自动备份首轮延迟
      startup_delay_s: 900

优先级：配置文件 > DBOPS_* 环境变量 > 内置默认值（便于 Docker 与本地开发继续使用环境变量）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import yaml

from app.core.config import Settings

DEFAULT_CONFIG_NAME = "config.yaml"
DEFAULT_DB_NAME = "dbops"
DEFAULT_SERVER_PORT = 8080


class ConfigError(ValueError):
    """配置文件缺项/格式错误，消息可直接展示给用户。"""


def _parse_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
    raise ConfigError(f"配置项 {field} 必须是 true/false")


def _parse_number(value: Any, field: str, *, integer: bool = False) -> Any:
    try:
        return int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置项 {field} 必须是数字") from exc


def find_config_path(explicit: str | Path | None = None) -> Path | None:
    """显式指定 > 当前目录 config.yaml > 可执行文件同目录 config.yaml。"""
    if explicit:
        return Path(explicit)
    candidates = [Path.cwd() / DEFAULT_CONFIG_NAME]
    candidates.append(Path.cwd().parent / DEFAULT_CONFIG_NAME)
    for path in candidates:
        if path.is_file():
            return path
    return None


def build_database_url(host: str, port: int, name: str, user: str, password: str) -> str:
    return (
        f"postgresql+asyncpg://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{int(port)}/{name}"
    )


def parse_config(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - 依赖用户输入
        raise ConfigError(f"配置文件格式错误（YAML 解析失败）：{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置文件内容必须是键值结构（database / server 等）")

    database = raw.get("database") or {}
    if not isinstance(database, dict):
        raise ConfigError("配置项 database 必须是键值结构")

    required_keys = ("host", "port", "user", "password")
    # 密码允许为空串（本地 trust 认证），但键必须存在，避免用户漏填而不自知
    missing_keys = [key for key in required_keys if database.get(key) is None]
    if missing_keys:
        raise ConfigError(
            "配置文件缺少必填项：" + "、".join(f"database.{key}" for key in missing_keys)
        )
    return raw


def load_settings(config_path: str | Path | None = None) -> Settings:
    """读取配置文件并生成 Settings；找不到配置文件时退回环境变量/默认值。"""
    path = find_config_path(config_path)
    if path is None:
        return Settings()
    if not path.is_file():
        raise ConfigError(f"配置文件不存在：{path}")
    raw = parse_config(path)

    database = raw["database"]
    server = raw.get("server") or {}
    name = str(database.get("name") or DEFAULT_DB_NAME)
    overrides: dict = {
        "database_url": build_database_url(
            str(database["host"]),
            int(database["port"]),
            name,
            str(database["user"]),
            str(database.get("password", "")),
        ),
        "listen_port": int(server.get("port") or DEFAULT_SERVER_PORT),
    }
    if server.get("host"):
        overrides["listen_host"] = str(server["host"])
    if raw.get("data_dir"):
        overrides["data_dir"] = str(raw["data_dir"])

    maintenance = raw.get("maintenance") or {}
    if not isinstance(maintenance, dict):
        raise ConfigError("配置项 maintenance 必须是键值结构")
    if "enabled" in maintenance:
        overrides["enable_maintenance"] = _parse_bool(
            maintenance["enabled"], "maintenance.enabled"
        )
    if maintenance.get("heartbeat_interval_s") is not None:
        overrides["maintenance_heartbeat_interval_s"] = _parse_number(
            maintenance["heartbeat_interval_s"], "maintenance.heartbeat_interval_s"
        )
    if maintenance.get("startup_delay_s") is not None:
        overrides["maintenance_startup_delay_s"] = _parse_number(
            maintenance["startup_delay_s"], "maintenance.startup_delay_s"
        )

    watchdog = raw.get("watchdog") or {}
    if not isinstance(watchdog, dict):
        raise ConfigError("配置项 watchdog 必须是键值结构")
    if watchdog.get("heartbeat_timeout_s") is not None:
        overrides["watchdog_heartbeat_timeout_s"] = _parse_number(
            watchdog["heartbeat_timeout_s"], "watchdog.heartbeat_timeout_s"
        )
    if watchdog.get("miss_threshold") is not None:
        overrides["watchdog_miss_threshold"] = _parse_number(
            watchdog["miss_threshold"], "watchdog.miss_threshold", integer=True
        )

    backup = raw.get("backup") or {}
    if not isinstance(backup, dict):
        raise ConfigError("配置项 backup 必须是键值结构")
    if backup.get("startup_delay_s") is not None:
        overrides["backup_startup_delay_s"] = _parse_number(
            backup["startup_delay_s"], "backup.startup_delay_s"
        )
    return Settings(**overrides)
