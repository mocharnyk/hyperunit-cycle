"""Параметри циклу, які редагуються з дашборда і лежать у БД.

pipeline.config.Config отримує цей словник напряму.
"""
from __future__ import annotations

import copy
import json
import re

from .db import Database

STAGES = ["bitget", "deposit", "trade", "withdraw", "bitget_return"]
STAGE_NAMES = {
    "bitget": "Вивід з Bitget",
    "deposit": "Депозит на Hyperliquid (Unit)",
    "trade": "Торгівля / обсяг",
    "withdraw": "Вивід з Hyperliquid (Unit)",
    "bitget_return": "Повернення на Bitget",
}

DEFAULTS: dict = {
    "modules": {k: True for k in STAGES},
    "randomize_wallets": False,
    "resume_failed": False,
    "limit_orders": False,
    "proxy_bitget": False,
    "disable_dex_abstraction": True,
    "bitget_amount_eth": "80-100%",
    "deposit_percent": "90-95",
    "trade_hip3": ["NVDA", "TSLA", "AAPL", "MSFT", "GOLD", "SP500"],
    "trade_perp": "pair",
    "trade_single_coin": ["BTC", "ETH", "SOL", "BNB", "XRP", "HYPE", "NEAR"],
    "trade_target_hip3": "800-1200",
    "trade_target_perp": "800-1200",
    "trade_margin_pct": "50-95",
    "trade_leverage": "5-7",
    "trade_hold_minutes": [0.5, 2],
    "trade_gap_minutes": [0.2, 1],
    "withdraw_amount": "all",
    "bitget_return_percent": 100,
    "advanced": {
        "module_gap_sec": [15, 30],
        "bitget_wait_arrival": True,
        "bitget_wait_timeout_sec": 900,
        "bitget_withdraw_unlock_wait_min": 30,
        "deposit_wait_credit": True,
        "deposit_wait_timeout_min": 0,
        "network_wait_max_min": 30,
        "trade_reserve_usdc": 1.0,
        "trade_size_jitter": 0.35,
        "withdraw_wait": True,
        "withdraw_wait_timeout_min": 30,
        "withdraw_poll_sec": 20,
        "bitget_return_wait": True,
        "bitget_return_wait_credit": True,
    },
}

BOOL_KEYS = ["randomize_wallets", "resume_failed", "limit_orders", "proxy_bitget", "disable_dex_abstraction"]
# «вилка»: число, "a-b" (опційно з %), для bitget_amount_eth ще "all" і "NN%"
RANGE_KEYS = ["deposit_percent", "trade_target_hip3", "trade_target_perp", "trade_margin_pct",
              "trade_leverage", "bitget_return_percent"]
LIST_KEYS = ["trade_hip3", "trade_single_coin"]
MINUTE_KEYS = ["trade_hold_minutes", "trade_gap_minutes"]
ADV_NUM = ["bitget_wait_timeout_sec", "bitget_withdraw_unlock_wait_min", "deposit_wait_timeout_min",
           "network_wait_max_min", "trade_reserve_usdc", "trade_size_jitter", "withdraw_wait_timeout_min",
           "withdraw_poll_sec"]
ADV_BOOL = ["bitget_wait_arrival", "deposit_wait_credit", "withdraw_wait", "bitget_return_wait",
            "bitget_return_wait_credit"]

_NUM = r"\d+(?:\.\d+)?"
_RANGE = re.compile(rf"^\s*{_NUM}\s*(?:-\s*{_NUM})?\s*%?\s*$")
_TICKER = re.compile(r"^[A-Za-z0-9]{1,12}$")


class ConfigInvalid(ValueError):
    pass


def _range(key: str, v) -> str | float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if v < 0:
            raise ConfigInvalid(f"{key}: не може бути відʼємним")
        return v
    s = str(v).strip().replace(",", ".").replace(" ", "")
    if not _RANGE.match(s):
        raise ConfigInvalid(f"{key}: очікую число або вилку на кшталт 90-95, отримано «{v}»")
    lo_hi = [float(x) for x in s.rstrip("%").split("-")]
    if len(lo_hi) == 2 and lo_hi[0] > lo_hi[1]:
        raise ConfigInvalid(f"{key}: ліва межа більша за праву")
    return s


