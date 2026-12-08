# SPDX-License-Identifier: MIT
"""Пʼять стадій циклу. Мережеві виклики йдуть лише через переданий clients."""
from __future__ import annotations

import random
import time

from .amounts import amount_from_spec, resolve_percent, withdraw_eth
from .chain import (
    MIN_DEPOSIT_WEI,
    WEI,
    fee_eth,
    fmt_eth,
    gas_reserve_wei,
    receipt_ok,
    send_eth,
)
from .errors import Rejected, UpstreamDown, is_network
from .guardians import is_evm_address, verify_guardians
from .hlutil import eth_token_string, hl_error, spot_eth_qty

_DOWN = {
    "Bitget": "немає звʼязку з Bitget",
    "Unit": "немає звʼязку з Unit",
    "Hyperliquid": "немає звʼязку з Hyperliquid",
    "Ethereum": "немає звʼязку з Ethereum",
}


def _fail(stage: str, summary: str, spent=None, network: bool = False) -> dict:
    item = {"stage": stage, "ok": False, "summary": summary, "spent": spent or {}}
    if network:
        item["_network_stop"] = True
    return item


def _ok(stage: str, summary: str, spent: dict) -> dict:
    return {"stage": stage, "ok": True, "summary": summary, "spent": spent}


def _down(stage: str, exc: UpstreamDown) -> dict:
    return _fail(stage, _DOWN.get(getattr(exc, "service", ""), "немає звʼязку з мережею"), network=True)


def _adv(wcfg, key, default):
    data = getattr(wcfg, "advanced", None) or {}
    return data[key] if key in data else default


def _rng(clients):
    return getattr(clients, "rng", None) or random


def _mono(clients) -> float:
    fn = getattr(clients, "monotonic", None)
    return float(fn()) if fn else time.monotonic()


def _sleep(clients, seconds: float) -> None:
    if seconds and seconds > 0:
        fn = getattr(clients, "sleep", None) or time.sleep
        fn(float(seconds))


def _timeout_sec(wcfg, minutes_key: str) -> float:
    try:
        minutes = float(_adv(wcfg, minutes_key, 0) or 0)
    except (TypeError, ValueError):
        minutes = 0.0
    if minutes <= 0:
        try:
            minutes = float(_adv(wcfg, "network_wait_max_min", 0) or 0)
        except (TypeError, ValueError):
            minutes = 0.0
    if minutes <= 0:
        minutes = 30.0
    return minutes * 60.0


def _call(fn, service: str):
    try:
        return fn()
    except UpstreamDown:
        raise
    except Rejected:
        raise
    except Exception as exc:
        if is_network(exc):
            raise UpstreamDown(service) from None
        raise


def _eth_str(amount: float) -> str:
    text = f"{float(amount):.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


def _guard(stage, fn):
    try:
        return fn()
    except UpstreamDown as exc:
        return _down(stage, exc)
    except Rejected as exc:
        return _fail(stage, str(exc) or "дію відхилено")


def stage_bitget(wcfg, clients, live: bool) -> dict:
    def run():
        available = float(_call(lambda: clients.bitget.eth_available(), "Bitget"))
        amount = amount_from_spec(getattr(wcfg, "bitget_amount_eth", "0"), available, _rng(clients))
        if amount <= 0:
            return _fail("bitget", "сума виводу з Bitget не більша за нуль")
        if amount > available + 1e-12:
            return _fail("bitget", "на Bitget недостатньо ETH для цієї суми")
        if not live:
            return _ok("bitget", f"пробний прогін: з Bitget було б виведено {_eth_str(amount)} ETH", {"eth": amount})
        waiting = bool(_adv(wcfg, "bitget_wait_arrival", True))
        before = int(_call(lambda: clients.eth.get_balance_wei(wcfg.address), "Ethereum")) if waiting else 0
        _call(lambda: clients.bitget.withdraw(wcfg.address, _eth_str(amount)), "Bitget")
        if waiting:
            need = max(int(amount * WEI * 0.5), 1)
            timeout = float(_adv(wcfg, "bitget_wait_timeout_sec", 900) or 900)
            arrived = _wait_wei(
                clients,
                wcfg.address,
                lambda bal, before=before, need=need: bal >= before + need,
                timeout,
                5,
            )
            if arrived is None:
                return _fail("bitget", "ETH з Bitget не надійшов на гаманець")
        return _ok("bitget", f"з Bitget виведено {_eth_str(amount)} ETH на гаманець", {"eth": float(amount)})

    return _guard("bitget", run)


