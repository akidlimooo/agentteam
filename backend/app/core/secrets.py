"""密钥自管理：JWT 密钥未显式配置时，首次启动自动生成并持久化，重启后复用。"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from app.core.config import Settings

DEFAULT_JWT_SECRET = "dev-only-secret-change-in-production"
JWT_KEY_FILENAME = "jwt.key"


def jwt_key_path(settings: Settings) -> Path:
    return Path(settings.data_dir) / JWT_KEY_FILENAME


def ensure_jwt_secret(settings: Settings) -> str:
    """返回可用的 JWT 密钥：显式配置优先，否则读取/生成 data_dir/jwt.key。"""
    if settings.jwt_secret and settings.jwt_secret != DEFAULT_JWT_SECRET:
        return settings.jwt_secret

    path = jwt_key_path(settings)
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing

    secret = secrets.token_urlsafe(48)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - Windows/受限文件系统
        pass
    return secret
