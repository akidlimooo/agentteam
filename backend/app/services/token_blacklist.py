"""令牌吊销：登出后使原令牌立即失效（单机内存实现）。"""

from __future__ import annotations

import time
from typing import Any

from app.core.config import Settings
from app.core.security import decode_token


class TokenBlacklist:
    def __init__(self) -> None:
        self._revoked: dict[str, float] = {}

    def revoke(self, token: str, settings: Settings | None = None, exp: float | None = None) -> None:
        expire_at = exp
        if expire_at is None and settings is not None:
            try:
                expire_at = float(decode_token(settings, token).get("exp", 0))
            except Exception:  # noqa: BLE001
                expire_at = time.time() + 3600
        self._revoked[token] = expire_at or time.time() + 3600

    def is_revoked(self, token: str) -> bool:
        self._purge()
        return token in self._revoked

    def _purge(self) -> None:
        now = time.time()
        expired = [t for t, exp in self._revoked.items() if exp and exp < now]
        for token in expired:
            self._revoked.pop(token, None)

    def clear(self) -> None:
        self._revoked.clear()

    def stats(self) -> dict[str, Any]:
        return {"revoked": len(self._revoked)}


blacklist = TokenBlacklist()
