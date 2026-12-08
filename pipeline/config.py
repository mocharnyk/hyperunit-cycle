# SPDX-License-Identifier: MIT
"""Конфіг гаманця для циклу. Комісія builder завжди вимкнена, окремого вмикача немає."""
from __future__ import annotations

import os
import random

from eth_account import Account

from .amounts import resolve_percent

STAGES = ("bitget", "deposit", "trade", "withdraw", "bitget_return")


def _modules(raw: dict) -> dict:
    src = raw.get("modules")
    if not isinstance(src, dict):
        return {name: True for name in STAGES}
    return {name: bool(src[name]) if name in src else True for name in STAGES}


def _copy_hold(value, default):
    chosen = default if value is None else value
    if isinstance(chosen, (list, tuple)):
        return [float(x) for x in chosen]
    return chosen


class Config:
    def __init__(self, env_dict=None, botconfig_dict=None):
        env = dict(env_dict or {})
        raw = dict(botconfig_dict or {})
        self.bitget = {
            "api_key": str(env.get("BITGET_API_KEY") or ""),
            "api_secret": str(env.get("BITGET_API_SECRET") or ""),
            "api_passphrase": str(env.get("BITGET_API_PASSPHRASE") or ""),
        }
        self.eth_rpc_url = str(
            env.get("HU_ETH_RPC_URL")
            or env.get("ETH_RPC_URL")
            or os.environ.get("HU_ETH_RPC_URL")
            or os.environ.get("ETH_RPC_URL")
            or ""
        )
        self.modules = _modules(raw)
        advanced = raw.get("advanced") if isinstance(raw.get("advanced"), dict) else {}
        self.advanced = dict(advanced)
        self.module_gap_sec = self.advanced.get("module_gap_sec", [15, 30])
        self.bitget_amount_eth = raw.get("bitget_amount_eth", "80-100%")
        self.deposit_percent = raw.get("deposit_percent", "90-95")
        self.deposit_cfg = {"percent": resolve_percent(self.deposit_percent, random)}
        self.trade_hip3 = [str(item) for item in (raw.get("trade_hip3") or [])]
        self.trade_perp = raw.get("trade_perp", "pair")
        self.trade_single_coin = [str(item) for item in (raw.get("trade_single_coin") or [])]
        self.trade_target_hip3 = raw.get("trade_target_hip3", "800-1200")
        self.trade_target_perp = raw.get("trade_target_perp", "800-1200")
        self.trade_margin_pct = raw.get("trade_margin_pct", "50-95")
        self.trade_leverage = raw.get("trade_leverage", "5-7")
        self.trade_hold_minutes = _copy_hold(raw.get("trade_hold_minutes"), [0.5, 2])
        self.trade_gap_minutes = _copy_hold(raw.get("trade_gap_minutes"), [0.2, 1])
        self.limit_orders = bool(raw.get("limit_orders", False))
        self.disable_dex_abstraction = bool(raw.get("disable_dex_abstraction", True))
        self.withdraw_amount = raw.get("withdraw_amount", "all")
        self.bitget_return_percent = raw.get("bitget_return_percent", 100)
        self.private_key = ""
        self.address = ""
        self.return_address = ""
        self.proxy = ""
        self.clients = None
        self.leftover: list[str] = []  # позиції, які не вдалося закрити при зупинці/збої

    @property
    def builder(self):
        return {"enabled": False}

    def __repr__(self) -> str:
        return f"Config(address={self.address!r})"


def _settings_dict(base: Config) -> dict:
    return {
        "modules": dict(base.modules),
        "bitget_amount_eth": base.bitget_amount_eth,
        "deposit_percent": base.deposit_percent,
        "trade_hip3": list(base.trade_hip3),
        "trade_perp": base.trade_perp,
        "trade_single_coin": list(base.trade_single_coin),
        "trade_target_hip3": base.trade_target_hip3,
        "trade_target_perp": base.trade_target_perp,
        "trade_margin_pct": base.trade_margin_pct,
        "trade_leverage": base.trade_leverage,
        "trade_hold_minutes": base.trade_hold_minutes,
        "trade_gap_minutes": base.trade_gap_minutes,
        "limit_orders": base.limit_orders,
        "disable_dex_abstraction": base.disable_dex_abstraction,
        "withdraw_amount": base.withdraw_amount,
        "bitget_return_percent": base.bitget_return_percent,
        "advanced": dict(base.advanced),
    }


def clone_for_wallet(base: Config, private_key: str, return_address: str, proxy: str = "") -> Config:
    """Копія для одного гаманця. Приватний ключ лишається лише на цьому обʼєкті в памʼяті."""
    wallet = Config(
        {
            "BITGET_API_KEY": base.bitget.get("api_key", ""),
            "BITGET_API_SECRET": base.bitget.get("api_secret", ""),
            "BITGET_API_PASSPHRASE": base.bitget.get("api_passphrase", ""),
            "ETH_RPC_URL": base.eth_rpc_url,
        },
        _settings_dict(base),
    )
    key = (private_key or "").strip()
    wallet.private_key = key
    wallet.address = Account.from_key(key).address
    wallet.return_address = return_address or ""
    wallet.proxy = proxy or ""
    wallet.module_gap_sec = base.module_gap_sec
    wallet.deposit_cfg = {"percent": resolve_percent(base.deposit_percent, random)}
    wallet.advanced = dict(base.advanced)
    wallet.modules = dict(base.modules)
    wallet.clients = getattr(base, "clients", None)
    return wallet
