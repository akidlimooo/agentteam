"""AI 诊断接口。"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.deps import Account, current_admin, current_user, get_pool, get_settings_repo
from app.api.schemas import AiReportOut, AiReportRequest
from app.core.timeutil import iso
from app.services import ai_service
from app.services.ai_provider import ProviderError, build_provider
from app.services.config_repo import SettingsRepository
from app.services.report_naming import format_report_name, sanitize_instance_name

router = APIRouter(prefix="/api/ai", tags=["ai"])


def _base_display_name(row: dict) -> str:
    created = row.get("created_at")
    if created is None:
        return f"{sanitize_instance_name(row.get('instance_name'))}_报告{row['id']}"
    return format_report_name(row.get("instance_name"), created)


def _serialize(row: dict, display_name: str | None = None) -> AiReportOut:
    data = dict(row)
    data.pop("display_name", None)
    for key in ("start_ts", "end_ts", "created_at", "finished_at"):
        if data.get(key) is not None and not isinstance(data.get(key), str):
            data[key] = iso(data[key])
    data["display_name"] = display_name or _base_display_name(row)
    return AiReportOut(**data)


def _serialize_list(rows: list[dict]) -> list[AiReportOut]:
    """同一实例同一秒的多份报告按生成顺序追加 _2/_3，保证名称唯一。"""
    ordered = sorted(
        rows,
        key=lambda row: (
            row["created_at"].timestamp() if row.get("created_at") else 0.0,
            row["id"],
        ),
    )
    counters: dict[str, int] = {}
    names: dict[int, str] = {}
    for row in ordered:
        base = _base_display_name(row)
        counters[base] = counters.get(base, 0) + 1
        names[row["id"]] = base if counters[base] == 1 else f"{base}_{counters[base]}"
    return [_serialize(row, names[row["id"]]) for row in rows]


async def _detail_display_name(pool, row: dict) -> str:
    base = _base_display_name(row)
    created = row.get("created_at")
    if created is None:
        return base
    start = created.replace(microsecond=0)
    earlier = await pool.fetchval(
        "SELECT count(*) FROM ai_reports "
        "WHERE instance_id IS NOT DISTINCT FROM $1 "
        "AND created_at >= $2 AND created_at < $3 AND id < $4",
        row.get("instance_id"),
        start,
        start + timedelta(seconds=1),
        row["id"],
    )
    return base if not earlier else f"{base}_{int(earlier) + 1}"


@router.post("/reports", response_model=AiReportOut, status_code=status.HTTP_202_ACCEPTED)
async def create_report(
    payload: AiReportRequest,
    request: Request,
    pool=Depends(get_pool),
    settings_repo: SettingsRepository = Depends(get_settings_repo),
    _: str = Depends(current_user),
) -> AiReportOut:
    if payload.end <= payload.start:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="结束时间必须晚于开始时间")
    exists = await pool.fetchval("SELECT 1 FROM instances WHERE id = $1", payload.instance_id)
    if not exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    settings_map = await settings_repo.all()
    try:
        build_provider(settings_map)
    except ProviderError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    # 1.3：全局开关与本次勾选取「与」；全局关闭时即使勾选也不生效
    include_logs = bool(settings_map.get("ai_include_logs", False)) and payload.include_logs
    report_id = await ai_service.create_report(
        pool, payload.instance_id, payload.start, payload.end, include_logs=include_logs
    )
    request.app.state.ai_tasks = getattr(request.app.state, "ai_tasks", set())
    ai_service.schedule_diagnosis(
        request.app.state,
        report_id,
        payload.instance_id,
        payload.start,
        payload.end,
        include_logs=include_logs,
    )
    row = await ai_service.fetch_report(pool, report_id)
    assert row is not None
    return _serialize(row, await _detail_display_name(pool, row))


@router.get("/reports", response_model=list[AiReportOut])
async def list_reports(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    kind: str | None = Query(default=None, pattern="^(diagnosis|log_analysis)$"),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> list[AiReportOut]:
    rows = await ai_service.list_reports(pool, limit, offset, kind)
    return _serialize_list(rows)


@router.get("/reports/{report_id}", response_model=AiReportOut)
async def get_report(
    report_id: int,
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> AiReportOut:
    row = await ai_service.fetch_report(pool, report_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="报告不存在")
    return _serialize(row, await _detail_display_name(pool, row))


@router.delete(
    "/reports/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def delete_report(
    report_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    deleted = await pool.execute("DELETE FROM ai_reports WHERE id = $1", report_id)
    if deleted.split()[-1] == "0":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="报告不存在")


@router.post("/test-provider")
async def test_provider(
    settings_repo: SettingsRepository = Depends(get_settings_repo),
    _: str = Depends(current_user),
) -> dict[str, object]:
    settings_map = await settings_repo.all()
    try:
        provider = build_provider(settings_map, timeout=30.0)
        reply = await provider.test()
    except ProviderError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"连通性测试失败: {exc}"}
    return {"ok": True, "message": "连通成功", "provider": provider.name, "reply": reply[:200]}
