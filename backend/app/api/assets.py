"""资产管理接口：主机 / 资产组 / 主机成员 / 实例挂载。

权限：读接口登录即可；全部写接口仅管理员（current_admin），后端强制校验。
模型（PRD3 V3.1）：资产组 → 主机成员（CPU/内存/license）→ 主机下的数据库实例。
"""

from __future__ import annotations

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import Account, current_admin, current_user, get_pool
from app.api.schemas import (
    AssetCustomInstanceCreate,
    AssetCustomInstanceOut,
    AssetCustomInstanceUpdate,
    AssetGroupCreate,
    AssetGroupOrderUpdate,
    AssetGroupOut,
    AssetGroupUpdate,
    AssetMemberAdd,
    AssetMemberUpdate,
    HostCreate,
    HostOut,
    HostUpdate,
    MountInstanceRequest,
    UnmanagedInstanceOut,
)
from app.services import assets

router = APIRouter(prefix="/api/assets", tags=["assets"])

UNIQUE_VIOLATION = asyncpg.exceptions.UniqueViolationError


# ===== 主机 =====


@router.get("/hosts", response_model=list[HostOut])
async def list_hosts(pool=Depends(get_pool), _: str = Depends(current_user)) -> list[HostOut]:
    return [HostOut(**row) for row in await assets.list_hosts(pool)]


@router.post("/hosts", response_model=HostOut, status_code=status.HTTP_201_CREATED)
async def create_host(
    payload: HostCreate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> HostOut:
    try:
        row = await pool.fetchrow(
            "INSERT INTO hosts (name, ip, cpu_cores, memory_gb, license_count, remark) "
            "VALUES ($1, $2, $3, $4, $5, $6) RETURNING *",
            payload.name,
            payload.ip,
            payload.cpu_cores,
            payload.memory_gb,
            payload.license_count,
            payload.remark,
        )
    except UNIQUE_VIOLATION:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="主机 IP 已存在") from None
    return HostOut(**dict(row))


@router.patch("/hosts/{host_id}", response_model=HostOut)
async def update_host(
    host_id: int,
    payload: HostUpdate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> HostOut:
    existing = await pool.fetchrow("SELECT * FROM hosts WHERE id = $1", host_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="主机不存在")
    try:
        row = await pool.fetchrow(
            "UPDATE hosts SET name = $2, ip = $3, cpu_cores = $4, memory_gb = $5, "
            "license_count = $6, remark = $7, updated_at = now() WHERE id = $1 RETURNING *",
            host_id,
            payload.name if payload.name is not None else existing["name"],
            payload.ip if payload.ip is not None else existing["ip"],
            payload.cpu_cores if payload.cpu_cores is not None else existing["cpu_cores"],
            payload.memory_gb if payload.memory_gb is not None else existing["memory_gb"],
            (
                payload.license_count
                if payload.license_count is not None
                else existing["license_count"]
            ),
            payload.remark if payload.remark is not None else existing["remark"],
        )
    except UNIQUE_VIOLATION:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="主机 IP 已存在") from None
    return HostOut(**dict(row))


@router.delete("/hosts/{host_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_host(
    host_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    # 成员随主机级联删除；已挂载实例经 asset_member_id 自动退回"未纳管"，实例本身不删除
    result = await pool.execute("DELETE FROM hosts WHERE id = $1", host_id)
    if result.endswith(" 0"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="主机不存在")


# ===== 资产组 =====


@router.get("/groups", response_model=list[AssetGroupOut])
async def list_groups(
    pool=Depends(get_pool), _: str = Depends(current_user)
) -> list[AssetGroupOut]:
    return [AssetGroupOut(**row) for row in await assets.list_groups(pool)]


@router.post("/groups", response_model=AssetGroupOut, status_code=status.HTTP_201_CREATED)
async def create_group(
    payload: AssetGroupCreate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetGroupOut:
    if not assets.combo_valid(payload.db_type, payload.form):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"数据库类型 {payload.db_type} 不支持架构 {payload.form}",
        )
    try:
        row = await pool.fetchrow(
            "INSERT INTO asset_groups (name, db_type, form, remark, sort_order) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            payload.name,
            payload.db_type,
            payload.form,
            payload.remark,
            await assets.next_sort_order(pool, payload.db_type, payload.form),
        )
    except UNIQUE_VIOLATION:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="资产组名称已存在") from None
    group = await assets.get_group(pool, int(row["id"]))
    assert group is not None
    return AssetGroupOut(**group)


