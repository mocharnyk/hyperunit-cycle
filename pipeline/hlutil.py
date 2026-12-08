# SPDX-License-Identifier: MIT
"""Допоміжні речі Hyperliquid: токен ETH і назви монет. Аргумент builder сюди не передається."""
from __future__ import annotations

import math

from .errors import Rejected


def eth_token_string(spot_meta: dict) -> str:
    tokens = (spot_meta or {}).get("tokens") or []
    chosen = next((token for token in tokens if token.get("name") == "UETH"), None)
    if chosen is None:
        chosen = next((token for token in tokens if token.get("name") == "ETH"), None)
    if chosen is None:
        raise Rejected("у spot meta немає токена ETH")
    name = str(chosen["name"])
    token_id = chosen.get("tokenId")
    if token_id:
        return f"{name}:{token_id}"
    return name


def dex_of(coin: str) -> str:
    if ":" in coin:
        return coin.split(":", 1)[0]
    return ""


def universe_by_name(meta: dict) -> dict:
    return {item.get("name"): item for item in (meta or {}).get("universe") or [] if item.get("name")}


def hl_error(response) -> str:
    if not isinstance(response, dict):
        return ""
    if str(response.get("status") or "").lower() == "err":
        text = str(response.get("response") or "ордер відхилено")
        return text[:180]
    return ""


def floor_size(value: float, decimals: int) -> float:
    places = max(0, int(decimals))
    scale = 10**places
    return math.floor(float(value) * scale + 1e-12) / scale


def spot_eth_qty(balances) -> float:
    rows = balances or []
    found = {}
    for row in rows:
        found[str(row.get("coin") or "").upper()] = float(row.get("total") or 0)
    if "UETH" in found:
        return found["UETH"]
    return found.get("ETH", 0.0)


def hip3_coin(ticker: str) -> str:
    name = str(ticker).strip().upper()
    if ":" in name:
        return name
    return f"xyz:{name}"
