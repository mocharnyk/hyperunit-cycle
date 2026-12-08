# SPDX-License-Identifier: MIT
"""Текст звітів без приватних ключів, секретів API і паролів проксі."""
from __future__ import annotations

import contextvars

_secrets: contextvars.ContextVar[tuple] = contextvars.ContextVar("pipeline_secrets", default=())
_address: contextvars.ContextVar[str] = contextvars.ContextVar("pipeline_address", default="")

_DROP = {
    "private_key",
    "api_secret",
    "api_passphrase",
    "api_key",
    "passphrase",
    "proxy",
    "pk",
    "secret",
}


def proxy_password(proxy: str) -> str:
    if "://" in (proxy or "") and "@" in proxy:
        auth = proxy.split("://", 1)[1].rsplit("@", 1)[0]
        if ":" in auth:
            return auth.split(":", 1)[1]
    return ""


def collect_secrets(wcfg) -> tuple[str, ...]:
    found: list[str] = []
    key = str(getattr(wcfg, "private_key", "") or "")
    if key:
        found.append(key)
        if key.lower().startswith("0x"):
            found.append(key[2:])
        elif len(key) == 64:
            found.append("0x" + key)
    bitget = getattr(wcfg, "bitget", None) or {}
    for name in ("api_key", "api_secret", "api_passphrase"):
        value = str(bitget.get(name) or "")
        if value:
            found.append(value)
    proxy = str(getattr(wcfg, "proxy", "") or "")
    password = proxy_password(proxy)
    if password:
        found.append(password)
    if "@" in proxy:
        found.append(proxy)
    unique: list[str] = []
    for item in found:
        if len(item) >= 6 and item not in unique:
            unique.append(item)
    return tuple(unique)


def arm(wcfg) -> None:
    _secrets.set(collect_secrets(wcfg))
    _address.set(str(getattr(wcfg, "address", "") or ""))


def clear() -> None:
    _secrets.set(())


def report_address() -> str:
    return _address.get()


def scrub(text: str) -> str:
    redacted = text
    for secret in sorted(_secrets.get(), key=len, reverse=True):
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "***")
    return redacted


def strip_secrets(obj):
    if isinstance(obj, dict):
        return {key: strip_secrets(value) for key, value in obj.items() if str(key) not in _DROP}
    if isinstance(obj, list):
        return [strip_secrets(value) for value in obj]
    return obj
