"""v2.7：系统日志输出（Linux syslog）。

站内告警下线后，告警类提示改为写入操作系统日志：
- Linux 下向 `/dev/log` 注册 SysLogHandler（ident `dbops`，仅 WARNING 及以上）；
- 非 Linux 或 `/dev/log` 不可用时返回 None，保留原控制台输出，不影响启动。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from typing import Any

SYSLOG_IDENT = "dbops"
SYSLOG_LEVEL = logging.WARNING
DEFAULT_SYSLOG_ADDRESS = "/dev/log"


def build_syslog_handler(
    platform: str | None = None,
    address: Any = DEFAULT_SYSLOG_ADDRESS,
    ident: str = SYSLOG_IDENT,
    level: int = SYSLOG_LEVEL,
) -> logging.Handler | None:
    """构造 syslog handler；非 Linux 或地址不可用时返回 None。"""
    if (platform or sys.platform) != "linux":
        return None
    # Python 3.13 起 SysLogHandler 延迟到首次 emit 才连接 unix socket，
    # 构造不再抛错；显式检查地址是否存在，保证「地址不可用即回退控制台」的行为一致。
    if isinstance(address, (str, os.PathLike)) and not os.path.exists(address):
        return None
    try:
        handler = logging.handlers.SysLogHandler(
            address=address,
            facility=logging.handlers.SysLogHandler.LOG_DAEMON,
        )
    except (OSError, AttributeError):
        # /dev/log 不存在、无权限或平台不支持：退回仅控制台输出
        return None
    handler.ident = ident + " "
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    return handler


def attach_syslog(**kwargs: Any) -> logging.Handler | None:
    """把 syslog handler 挂到 root logger；返回挂上的 handler（未挂则 None）。"""
    handler = build_syslog_handler(**kwargs)
    if handler is None:
        return None
    logging.getLogger().addHandler(handler)
    return handler