@router.patch("/groups/{group_id}", response_model=AssetGroupOut)
async def update_group(
    group_id: int,
    payload: AssetGroupUpdate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetGroupOut:
    existing = await pool.fetchrow("SELECT * FROM asset_groups WHERE id = $1", group_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")

    db_type = payload.db_type if payload.db_type is not None else existing["db_type"]
    form = payload.form if payload.form is not None else existing["form"]
    if not assets.combo_valid(db_type, form):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"数据库类型 {db_type} 不支持架构 {form}",
        )
    if db_type != existing["db_type"] and await assets.count_mounted_instances(pool, group_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="组内已有挂载实例，数据库类型不可修改",
        )
    if form != existing["form"] or db_type != existing["db_type"]:
        # 改形态或类型时校验现有成员角色是否仍合法（角色矩阵随类型+形态变化）
        roles = await pool.fetch(
            "SELECT role FROM asset_group_members WHERE group_id = $1", group_id
        )
        allowed = assets.allowed_roles(db_type, form)
        invalid = sorted({row["role"] for row in roles} - allowed)
        if invalid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"现有成员角色 {invalid} 与新类型/形态不兼容，请先调整成员",
            )
    # 变更类型或形态后重新追加到目标分区末尾，避免与目标分区已有顺序冲突
    sort_order = existing["sort_order"]
    if db_type != existing["db_type"] or form != existing["form"]:
        sort_order = await assets.next_sort_order(pool, db_type, form)
    try:
        await pool.execute(
            "UPDATE asset_groups SET name = $2, db_type = $3, form = $4, remark = $5, "
            "sort_order = $6, updated_at = now() WHERE id = $1",
            group_id,
            payload.name if payload.name is not None else existing["name"],
            db_type,
            form,
            payload.remark if payload.remark is not None else existing["remark"],
            sort_order,
        )
    except UNIQUE_VIOLATION:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="资产组名称已存在") from None
    # 组类型变更后，自定义录入记录跟随组类型，保持「组内记录类型一致」
    if db_type != existing["db_type"]:
        await pool.execute(
            "UPDATE asset_custom_instances SET db_type = $2, updated_at = now() "
            "WHERE group_id = $1",
            group_id,
            db_type,
        )
    group = await assets.get_group(pool, group_id)
    assert group is not None
    return AssetGroupOut(**group)


