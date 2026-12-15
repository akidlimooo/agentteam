"""配置数据仓储：实例 / 用户 / 设置 / 状态。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import CredentialCipher
from app.core.security import hash_password
from app.core.config import Settings


@dataclass(slots=True)
class InstanceRecord:
    id: int
    name: str
    db_type: str
    host: str
    port: int
    database_name: str | None
    username: str
    password: str
    environment: str
    enabled: bool
    # v2.5：实例级采样间隔（秒），为空时沿用全局默认
    sample_interval_s: int | None = None


def _row_instance(row: Any, cipher: CredentialCipher) -> InstanceRecord:
    return InstanceRecord(
        id=int(row["id"]),
        name=row["name"],
        db_type=row["db_type"],
        host=row["host"],
        port=int(row["port"]),
        database_name=row["database_name"],
        username=row["username"],
        password=cipher.decrypt(row["password_enc"]),
        environment=row["environment"],
        enabled=bool(row["enabled"]),
        sample_interval_s=(
            int(row["sample_interval_s"]) if row["sample_interval_s"] is not None else None
        ),
    )


def serialize_instance(row: Any) -> dict[str, Any]:
    """对外输出：绝不包含 password_enc。"""
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "db_type": row["db_type"],
        "host": row["host"],
        "port": int(row["port"]),
        "database_name": row["database_name"],
        "username": row["username"],
        # v1.2：业务系统 / 备注（存量数据为 NULL）
        "business_system": row["business_system"],
        "remark": row["remark"],
        "environment": row["environment"],
        "enabled": bool(row["enabled"]),
        "sample_interval_s": row["sample_interval_s"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


class InstanceRepository:
    def __init__(self, session: AsyncSession, cipher: CredentialCipher, settings: Settings) -> None:
        self.session = session
        self.cipher = cipher
        self.settings = settings

    async def list_rows(self, enabled_only: bool = False) -> list[Any]:
        sql = "SELECT * FROM instances"
        if enabled_only:
            sql += " WHERE enabled = TRUE"
        sql += " ORDER BY id"
        result = await self.session.execute(text(sql))
        return list(result.mappings().all())

    async def list_instances(self, enabled_only: bool = False) -> list[InstanceRecord]:
        return [_row_instance(r, self.cipher) for r in await self.list_rows(enabled_only)]

    async def get_row(self, instance_id: int) -> Any | None:
        result = await self.session.execute(
            text("SELECT * FROM instances WHERE id = :id"), {"id": instance_id}
        )
        row = result.mappings().first()
        return row

    async def get_instance(self, instance_id: int) -> InstanceRecord | None:
        row = await self.get_row(instance_id)
        return _row_instance(row, self.cipher) if row else None

    async def create(self, payload: dict[str, Any]) -> Any:
        result = await self.session.execute(
            text(
                """
                INSERT INTO instances (name, db_type, host, port, database_name, username,
                                       password_enc, business_system, remark, environment, enabled,
                                       sample_interval_s)
                VALUES (:name, :db_type, :host, :port, :database_name, :username,
                        :password_enc, :business_system, :remark, :environment, :enabled,
                        :sample_interval_s)
                RETURNING *
                """
            ),
            {
                "name": payload["name"],
                "db_type": payload["db_type"],
                "host": payload["host"],
                "port": payload["port"],
                "database_name": payload.get("database_name"),
                "username": payload["username"],
                "password_enc": self.cipher.encrypt(payload["password"]),
                "business_system": payload.get("business_system"),
                "remark": payload.get("remark"),
                "environment": payload.get("environment", "production"),
                "enabled": payload.get("enabled", True),
                "sample_interval_s": payload.get("sample_interval_s"),
            },
        )
        row = result.mappings().first()
        await self.session.execute(
            text(
                "INSERT INTO instance_status (instance_id, current_interval_s) "
                "VALUES (:id, :interval) ON CONFLICT (instance_id) DO NOTHING"
            ),
            {"id": row["id"], "interval": self.settings.default_sample_interval_s},
        )
        await self.session.commit()
        return row

    async def update(self, instance_id: int, payload: dict[str, Any]) -> Any | None:
        existing = await self.get_row(instance_id)
        if existing is None:
            return None
        params: dict[str, Any] = {
            "id": instance_id,
            "name": payload.get("name", existing["name"]),
            "db_type": payload.get("db_type", existing["db_type"]),
            "host": payload.get("host", existing["host"]),
            "port": payload.get("port", existing["port"]),
            "database_name": payload.get("database_name", existing["database_name"]),
            "username": payload.get("username", existing["username"]),
            "business_system": payload.get("business_system", existing["business_system"]),
            "remark": payload.get("remark", existing["remark"]),
            "environment": payload.get("environment", existing["environment"]),
            "enabled": payload.get("enabled", existing["enabled"]),
            "sample_interval_s": payload.get("sample_interval_s", existing["sample_interval_s"]),
            "password_enc": existing["password_enc"],
        }
        if payload.get("password"):
            params["password_enc"] = self.cipher.encrypt(payload["password"])
        result = await self.session.execute(
            text(
                """
                UPDATE instances SET name = :name, db_type = :db_type, host = :host, port = :port,
                       database_name = :database_name, username = :username,
                       password_enc = :password_enc,
                       business_system = :business_system, remark = :remark,
                       environment = :environment,
                       enabled = :enabled,
                       sample_interval_s = :sample_interval_s,
                       -- 只有生产环境实例能留在资产范围内；改为测试环境时自动解除挂载
                       asset_member_id = CASE WHEN :environment = 'production'
                                              THEN asset_member_id ELSE NULL END,
                       updated_at = now()
                WHERE id = :id
                RETURNING *
                """
            ),
            params,
        )
        await self.session.commit()
        return result.mappings().first()

    async def delete(self, instance_id: int) -> bool:
        result = await self.session.execute(
            text("DELETE FROM instances WHERE id = :id"), {"id": instance_id}
        )
        await self.session.commit()
        return result.rowcount > 0

    async def set_enabled(self, instance_id: int, enabled: bool) -> Any | None:
        result = await self.session.execute(
            text("UPDATE instances SET enabled = :enabled, updated_at = now() WHERE id = :id RETURNING *"),
            {"id": instance_id, "enabled": enabled},
        )
        await self.session.commit()
        return result.mappings().first()

    async def status_rows(self) -> dict[int, Any]:
        result = await self.session.execute(text("SELECT * FROM instance_status"))
        return {int(r["instance_id"]): r for r in result.mappings().all()}

    async def mark_success(self, instance_id: int, ts: datetime, sessions: int, interval: int) -> None:
        await self.session.execute(
            text(
                """
                UPDATE instance_status
                SET last_collect_at = :ts, last_success_at = :ts, last_error = NULL,
                    consecutive_failures = 0, current_interval_s = :interval,
                    total_collections = total_collections + 1, updated_at = now()
                WHERE instance_id = :id
                """
            ),
            {"id": instance_id, "ts": ts, "interval": interval, "sessions": sessions},
        )
        await self.session.commit()

    async def mark_failure(self, instance_id: int, ts: datetime, error: str, interval: int) -> None:
        await self.session.execute(
            text(
                """
                UPDATE instance_status
                SET last_collect_at = :ts, last_error = :error,
                    consecutive_failures = consecutive_failures + 1,
                    current_interval_s = :interval,
                    total_failures = total_failures + 1, updated_at = now()
                WHERE instance_id = :id
                """
            ),
            {"id": instance_id, "ts": ts, "error": error[:500], "interval": interval},
        )
        await self.session.commit()

    async def reset_backoff(self, instance_id: int, base_interval: int) -> None:
        await self.session.execute(
            text(
                "UPDATE instance_status SET current_interval_s = :interval, "
                "consecutive_failures = 0 WHERE instance_id = :id"
            ),
            {"id": instance_id, "interval": base_interval},
        )


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_username(self, username: str) -> Any | None:
        result = await self.session.execute(
            text("SELECT * FROM users WHERE username = :u"), {"u": username}
        )
        return result.mappings().first()

    async def get_by_id(self, user_id: int) -> Any | None:
        result = await self.session.execute(
            text("SELECT * FROM users WHERE id = :id"), {"id": user_id}
        )
        return result.mappings().first()

    async def create(self, username: str, password: str, role: str = "admin") -> Any:
        result = await self.session.execute(
            text(
                "INSERT INTO users (username, password_hash, role) "
                "VALUES (:u, :h, :role) RETURNING *"
            ),
            {"u": username, "h": hash_password(password), "role": role},
        )
        await self.session.commit()
        return result.mappings().first()

    async def list_all(self) -> list[Any]:
        result = await self.session.execute(text("SELECT * FROM users ORDER BY id"))
        return list(result.mappings().all())

    async def set_enabled(self, user_id: int, enabled: bool) -> Any | None:
        result = await self.session.execute(
            text("UPDATE users SET enabled = :enabled WHERE id = :id RETURNING *"),
            {"id": user_id, "enabled": enabled},
        )
        await self.session.commit()
        return result.mappings().first()

    async def update_password(self, username: str, password: str) -> bool:
        result = await self.session.execute(
            text("UPDATE users SET password_hash = :h WHERE username = :u"),
            {"u": username, "h": hash_password(password)},
        )
        await self.session.commit()
        return result.rowcount > 0

    async def count(self) -> int:
        result = await self.session.execute(text("SELECT count(*) AS c FROM users"))
        return int(result.mappings().first()["c"])


class SettingsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def all(self) -> dict[str, Any]:
        result = await self.session.execute(text("SELECT key, value FROM app_settings"))
        return {r["key"]: r["value"] for r in result.mappings().all()}

    async def get(self, key: str, default: Any = None) -> Any:
        result = await self.session.execute(
            text("SELECT value FROM app_settings WHERE key = :k"), {"k": key}
        )
        row = result.mappings().first()
        return row["value"] if row else default

    async def get_int(self, key: str, default: int) -> int:
        value = await self.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def set_many(self, values: dict[str, Any]) -> dict[str, Any]:
        for key, value in values.items():
            await self.session.execute(
                text(
                    """
                    INSERT INTO app_settings (key, value) VALUES (:k, CAST(:v AS JSONB))
                    ON CONFLICT (key) DO UPDATE SET value = CAST(:v AS JSONB), updated_at = now()
                    """
                ),
                {"k": key, "v": json.dumps(value)},
            )
        await self.session.commit()
        return await self.all()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
