"""v2.9：AI 报告显示名——实例名_生成时间，例如 BI_20261211095510。"""

from __future__ import annotations

import re
from datetime import datetime

_UNSAFE = re.compile(r"[^\w\u4e00-\u9fa5\-]", re.UNICODE)


def sanitize_instance_name(name: str | None) -> str:
    """保留中文、字母、数字、下划线与连字符，其余替换为下划线。"""
    value = _UNSAFE.sub("_", (name or "").strip())
    value = re.sub(r"_+", "_", value).strip("_")
    return value or "DB"


def format_report_name(instance_name: str | None, created_at: datetime) -> str:
    """按服务器本地时区生成 实例名_YYYYMMDDHHmmss。"""
    stamp = created_at.astimezone().strftime("%Y%m%d%H%M%S")
    return f"{sanitize_instance_name(instance_name)}_{stamp}"
