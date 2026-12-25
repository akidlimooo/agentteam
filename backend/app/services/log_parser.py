"""1.2 T5：数据库 alert/error 日志行解析。

解析目标：时间、级别、错误码、来源与正文；无法识别的行原样保留（level=UNKNOWN），
保证「解析失败不丢数据」。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ]"
    r"(?P<time>\d{2}:\d{2}:\d{2}(?:\.\d+)?)"
    r"(?:\s*(?P<tz>Z|[+-]\d{2}:?\d{2}))?"
)
_ORA_RE = re.compile(r"\bORA-\d{5}\b")
_MY_RE = re.compile(r"\bMY-\d{6}\b")
_SQLSTATE_RE = re.compile(r"(?i)\bSQL\s*state\s*[:=]?\s*([0-9A-Z]{5})\b")
_SQLSERVER_CODE_RE = re.compile(r"(?i)\bError\s*[:=]\s*(\d+)")
_LEVEL_RE = re.compile(r"\b(FATAL|ERROR|WARN|WARNING|INFO|NOTICE|DEBUG|TRACE)\b", re.IGNORECASE)
# 级别只看行首这一段（时间戳之后的级别标记），避免正文里的 "error" 字样把普通日志误判为错误
_LEVEL_WINDOW = 48

# 数据库类型 → 日志来源标识
SOURCES = {
    "oracle": "alert",
    "postgresql": "error",
    "mysql": "error",
    "sqlserver": "error",
}


def _parse_ts(match: re.Match[str]) -> datetime | None:
    """解析行首时间；无时区标记按 UTC 处理。"""
    try:
        base = datetime.fromisoformat(f"{match.group('date')}T{match.group('time')}")
    except ValueError:
        return None
    tz = match.group("tz")
    if not tz:
        return base.replace(tzinfo=timezone.utc)
    if tz == "Z":
        return base.replace(tzinfo=timezone.utc)
    sign = 1 if tz[0] == "+" else -1
    digits = tz[1:].replace(":", "")
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
    return base.replace(tzinfo=timezone(sign * offset))


def parse_line(db_type: str, line: str, fallback_ts: datetime | None = None) -> dict[str, object]:
    """解析单行日志，返回 ts/level/error_code/source/message/raw。

    不使用 fallback_ts 填充 ts：调用方（采集服务）据此决定位点是否前进。
    """
    text = (line or "").rstrip("\r\n")
    ts: datetime | None = None
    rest = text
    match = _TS_RE.match(text)
    if match:
        ts = _parse_ts(match)
        if ts is not None:
            rest = text[match.end() :].lstrip(" ,")

    level = "UNKNOWN"
    level_match = _LEVEL_RE.search(rest[:_LEVEL_WINDOW])
    if level_match:
        level = level_match.group(1).upper()
        if level == "WARNING":
            level = "WARN"

    error_code: str | None = None
    for pattern in (_ORA_RE, _MY_RE, _SQLSTATE_RE, _SQLSERVER_CODE_RE):
        code_match = pattern.search(rest)
        if code_match:
            if pattern is _SQLSTATE_RE or pattern is _SQLSERVER_CODE_RE:
                error_code = code_match.group(1)
            else:
                error_code = code_match.group(0)
            break

    # Oracle alert 行通常不含 ERROR 字样，出现 ORA- 错误码即视为 ERROR
    if level == "UNKNOWN" and error_code and error_code.startswith("ORA-"):
        level = "ERROR"

    return {
        "ts": ts,
        "level": level,
        "error_code": error_code,
        "source": SOURCES.get(db_type, "log"),
        "message": rest or text,
        "raw": text,
    }
