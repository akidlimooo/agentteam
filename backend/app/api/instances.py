"""实例接入与管理接口。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    Account,
    current_admin,
    current_user,
    get_cipher,
    get_instance_repo,
    get_pool,
    get_scheduler,
    get_settings,
)
from app.api.schemas import (
    ConnectionTestRequest,
    ConnectionTestResponse,
    EnableRequest,
    InstanceCreate,
    InstanceOut,
    InstanceUpdate,
)
from app.collectors.base import InstanceConn
from app.collectors.registry import build_collector
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.timeutil import iso
from app.services import analytics
from app.services.config_repo import InstanceRepository, serialize_instance

router = APIRouter(prefix="/api/instances", tags=["instances"])


async def _run_connection_test(
    db_type: str, conn: InstanceConn, timeout_s: float
) -> ConnectionTestResponse:
    collector = build_collector(db_type, conn, timeout_s)
    try:
        info = await collector.test_connection()
    finally:
        try:
            await collector.close()
        except Exception:  # noqa: BLE001
            pass
    return ConnectionTestResponse(
        ok=info.ok, message=info.message, version=info.version, error_kind=info.error_kind
    )


@router.get("", response_model=list[InstanceOut])
async def list_instances(
    repo: InstanceRepository = Depends(get_instance_repo),
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> list[InstanceOut]:
    from datetime import datetime, timezone

    health = await analytics.instance_health(
        pool, settings.abnormal_interval_factor, datetime.now(timezone.utc)
    )
    return [
        InstanceOut(
            id=int(row["id"]),
            name=row["name"],
            db_type=row["db_type"],
            host=row["host"],
            port=int(row["port"]),
            database_name=row["database_name"],
            username=row["username"],
            business_system=row["business_system"],
            remark=row["remark"],
            environment=row["environment"],
            environment_deprecated=row["environment"] not in ("production", "test"),
            enabled=bool(row["enabled"]),
            sample_interval_s=(
                int(row["sample_interval_s"]) if row["sample_interval_s"] is not None else None
            ),
            last_collect_at=row["last_collect_at"],
            last_success_at=row["last_success_at"],
            last_error=row["last_error"],
            consecutive_failures=int(row["consecutive_failures"] or 0),
            current_interval_s=int(row["current_interval_s"] or 5),
            abnormal=bool(row["abnormal"]),
            sessions_active=float(row["sessions_active"]),
            blocking_sessions=float(row["blocking_sessions"]),
        )
        for row in health
    ]


@router.post("", response_model=InstanceOut, status_code=status.HTTP_201_CREATED)
async def create_instance(
    payload: InstanceCreate,
    repo: InstanceRepository = Depends(get_instance_repo),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> InstanceOut:
    try:
        row = await repo.create(payload.model_dump())
    except IntegrityError:
        await repo.session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="实例名称已存在") from None
    await scheduler.reload()
    return InstanceOut(**serialize_instance(row))


@router.get("/{instance_id}", response_model=InstanceOut)
async def get_instance(
    instance_id: int,
    repo: InstanceRepository = Depends(get_instance_repo),
    _: str = Depends(current_user),
) -> InstanceOut:
    row = await repo.get_row(instance_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    result = serialize_instance(row)
    result["environment_deprecated"] = row["environment"] not in ("production", "test")
    status_result = await repo.session.execute(
        text("SELECT * FROM instance_status WHERE instance_id = :id"),
        {"id": instance_id},
    )
    st = status_result.mappings().first()
    if st:
        stage_timings = st["last_stage_timings"]
        if isinstance(stage_timings, str):
            try:
                stage_timings = json.loads(stage_timings)
            except ValueError:
                stage_timings = None
        result.update(
            {
                "last_collect_at": st["last_collect_at"],
                "last_success_at": st["last_success_at"],
                "last_error": st["last_error"],
                "consecutive_failures": int(st["consecutive_failures"] or 0),
                "current_interval_s": int(st["current_interval_s"] or 5),
                "last_queue_ms": st["last_queue_ms"],
                "last_connect_ms": st["last_connect_ms"],
                "last_collect_ms": st["last_collect_ms"],
                "last_stage_timings": stage_timings,
                "skipped_ticks": int(st["skipped_ticks"] or 0),
            }
        )
    return InstanceOut(**result)


@router.put("/{instance_id}", response_model=InstanceOut)
async def update_instance(
    instance_id: int,
    payload: InstanceUpdate,
    repo: InstanceRepository = Depends(get_instance_repo),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> InstanceOut:
    try:
        row = await repo.update(instance_id, payload.model_dump(exclude_unset=True))
    except IntegrityError:
        await repo.session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="实例名称已存在") from None
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    await scheduler.reload()
    return InstanceOut(**serialize_instance(row))


@router.delete(
    "/{instance_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def delete_instance(
    instance_id: int,
    repo: InstanceRepository = Depends(get_instance_repo),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> None:
    deleted = await repo.delete(instance_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    # v1.7：清理该实例的会话增量计数器
    storage = getattr(scheduler, "storage", None)
    if storage is not None:
        storage.forget_instance(instance_id)
    await scheduler.reload()


@router.put("/{instance_id}/enabled", response_model=InstanceOut)
async def set_enabled(
    instance_id: int,
    payload: EnableRequest,
    repo: InstanceRepository = Depends(get_instance_repo),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> InstanceOut:
    row = await repo.set_enabled(instance_id, payload.enabled)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    await scheduler.reload()
    return InstanceOut(**serialize_instance(row))


@router.post("/test-connection", response_model=ConnectionTestResponse)
async def test_connection_unsaved(
    payload: ConnectionTestRequest,
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> ConnectionTestResponse:
    conn = InstanceConn(
        host=payload.host,
        port=payload.port,
        database=payload.database_name,
        username=payload.username,
        password=payload.password,
    )
    return await _run_connection_test(payload.db_type, conn, settings.collect_timeout_s)


@router.post("/{instance_id}/test-connection", response_model=ConnectionTestResponse)
async def test_connection_saved(
    instance_id: int,
    repo: InstanceRepository = Depends(get_instance_repo),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> ConnectionTestResponse:
    inst = await repo.get_instance(instance_id)
    if inst is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    conn = InstanceConn(
        host=inst.host,
        port=inst.port,
        database=inst.database_name,
        username=inst.username,
        password=inst.password,
    )
    return await _run_connection_test(inst.db_type, conn, settings.collect_timeout_s)


@router.post("/{instance_id}/collect")
async def collect_now(
    instance_id: int,
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> dict[str, object]:
    try:
        result = await scheduler.collect_now(instance_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在") from None
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from None
    return {
        "message": "采集完成",
        "sessions": result["sessions"],
        "waits": result["waits"],
        "metrics": result["metrics"],
        "ts": iso(result["ts"]),
    }
