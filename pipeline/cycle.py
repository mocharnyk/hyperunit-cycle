# SPDX-License-Identifier: MIT
"""Точка входу циклу: пʼять стадій, ціна ETH і звіти."""
from __future__ import annotations

import re

from eth_account import Account

from .config import STAGES as STAGE_ORDER
from .errors import UpstreamDown, is_network
from .redact import arm, scrub
from .report import (
    _pick_delay,
    _totals,
    _volumes,
    print_spent_report,
    save_run_report,
)
from .stages import STAGES

_HEX64 = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
_HEX40 = re.compile(r"^(0x)?[0-9a-fA-F]{40}$")


def _clients_for(wcfg):
    existing = getattr(wcfg, "clients", None)
    if existing is not None:
        return existing
    from .clients import build_clients

    return build_clients(wcfg)


def _selected(account_keys, wcfg) -> list[str]:
    modules = getattr(wcfg, "modules", None)
    if account_keys is None:
        names = list(STAGE_ORDER)
    else:
        names = list(account_keys)
    chosen = []
    for name in STAGE_ORDER:
        if name not in names:
            continue
        if modules is None or bool(modules.get(name, False)):
            chosen.append(name)
    return chosen


def _network_result(stage: str, exc: BaseException) -> dict:
    service = getattr(exc, "service", "") if isinstance(exc, UpstreamDown) else ""
    summary = {
        "Bitget": "немає звʼязку з Bitget",
        "Unit": "немає звʼязку з Unit",
        "Hyperliquid": "немає звʼязку з Hyperliquid",
        "Ethereum": "немає звʼязку з Ethereum",
    }.get(service, "немає звʼязку з мережею")
    return {"stage": stage, "ok": False, "summary": summary, "spent": {}, "_network_stop": True}


def run_stage_list(account_keys, wcfg, live, is_cycle=False, assume_yes=False):
    """Пройти увімкнені стадії по порядку. Перша з ok=False зупиняє список."""
    del is_cycle, assume_yes
    arm(wcfg)
    plan = _selected(account_keys, wcfg)
    if not plan:
        return []
    try:
        clients = _clients_for(wcfg)
    except Exception as exc:
        if is_network(exc):
            return [_network_result(plan[0], exc)]
        raise
    results = []
    for name in plan:
        try:
            result = STAGES[name](wcfg, clients, bool(live))
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            if is_network(exc):
                result = _network_result(name, exc)
            else:
                result = {
                    "stage": name,
                    "ok": False,
                    "summary": f"помилка стадії: {type(exc).__name__}",
                    "spent": {},
                }
        leftover = getattr(wcfg, "leftover", None)
        if leftover and not result.get("ok"):
            result["summary"] = f"{result.get('summary', '')}; ⚠ відкриті позиції: {', '.join(leftover)}"
        results.append(result)
        print(scrub(f"  • {result.get('summary', '')}"), flush=True)
        if not result.get("ok"):
            break
    return results


def _address_from(value: str) -> str:
    text = (value or "").strip()
    if _HEX64.match(text):
        key = text if text.lower().startswith("0x") else "0x" + text
        return Account.from_key(key).address
    if _HEX40.match(text):
        return text if text.lower().startswith("0x") else "0x" + text
    raise ValueError("address")


def _public_clients(clients):
    if clients is not None:
        return clients
    try:
        from .clients import build_public_clients

        return build_public_clients()
    except Exception:
        return None


def _eth_price_usd(clients=None):
    """Середина ETH на Hyperliquid або публічний тікер Bitget. None, якщо обидва недоступні."""
    clients = _public_clients(clients)
    if clients is None:
        return None
    try:
        mids = clients.hl.all_mids("")
        if mids and mids.get("ETH") not in (None, ""):
            return float(mids["ETH"])
    except Exception:
        pass
    try:
        return float(clients.bitget.eth_ticker_usd())
    except Exception:
        return None


def _hl_funds_usd(address, clients=None):
    """Оцінка споту в USD (баланс × mid). None, якщо запит не вдався. Ключ у відповідь не потрапляє."""
    try:
        clients = _public_clients(clients)
        if clients is None:
            return None
        owner = _address_from(str(address))
        state = clients.hl.spot_user_state(owner)
        balances = state.get("balances") if isinstance(state, dict) else state
        mids = clients.hl.all_mids("") or {}
        total = 0.0
        for row in balances or []:
            coin = str(row.get("coin") or "")
            qty = float(row.get("total") or 0)
            upper = coin.upper()
            if coin in mids and mids[coin] not in (None, ""):
                px = float(mids[coin])
            elif upper in ("UETH", "ETH") and mids.get("ETH") not in (None, ""):
                px = float(mids["ETH"])
            elif upper in ("USDC", "USDT", "USDT0"):
                px = 1.0
            else:
                continue
            total += qty * px
        return float(total)
    except Exception:
        return None


__all__ = [
    "run_stage_list",
    "_eth_price_usd",
    "print_spent_report",
    "save_run_report",
    "_pick_delay",
    "_hl_funds_usd",
    "_totals",
    "_volumes",
]