def _minutes(key: str, v) -> float | list[float]:
    if isinstance(v, (list, tuple)) and len(v) == 2:
        lo, hi = float(v[0]), float(v[1])
    else:
        s = str(v).strip().replace(",", ".").replace(" ", "")
        parts = s.split("-")
        try:
            if len(parts) == 1:
                x = float(parts[0])
                if x < 0:
                    raise ValueError
                return x
            lo, hi = float(parts[0]), float(parts[1])
        except ValueError as e:
            raise ConfigInvalid(f"{key}: очікую хвилини, напр. 0.5-2") from e
    if lo < 0 or hi < lo:
        raise ConfigInvalid(f"{key}: неправильна вилка хвилин")
    return [lo, hi]


def _tickers(key: str, v) -> list[str]:
    items = v if isinstance(v, list) else re.split(r"[,\s;]+", str(v or ""))
    out = []
    for t in items:
        t = str(t).strip().upper()
        if not t:
            continue
        if not _TICKER.match(t):
            raise ConfigInvalid(f"{key}: дивний тікер «{t}»")
        if t not in out:
            out.append(t)
    return out


def normalize(raw: dict) -> dict:
    """Перевірити й привести до формату pipeline. Невідомі ключі відкидаються."""
    if not isinstance(raw, dict):
        raise ConfigInvalid("налаштування мають бути обʼєктом")
    cfg = copy.deepcopy(DEFAULTS)
    mods = raw.get("modules") or {}
    for k in STAGES:
        if k in mods:
            cfg["modules"][k] = bool(mods[k])
    for k in BOOL_KEYS:
        if k in raw:
            cfg[k] = bool(raw[k])
    if "bitget_amount_eth" in raw:
        v = str(raw["bitget_amount_eth"]).strip().lower()
        cfg["bitget_amount_eth"] = "all" if v in ("all", "max", "все", "всё", "100%") else _range("bitget_amount_eth", v)
    for k in RANGE_KEYS:
        if k in raw:
            cfg[k] = _range(k, raw[k])
    for k in LIST_KEYS:
        if k in raw:
            cfg[k] = _tickers(k, raw[k])
    for k in MINUTE_KEYS:
        if k in raw:
            cfg[k] = _minutes(k, raw[k])
    if "trade_perp" in raw:
        v = str(raw["trade_perp"]).strip().lower()
        if v not in ("none", "pair", "single"):
            raise ConfigInvalid("trade_perp: none, pair або single")
        cfg["trade_perp"] = v
    if "withdraw_amount" in raw:
        v = str(raw["withdraw_amount"]).strip().lower()
        cfg["withdraw_amount"] = "all" if v in ("all", "все", "всё") else _range("withdraw_amount", v)
    adv = raw.get("advanced") or {}
    if "module_gap_sec" in adv:
        cfg["advanced"]["module_gap_sec"] = _minutes("module_gap_sec", adv["module_gap_sec"])
    for k in ADV_NUM:
        if k in adv:
            try:
                x = float(adv[k])
            except (TypeError, ValueError) as e:
                raise ConfigInvalid(f"advanced.{k}: потрібне число") from e
            if x < 0:
                raise ConfigInvalid(f"advanced.{k}: не може бути відʼємним")
            cfg["advanced"][k] = x
    for k in ADV_BOOL:
        if k in adv:
            cfg["advanced"][k] = bool(adv[k])
    if cfg["modules"]["trade"] and not cfg["trade_hip3"] and cfg["trade_perp"] == "none":
        raise ConfigInvalid("торгівля увімкнена, але не вибрано ні HIP-3, ні перпів")
    return cfg


def load(db: Database) -> dict:
    row = db.one("SELECT value FROM kv WHERE key='config'")
    if not row:
        return copy.deepcopy(DEFAULTS)
    try:
        return normalize(json.loads(row["value"]))
    except (ValueError, ConfigInvalid):
        return copy.deepcopy(DEFAULTS)


def save(db: Database, cfg: dict) -> dict:
    cfg = normalize(cfg)
    db.execute("INSERT INTO kv(key, value) VALUES('config', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (json.dumps(cfg, ensure_ascii=False),))
    return cfg


def enabled_stages(cfg: dict) -> list[str]:
    return [k for k in STAGES if cfg["modules"].get(k)]
