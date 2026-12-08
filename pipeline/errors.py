# SPDX-License-Identifier: MIT
"""Помилки циклу. Повідомлення без секретів."""
from __future__ import annotations


class UpstreamDown(Exception):
    """Немає зʼєднання з біржею, Unit або мережею. У тексті лише назва сервісу."""

    def __init__(self, service: str):
        self.service = service
        super().__init__(service)


class Rejected(Exception):
    """Біржа або протокол відхилили дію. Текст уже безпечний для логу."""


class BitgetError(Exception):
    """Помилка Bitget без ключів і без тіла відповіді."""


_CONN_NAMES = {
    "ConnectionError",
    "Timeout",
    "TimeoutError",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "ConnectError",
    "NetworkError",
    "TransportError",
    "SSLError",
}


def is_network(exc: BaseException) -> bool:
    if isinstance(exc, (UpstreamDown, ConnectionError, TimeoutError)):
        return True
    return type(exc).__name__ in _CONN_NAMES
