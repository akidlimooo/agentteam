"""SQL 脱敏：发送给大模型前统一拦截处理。"""

from __future__ import annotations

import re
from typing import Any

STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
NUMBER_LITERAL = re.compile(r"(?<![\w.])(?:-?\d+(?:\.\d+)?)(?![\w.])")
IN_LIST = re.compile(r"\bIN\s*\((?:[^()]{60,})\)", re.IGNORECASE)
WHITESPACE = re.compile(r"\s+")

SENSITIVE_COLUMNS = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|id_card|mobile|phone|email|card_no|account_no)\b"
)

IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
USER_FIELD = re.compile(
    r"(?i)\b(user(?:name)?|os_user|client_user|db_user)\s*[=:]\s*([^\s,;]+)"
)
USER_AT_HOST = re.compile(r"\b[\w.+-]+@[\w.-]+\b")


def mask_text(text: str | None, max_chars: int = 4000) -> str:
    """日志行脱敏：IP → x.x.x.x，用户名/邮箱 → ?；保留错误码与数字，便于排查。"""
    if not text:
        return ""
    masked = IPV4.sub("x.x.x.x", text)
    masked = USER_FIELD.sub(lambda m: f"{m.group(1)}=?", masked)
    masked = USER_AT_HOST.sub("?@?", masked)
    if len(masked) > max_chars:
        masked = masked[:max_chars] + " ...[已截断]"
    return masked


def mask_sql(sql: str | None, max_chars: int = 3000) -> str | None:
    """脱敏规则：字符串字面量 → ?，数字字面量 → ?，超长 IN 列表截断，超长截断。"""
    if not sql:
        return None
    text = WHITESPACE.sub(" ", sql).strip()
    text = IN_LIST.sub("IN (...)", text)
    text = STRING_LITERAL.sub("?", text)
    text = NUMBER_LITERAL.sub("?", text)
    text = SENSITIVE_COLUMNS.sub("?column?", text)
    if len(text) > max_chars:
        text = text[:max_chars] + " ...[已截断]"
    return text


def mask_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """对诊断输入中的 SQL 文本字段统一脱敏。"""
    for key in ("sessions", "long_running", "blocked_sessions", "samples"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("sql_text"):
                    item["sql_text"] = mask_sql(item["sql_text"], max_chars)
    return payload


def mask_log_payload(payload: dict[str, Any], max_chars: int = 60000) -> dict[str, Any]:
    """对日志分析输入脱敏：只替换字符串字面量与敏感列名，保留错误码与行号。

    不能复用 mask_sql：它会把数字字面量一并替换，导致 ORA-00942、错误号
    ERROR 1205 等关键信息丢失，模型无法定位问题。
    """
    log = payload.get("log")
    if not isinstance(log, dict):
        return payload
    lines = log.get("content_lines")
    if isinstance(lines, list):
        for item in lines:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            masked = STRING_LITERAL.sub("?", text)
            masked = SENSITIVE_COLUMNS.sub("?column?", masked)
            item["text"] = masked
        import json

        original_count = len(lines)
        while len(lines) > 1 and len(json.dumps(payload, ensure_ascii=False, default=str)) > max_chars:
            lines = lines[len(lines) // 4 or 1 :]
            log["content_lines"] = lines
        log["truncated"] = len(log.get("content_lines") or []) < original_count
    return payload


def truncate_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """按序列化长度限制整体体积，超出时优先压缩样本列表。"""
    import json

    def size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=False, default=str))

    for key in ("samples", "sessions", "long_running", "blocked_sessions", "top_waits"):
        while size(payload) > max_chars:
            items = payload.get(key)
            if not isinstance(items, list) or len(items) <= 1:
                break
            payload[key] = items[: max(1, len(items) // 2)]
    return payload
