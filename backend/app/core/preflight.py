"""启动自检：校验数据库连通性，库不存在时自动创建；失败给出可读中文原因。"""

from __future__ import annotations

import asyncio
import socket
from urllib.parse import urlsplit, unquote

import asyncpg

from app.core.config import Settings

CONNECT_TIMEOUT_S = 10.0


class PreflightError(RuntimeError):
    """启动前置检查失败，消息可直接打印给用户。"""


def split_dsn(settings: Settings) -> tuple[str, int, str, str, str]:
    """把 DSN 拆成 host/port/user/password/database（密码可能含特殊字符，需解码）。"""
    parts = urlsplit(settings.async_dsn)
    return (
        parts.hostname or "127.0.0.1",
        parts.port or 5432,
        unquote(parts.username or ""),
        unquote(parts.password or ""),
        (parts.path or "/dbops").lstrip("/") or "dbops",
    )


def describe_error(settings: Settings, exc: BaseException) -> str:
    host, port, user, _, database = split_dsn(settings)
    if isinstance(exc, asyncpg.InvalidPasswordError):
        return f"数据库认证失败：账号 {user} 或密码错误，请检查配置文件中的 database.user / database.password"
    if isinstance(exc, asyncpg.InvalidAuthorizationSpecificationError):
        return (
            f"数据库拒绝该连接（pg_hba 限制）：请确认数据库允许 {user} 从本机/当前网段以密码方式登录"
        )
    if isinstance(exc, asyncpg.InsufficientPrivilegeError):
        return f"数据库账号 {user} 权限不足：自动创建数据库 {database} 需要 CREATEDB 权限"
    if isinstance(exc, (socket.gaierror, socket.herror)):
        return f"数据库地址无法解析：{host}，请检查配置文件中的 database.host"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"连接数据库 {host}:{port} 超时：请检查网络、防火墙与数据库端口"
    if isinstance(exc, ConnectionRefusedError):
        return f"无法连接数据库 {host}:{port}：连接被拒绝，请确认数据库服务已启动且端口正确"
    if isinstance(exc, OSError):
        return f"无法连接数据库 {host}:{port}：{exc.strerror or exc}"
    return f"数据库连接失败（{type(exc).__name__}）：{str(exc)[:200]}"


async def _admin_connect(settings: Settings, database: str):
    host, port, user, password, _ = split_dsn(settings)
    return await asyncpg.connect(
        host=host,
        port=port,
        user=user,
        password=password or None,
        database=database,
        timeout=CONNECT_TIMEOUT_S,
    )


async def _create_database(settings: Settings, database: str) -> None:
    conn = await _admin_connect(settings, "postgres")
    try:
        await conn.execute(f'CREATE DATABASE "{database}"')
    except asyncpg.DuplicateDatabaseError:  # 并发启动时的竞态
        pass
    finally:
        await conn.close()


async def check_database(settings: Settings) -> str:
    """连接校验；目标库不存在时自动创建。返回可直接展示的成功说明。"""
    _, _, _, _, database = split_dsn(settings)
    try:
        conn = await _admin_connect(settings, database)
    except asyncpg.InvalidCatalogNameError:
        try:
            await _create_database(settings, database)
        except Exception as exc:  # noqa: BLE001 - 统一转为可读原因
            raise PreflightError(describe_error(settings, exc)) from exc
        return f"数据库 {database} 不存在，已自动创建"
    except Exception as exc:  # noqa: BLE001 - 统一转为可读原因
        raise PreflightError(describe_error(settings, exc)) from exc

    try:
        version = await conn.fetchval("SHOW server_version")
    finally:
        await conn.close()
    return f"数据库连接正常（PostgreSQL {version}），表结构将自动检查并创建"
