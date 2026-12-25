"""系统设置与数据管理接口（配置、磁盘、备份恢复）。"""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse

from app.api.deps import (
    Account,
    current_admin,
    current_user,
    get_cipher,
    get_pool,
    get_scheduler,
    get_settings,
    get_settings_repo,
)
from app.api.schemas import SettingsUpdate
from app.core.config import Settings
from app.core.timeutil import iso
from app.services import backup as backup_service
from app.services import disk_usage, query_cache, retention
from app.services.config_repo import SettingsRepository

router = APIRouter(prefix="/api", tags=["settings"])

logger = logging.getLogger(__name__)

MASKED_API_KEY = "******"

# 1.1：磁盘占用结果缓存（秒）与缓存键；备份创建/清理/恢复后主动失效
STORAGE_CACHE_KEY = "settings:storage"
STORAGE_CACHE_TTL_S = 60.0


def _masked(values: dict[str, object]) -> dict[str, object]:
    """接口统一输出：ai_api_key 永不返回明文。"""
    masked = dict(values)
    if masked.get("ai_api_key"):
        masked["ai_api_key"] = MASKED_API_KEY
    return masked


@router.get("/settings")
async def get_all_settings(
    repo: SettingsRepository = Depends(get_settings_repo),
    _: str = Depends(current_user),
) -> dict[str, object]:
    return _masked(await repo.all())


