"""认证接口：登录 / 登出 / 改密 / 当前用户。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Account, bearer, current_account, current_user, get_session, get_settings
from app.api.schemas import ChangePasswordRequest, LoginRequest, TokenResponse
from app.core.config import Settings
from app.core.security import create_token, verify_password
from app.services.config_repo import UserRepository
from app.services.token_blacklist import blacklist

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TokenResponse:
    user = await UserRepository(session).get_by_username(payload.username)
    if user is None or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误"
        )
    if not bool(user["enabled"]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已停用，请联系管理员")
    token = create_token(settings, subject=user["username"])
    return TokenResponse(access_token=token, username=user["username"])


@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    username: str = Depends(current_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if credentials is not None:
        blacklist.revoke(credentials.credentials, settings)
    return {"message": f"{username} 已登出"}


@router.get("/me")
async def me(account: Account = Depends(current_account)) -> dict[str, object]:
    return {
        "username": account.username,
        "role": account.role,
        "is_admin": account.is_admin,
    }


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    username: str = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    repo = UserRepository(session)
    user = await repo.get_by_username(username)
    if user is None or not verify_password(payload.old_password, user["password_hash"]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="原密码不正确")
    if payload.old_password == payload.new_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="新密码不能与原密码相同")
    await repo.update_password(username, payload.new_password)
    return {"message": "密码已修改"}
