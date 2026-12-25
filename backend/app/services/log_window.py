"""1.3 P5：AI 诊断关联日志的实时拉取与预处理（不落库）。

设计口径（PRD A2/A3）：
- 时段 = 本次诊断时间窗，复用采集器「最近 N 行」能力后按时间过滤；
- 解析 → 脱敏 → 指纹去重 → 错误优先抽样（最多 500 行）；
- 任何失败都返回结构化原因，不抛异常、不阻断诊断。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.collectors.base import classify_log_error
from app.services import log_parser, masking
from app.services.log_collector import line_fingerprint

logger = logging.getLogger(__name__)

SAMPLE_LIMIT = 500
SAMPLE_MESSAGE_CHARS = 400
SAMPLE_TOTAL_CHARS = 100000
ERROR_LEVELS = frozenset({"FATAL", "ERROR"})


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _failure(kind: str | None, message: str | None) -> dict[str, Any]:
    return {
        "ok": False,
        "error_kind": kind or "unknown",
        "error_message": (message or "日志拉取失败")[:500],
        "total": 0,
        "matched": 0,
        "levels": {},
        "top_codes": [],
        "samples": [],
    }


def _sample(matched_rows: list[dict[str, Any]], sample: int) -> list[dict[str, Any]]:
    """错误优先抽样：FATAL/ERROR 先入选，其余按时间倒序补足，最后按时间正序输出。"""
    errors = [row for row in matched_rows if row["level"] in ERROR_LEVELS]
    others = [row for row in matched_rows if row["level"] not in ERROR_LEVELS]
    errors.sort(key=lambda row: row["ts"], reverse=True)
    others.sort(key=lambda row: row["ts"], reverse=True)
    picked: list[dict[str, Any]] = []
    used = 0
    for row in [*errors, *others]:
        if len(picked) >= sample:
            break
        cost = len(row["message"]) + 80
        if picked and used + cost > SAMPLE_TOTAL_CHARS:
            break
        used += cost
        picked.append(row)
    picked.sort(key=lambda row: row["ts"])
    return picked


async def fetch_log_window(
    pool: Any,
    instance: dict[str, Any],
    collector: Any,
    *,
    start: datetime,
    end: datetime,
    max_lines: int = 10000,
    sample: int = SAMPLE_LIMIT,
) -> dict[str, Any]:
    """按时间窗实时拉取日志并预处理（不写 ``log_entries``）。"""
    instance_id = int(instance["id"])
    db_type = str(instance.get("db_type") or "")
    start_utc, end_utc = _utc(start), _utc(end)
    try:
        result = await collector.fetch_error_logs(max_lines)
    except Exception as exc:  # noqa: BLE001 - 拉取失败不阻断诊断
        kind, message = classify_log_error(db_type, exc)
        logger.warning("AI 诊断拉取日志失败 instance=%s(%s): %s", instance_id, kind, message)
        return _failure(kind, message)
    if not result.ok:
        logger.warning(
            "AI 诊断拉取日志失败 instance=%s(%s): %s",
            instance_id,
            result.error_kind,
            result.message,
        )
        return _failure(result.error_kind, result.message)

    lines = [line for line in (result.content or "").splitlines() if line.strip()]
    levels: dict[str, int] = {}
    codes: dict[str, int] = {}
    matched_rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines:
        try:
            parsed = log_parser.parse_line(db_type, line) or {}
        except Exception:  # noqa: BLE001 - 单行解析失败跳过，不影响整体
            continue
        raw_ts = parsed.get("ts")
        if not isinstance(raw_ts, datetime):
            continue
        ts = _utc(raw_ts)
        if ts < start_utc or ts > end_utc:
            continue
        try:
            message = masking.mask_text(str(parsed.get("message") or line))
        except Exception:  # noqa: BLE001
            message = line
        fingerprint = line_fingerprint(instance_id, ts, message)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        level = str(parsed.get("level") or "UNKNOWN")
        levels[level] = levels.get(level, 0) + 1
        code = parsed.get("error_code")
        if code:
            codes[str(code)] = codes.get(str(code), 0) + 1
        matched_rows.append(
            {
                "ts": ts,
                "level": level,
                "error_code": code,
                "message": message[:SAMPLE_MESSAGE_CHARS],
            }
        )

    top_codes = [
        {"code": code, "count": count}
        for code, count in sorted(codes.items(), key=lambda item: item[1], reverse=True)[:10]
    ]
    samples = _sample(matched_rows, sample)
    return {
        "ok": True,
        "error_kind": None,
        "error_message": None,
        "total": len(lines),
        "matched": len(matched_rows),
        "levels": levels,
        "top_codes": top_codes,
        "samples": [
            {
                "ts": row["ts"].isoformat(),
                "level": row["level"],
                "error_code": row["error_code"],
                "message": row["message"],
            }
            for row in samples
        ],
        "range": {"start": start_utc.isoformat(), "end": end_utc.isoformat()},
    }
