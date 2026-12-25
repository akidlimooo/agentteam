"""日志采集与查看接口。

采集为手动触发（仅管理员），查看对登录用户开放。
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.deps import (
    Account,
    current_admin,
    current_user,
    get_instance_repo,
    get_pool,
    get_settings_repo,
)
from app.api.schemas import (
    AiReportOut,
    LogCollectDeleteOut,
    LogCollectOut,
    LogCollectRunOut,
    LogCollectSettingsIn,
    LogCollectSettingsOut,
    LogDetailOut,
)
from app.collectors.base import (
    LOG_MAX_LINES,
    InstanceConn,
    classify_log_error,
    sanitize_log_text,
)
from app.collectors.registry import build_collector
from app.core.timeutil import iso
from app.services import ai_service, log_collector
from app.services.ai_provider import ProviderError, build_provider
from app.services.config_repo import InstanceRepository, SettingsRepository

router = APIRouter(tags=["logs"])

logger = logging.getLogger(__name__)

# 1.2：检索支持的级别（TRACE 等噪声级别不接受筛选，未过滤时仍可返回）
LOG_SEARCH_LEVELS = frozenset({"INFO", "NOTICE", "WARN", "ERROR", "FATAL", "DEBUG", "UNKNOWN"})

# 1.4.1：日志采集预算拆分为「建连」与「单条 SQL」
# - 建连：Oracle thick 模式首次建连（装载 OCI、建立会话）常需数秒，不能再按 5s 兜底；
# - 查询：ADR 告警日志（v$diag_alert_ext）要扫 ADR 目录，30s 与「大日志量读取预算」对齐。
LOG_CONNECT_TIMEOUT_S = 10.0
LOG_QUERY_TIMEOUT_S = 30.0


def _encode_cursor(ts: datetime, row_id: int) -> str:
    raw = f"{ts.astimezone(timezone.utc).isoformat()}|{row_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_part, id_part = raw.split("|", 1)
        return datetime.fromisoformat(ts_part), int(id_part)
    except Exception as exc:  # noqa: BLE001 - 非法游标统一按 422 处理
        raise HTTPException(status_code=422, detail="非法的翻页游标") from exc


def _serialize(
    row: Any, include_content: bool = False, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": int(row["id"]),
        "instance_id": int(row["instance_id"]),
        "instance_name": row["instance_name"] if "instance_name" in row else None,
        "db_type": row["db_type"] if "db_type" in row else None,
        "status": row["status"],
        "lines": int(row["lines"] or 0),
        "error_kind": row["error_kind"],
        "error_message": row["error_message"],
        "created_at": row["created_at"],
    }
    if include_content:
        payload["content"] = row["content"] or ""
    if extra:
        payload.update(extra)
    return payload


@router.post(
    "/api/instances/{instance_id}/logs/collect",
    response_model=LogCollectOut,
    status_code=status.HTTP_201_CREATED,
)
async def collect_logs(
    instance_id: int,
    max_lines: int | None = Query(default=None, ge=1, le=LOG_MAX_LINES),
    repo: InstanceRepository = Depends(get_instance_repo),
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> LogCollectOut:
    instance = await repo.get_instance(instance_id)
    if instance is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    if not instance.enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="实例已停用，无法采集日志")

    # 1.3：采集链路上任何失败都返回 2xx + 结构化失败，绝不出现「服务器内部错误」
    try:
        collector = build_collector(
            instance.db_type,
            InstanceConn(
                host=instance.host,
                port=instance.port,
                database=instance.database_name,
                username=instance.username,
                password=instance.password,
            ),
            timeout_s=LOG_CONNECT_TIMEOUT_S,
            query_timeout_s=LOG_QUERY_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 - 构造失败（类型不支持/凭据异常）转可读失败
        logger.warning(
            "实例 %s 构造采集器失败(%s): %s", instance_id, type(exc).__name__, exc
        )
        result = log_collector.build_failure_result(
            "config", f"构造采集器失败（{type(exc).__name__}）：{exc}"
        )
    else:
        try:
            result = await log_collector.collect_instance(
                pool,
                {"id": instance_id, "db_type": instance.db_type},
                collector,
                max_lines=max_lines,
            )
        except Exception as exc:  # noqa: BLE001 - 未预期异常按分类转可读失败
            kind, message = classify_log_error(instance.db_type, exc)
            logger.warning(
                "实例 %s 采集异常(%s): %s", instance_id, type(exc).__name__, exc
            )
            result = log_collector.build_failure_result(kind, message)

    content = sanitize_log_text(result.get("content") or "")
    # 1.4：采集记录已由服务层先落库（running → done/failed），这里只做兜底与序列化
    collect_id = result.get("collect_id")
    row = None
    if collect_id is not None:
        row = await pool.fetchrow(
            "SELECT * FROM log_collects WHERE id = $1", collect_id
        )
    if row is None:
        # 兜底路径（构造采集器失败等尚未落库的失败）补一条失败记录
        try:
            row = await pool.fetchrow(
                """
                INSERT INTO log_collects (instance_id, status, lines, content, error_kind, error_message)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *
                """,
                instance_id,
                result["status"],
                result["fetched"],
                content,
                result["error_kind"],
                result["error_message"],
            )
        except Exception as exc:  # noqa: BLE001 - 采集记录写入失败也不返回 500
            logger.exception("实例 %s 采集记录写入失败: %s", instance_id, exc)
            return LogCollectOut(
                id=0,
                instance_id=instance_id,
                instance_name=instance.name,
                db_type=instance.db_type,
                status="failed",
                lines=0,
                error_kind="storage",
                error_message=f"采集记录写入失败（{type(exc).__name__}）：{exc}"[:500],
                created_at=datetime.now(timezone.utc),
            )
    data = dict(row)
    data["instance_name"] = instance.name
    data["db_type"] = instance.db_type
    return LogCollectOut(**_serialize(data))


@router.get("/api/instances/{instance_id}/logs", response_model=list[LogCollectOut])
async def list_logs(
    instance_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> list[LogCollectOut]:
    # 1.4：实例不存在返回 404（与 settings / 结构化检索接口保持一致，避免空数组误导）
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", instance_id)
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    rows = await pool.fetch(
        """
        SELECT lc.*, i.name AS instance_name, i.db_type
        FROM log_collects lc
        JOIN instances i ON i.id = lc.instance_id
        WHERE lc.instance_id = $1
        ORDER BY lc.created_at DESC, lc.id DESC
        LIMIT $2
        """,
        instance_id,
        limit,
    )
    return [LogCollectOut(**_serialize(dict(row))) for row in rows]


@router.delete(
    "/api/instances/{instance_id}/logs/{collect_id}",
    response_model=LogCollectDeleteOut,
)
async def delete_log_collect(
    instance_id: int,
    collect_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> LogCollectDeleteOut:
    """删除一条采集记录，并联动删除该批次入库的结构化日志（仅管理员）。

    老记录（1.4 之前采集，日志行无批次归属）只删记录本身；
    删除不影响 `log_collect_state` 的增量位点。
    """
    exists = await pool.fetchval(
        "SELECT 1 FROM log_collects WHERE id = $1 AND instance_id = $2",
        collect_id,
        instance_id,
    )
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="采集记录不存在")
    deleted = await pool.execute(
        "DELETE FROM log_entries WHERE instance_id = $1 AND log_collect_id = $2",
        instance_id,
        collect_id,
    )
    deleted_entries = int(str(deleted).split()[-1]) if deleted else 0
    await pool.execute("DELETE FROM log_collects WHERE id = $1", collect_id)
    return LogCollectDeleteOut(
        id=collect_id,
        deleted_entries=deleted_entries,
        had_entries=deleted_entries > 0,
    )


@router.get("/api/logs")
async def search_logs(
    instance_id: int,
    start: datetime | None = None,
    end: datetime | None = None,
    level: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, Any]:
    """日志结构化检索：时间窗 + 实例 + 级别 + 关键词，keyset 分页。"""
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", instance_id)
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    end_ts = end or datetime.now(timezone.utc)
    start_ts = start or (end_ts - timedelta(hours=24))
    if start_ts > end_ts:
        raise HTTPException(status_code=422, detail="开始时间不能晚于结束时间")
    if level is not None:
        level = level.upper()
        if level not in LOG_SEARCH_LEVELS:
            raise HTTPException(status_code=422, detail="不支持的日志级别")

    conditions = ["instance_id = $1", "ts >= $2", "ts <= $3"]
    args: list[Any] = [instance_id, start_ts, end_ts]
    if level:
        args.append(level)
        conditions.append(f"level = ${len(args)}")
    if q:
        args.append(f"%{q}%")
        conditions.append(f"(message ILIKE ${len(args)} OR error_code ILIKE ${len(args)})")

    total_estimate = int(
        await pool.fetchval(
            f"SELECT count(*) FROM log_entries WHERE {' AND '.join(conditions)}", *args
        )
    )

    page_conditions = list(conditions)
    page_args = list(args)
    if cursor:
        cursor_ts, cursor_id = _decode_cursor(cursor)
        page_args.extend([cursor_ts, cursor_id])
        page_conditions.append(f"(ts, id) < (${len(page_args) - 1}, ${len(page_args)})")

    page_args.append(limit + 1)
    rows = await pool.fetch(
        "SELECT id, instance_id, ts, level, error_code, source, message FROM log_entries "
        f"WHERE {' AND '.join(page_conditions)} "
        f"ORDER BY ts DESC, id DESC LIMIT ${len(page_args)}",
        *page_args,
    )
    items = [
        {
            "id": int(row["id"]),
            "instance_id": int(row["instance_id"]),
            "ts": iso(row["ts"]),
            "level": row["level"],
            "error_code": row["error_code"],
            "source": row["source"],
            "message": row["message"],
        }
        for row in rows[:limit]
    ]
    next_cursor = None
    if len(rows) > limit and items:
        next_cursor = _encode_cursor(rows[limit - 1]["ts"], int(rows[limit - 1]["id"]))
    return {"items": items, "next_cursor": next_cursor, "total_estimate": total_estimate}


@router.get(
    "/api/instances/{instance_id}/logs/settings",
    response_model=LogCollectSettingsOut,
)
async def get_log_settings(
    instance_id: int,
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> LogCollectSettingsOut:
    """实例级日志采集配置与最近一次采集结果（未配置时按默认关闭返回）。"""
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", instance_id)
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    state = await pool.fetchrow(
        "SELECT enabled, interval_seconds, last_collected_at "
        "FROM log_collect_state WHERE instance_id = $1",
        instance_id,
    )
    run = await pool.fetchrow(
        "SELECT status, lines, error_kind, error_message, started_at, finished_at "
        "FROM log_collect_runs WHERE instance_id = $1 ORDER BY id DESC LIMIT 1",
        instance_id,
    )
    config = await log_collector.load_filter_config(pool, instance_id)
    return LogCollectSettingsOut(
        instance_id=instance_id,
        enabled=bool(state["enabled"]),
        interval_seconds=int(state["interval_seconds"]),
        last_collected_at=state["last_collected_at"],
        last_run=LogCollectRunOut(**dict(run)) if run else None,
        filter_lines=config["lines"],
    )


@router.put(
    "/api/instances/{instance_id}/logs/settings",
    response_model=LogCollectSettingsOut,
)
async def update_log_settings(
    instance_id: int,
    payload: LogCollectSettingsIn,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> LogCollectSettingsOut:
    """管理员开启/关闭自动采集、设置采集间隔与采集行数（500/1000/5000）。"""
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", instance_id)
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    await pool.execute(
        "UPDATE log_collect_state SET enabled = COALESCE($2, enabled), "
        "interval_seconds = COALESCE($3, interval_seconds), updated_at = now() "
        "WHERE instance_id = $1",
        instance_id,
        payload.enabled,
        payload.interval_seconds,
    )
    if payload.filter_lines is not None:
        await log_collector.save_filter_config(
            pool, instance_id, lines=payload.filter_lines
        )
    return await get_log_settings(instance_id, pool=pool, _="")


@router.post(
    "/api/instances/{instance_id}/logs/settings/reset",
    response_model=LogCollectSettingsOut,
)
async def reset_log_settings(
    instance_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> LogCollectSettingsOut:
    """恢复默认筛选：采集行数回到 500。"""
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", instance_id)
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    await log_collector.reset_filter_config(pool, instance_id)
    return await get_log_settings(instance_id, pool=pool, _="")


@router.get("/api/logs/{collect_id}", response_model=LogDetailOut)
async def get_log_detail(
    collect_id: int,
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> LogDetailOut:
    row = await pool.fetchrow(
        """
        SELECT lc.*, i.name AS instance_name, i.db_type
        FROM log_collects lc
        JOIN instances i ON i.id = lc.instance_id
        WHERE lc.id = $1
        """,
        collect_id,
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="日志记录不存在")
    return LogDetailOut(**_serialize(dict(row), include_content=True))


@router.post(
    "/api/logs/{collect_id}/analyze",
    response_model=AiReportOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def analyze_log(
    collect_id: int,
    request: Request,
    pool=Depends(get_pool),
    settings_repo: SettingsRepository = Depends(get_settings_repo),
    _: str = Depends(current_user),
) -> AiReportOut:
    """发起 AI 日志分析；管理员与只读用户均可发起，报告仍归平台统一管理。"""
    row = await pool.fetchrow(
        "SELECT id, status FROM log_collects WHERE id = $1", collect_id
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="日志记录不存在")
    if row["status"] != "done":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该次采集失败，没有可分析的日志内容",
        )
    settings_map = await settings_repo.all()
    try:
        build_provider(settings_map)
    except ProviderError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    report_id = await ai_service.create_log_report(pool, collect_id)
    request.app.state.ai_tasks = getattr(request.app.state, "ai_tasks", set())
    ai_service.schedule_log_analysis(request.app.state, report_id, collect_id)
    report = await ai_service.fetch_report(pool, report_id)
    assert report is not None
    data = dict(report)
    for key in ("start_ts", "end_ts", "created_at", "finished_at"):
        if data.get(key) is not None:
            data[key] = iso(data[key])
    return AiReportOut(**data)
