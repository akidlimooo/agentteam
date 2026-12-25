"""1.2 T2：通用分区基础设施（按天 RANGE 分区）。

只服务本迭代需要分区的两张表：会话快照明细与日志条目。表名走白名单，
分区名按 ``{table}_pYYYYMMDD`` 规范生成，避免拼接任意 SQL。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

# 允许分区的表（白名单）：新增表必须显式登记
ALLOWED_TABLES = frozenset({"session_snapshots", "log_entries"})

_PARTITION_RE = re.compile(r"^(?P<table>[a-z_][a-z0-9_]*)_p(?P<ymd>\d{8})$")
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _check_table(table: str) -> None:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"不允许操作的分区表: {table!r}")


def partition_name(table: str, day: date) -> str:
    """分区名规范：{table}_pYYYYMMDD。"""
    _check_table(table)
    return f"{table}_p{day.strftime('%Y%m%d')}"


def partition_day(name: str) -> date | None:
    """从分区名解析出所属日期；不符合规范返回 None。"""
    match = _PARTITION_RE.match(name)
    if not match:
        return None
    raw = match.group("ymd")
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
    except ValueError:
        return None


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _create_partition_sql(table: str, day: date) -> tuple[str, str]:
    name = partition_name(table, day)
    start = _day_start(day)
    end = start + timedelta(days=1)
    sql = (
        f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF {table} "
        f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
    )
    return name, sql


async def ensure_daily_partitions(
    pool: Any,
    table: str,
    *,
    days_ahead: int = 1,
    now: datetime | None = None,
) -> list[str]:
    """确保「当天 + 未来 days_ahead 天」的日分区存在（幂等）。"""
    _check_table(table)
    base = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    created: list[str] = []
    for offset in range(0, max(0, int(days_ahead)) + 1):
        name, sql = _create_partition_sql(table, base + timedelta(days=offset))
        await pool.execute(sql)
        created.append(name)
    return created


async def ensure_partitions_for_range(
    pool: Any,
    table: str,
    start: datetime,
    end: datetime,
    *,
    max_days: int = 400,
) -> list[str]:
    """按写入数据的实际时间范围补建分区（历史恢复等场景）；未分区表直接跳过。"""
    _check_table(table)
    if not await is_partitioned(pool, table):
        return []
    start_day = start.astimezone(timezone.utc).date()
    end_day = end.astimezone(timezone.utc).date()
    span = (end_day - start_day).days + 1
    if span > max_days:
        raise ValueError(f"分区跨度 {span} 天超过上限 {max_days}")
    created: list[str] = []
    day = start_day
    while day <= end_day:
        name, sql = _create_partition_sql(table, day)
        await pool.execute(sql)
        created.append(name)
        day += timedelta(days=1)
    return created


async def ensure_partitions_for_days(
    pool: Any, table: str, days: Iterable[date]
) -> list[str]:
    """按给定日期集合补建日分区（去重排序、幂等）；未分区表直接跳过。

    与 ``ensure_partitions_for_range`` 的区别：调用方已经知道数据落在哪些天
    （如一批日志行），只补建这些天，避免按首尾跨度创建大量用不到的分区。
    """
    _check_table(table)
    unique_days = sorted(set(days))
    if not unique_days:
        return []
    if not await is_partitioned(pool, table):
        return []
    created: list[str] = []
    for day in unique_days:
        name, sql = _create_partition_sql(table, day)
        await pool.execute(sql)
        created.append(name)
    return created


async def is_partitioned(pool: Any, table: str) -> bool:
    """判断表是否为分区父表（未迁移的存量库返回 False）。"""
    _check_table(table)
    value = await pool.fetchval(
        "SELECT 1 FROM pg_partitioned_table pt JOIN pg_class c ON c.oid = pt.partrelid "
        "WHERE c.relname = $1 AND c.relkind = 'p'",
        table,
    )
    return value is not None


async def ensure_table_partitions(
    pool: Any, table: str, *, days_ahead: int = 1, now: datetime | None = None
) -> list[str]:
    """仅在表已分区时补建日分区；存量未迁移库安全返回空列表。"""
    if not await is_partitioned(pool, table):
        # 1.4.1：存量库（1.1 及更早创建）的普通表不会被自动改造成分区表，
        # 单表上亿行时会话/日志页会 30s 查询超时。这里显式告警，便于运维按
        # docs/sql/rebuild_session_snapshots_partitioned.sql 手工重建。
        logger.warning(
            "表 %s 不是分区表（存量库未迁移），大数据量下查询可能超时；"
            "请按 docs/sql/rebuild_session_snapshots_partitioned.sql 重建为分区表",
            table,
        )
        return []
    return await ensure_daily_partitions(pool, table, days_ahead=days_ahead, now=now)


async def list_partitions(pool: Any, table: str) -> list[dict[str, Any]]:
    """列出分区名、占用字节与分区边界表达式。"""
    _check_table(table)
    rows = await pool.fetch(
        """
        SELECT c.relname AS name,
               pg_total_relation_size(c.oid) AS size_bytes,
               pg_get_expr(c.relpartbound, c.oid) AS bound
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = $1
        ORDER BY c.relname
        """,
        table,
    )
    return [
        {
            "name": row["name"],
            "size_bytes": int(row["size_bytes"] or 0),
            "bound": row["bound"],
        }
        for row in rows
    ]


async def expired_partitions(pool: Any, table: str, cutoff: datetime) -> list[str]:
    """返回已被 cutoff 完全覆盖（可整段删除）的分区名。"""
    cutoff_day = cutoff.astimezone(timezone.utc).date()
    expired: list[str] = []
    for item in await list_partitions(pool, table):
        day = partition_day(item["name"])
        if day is None:
            continue
        # 分区覆盖 [day, day+1)；day+1 <= cutoff 时该分区所有行都早于 cutoff
        if day + timedelta(days=1) <= cutoff_day:
            expired.append(item["name"])
    return expired


async def drop_partitions(
    pool: Any, names: list[str], *, dry_run: bool = False
) -> dict[str, str]:
    """逐个删除分区；单个失败只记录，不影响其余分区。"""
    result: dict[str, str] = {}
    for name in names:
        if not _IDENT_RE.match(name) or partition_day(name) is None:
            result[name] = "error: 非法分区名"
            continue
        if dry_run:
            result[name] = "dry_run"
            continue
        try:
            await pool.execute(f"DROP TABLE IF EXISTS {name}")
            result[name] = "dropped"
        except Exception as exc:  # noqa: BLE001 - 单分区失败不拖垮清理任务
            logger.warning("分区删除失败 name=%s error=%s", name, exc)
            result[name] = f"error: {exc}"
    return result
