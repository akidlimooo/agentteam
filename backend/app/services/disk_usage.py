"""1.1：磁盘占用分项采集（数据库表 + 备份目录 + 服务器磁盘 + 行数）。

设计约束（见 PRD1.1 B2/B3/B5/B6）：
- 四个分项并行采集，任一子项失败只影响该子项，接口整体不失败；
- 备份目录遍历在线程中执行并设置超时，不阻塞事件循环，不跟随符号链接；
- 行数统计先用精确 `count(*)`，超时或失败时降级为 `pg_class.reltuples` 估算并标注；
- 每个分项统一返回 `status`（ok/missing/degraded/error）与 `error` 文案。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

from app.services import retention

STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_DEGRADED = "degraded"
STATUS_ERROR = "error"

# 备份目录遍历默认超时（秒）
BACKUP_SCAN_TIMEOUT_S = 3.0
# 精确行数统计预算（秒）：超过即降级，不做「调大超时」
ROW_COUNT_TIMEOUT_S = 2.0
# 估算查询预算（秒）
ESTIMATE_TIMEOUT_S = 1.0

# 通过模块属性调用，便于测试替换文件系统访问
_scandir = os.scandir
_disk_usage = shutil.disk_usage


def _dir_usage_sync(path: Path) -> tuple[int, int]:
    """同步遍历目录，返回（总字节数, 文件数）；跳过符号链接，避免环路与越界。"""
    total = 0
    files = 0
    stack = [path]
    while stack:
        current = stack.pop()
        with _scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    files += 1
                    total += entry.stat(follow_symlinks=False).st_size
    return total, files


async def backup_dir_usage(
    path: str | Path, timeout_s: float = BACKUP_SCAN_TIMEOUT_S
) -> dict[str, Any]:
    """备份目录占用；目录不存在按「未配置」处理，读取失败按 error 返回。"""
    target = Path(path)
    base: dict[str, Any] = {"path": str(target), "size_bytes": 0, "files": 0}
    if not target.exists():
        return {**base, "status": STATUS_MISSING, "error": None}
    if not target.is_dir():
        return {**base, "status": STATUS_ERROR, "error": "备份路径不是目录"}
    try:
        size, files = await asyncio.wait_for(
            asyncio.to_thread(_dir_usage_sync, target), timeout_s
        )
    except asyncio.TimeoutError:
        return {
            **base,
            "status": STATUS_ERROR,
            "error": f"备份目录统计超时（>{timeout_s:g}s）",
        }
    except Exception as exc:  # noqa: BLE001 - 分项失败不影响整块
        return {**base, "status": STATUS_ERROR, "error": f"备份目录统计失败：{exc}"}
    return {
        **base,
        "size_bytes": int(size),
        "files": int(files),
        "status": STATUS_OK,
        "error": None,
    }


async def server_disk_usage(path: str | Path) -> dict[str, Any]:
    """服务器磁盘总量/已用/剩余；取不到时返回 error，不抛异常。"""
    target = Path(path)
    base: dict[str, Any] = {
        "path": str(target),
        "total_bytes": 0,
        "used_bytes": 0,
        "free_bytes": 0,
    }
    try:
        usage = await asyncio.to_thread(_disk_usage, str(target))
    except Exception as exc:  # noqa: BLE001 - 分项失败不影响整块
        return {**base, "status": STATUS_ERROR, "error": f"磁盘容量获取失败：{exc}"}
    return {
        **base,
        "total_bytes": int(usage.total),
        "used_bytes": int(usage.used),
        "free_bytes": int(usage.free),
        "status": STATUS_OK,
        "error": None,
    }


async def _exact_counts(pool) -> dict[str, int]:
    return await retention.counts(pool)


async def _estimated_counts(pool) -> dict[str, int]:
    rows = await pool.fetch(
        """
        SELECT relname, GREATEST(reltuples, 0)::bigint AS rows
        FROM pg_catalog.pg_class
        WHERE relkind IN ('r', 'p') AND pg_table_is_visible(oid)
          AND relname = ANY($1::text[])
        """,
        list(retention.COUNT_TABLES),
    )
    found = {row["relname"]: int(row["rows"]) for row in rows}
    return {name: found.get(name, 0) for name in retention.COUNT_TABLES}


async def row_counts(
    pool, timeout_s: float = ROW_COUNT_TIMEOUT_S
) -> dict[str, Any]:
    """行数统计：精确优先，超时/失败降级为估算，两条路都失败则标记 error。"""
    try:
        counts = await asyncio.wait_for(_exact_counts(pool), timeout_s)
    except Exception as exc:  # noqa: BLE001 - 降级而不是整体失败
        try:
            estimates = await asyncio.wait_for(_estimated_counts(pool), ESTIMATE_TIMEOUT_S)
        except Exception as exc2:  # noqa: BLE001 - 估算也失败时只标记该项
            return {
                "status": STATUS_ERROR,
                "estimated": False,
                "row_counts": {},
                "error": f"行数统计失败：{exc}；估算失败：{exc2}",
            }
        return {
            "status": STATUS_DEGRADED,
            "estimated": True,
            "row_counts": estimates,
            "error": f"精确行数统计失败，已使用估算值：{exc}",
        }
    return {"status": STATUS_OK, "estimated": False, "row_counts": counts, "error": None}


def _check(status: str, error: str | None) -> dict[str, Any]:
    return {"status": status, "error": error}


async def collect_storage(
    pool,
    *,
    backup_path: str | Path,
    disk_path: str | Path,
    counts_timeout_s: float = ROW_COUNT_TIMEOUT_S,
) -> dict[str, Any]:
    """并行采集四个分项，任一失败只降级该项，整体始终返回结构完整的字典。"""
    database, backup, disk, counts, parts = await asyncio.gather(
        retention.storage_usage(pool),
        backup_dir_usage(backup_path),
        server_disk_usage(disk_path),
        row_counts(pool, counts_timeout_s),
        retention.partition_usage(pool),
        return_exceptions=True,
    )

    if isinstance(database, BaseException):
        database_payload: dict[str, Any] = {"database_size_bytes": 0, "tables": []}
        database_check = _check(STATUS_ERROR, f"数据库占用统计失败：{database}")
    else:
        database_payload = {
            "database_size_bytes": int(database.get("database_size_bytes") or 0),
            "tables": database.get("tables") or [],
        }
        database_check = _check(STATUS_OK, None)

    if isinstance(backup, BaseException):
        backup = {
            "path": str(backup_path),
            "size_bytes": 0,
            "files": 0,
            "status": STATUS_ERROR,
            "error": f"备份目录统计失败：{backup}",
        }
    if isinstance(disk, BaseException):
        disk = {
            "path": str(disk_path),
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "status": STATUS_ERROR,
            "error": f"磁盘容量获取失败：{disk}",
        }
    if isinstance(counts, BaseException):
        counts = {
            "status": STATUS_ERROR,
            "estimated": False,
            "row_counts": {},
            "error": f"行数统计失败：{counts}",
        }

    if isinstance(parts, BaseException):
        parts_payload: dict[str, Any] = {
            "table": "session_snapshots",
            "partitioned": False,
            "items": [],
            "total_bytes": 0,
            "latest_day_bytes": 0,
            "status": STATUS_ERROR,
            "error": f"分区占用统计失败：{parts}",
        }
        parts_check = _check(STATUS_ERROR, parts_payload["error"])
    else:
        parts_payload = {
            "table": parts["table"],
            "partitioned": bool(parts["partitioned"]),
            "items": parts["items"],
            "total_bytes": int(parts["total_bytes"]),
            "latest_day_bytes": int(parts["latest_day_bytes"]),
            "status": STATUS_OK,
            "error": None,
        }
        parts_check = _check(STATUS_OK, None)

    # 可保留天数：按最近一天分区大小估算日增，结合磁盘剩余空间推算
    retain_days: int | None = None
    daily_growth = int(parts_payload["latest_day_bytes"])
    if daily_growth > 0 and disk.get("status") == STATUS_OK:
        capacity = int(disk.get("free_bytes") or 0) + int(parts_payload["total_bytes"])
        retain_days = max(0, capacity // daily_growth)

    return {
        "database_size_bytes": database_payload["database_size_bytes"],
        "tables": database_payload["tables"],
        "row_counts": counts["row_counts"],
        "backup": backup,
        "disk": disk,
        "partitions": parts_payload,
        "retain_days_estimate": retain_days,
        "checks": {
            "database": database_check,
            "backup": _check(backup["status"], backup["error"]),
            "disk": _check(disk["status"], disk["error"]),
            "row_counts": {
                "status": counts["status"],
                "error": counts["error"],
                "estimated": counts["estimated"],
            },
            "partitions": parts_check,
        },
    }