def _wait_wei(clients, address, predicate, timeout_sec, poll_sec):
    poll = max(float(poll_sec or 1), 0.001)
    timeout = max(float(timeout_sec or poll), poll)
    deadline = _mono(clients) + timeout
    steps = max(1, int(timeout / poll) + 1)
    for i in range(steps):
        bal = int(_call(lambda: clients.eth.get_balance_wei(address), "Ethereum"))
        if predicate(bal):
            return bal
        if _mono(clients) >= deadline or i + 1 == steps:
            return None
        _sleep(clients, poll)
    return None


def _unit_env(clients) -> str:
    env = getattr(getattr(clients, "unit", None), "environment", None)
    if env in ("mainnet", "testnet"):
        return env
    return "mainnet"


def _guardians_ok(gen: dict, *, destination_chain: str, destination_address: str, clients) -> bool:
    if str((gen or {}).get("status") or "").upper() != "OK":
        return False
    protocol = str((gen or {}).get("address") or "")
    if not is_evm_address(protocol):
        return False
    return verify_guardians(
        (gen or {}).get("signatures"),
        coin_type="ethereum",
        destination_chain=destination_chain,
        destination_address=destination_address,
        protocol_address=protocol,
        environment=_unit_env(clients),
    )


def _normalize_ops(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if "state" in payload:
            return [payload]
        for key in ("operations", "data", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def _tx_key(value) -> str:
    """Хеш без 0x і без хвоста «:індекс» (у доках Unit буває 0xhash:0)."""
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if ":" in text:
        text = text.split(":", 1)[0]
    return text


def _op_key(op) -> str:
    """Ідентичність операції Unit: operationId, інакше хеш джерела + час створення."""
    if not isinstance(op, dict):
        return ""
    oid = op.get("operationId") or op.get("opId") or op.get("id")
    if oid:
        return f"id:{oid}"
    return f"tx:{_tx_key(op.get('sourceTxHash'))}|{op.get('opCreatedAt') or ''}"


def _pick_op(ops: list, source_tx: str | None, protocol_address: str | None = None, skip=None):
    """Депозит шукає свій sourceTxHash. Вивід — найновішу ETH-операцію з Hyperliquid на цю адресу Unit.

    Якщо source_tx заданий і збігу немає, чужий done (навіть перший у списку) не береться.
    """
    if source_tx:
        wanted = _tx_key(source_tx)
        if not wanted:
            return None
        for op in ops:
            have = _tx_key(op.get("sourceTxHash"))
            if have and have == wanted:
                return op
        return None
    wanted_proto = str(protocol_address or "").strip().lower()
    ranked = list(ops)
    if any(op.get("opCreatedAt") for op in ranked):
        ranked = sorted(ranked, key=lambda op: str(op.get("opCreatedAt") or ""), reverse=True)
    for op in ranked:
        if skip and _op_key(op) in skip:
            continue  # була ще до нашого переказу — це не наш вивід
        if str(op.get("asset") or "").lower() != "eth":
            continue
        if str(op.get("sourceChain") or "").lower() != "hyperliquid":
            continue
        proto = str(op.get("protocolAddress") or "").strip().lower()
        if wanted_proto and proto != wanted_proto:
            continue
        return op
    return None


def _fee_wei(raw) -> float:
    """Поля комісії Unit уже в wei, включно з дробовим рядком."""
    if raw in (None, ""):
        return 0.0
    return float(raw)


def _ops_fee_eth(ops: list) -> float:
    total = 0.0
    for op in ops:
        if str(op.get("state") or "").lower() != "done":
            continue
        for key in ("destinationFeeAmount", "sweepFeeAmount"):
            total += _fee_wei(op.get(key))
    return total / WEI


def _poll_unit(clients, address: str, timeout_sec: float, poll_sec: float, source_tx: str | None, protocol_address: str | None = None, skip=None):
    poll = max(float(poll_sec or 1), 0.001)
    timeout = max(float(timeout_sec or poll), poll)
    deadline = _mono(clients) + timeout
    steps = max(1, int(timeout / poll) + 1)
    for i in range(steps):
        payload = _call(lambda: clients.unit.operations(address), "Unit")
        ops = _normalize_ops(payload)
        op = _pick_op(ops, source_tx, protocol_address, skip)
        if op is not None:
            state = str(op.get("state") or "").lower()
            if state in ("done", "failure"):
                return state, [op]
        if _mono(clients) >= deadline or i + 1 == steps:
            break
        _sleep(clients, poll)
    return "timeout", []


def _finish_unit(stage: str, state: str, ops: list, amount_eth: float, gas_fee: float) -> dict:
    if state == "failure":
        return _fail(stage, "Unit завершив операцію зі станом failure")
    if state != "done":
        return _fail(stage, "очікування операції Unit вичерпано")
    spent = {
        "eth": amount_eth,
        "fee_eth": gas_fee + _ops_fee_eth(ops),
        "volume": {"unit": 0.0, "hip3": 0.0, "perp": 0.0, "spot": 0.0},
    }
    if stage == "deposit":
        summary = f"депозит {_eth_str(amount_eth)} ETH через Unit завершено"
    else:
        summary = f"з Hyperliquid виведено {_eth_str(amount_eth)} ETH на гаманець"
    return _ok(stage, summary, spent)


def stage_deposit(wcfg, clients, live: bool) -> dict:
    def run():
        balance = int(_call(lambda: clients.eth.get_balance_wei(wcfg.address), "Ethereum"))
        gas_price = int(_call(lambda: clients.eth.gas_price_wei(), "Ethereum"))
        reserve = gas_reserve_wei(gas_price)
        percent = float((getattr(wcfg, "deposit_cfg", None) or {}).get("percent") or 0)
        desired = int(balance * percent / 100.0)
        send = min(desired, balance - reserve) if balance > reserve else 0
        if send < MIN_DEPOSIT_WEI:
            return _fail(
                "deposit",
                "сума депозиту менша за мінімум Unit 0.007 ETH — транзакцію не надіслано",
            )
        if not live:
            return _ok("deposit", f"пробний прогін: депозит {_eth_str(send)} ETH", {"eth": send / WEI})
        gen = _call(lambda: clients.unit.gen_deposit(wcfg.address), "Unit")
        if not _guardians_ok(
            gen,
            destination_chain="hyperliquid",
            destination_address=wcfg.address,
            clients=clients,
        ):
            return _fail("deposit", "підписи охоронців Unit не підтверджено — кошти не надіслано")
        tx_hash, receipt, price = send_eth(wcfg, clients, gen["address"], send)
        if not receipt_ok(receipt):
            return _fail("deposit", "транзакцію депозиту відхилено мережею")
        gas_fee = fee_eth(receipt, price)
        if not bool(_adv(wcfg, "deposit_wait_credit", True)):
            state, ops = _one_shot_unit(clients, wcfg.address, tx_hash, gen["address"])
        else:
            state, ops = _poll_unit(
                clients,
                wcfg.address,
                _timeout_sec(wcfg, "deposit_wait_timeout_min"),
                float(_adv(wcfg, "withdraw_poll_sec", 20) or 20),
                tx_hash,
                gen["address"],
            )
        return _finish_unit("deposit", state, ops, send / WEI, gas_fee)

    return _guard("deposit", run)


def _one_shot_unit(clients, address: str, source_tx: str | None, protocol_address: str | None = None, skip=None):
    payload = _call(lambda: clients.unit.operations(address), "Unit")
    ops = _normalize_ops(payload)
    op = _pick_op(ops, source_tx, protocol_address, skip)
    if op is not None:
        state = str(op.get("state") or "").lower()
        if state in ("done", "failure"):
            return state, [op]
    return "timeout", []


def stage_trade(wcfg, clients, live: bool) -> dict:
    """Торгівля: UETH → USDC, HIP-3 і перпи до цілей обсягу, назад у UETH. Деталі — pipeline/trading.py."""
    from .trading import TradeError, run_trade

    def run():
        try:
            out = run_trade(wcfg, clients, live)
        except TradeError as exc:
            return _fail("trade", str(exc) or "торгівля не вдалася")
        if out.get("dry"):
            coins = ", ".join(out["hip3"] + out["perps"])
            return _ok(
                "trade",
                f"пробний прогін торгівлі без ордерів: бюджет ~${out['budget']:.0f}, монети {coins}",
                {"volume": _empty_volume()},
            )
        vol = out["volume"]
        volume = _empty_volume()
        volume.update({"hip3": vol["hip3"], "perp": vol["perp"], "spot": vol["spot"]})
        if out["trades"] == 0:
            return _fail("trade", "не вдалося відкрити жодної позиції (мало коштів або ринки закриті)",
                         {"volume": volume})
        summary = (f"торгівля завершена: {out['trades']} угод, HIP-3 ${vol['hip3']:.0f}, "
                   f"перпи ${vol['perp']:.0f}, спот ${vol['spot']:.0f}")
        if out.get("dust"):
            summary += f"; дрібний залишок позиції (менше $10): {', '.join(out['dust'])}"
        return _ok("trade", summary, {"volume": volume, "rounds": out["trades"]})

    return _guard("trade", run)


def _empty_volume() -> dict:
    return {"unit": 0.0, "hip3": 0.0, "perp": 0.0, "spot": 0.0}


def stage_withdraw(wcfg, clients, live: bool) -> dict:
    def run():
        if live:
            from .trading import TradeError, unwind

            try:
                unwind(wcfg, clients)  # USDC і позиції після перерваної торгівлі → назад у UETH
            except TradeError as exc:
                return _fail("withdraw", str(exc) or "не вдалося підготувати кошти до виводу")
        state = _call(lambda: clients.hl.spot_user_state(wcfg.address), "Hyperliquid")
        balances = state.get("balances") if isinstance(state, dict) else state
        balance = spot_eth_qty(balances)
        amount = withdraw_eth(getattr(wcfg, "withdraw_amount", "all"), balance, _rng(clients))
        if amount <= 0:
            return _fail("withdraw", "сума виводу з Hyperliquid не більша за нуль")
        if not live:
            return _ok("withdraw", f"пробний прогін: вивід {_eth_str(amount)} ETH", {"eth": amount})
        gen = _call(lambda: clients.unit.gen_withdraw(wcfg.address), "Unit")
        if not _guardians_ok(
            gen,
            destination_chain="ethereum",
            destination_address=wcfg.address,
            clients=clients,
        ):
            return _fail("withdraw", "підписи охоронців Unit не підтверджено — вивід не надіслано")
        token = eth_token_string(_call(lambda: clients.hl.spot_meta(), "Hyperliquid"))
        seen = {_op_key(op) for op in _normalize_ops(_call(lambda: clients.unit.operations(wcfg.address), "Unit"))}
        sent = _call(
            lambda: clients.hl.spot_transfer(float(amount), gen["address"], token),
            "Hyperliquid",
        )
        if hl_error(sent):
            return _fail("withdraw", "spot-переказ на адресу Unit відхилено")
        if not bool(_adv(wcfg, "withdraw_wait", True)):
            state_name, ops = _one_shot_unit(clients, wcfg.address, None, gen["address"], seen)
        else:
            state_name, ops = _poll_unit(
                clients,
                wcfg.address,
                _timeout_sec(wcfg, "withdraw_wait_timeout_min"),
                float(_adv(wcfg, "withdraw_poll_sec", 20) or 20),
                None,
                gen["address"],
                seen,
            )
        return _finish_unit("withdraw", state_name, ops, float(amount), 0.0)

    return _guard("withdraw", run)


def stage_bitget_return(wcfg, clients, live: bool) -> dict:
    def run():
        if not is_evm_address(getattr(wcfg, "return_address", "") or ""):
            return _fail("bitget_return", "адреса повернення на Bitget некоректна")
        if bool(_adv(wcfg, "bitget_return_wait", True)):
            gas_price = int(_call(lambda: clients.eth.gas_price_wei(), "Ethereum"))
            reserve = gas_reserve_wei(gas_price)
            found = _wait_wei(
                clients,
                wcfg.address,
                lambda bal, reserve=reserve: bal > reserve,
                _timeout_sec(wcfg, "withdraw_wait_timeout_min"),
                5,
            )
            if found is None:
                return _fail("bitget_return", "ETH ще не повернувся на гаманець")
        balance = int(_call(lambda: clients.eth.get_balance_wei(wcfg.address), "Ethereum"))
        gas_price = int(_call(lambda: clients.eth.gas_price_wei(), "Ethereum"))
        reserve = gas_reserve_wei(gas_price)
        if balance <= reserve:
            return _fail("bitget_return", "балансу не вистачає на газ і додатну суму")
        percent = resolve_percent(getattr(wcfg, "bitget_return_percent", 100), _rng(clients))
        desired = int(balance * percent / 100.0)
        send = min(desired, balance - reserve)
        if send <= 0:
            return _fail("bitget_return", "балансу не вистачає на газ і додатну суму")
        if not live:
            return _ok("bitget_return", f"пробний прогін: повернення {fmt_eth(send)} ETH", {"eth": send / WEI})
        before = None
        if bool(_adv(wcfg, "bitget_return_wait_credit", False)):
            before = float(_call(lambda: clients.bitget.eth_available(), "Bitget"))
        _tx, receipt, price = send_eth(wcfg, clients, wcfg.return_address, send)
        if not receipt_ok(receipt):
            return _fail("bitget_return", "транзакцію повернення на Bitget відхилено")
        if before is not None:
            credited = _wait_credit(
                clients,
                before,
                send / WEI,
                _timeout_sec(wcfg, "network_wait_max_min"),
            )
            if not credited:
                return _fail("bitget_return", "Bitget не підтвердив зарахування ETH")
        return _ok(
            "bitget_return",
            f"на Bitget повернено {fmt_eth(send)} ETH",
            {"eth": send / WEI, "fee_eth": fee_eth(receipt, price)},
        )

    return _guard("bitget_return", run)


def _wait_credit(clients, before: float, amount_eth: float, timeout: float) -> bool:
    poll = 5.0
    timeout = max(float(timeout or poll), poll)
    deadline = _mono(clients) + timeout
    steps = max(1, int(timeout / poll) + 1)
    need = before + amount_eth * 0.5
    for i in range(steps):
        available = float(_call(lambda: clients.bitget.eth_available(), "Bitget"))
        if available + 1e-12 >= need:
            return True
        if _mono(clients) >= deadline or i + 1 == steps:
            return False
        _sleep(clients, poll)
    return False


STAGES = {
    "bitget": stage_bitget,
    "deposit": stage_deposit,
    "trade": stage_trade,
    "withdraw": stage_withdraw,
    "bitget_return": stage_bitget_return,
}