@router.put("/settings")
async def update_settings(
    payload: SettingsUpdate,
    repo: SettingsRepository = Depends(get_settings_repo),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> dict[str, object]:
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    if not updates:
        return _masked(await repo.all())
    if updates.get("ai_api_key") == MASKED_API_KEY:
        updates.pop("ai_api_key")
    if "ai_provider" in updates:
        current = await repo.get("ai_provider")
        if current == updates["ai_provider"]:
            pass
    await repo.set_many(updates)
    if "sample_interval_s" in updates:
        scheduler.invalidate_config()
    return _masked(await repo.all())


@router.get("/settings/storage")
async def storage_usage(
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> dict[str, object]:
    async def load() -> dict[str, object]:
        return await disk_usage.collect_storage(
            pool,
            backup_path=settings.backup_path,
            disk_path=settings.data_dir,
        )

    return await query_cache.get_or_load(STORAGE_CACHE_KEY, load, STORAGE_CACHE_TTL_S)


@router.post("/settings/purge")
async def purge_now(
    repo: SettingsRepository = Depends(get_settings_repo),
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> dict[str, object]:
    retention_days = retention.clamp_days(await repo.get_int("detail_retention_days", 3))
    log_days = retention.clamp_log_days(
        await repo.get_int("log_retention_days", retention.LOG_RETENTION_DEFAULT_DAYS)
    )
    result = await retention.purge_detail(pool, retention_days)
    result["log_collects"] = await retention.purge_logs(pool, retention_days)
    result["log_entries"] = await retention.purge_log_entries(pool, log_days)
    result["log_collect_runs"] = await retention.purge_log_runs(pool, log_days)
    query_cache.invalidate(STORAGE_CACHE_KEY)
    return result


@router.post("/backups")
async def create_backup(
    settings: Settings = Depends(get_settings),
    repo: SettingsRepository = Depends(get_settings_repo),
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> dict[str, object]:
    include_detail = bool(await repo.get("backup_include_detail", False))
    result = await backup_service.build_backup(pool, settings.backup_path, include_detail)
    keep = await repo.get_int("backup_keep", 7)
    removed = backup_service.prune_backups(settings.backup_path, keep)
    record_id = await pool.fetchval(
        """
        INSERT INTO backups (filename, path, size_bytes, includes_detail, kind)
        VALUES ($1, $2, $3, $4, 'manual') RETURNING id
        """,
        result["filename"],
        result["path"],
        result["size_bytes"],
        include_detail,
    )
    query_cache.invalidate(STORAGE_CACHE_KEY)
    return {
        "id": int(record_id),
        "filename": result["filename"],
        "size_bytes": result["size_bytes"],
        "includes_detail": include_detail,
        "manifest": result["manifest"],
        "pruned": removed,
    }


@router.get("/backups")
async def list_backups(
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    rows = await pool.fetch("SELECT * FROM backups ORDER BY created_at DESC LIMIT 100")
    return {
        "items": [
            {
                "id": int(r["id"]),
                "filename": r["filename"],
                "size_bytes": int(r["size_bytes"]),
                "includes_detail": r["includes_detail"],
                "kind": r["kind"],
                "created_at": iso(r["created_at"]),
            }
            for r in rows
        ]
    }


@router.get("/backups/{backup_id}/download")
async def download_backup(
    backup_id: int,
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> FileResponse:
    row = await pool.fetchrow("SELECT * FROM backups WHERE id = $1", backup_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="备份不存在")
    path = Path(row["path"])
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="备份文件已丢失")
    return FileResponse(path, filename=row["filename"], media_type="application/gzip")


@router.delete("/backups/{backup_id}")
async def delete_backup(
    backup_id: int,
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    account: Account = Depends(current_admin),
) -> dict[str, object]:
    """永久删除备份（G3 方案 A）：先删磁盘文件，再删记录。

    - 文件不存在：仍删除记录，返回 `file_missing=true`；
    - 文件删除失败：保留记录并返回 500；
    - 只允许删除备份目录内、且文件名与记录一致的文件。
    """
    row = await pool.fetchrow(
        "SELECT id, filename, path FROM backups WHERE id = $1", backup_id
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="备份不存在")
    filename = str(row["filename"])
    backup_root = settings.backup_path.resolve()
    try:
        target = Path(str(row["path"])).resolve()
        inside = target.is_relative_to(backup_root)
    except (OSError, ValueError):
        target = Path(str(row["path"]))
        inside = False
    if not inside or target.name != filename:
        logger.warning(
            "备份删除 已拒绝 admin=%s id=%s filename=%s reason=path_outside_backup_dir",
            account.username,
            backup_id,
            filename,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="备份文件路径非法，已拒绝删除"
        )

    file_missing = not target.exists()
    if not file_missing:
        try:
            target.unlink()
        except OSError as exc:
            logger.warning(
                "备份删除 失败 admin=%s id=%s filename=%s result=file_unlink_failed error=%s",
                account.username,
                backup_id,
                filename,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"备份文件删除失败，记录已保留：{exc}",
            ) from exc

    await pool.execute("DELETE FROM backups WHERE id = $1", backup_id)
    query_cache.invalidate(STORAGE_CACHE_KEY)
    logger.info(
        "备份删除 成功 admin=%s id=%s filename=%s file=%s",
        account.username,
        backup_id,
        filename,
        "missing" if file_missing else "deleted",
    )
    return {
        "id": backup_id,
        "filename": filename,
        "file_deleted": not file_missing,
        "file_missing": file_missing,
    }


@router.post("/backups/restore")
async def restore_backup(
    file: UploadFile = File(...),
    overwrite: bool = Query(default=False),
    cipher=Depends(get_cipher),
    pool=Depends(get_pool),
    scheduler=Depends(get_scheduler),
    _: Account = Depends(current_admin),
) -> dict[str, object]:
    if not file.filename.endswith(".tar.gz"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="仅支持 .tar.gz 备份包")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "upload.tar.gz"
        with target.open("wb") as handle:
            shutil.copyfileobj(file.file, handle)
        try:
            result = await backup_service.restore_backup(pool, target, overwrite)
        except (ValueError, KeyError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"备份包无效: {exc}"
            ) from None
    verification = await backup_service.verify_instances(pool, cipher)
    await scheduler.reload()
    query_cache.invalidate(STORAGE_CACHE_KEY)
    return {
        "inserted": result["inserted"],
        "manifest": result["manifest"],
        "verified": verification,
        "verified_ok": len([v for v in verification if v["ok"]]),
        "verified_failed": len([v for v in verification if not v["ok"]]),
    }
