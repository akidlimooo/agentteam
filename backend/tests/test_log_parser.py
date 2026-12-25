"""1.2 T5：日志行解析与脱敏。"""

from __future__ import annotations

from datetime import datetime, timezone

from app.services import log_parser, masking

ORACLE_LINE = (
    "2026-12-21 10:00:00.123 +08:00 ORA-00600: internal error code, "
    "arguments: [kdsgrp1], [], [], [], [], [], [], []"
)
PG_LINE = (
    '2026-12-21 10:00:01.456 CST [1234] ERROR:  duplicate key value violates '
    "unique constraint \"users_pkey\" SQL state: 23505"
)
MYSQL_LINE = (
    "2026-12-21T10:00:02.123456+08:00 0 [ERROR] [MY-012345] [InnoDB] 表空间损坏"
)
SQLSERVER_LINE = (
    "2026-12-21 10:00:03.12 spid51  Error: 1205, Severity: 13, State: 51. 死锁"
)


def test_parse_oracle_alert_line():
    parsed = log_parser.parse_line("oracle", ORACLE_LINE, datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert parsed["level"] == "ERROR"
    assert parsed["error_code"] == "ORA-00600"
    assert parsed["source"] == "alert"
    assert parsed["ts"] is not None and parsed["ts"].month == 12
    assert "ORA-00600" in parsed["message"]


def test_parse_postgres_line_with_sqlstate():
    parsed = log_parser.parse_line("postgresql", PG_LINE, datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert parsed["level"] == "ERROR"
    assert parsed["error_code"] == "23505"
    assert parsed["ts"] is not None
    assert "duplicate key" in parsed["message"]


def test_parse_mysql_line():
    parsed = log_parser.parse_line("mysql", MYSQL_LINE, datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert parsed["level"] == "ERROR"
    assert parsed["error_code"] == "MY-012345"
    assert parsed["ts"] is not None


def test_parse_sqlserver_line():
    parsed = log_parser.parse_line(
        "sqlserver", SQLSERVER_LINE, datetime(2026, 1, 1, tzinfo=timezone.utc)
    )

    assert parsed["level"] == "ERROR"
    assert parsed["error_code"] == "1205"
    assert parsed["ts"] is not None


def test_level_not_taken_from_message_body():
    """正文里出现 error 字样不应把 LOG 行误判为 ERROR（影响级别筛选）。"""
    line = (
        "2026-12-21 10:00:01.456 CST [1234] LOG:  statement: "
        "select msg from t where body = 'ERROR'"
    )

    parsed = log_parser.parse_line("postgresql", line)

    assert parsed["level"] == "UNKNOWN"


def test_unknown_format_keeps_raw():
    line = "some random alert text without structure"
    fallback = datetime(2026, 1, 1, tzinfo=timezone.utc)

    parsed = log_parser.parse_line("oracle", line, fallback)

    assert parsed["level"] == "UNKNOWN"
    assert parsed["error_code"] is None
    assert parsed["ts"] is None
    assert parsed["raw"] == line
    assert parsed["message"] == line


def test_mask_ips_and_users():
    text = "connect from 10.20.30.40 user=scott USER: SYSTEM ORA-00600 alive"

    masked = masking.mask_text(text)

    assert "10.20.30.40" not in masked
    assert "x.x.x.x" in masked
    assert "scott" not in masked
    assert "SYSTEM" not in masked
    # 错误码必须保留，便于排查
    assert "ORA-00600" in masked


# ---- 1.3 P1：解析/脱敏边界（脏行不能抛异常，也不能把超大行原样入库） ----
def test_parse_line_handles_empty_and_huge_line():
    """空行与 10 万字符超长行都不能抛异常（生产采集 500 的候选路径之一）。"""
    empty = log_parser.parse_line("postgresql", "")
    assert empty["level"] == "UNKNOWN" and empty["ts"] is None

    huge = "2026-12-21 10:00:01.456 CST [1] ERROR: " + "x" * 100_000
    parsed = log_parser.parse_line("postgresql", huge)

    assert parsed["level"] == "ERROR"
    assert parsed["ts"] is not None
    assert len(parsed["raw"]) == len(huge)


def test_mask_text_truncates_huge_and_keeps_error_code():
    """脱敏对超长文本按上限截断，且保留错误码。"""
    text = "ORA-00600 " + "y" * 50_000

    masked = masking.mask_text(text)

    assert "ORA-00600" in masked
    assert masked.endswith("[已截断]")
    assert len(masked) < len(text)


def test_parse_line_handles_invalid_timestamp_text():
    """行首形似时间但非法（13 月）时不抛异常，原文保留。"""
    parsed = log_parser.parse_line("oracle", "2026-13-45 99:99:99 ORA-00600 bad")

    assert parsed["level"] == "ERROR"
    assert parsed["error_code"] == "ORA-00600"
