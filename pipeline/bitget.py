# SPDX-License-Identifier: MIT
"""Bitget v2: підпис HMAC і вивід ETH. Секрет у лог не пишеться."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from .errors import BitgetError, Rejected, UpstreamDown, is_network
from .proxy import current_proxy

BITGET_BASE = "https://api.bitget.com"
_KEYS: dict | None = None


def use_keys(cfg) -> None:
    """Запамʼятати cfg.bitget для наступних викликів (sweep). Значення не логуються."""
    global _KEYS
    bitget = getattr(cfg, "bitget", None) or {}
    _KEYS = {
        "api_key": str(bitget.get("api_key") or ""),
        "api_secret": str(bitget.get("api_secret") or ""),
        "api_passphrase": str(bitget.get("api_passphrase") or ""),
    }


def signed_headers(keys: dict, timestamp: str, method: str, path: str, body: str = "") -> dict:
    """sign = base64(hmac_sha256(secret, timestamp + METHOD + requestPath + body))."""
    method_up = method.upper()
    message = f"{timestamp}{method_up}{path}{body}"
    digest = hmac.new(str(keys["api_secret"]).encode(), message.encode(), hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode()
    return {
        "ACCESS-KEY": str(keys["api_key"]),
        "ACCESS-SIGN": sign,
        "ACCESS-TIMESTAMP": str(timestamp),
        "ACCESS-PASSPHRASE": str(keys["api_passphrase"]),
        "Content-Type": "application/json",
        "locale": "en-US",
    }


def _keys_from(wcfg=None) -> dict:
    if wcfg is not None:
        bitget = getattr(wcfg, "bitget", None) or {}
        if all(bitget.get(name) for name in ("api_key", "api_secret", "api_passphrase")):
            return {
                "api_key": str(bitget["api_key"]),
                "api_secret": str(bitget["api_secret"]),
                "api_passphrase": str(bitget["api_passphrase"]),
            }
    if _KEYS and all(_KEYS.values()):
        return dict(_KEYS)
    raise Rejected("ключі Bitget не задані")


def _client():
    import httpx

    proxy = current_proxy(for_bitget=True)
    kwargs = {"base_url": BITGET_BASE, "timeout": 30.0}
    if not proxy:
        return httpx.Client(**kwargs)
    try:
        return httpx.Client(proxy=proxy, **kwargs)
    except TypeError:
        return httpx.Client(proxies=proxy, **kwargs)


def _request(method: str, path: str, body: str = "", wcfg=None) -> dict:
    keys = _keys_from(wcfg)
    timestamp = str(int(time.time() * 1000))
    headers = signed_headers(keys, timestamp, method, path, body)
    try:
        with _client() as client:
            if method.upper() == "GET":
                response = client.get(path, headers=headers)
            else:
                response = client.request(method.upper(), path, content=body.encode(), headers=headers)
    except Exception as exc:
        if is_network(exc):
            raise UpstreamDown("Bitget") from None
        raise UpstreamDown("Bitget") from None
    try:
        payload = response.json()
    except Exception as exc:
        raise Rejected("Bitget повернув не JSON") from exc
    if response.status_code != 200 or str(payload.get("code")) != "00000":
        raise Rejected("Bitget відхилив запит")
    return payload


def eth_available(wcfg=None) -> float:
    payload = _request("GET", "/api/v2/spot/account/assets?coin=ETH", wcfg=wcfg)
    rows = payload.get("data") or []
    for row in rows:
        if str(row.get("coin", "")).upper() == "ETH":
            return float(row.get("available") or 0)
    return 0.0


def withdraw_eth(address: str, size: str, wcfg=None) -> dict:
    body = json.dumps(
        {
            "coin": "ETH",
            "transferType": "on_chain",
            "address": address,
            "chain": "ETH",
            "size": size,
        },
        separators=(",", ":"),
    )
    return _request("POST", "/api/v2/spot/wallet/withdrawal", body, wcfg=wcfg)


def eth_ticker_usd() -> float:
    import httpx

    proxy = current_proxy(for_bitget=True)
    kwargs = {"base_url": BITGET_BASE, "timeout": 20.0}
    try:
        client_cls_kwargs = dict(kwargs)
        if proxy:
            try:
                client = httpx.Client(proxy=proxy, **client_cls_kwargs)
            except TypeError:
                client = httpx.Client(proxies=proxy, **client_cls_kwargs)
        else:
            client = httpx.Client(**client_cls_kwargs)
        with client:
            response = client.get("/api/v2/spot/market/tickers?symbol=ETHUSDT")
            payload = response.json()
    except Exception as exc:
        if is_network(exc):
            raise UpstreamDown("Bitget") from None
        raise Rejected("немає публічної ціни ETH") from None
    data = payload.get("data") or []
    row = data[0] if isinstance(data, list) and data else {}
    for key in ("lastPr", "last", "close"):
        if row.get(key) not in (None, ""):
            return float(row[key])
    raise Rejected("немає публічної ціни ETH")


def _sub_rows(item: dict) -> list:
    rows = item.get("assetsList")
    if rows is None:
        rows = item.get("assets") or []
    return rows


def sweep_all_subs_to_main(coin: str = "ETH", log=None) -> float:
    """Переказ ETH із субакаунтів на мейн. Якщо список не відкрився — чиста помилка без секретів."""
    if not _KEYS or not all(_KEYS.values()):
        return 0.0
    try:
        info = _request("GET", "/api/v2/spot/account/info")
        main_id = str((info.get("data") or {}).get("userId") or "")
        listed = _request("GET", f"/api/v2/spot/account/subaccount-assets?coin={coin}")
    except Rejected as exc:
        raise BitgetError("не вдалося отримати список субакаунтів Bitget") from exc
    except UpstreamDown as exc:
        raise BitgetError("не вдалося отримати список субакаунтів Bitget") from exc
    if not main_id:
        raise BitgetError("не вдалося отримати список субакаунтів Bitget")
    subs = listed.get("data") or []
    moved = 0.0
    for sub in subs:
        user_id = str(sub.get("userId") or "")
        if not user_id or user_id == main_id:
            continue
        available = 0.0
        for row in _sub_rows(sub):
            if str(row.get("coin", "")).upper() == coin.upper():
                available = float(row.get("available") or 0)
                break
        if available <= 0:
            continue
        size = f"{available:.8f}".rstrip("0").rstrip(".")
        body = json.dumps(
            {
                "fromType": "spot",
                "toType": "spot",
                "amount": size,
                "coin": coin,
                "fromUserId": user_id,
                "toUserId": main_id,
            },
            separators=(",", ":"),
        )
        try:
            _request("POST", "/api/v2/spot/wallet/subaccount-transfer", body)
        except (Rejected, UpstreamDown) as exc:
            raise BitgetError("не вдалося отримати список субакаунтів Bitget") from exc
        moved += available
        if log:
            log(f"субакаунт …{user_id[-4:]}: {size} {coin}")
    return moved


class LiveBitget:
    """Тонка обгортка: стадії кличуть її, тести підміняють клієнта цілком."""

    def __init__(self, wcfg):
        self.wcfg = wcfg

    def eth_available(self) -> float:
        return eth_available(self.wcfg)

    def withdraw(self, address: str, size: str) -> dict:
        return withdraw_eth(address, size, self.wcfg)

    def eth_ticker_usd(self) -> float:
        return eth_ticker_usd()
