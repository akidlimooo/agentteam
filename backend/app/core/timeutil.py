"""时间工具：5 秒对齐、分桶。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def align_to_interval(ts: datetime, seconds: int) -> datetime:
    """向下对齐到 interval 的整数倍（基于 UTC 纪元秒）。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    epoch = int(ts.timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds, tz=timezone.utc)


def bucket_size_for_range(range_seconds: int, max_points: int = 500) -> int:
    """按时间范围选择合适的聚合桶大小，保证点数不超过 max_points。"""
    if range_seconds <= 0:
        return 5
    raw = range_seconds / max_points
    for candidate in (5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600, 10800, 21600):
        if candidate >= raw:
            return candidate
    return 86400


def parse_range(text_value: str) -> int:
    """支持 15m / 1h / 6h / 24h / 7d 形式的范围，返回秒数。"""
    value = text_value.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if not value or value[0] not in "0123456789":
        raise ValueError(f"非法时间范围: {text_value}")
    unit = value[-1]
    if unit in units:
        return int(float(value[:-1]) * units[unit])
    return int(float(value))


def iso(ts: datetime | None) -> str | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def minus(ts: datetime, seconds: int) -> datetime:
    return ts - timedelta(seconds=seconds)
