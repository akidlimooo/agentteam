"""FastAPI 依赖：从 app.state 取运行期组件，统一鉴权。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator

import asyncpg
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.security import decode_token
from app.services.config_repo import InstanceRepository, SettingsRepository, UserRepository
from app.services.token_blacklist import blacklist

bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.storage.pool  # type: ignore[no-any-return]


def get_storage(request: Request) -> Any:
    return request.app.state.storage


def get_scheduler(request: Request) -> Any:
    return request.app.state.scheduler


def get_cipher(request: Request) -> CredentialCipher:
    return request.app.state.cipher


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    factory = request.app.state.session_factory
    async with factory() as session:
        yield session


def get_instance_repo(
    session: AsyncSession = Depends(get_session),
    cipher: CredentialCipher = Depends(get_cipher),
    settings: Settings = Depends(get_settings),
) -> InstanceRepository:
    return InstanceRepository(session, cipher, settings)


def get_settings_repo(session: AsyncSession = Depends(get_session)) -> SettingsRepository:
    return SettingsRepository(session)


@dataclass(slots=True)
class Account:
    """当前登录账号（角色每次查库，保证停用/改角色即时生效）。"""

    id: int
    username: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


async def current_account(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> Account:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或登录已失效",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if blacklist.is_revoked(credentials.credentials):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已失效，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(settings, credentials.credentials)
    except Exception:  # noqa: BLE001 - 任何解析失败都视为未认证
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或登录已失效",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    subject = payload.get("sub")
    if not subject:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="令牌无效")
    row = await UserRepository(session).get_by_username(str(subject))
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号不存在，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not bool(row["enabled"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return Account(id=int(row["id"]), username=row["username"], role=row["role"])


async def current_user(account: Account = Depends(current_account)) -> str:
    return account.username


async def current_admin(account: Account = Depends(current_account)) -> Account:
    """写操作依赖：仅管理员可通过。"""
    if not account.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="只读用户无权执行该操作"
        )
    return account
