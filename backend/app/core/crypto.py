"""实例凭据加密：AES-256-GCM，密钥由本地 keyfile 管理。"""

from __future__ import annotations

import base64
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_AAD = b"dbops-credential"


class CredentialCipher:
    def __init__(self, key_file: Path) -> None:
        self.key_file = Path(key_file)
        self._key = self._load_or_create()

    def _load_or_create(self) -> bytes:
        if self.key_file.exists():
            raw = self.key_file.read_bytes()
            if len(raw) != 32:
                raise ValueError(f"密钥文件长度非法: {self.key_file}")
            return raw
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        key = AESGCM.generate_key(bit_length=256)
        self.key_file.write_bytes(key)
        try:
            os.chmod(self.key_file, 0o600)
        except OSError:
            pass
        return key

    def encrypt(self, plain: str) -> str:
        nonce = os.urandom(12)
        payload = AESGCM(self._key).encrypt(nonce, plain.encode("utf-8"), _AAD)
        return base64.b64encode(nonce + payload).decode("ascii")

    def decrypt(self, token: str) -> str:
        raw = base64.b64decode(token)
        return AESGCM(self._key).decrypt(raw[:12], raw[12:], _AAD).decode("utf-8")
