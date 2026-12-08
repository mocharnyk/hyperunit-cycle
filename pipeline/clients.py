# SPDX-License-Identifier: MIT
"""Живі клієнти Bitget, Unit, Ethereum і Hyperliquid. Імпорт SDK — лише під час виклику."""
from __future__ import annotations

import os
import random
import time

from .bitget import LiveBitget
from .errors import Rejected, UpstreamDown, is_network
from .proxy import current_proxy

UNIT_MAINNET = "https://api.hyperunit.xyz"
PUBLIC_ETH_RPC = "https://ethereum.publicnode.com"


class _Bundle:
    def __init__(self, **parts):
        self.__dict__.update(parts)


def _httpx_client(base_url: str, proxy: str, timeout: float):
    import httpx

    kwargs = {"base_url": base_url, "timeout": timeout}
    if not proxy:
        return httpx.Client(**kwargs)
    try:
        return httpx.Client(proxy=proxy, **kwargs)
    except TypeError:
        return httpx.Client(proxies=proxy, **kwargs)


class LiveUnit:
    def __init__(self):
        base = (os.environ.get("UNIT_API_BASE") or UNIT_MAINNET).rstrip("/")
        self.base = base
        self.environment = "testnet" if "hyperunit-testnet" in base else "mainnet"

    def _get(self, path: str):
        try:
            with _httpx_client(self.base, current_proxy(for_bitget=False), 30.0) as client:
                response = client.get(path)
                response.raise_for_status()
                return response.json()
        except Exception as exc:
            if is_network(exc):
                raise UpstreamDown("Unit") from None
            raise Rejected("Unit відхилив запит") from None

    def gen_deposit(self, hl_address: str) -> dict:
        return self._get(f"/gen/ethereum/hyperliquid/eth/{hl_address}")

    def gen_withdraw(self, eth_address: str) -> dict:
        return self._get(f"/gen/hyperliquid/ethereum/eth/{eth_address}")

    def operations(self, address: str):
        return self._get(f"/operations/{address}")


class LiveEth:
    def __init__(self, wcfg):
        self.wcfg = wcfg
        self._w3 = None

    def _web3(self):
        if self._w3 is not None:
            return self._w3
        url = str(getattr(self.wcfg, "eth_rpc_url", "") or "").strip() or PUBLIC_ETH_RPC
        from web3 import Web3

        request_kwargs = {}
        proxy = current_proxy(for_bitget=False)
        if proxy:
            request_kwargs["proxies"] = {"http": proxy, "https": proxy}
        self._w3 = Web3(Web3.HTTPProvider(url, request_kwargs=request_kwargs))
        return self._w3

    def _call(self, fn):
        try:
            return fn()
        except (Rejected, UpstreamDown):
            raise
        except Exception as exc:
            if is_network(exc):
                raise UpstreamDown("Ethereum") from None
            raise Rejected("немає відповіді Ethereum RPC") from None

    def get_balance_wei(self, address: str) -> int:
        return int(self._call(lambda: self._web3().eth.get_balance(address)))

    def gas_price_wei(self) -> int:
        return int(self._call(lambda: self._web3().eth.gas_price))

    def chain_id(self) -> int:
        return int(self._call(lambda: self._web3().eth.chain_id))

    def nonce(self, address: str) -> int:
        return int(self._call(lambda: self._web3().eth.get_transaction_count(address)))

    def send_raw(self, raw: bytes) -> str:
        def run():
            sent = self._web3().eth.send_raw_transaction(raw)
            return sent.hex() if hasattr(sent, "hex") else str(sent)

        return self._call(run)

    def wait_receipt(self, tx_hash: str):
        return self._call(lambda: self._web3().eth.wait_for_transaction_receipt(tx_hash, timeout=180))


