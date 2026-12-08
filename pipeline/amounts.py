# SPDX-License-Identifier: MIT
"""Розбір сум і відсотків: число, вилка a-b, опційний %, all/max."""
from __future__ import annotations

import random

_ALL = {"all", "max", "100%", "все", "всё"}
DUST_ETH = 1e-6


def _rng(rng):
    return rng or random


def _range_value(spec: str, rng) -> float:
    if "-" not in spec:
        return float(spec)
    left, right = spec.split("-", 1)
    a, b = float(left), float(right)
    lo, hi = (a, b) if a <= b else (b, a)
    if lo == hi:
        return lo
    return float(_rng(rng).uniform(lo, hi))


def resolve_number(spec, rng=None) -> float:
    """Число, список [a, b] або рядок «a-b» / «a-b%»."""
    if isinstance(spec, bool):
        raise ValueError("очікую число")
    if isinstance(spec, (int, float)):
        return float(spec)
    if isinstance(spec, (list, tuple)):
        if len(spec) == 1:
            return float(spec[0])
        if len(spec) >= 2:
            a, b = float(spec[0]), float(spec[1])
            lo, hi = (a, b) if a <= b else (b, a)
            if lo == hi:
                return lo
            return float(_rng(rng).uniform(lo, hi))
        raise ValueError("порожня вилка")
    text = str(spec).strip().lower().replace(" ", "").replace(",", ".")
    if text.endswith("%"):
        text = text[:-1]
    return _range_value(text, rng)


def resolve_percent(spec, rng=None) -> float:
    """Відсоток: число, «a-b», «all»/«max»/«100%» → 100."""
    if isinstance(spec, str):
        token = spec.strip().lower().replace(" ", "")
        if token in _ALL:
            return 100.0
    return resolve_number(spec, rng)


def amount_from_spec(spec, available: float, rng=None) -> float:
    """Сума ETH: all/max/100% = увесь available; з % — частка available; інакше абсолют."""
    if isinstance(spec, (int, float)) and not isinstance(spec, bool):
        return float(spec)
    text = str(spec).strip().lower().replace(" ", "").replace(",", ".")
    if text in _ALL:
        return float(available)
    percent = text.endswith("%")
    if percent:
        text = text[:-1]
    value = _range_value(text, rng)
    if percent:
        return float(available) * value / 100.0
    return value


def withdraw_eth(spec, balance: float, rng=None) -> float:
    """«all» — баланс мінус дрібний пил. Не більше за сам баланс."""
    text = str(spec).strip().lower().replace(" ", "")
    if text in {"all", "max", "все", "всё"}:
        amount = max(0.0, float(balance) - DUST_ETH)
    else:
        amount = amount_from_spec(spec, balance, rng)
    return max(0.0, min(float(amount), float(balance)))
