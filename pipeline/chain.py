# SPDX-License-Identifier: MIT
"""Відправка ETH. Приватний ключ лишається в памʼяті й не потрапляє в квитанцію логу."""
from __future__ import annotations

from eth_account import Account
from eth_utils import to_checksum_address

from .errors import Rejected, UpstreamDown, is_network

WEI = 10**18
GAS_LIMIT = 21_000
MIN_DEPOSIT_WEI = 7 * 10**15  # 0.007 ETH
RESERVE_FLOOR_WEI = 2 * 10**15  # 0.002 ETH


def gas_reserve_wei(gas_price_wei: int) -> int:
    return max(RESERVE_FLOOR_WEI, 2 * GAS_LIMIT * int(gas_price_wei))


def fmt_eth(wei: int) -> str:
    text = f"{wei / WEI:.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


def send_eth(wcfg, clients, to: str, amount_wei: int) -> tuple[str, dict, int]:
    eth = clients.eth
    try:
        gas_price = int(eth.gas_price_wei())
        tx = {
            "to": to_checksum_address(to),
            "value": int(amount_wei),
            "gas": GAS_LIMIT,
            "gasPrice": gas_price,
            "nonce": int(eth.nonce(wcfg.address)),
            "chainId": int(eth.chain_id()),
        }
        signed = Account.sign_transaction(tx, wcfg.private_key)
        raw = getattr(signed, "raw_transaction", None)
        if raw is None:
            raw = signed.rawTransaction
        tx_hash = eth.send_raw(raw)
        receipt = eth.wait_receipt(tx_hash)
    except UpstreamDown:
        raise
    except Exception as exc:
        if is_network(exc):
            raise UpstreamDown("Ethereum") from None
        raise Rejected("не вдалося надіслати ETH") from None
    return str(tx_hash), receipt, gas_price


def receipt_ok(receipt) -> bool:
    if receipt is None:
        return False
    getter = getattr(receipt, "get", None)
    status = getter("status", 0) if getter else getattr(receipt, "status", 0)
    try:
        return int(status) == 1
    except (TypeError, ValueError):
        return False


def fee_eth(receipt, gas_price: int) -> float:
    getter = getattr(receipt, "get", None)
    if getter:
        gas_used = int(getter("gasUsed") or GAS_LIMIT)
        effective = getter("effectiveGasPrice")
    else:
        gas_used = int(getattr(receipt, "gasUsed", GAS_LIMIT) or GAS_LIMIT)
        effective = getattr(receipt, "effectiveGasPrice", None)
    price = int(effective if effective not in (None, "") else gas_price)
    return gas_used * price / WEI