class LiveHL:
    """Виклики офіційного SDK. Аргумент builder не передається."""

    def __init__(self, wcfg):
        self.wcfg = wcfg
        self._exchange = None

    def _exchange_client(self):
        if self._exchange is not None:
            return self._exchange
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils import constants

        account = Account.from_key(self.wcfg.private_key)
        url = constants.MAINNET_API_URL
        try:
            self._exchange = Exchange(account, url, perp_dexs=["", "xyz"])  # "" — основні перпи, xyz — HIP-3
        except Exception as exc:
            if is_network(exc):
                raise UpstreamDown("Hyperliquid") from None
            raise
        return self._exchange

    def _call(self, fn):
        try:
            return fn()
        except UpstreamDown:
            raise
        except Exception as exc:
            if is_network(exc):
                raise UpstreamDown("Hyperliquid") from None
            raise Rejected("Hyperliquid відхилив дію") from None

    def meta(self, dex: str = ""):
        return self._call(lambda: self._exchange_client().info.meta(dex=dex))

    def all_mids(self, dex: str = ""):
        return self._call(lambda: self._exchange_client().info.all_mids(dex))

    def user_state(self, address: str, dex: str = ""):
        return self._call(lambda: self._exchange_client().info.user_state(address, dex=dex))

    def spot_user_state(self, address: str):
        return self._call(lambda: self._exchange_client().info.spot_user_state(address))

    def spot_meta(self):
        return self._call(lambda: self._exchange_client().info.spot_meta())

    def l2_snapshot(self, coin: str):
        return self._call(lambda: self._exchange_client().info.l2_snapshot(coin))

    def order(self, name: str, is_buy: bool, sz: float, px: float, order_type: dict, reduce_only: bool = False):
        return self._call(lambda: self._exchange_client().order(name, bool(is_buy), float(sz), float(px),
                                                                 order_type, reduce_only=bool(reduce_only)))

    def open_orders(self, address: str, dex: str = ""):
        return self._call(lambda: self._exchange_client().info.open_orders(address, dex))

    def cancel(self, name: str, oid: int):
        return self._call(lambda: self._exchange_client().cancel(name, int(oid)))

    def market_open(self, name: str, is_buy: bool, sz: float, px=None, slippage: float = 0.05):
        return self._call(lambda: self._exchange_client().market_open(name, bool(is_buy), float(sz), px, float(slippage)))

    def market_close(self, coin: str, sz=None, px=None, slippage: float = 0.05):
        return self._call(lambda: self._exchange_client().market_close(coin, sz, px, float(slippage)))

    def usd_class_transfer(self, amount: float, to_perp: bool):
        return self._call(lambda: self._exchange_client().usd_class_transfer(float(amount), bool(to_perp)))

    def send_asset(self, destination: str, source_dex: str, destination_dex: str, token: str, amount: float):
        return self._call(lambda: self._exchange_client().send_asset(destination, source_dex, destination_dex,
                                                                      token, float(amount)))

    def set_abstraction_disabled(self, address: str):
        return self._call(lambda: self._exchange_client().user_set_abstraction(address, "disabled"))

    def spot_transfer(self, amount: float, destination: str, token: str):
        return self._call(lambda: self._exchange_client().spot_transfer(float(amount), destination, token))

    def update_leverage(self, leverage: int, name: str, is_cross: bool = True):
        return self._call(lambda: self._exchange_client().update_leverage(int(leverage), name, bool(is_cross)))


class _PublicHL:
    def __init__(self, info):
        self.info = info

    def all_mids(self, dex: str = ""):
        return self.info.all_mids(dex)

    def spot_user_state(self, address: str):
        return self.info.spot_user_state(address)


class _PublicBitget:
    def eth_ticker_usd(self) -> float:
        from .bitget import eth_ticker_usd

        return eth_ticker_usd()


def build_clients(wcfg):
    return _Bundle(
        bitget=LiveBitget(wcfg),
        unit=LiveUnit(),
        eth=LiveEth(wcfg),
        hl=LiveHL(wcfg),
        sleep=time.sleep,
        rng=random,
        monotonic=time.monotonic,
    )


def build_public_clients():
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    try:
        info = Info(constants.MAINNET_API_URL, True)
    except Exception as exc:
        if is_network(exc):
            raise UpstreamDown("Hyperliquid") from None
        raise
    return _Bundle(hl=_PublicHL(info), bitget=_PublicBitget(), sleep=time.sleep, rng=random, monotonic=time.monotonic)
