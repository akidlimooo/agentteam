"""日志采集与查看接口。

采集为手动触发（仅管理员），查看对登录用户开放。
"""

from __future__ import annotations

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
from app.api.schemas import AiReportOut, LogCollectOut, LogDetailOut
from app.collectors.base import LOG_DEFAULT_LINES, LOG_MAX_LINES, InstanceConn
from app.collectors.registry import build_collector
from app.core.timeutil import iso
from app.services import ai_service
from app.services.ai_provider import ProviderError, build_provider
from app.services.config_repo import InstanceRepository, SettingsRepository

router = APIRouter(tags=["logs"])


def _serialize(row: Any, include_content: bool = False) -> dict[str, Any]:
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
    return payload


@router.post(
    "/api/instances/{instance_id}/logs/collect",
    response_model=LogCollectOut,
    status_code=status.HTTP_201_CREATED,
)
async def collect_logs(
    instance_id: int,
    max_lines: int = Query(default=LOG_DEFAULT_LINES, ge=1, le=LOG_MAX_LINES),
    repo: InstanceRepository = Depends(get_instance_repo),
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> LogCollectOut:
    instance = await repo.get_instance(instance_id)
    if instance is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    if not instance.enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="实例已停用，无法采集日志")

    collector = build_collector(
        instance.db_type,
        InstanceConn(
            host=instance.host,
            port=instance.port,
            database=instance.database_name,
            username=instance.username,
            password=instance.password,
        ),
        timeout_s=5.0,
    )
    result = await collector.fetch_error_logs(max_lines)

    row = await pool.fetchrow(
        """
        INSERT INTO log_collects (instance_id, status, lines, content, error_kind, error_message)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING *
        """,
        instance_id,
        "done" if result.ok else "failed",
        result.lines,
        result.content,
        result.error_kind,
        None if result.ok else result.message,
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
    rows = await pool.fetch(
        """
        SELECT lc.*, i.name AS instance_name, i.db_type
        FROM log_collects lc
        JOIN instances i ON i.id = lc.instance_id
        WHERE lc.instance_id = $1
        ORDER BY lc.created_at DESC
        LIMIT $2
        """,
        instance_id,
        limit,
    )
    return [LogCollectOut(**_serialize(dict(row))) for row in rows]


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
