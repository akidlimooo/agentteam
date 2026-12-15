"""Oracle 驱动模式管理。

python-oracledb 的 thin 模式仅支持 12.1 及以上服务器；连接 Oracle 11g/10g
会报 `DPY-3010`。这类版本必须切换到 thick 模式，依赖本机安装的
Oracle Instant Client（19c 客户端可连接 11.2 服务器）。

由于 oracledb 要求在任何连接创建之前决定模式，本模块负责：
- 应用启动时按配置提前初始化 thick 模式；
- 运行期遇到 DPY-3010 时尝试自动切换并给出可操作的错误提示。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import oracledb

logger = logging.getLogger(__name__)

_thick: bool = False
_init_error: str | None = None
_lib_dir: str | None = None


def reset() -> None:
    """仅用于测试：清除模式状态。oracledb 自身模式无法回退，测试中不触发真实初始化。"""
    global _thick, _init_error, _lib_dir
    _thick = False
    _init_error = None
    _lib_dir = None


def resolve_lib_dir(explicit: str | None = None) -> str | None:
    """解析 Instant Client 目录：显式配置 > DBOPS_ORACLE_CLIENT_LIB_DIR > ORACLE_HOME。"""
    if explicit:
        return explicit
    env_dir = os.environ.get("DBOPS_ORACLE_CLIENT_LIB_DIR") or os.environ.get("ORACLE_CLIENT_LIB_DIR")
    if env_dir:
        return env_dir
    home = os.environ.get("ORACLE_HOME")
    if home:
        candidate = Path(home) / ("bin" if os.name == "nt" else "lib")
        return str(candidate if candidate.exists() else home)
    return None


def is_thick() -> bool:
    """当前连接是否走 thick（OCI）模式。

    初始化失败后 oracledb 的内部模式可能已切到 thick 但客户端库不可用，
    此时按 thin 处理（继续走失败提示），避免误判为可用。
    """
    if _thick:
        return True
    if _init_error:
        return False
    try:
        return not oracledb.is_thin_mode()
    except Exception:  # noqa: BLE001 - 驱动异常不应影响采集判断
        return False


def enable_thick(lib_dir: str | None = None) -> bool:
    """初始化 thick 模式；成功返回 True，失败记录原因并返回 False。"""
    global _thick, _init_error, _lib_dir
    if _thick:
        return True
    if _init_error:
        # 已尝试过且失败：不重复初始化（重复调用会覆盖真实原因），直接沿用首次失败信息
        return False
    target = resolve_lib_dir(lib_dir)
    try:
        oracledb.init_oracle_client(lib_dir=target)
    except Exception as exc:  # noqa: BLE001 - 需要把原因透出给用户
        _init_error = str(exc)
        _lib_dir = target
        logger.warning("Oracle thick 模式初始化失败(lib_dir=%s): %s", target, exc)
        return False
    _thick = True
    _init_error = None
    _lib_dir = target
    logger.info("Oracle thick 模式已启用(lib_dir=%s)", target)
    return True


def last_error() -> str | None:
    return _init_error


def has_init_error() -> bool:
    """是否已配置 thick 但 Instant Client 初始化失败（目录错误/库缺失）。"""
    return _init_error is not None


def configure(lib_dir: str | None = None) -> bool:
    """应用启动时调用：显式配置了 thick 模式则尝试启用。"""
    if not lib_dir:
        return False
    return enable_thick(lib_dir)


def unsupported_version_message(driver_error: str | None = None) -> str:
    """thin 无法连接旧版本/客户端库不可用时的可操作提示。"""
    init_error = last_error()
    if init_error:
        head = f"Oracle Instant Client 初始化失败：{init_error}"
    else:
        head = "该 Oracle 服务器版本低于 12.1，python-oracledb thin 模式不支持（DPY-3010）"
    driver_detail = ""
    if driver_error:
        text = str(driver_error).strip()
        if text:
            driver_detail = f"驱动返回：{text}；"
    return (
        f"{head}。{driver_detail}"
        "需使用 thick 模式连接：请安装 Oracle Instant Client 19c（可连接 11g/12c+），"
        "并设置环境变量 DBOPS_ORACLE_CLIENT_LIB_DIR 指向其目录"
        "（Windows 通常为 ...\\instantclient_19_xx，Linux 为该目录本身），重启服务后重试。"
    )
