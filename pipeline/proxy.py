# SPDX-License-Identifier: MIT
"""Проксі гаманця. Пароль не потрапляє в mask_proxy."""
from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager

_proxy: contextvars.ContextVar[str] = contextvars.ContextVar("pipeline_proxy", default="")
_bitget_through: contextvars.ContextVar[bool] = contextvars.ContextVar("pipeline_bitget_proxy", default=False)

_URL = re.compile(r"^(https?|socks5h?)://[^\s/]+:\d{2,5}/?$")


class ProxyInvalid(ValueError):
    pass


def normalize_proxy(p: str) -> str:
    """http://user:pass@host:port | host:port:user:pass | host:port."""
    text = (p or "").strip()
    if not text:
        return ""
    if "://" in text:
        if not _URL.match(text):
            raise ProxyInvalid("проксі: очікую http://user:pass@host:port")
        return text.rstrip("/")
    parts = text.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{parts[0]}:{parts[1]}"
    if len(parts) == 4 and parts[1].isdigit():
        host, port, user, password = parts
        return f"http://{user}:{password}@{host}:{port}"
    raise ProxyInvalid("проксі: формат http://user:pass@host:port, host:port:user:pass або host:port")


def mask_proxy(p: str) -> str:
    if not p:
        return ""
    match = re.match(r"^([a-z0-9]+)://(?:[^@]*@)?([^:/]+):(\d+)", p)
    if not match:
        return "задано"
    host = match.group(2)
    if len(host) > 8:
        host = host[:3] + "…" + host[-4:]
    return f"{match.group(1)}://{host}:{match.group(3)}"


def current_proxy(*, for_bitget: bool = False) -> str:
    """Проксі гаманця для Unit і Ethereum. Bitget — лише якщо bitget_through_proxy."""
    proxy = _proxy.get()
    if not proxy:
        return ""
    if for_bitget and not _bitget_through.get():
        return ""
    return proxy


@contextmanager
def account_proxy(proxy, bitget_through_proxy=False):
    token_proxy = _proxy.set(proxy or "")
    token_flag = _bitget_through.set(bool(bitget_through_proxy))
    try:
        yield proxy or ""
    finally:
        _proxy.reset(token_proxy)
        _bitget_through.reset(token_flag)
