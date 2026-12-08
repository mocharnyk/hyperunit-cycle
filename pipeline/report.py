# SPDX-License-Identifier: MIT
"""Звіти прогону: адреса, стадії, обсяги. Секрети вирізаються."""
from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

from .redact import arm, clear, report_address, scrub, strip_secrets


def _num(value) -> float:
    try:
        if value is None or value == "":
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _pick_delay(spec, rng=None) -> float:
    """Число повертається як є. «a-b» і список із двох меж — uniform."""
    rng = rng or random
    if isinstance(spec, bool):
        return 0.0
    if isinstance(spec, (int, float)):
        return float(spec)
    if isinstance(spec, (list, tuple)) and len(spec) >= 2:
        a, b = float(spec[0]), float(spec[1])
        lo, hi = (a, b) if a <= b else (b, a)
        if lo == hi:
            return lo
        return float(rng.uniform(lo, hi))
    text = str(spec).strip().replace(" ", "").replace(",", ".")
    if "-" in text:
        left, right = text.split("-", 1)
        a, b = float(left), float(right)
        lo, hi = (a, b) if a <= b else (b, a)
        if lo == hi:
            return lo
        return float(rng.uniform(lo, hi))
    return float(text)


def _volumes(results, price) -> dict:
    out = {"unit": 0.0, "hip3": 0.0, "perp": 0.0, "spot": 0.0}
    px = _num(price)
    for row in results or []:
        spent = row.get("spent") or {}
        volume = spent.get("volume") or {}
        for key in out:
            out[key] += _num(volume.get(key))
        if row.get("stage") in ("deposit", "withdraw") and not _num(volume.get("unit")):
            out["unit"] += _num(spent.get("eth")) * px
    return out


def _totals(results, price):
    px = _num(price)
    fees = 0.0
    for row in results or []:
        spent = row.get("spent") or {}
        fees += _num(spent.get("fees_usd"))
        fees += _num(spent.get("fee_eth")) * px
    return fees, sum(_volumes(results, price).values())


def _public_stages(results) -> list[dict]:
    rows = []
    for row in results or []:
        rows.append(
            {
                "stage": row.get("stage"),
                "ok": bool(row.get("ok")),
                "summary": row.get("summary"),
                "spent": strip_secrets(row.get("spent") or {}),
            }
        )
    return rows


def print_spent_report(results, price) -> None:
    address = report_address()
    volumes = _volumes(results, price)
    lines = [f"звіт {address}".rstrip(), f"ціна ETH: {_num(price):.2f} USD"]
    for row in _public_stages(results):
        mark = "ok" if row["ok"] else "помилка"
        lines.append(f"{row['stage']}: {mark} — {row['summary']} | {json.dumps(row['spent'], ensure_ascii=False)}")
    lines.append(
        "обсяги USD: "
        f"unit {volumes['unit']:.2f}, hip3 {volumes['hip3']:.2f}, "
        f"perp {volumes['perp']:.2f}, spot {volumes['spot']:.2f}"
    )
    print(scrub("\n".join(lines)), flush=True)


def save_run_report(wcfg, results, live, price) -> str:
    arm(wcfg)
    directory = Path(os.environ.get("HU_OUTPUT_DIR") or "output")
    directory.mkdir(parents=True, exist_ok=True)
    address = str(getattr(wcfg, "address", "") or "wallet")
    payload = {
        "address": address,
        "live": bool(live),
        "price_usd": _num(price) if price is not None else None,
        "volumes": _volumes(results, price),
        "stages": _public_stages(results),
    }
    text = scrub(json.dumps(strip_secrets(payload), ensure_ascii=False, indent=2))
    path = directory / f"{address}-{time.time_ns()}.json"
    path.write_text(text + "\n", encoding="utf-8")
    clear()
    return str(path)
