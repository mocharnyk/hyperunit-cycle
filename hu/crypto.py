"""Шифрування приватних ключів і проксі в БД (Fernet: AES-128-CBC + HMAC-SHA256).

Майстер-ключ лежить лише в .env (HU_MASTER_KEY), окремо від бази: копія hyperunit.db без .env
ключів не розкриває. Згенерувати: `python manage.py gen-master-key`.
"""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class CryptoError(Exception):
    pass


class Vault:
    def __init__(self, master_key: str):
        if not master_key:
            raise CryptoError("HU_MASTER_KEY не задано в .env — без нього ключі гаманців не зберегти")
        try:
            self._f = Fernet(master_key.encode())
        except Exception as e:  # noqa: BLE001
            raise CryptoError("HU_MASTER_KEY має неправильний формат (потрібен ключ Fernet)") from e

    def encrypt(self, plain: str) -> str:
        if not plain:
            return ""
        return self._f.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken as e:
            raise CryptoError("не вдалося розшифрувати (інший HU_MASTER_KEY?)") from e


def new_master_key() -> str:
    return Fernet.generate_key().decode()
