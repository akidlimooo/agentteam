"""用户管理接口（仅管理员）：查看 / 创建只读用户 / 停用启用 / 重置密码。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Account, current_admin, get_session, get_settings
from app.api.schemas import UserCreate, UserOut, UserUpdate
from app.core.config import Settings
from app.services.config_repo import UserRepository

router = APIRouter(prefix="/api/users", tags=["users"])


def _serialize(row) -> UserOut:
    return UserOut(
        id=int(row["id"]),
        username=row["username"],
        role=row["role"],
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
    )


@router.get("", response_model=list[UserOut])
async def list_users(
    session: AsyncSession = Depends(get_session),
    _: Account = Depends(current_admin),
) -> list[UserOut]:
    rows = await UserRepository(session).list_all()
    return [_serialize(row) for row in rows]


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    session: AsyncSession = Depends(get_session),
    _: Account = Depends(current_admin),
) -> UserOut:
    repo = UserRepository(session)
    if await repo.get_by_username(payload.username) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="用户名已存在")
    try:
        row = await repo.create(payload.username, payload.password, payload.role)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="用户名已存在") from None
    return _serialize(row)


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    account: Account = Depends(current_admin),
) -> UserOut:
    repo = UserRepository(session)
    row = await repo.get_by_id(user_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")

    if payload.enabled is False:
        if int(row["id"]) == account.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能停用当前登录账号")
        if row["username"] == settings.bootstrap_admin_user:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="内置管理员不可停用")

    if payload.enabled is not None:
        row = await repo.set_enabled(user_id, payload.enabled)
    if payload.password:
        await repo.update_password(row["username"], payload.password)
        row = await repo.get_by_id(user_id)
    assert row is not None
    return _serialize(row)