@router.put("/groups/order")
async def reorder_groups(
    payload: AssetGroupOrderUpdate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> dict[str, int]:
    """同一「数据库类型 + 形态」分区内按提交顺序持久化（必须提交完整集合）。"""
    rows = await pool.fetch(
        "SELECT id FROM asset_groups WHERE db_type = $1 AND form = $2",
        payload.db_type,
        payload.form,
    )
    current_ids = {int(row["id"]) for row in rows}
    submitted = set(payload.group_ids)
    if current_ids != submitted:
        missing = sorted(current_ids - submitted)
        extra = sorted(submitted - current_ids)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "排序列表必须且只能包含该数据库类型与形态下的全部资产组"
                f"（缺少 {missing}，多余或跨分区 {extra}）"
            ),
        )

    async with pool.acquire() as conn:
        async with conn.transaction():
            for index, group_id in enumerate(payload.group_ids):
                await conn.execute(
                    "UPDATE asset_groups SET sort_order = $2, updated_at = now() "
                    "WHERE id = $1",
                    group_id,
                    index,
                )
    return {"updated": len(payload.group_ids)}


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_group(
    group_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    # 成员级联删除；已挂载实例退回"未纳管"，实例与主机本身保留
    result = await pool.execute("DELETE FROM asset_groups WHERE id = $1", group_id)
    if result.endswith(" 0"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")


# ===== 成员（主机） =====


@router.post("/groups/{group_id}/members", response_model=AssetGroupOut)
async def add_member(
    group_id: int,
    payload: AssetMemberAdd,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetGroupOut:
    meta = await assets.group_meta(pool, group_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")
    db_type, form = meta["db_type"], meta["form"]
    if await assets.get_host(pool, payload.host_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="主机不存在")

    if payload.role not in assets.allowed_roles(db_type, form):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{db_type} 的 {form} 形态不支持角色 {payload.role}",
        )

    if await assets.member_row(pool, group_id, payload.host_id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该主机已在当前资产组中"
        )

    if form == "standalone" and await assets.count_members(pool, group_id) >= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="单机形态资产组只允许一个主机成员"
        )

    try:
        await pool.execute(
            "INSERT INTO asset_group_members (group_id, host_id, role) VALUES ($1, $2, $3)",
            group_id,
            payload.host_id,
            payload.role,
        )
    except UNIQUE_VIOLATION:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该主机已在当前资产组中"
        ) from None

    group = await assets.get_group(pool, group_id)
    assert group is not None
    return AssetGroupOut(**group)


@router.patch("/groups/{group_id}/members/{host_id}", response_model=AssetGroupOut)
async def update_member_role(
    group_id: int,
    host_id: int,
    payload: AssetMemberUpdate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetGroupOut:
    meta = await assets.group_meta(pool, group_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")
    db_type, form = meta["db_type"], meta["form"]
    if await assets.member_row(pool, group_id, host_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该主机不在资产组中")
    if payload.role not in assets.allowed_roles(db_type, form):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{db_type} 的 {form} 形态不支持角色 {payload.role}",
        )
    await pool.execute(
        "UPDATE asset_group_members SET role = $3 WHERE group_id = $1 AND host_id = $2",
        group_id,
        host_id,
        payload.role,
    )
    group = await assets.get_group(pool, group_id)
    assert group is not None
    return AssetGroupOut(**group)


@router.delete(
    "/groups/{group_id}/members/{host_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def remove_member(
    group_id: int,
    host_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    result = await pool.execute(
        "DELETE FROM asset_group_members WHERE group_id = $1 AND host_id = $2",
        group_id,
        host_id,
    )
    if result.endswith(" 0"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该主机不在资产组中")


# ===== 实例挂载 =====


@router.get("/unmanaged-instances", response_model=list[UnmanagedInstanceOut])
async def list_unmanaged_instances(
    pool=Depends(get_pool), _: str = Depends(current_user)
) -> list[UnmanagedInstanceOut]:
    return [
        UnmanagedInstanceOut(**row) for row in await assets.list_unmanaged_instances(pool)
    ]


@router.post("/groups/{group_id}/members/{host_id}/instances", response_model=AssetGroupOut)
async def mount_instance(
    group_id: int,
    host_id: int,
    payload: MountInstanceRequest,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetGroupOut:
    meta = await assets.group_meta(pool, group_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")
    member = await assets.member_row(pool, group_id, host_id)
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该主机不在资产组中")

    instance = await assets.instance_row(pool, payload.instance_id)
    if instance is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实例不存在")
    if instance["environment"] != assets.PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅生产环境（production）实例可纳入资产管理",
        )
    if instance["db_type"] != meta["db_type"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"实例类型 {instance['db_type']} 与资产组类型 {meta['db_type']} 不一致",
        )
    if instance["asset_member_id"] is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该实例已挂载到资产组，请先移出"
        )

    await pool.execute(
        "UPDATE instances SET asset_member_id = $1, updated_at = now() WHERE id = $2",
        int(member["id"]),
        payload.instance_id,
    )
    group = await assets.get_group(pool, group_id)
    assert group is not None
    return AssetGroupOut(**group)


@router.delete(
    "/groups/{group_id}/members/{host_id}/instances/{instance_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def unmount_instance(
    group_id: int,
    host_id: int,
    instance_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    member = await assets.member_row(pool, group_id, host_id)
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该主机不在资产组中")
    instance = await assets.instance_row(pool, instance_id)
    if instance is None or instance["asset_member_id"] is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该实例未挂载")
    if int(instance["asset_member_id"]) != int(member["id"]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该实例不在该主机下")
    await pool.execute(
        "UPDATE instances SET asset_member_id = NULL, updated_at = now() WHERE id = $1",
        instance_id,
    )


# ===== 自定义录入实例（v2.1：纯文本记录，与实例管理隔离） =====


@router.post(
    "/groups/{group_id}/custom-instances",
    response_model=AssetCustomInstanceOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_custom_instance(
    group_id: int,
    payload: AssetCustomInstanceCreate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetCustomInstanceOut:
    meta = await assets.group_meta(pool, group_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="资产组不存在")
    db_type = payload.db_type or meta["db_type"]
    if db_type != meta["db_type"]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"实例类型 {db_type} 与资产组类型 {meta['db_type']} 不一致",
        )
    row = await pool.fetchrow(
        "INSERT INTO asset_custom_instances "
        "(group_id, name, db_type, host, port, database_name) "
        "VALUES ($1, $2, $3, $4, $5, $6) RETURNING *",
        group_id,
        payload.name,
        db_type,
        payload.host,
        payload.port,
        payload.database_name,
    )
    assert row is not None
    return AssetCustomInstanceOut(**dict(row))


@router.patch(
    "/groups/{group_id}/custom-instances/{custom_id}",
    response_model=AssetCustomInstanceOut,
)
async def update_custom_instance(
    group_id: int,
    custom_id: int,
    payload: AssetCustomInstanceUpdate,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> AssetCustomInstanceOut:
    existing = await pool.fetchrow(
        "SELECT * FROM asset_custom_instances WHERE id = $1 AND group_id = $2",
        custom_id,
        group_id,
    )
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="自定义实例不存在")
    fields = payload.model_fields_set
    database_name = (
        payload.database_name if "database_name" in fields else existing["database_name"]
    )
    row = await pool.fetchrow(
        "UPDATE asset_custom_instances SET name = $3, host = $4, port = $5, "
        "database_name = $6, updated_at = now() WHERE id = $1 AND group_id = $2 RETURNING *",
        custom_id,
        group_id,
        payload.name if payload.name is not None else existing["name"],
        payload.host if payload.host is not None else existing["host"],
        payload.port if payload.port is not None else existing["port"],
        database_name,
    )
    assert row is not None
    return AssetCustomInstanceOut(**dict(row))


@router.delete(
    "/groups/{group_id}/custom-instances/{custom_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def delete_custom_instance(
    group_id: int,
    custom_id: int,
    pool=Depends(get_pool),
    _: Account = Depends(current_admin),
) -> None:
    result = await pool.execute(
        "DELETE FROM asset_custom_instances WHERE id = $1 AND group_id = $2",
        custom_id,
        group_id,
    )
    if result.endswith(" 0"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="自定义实例不存在")
