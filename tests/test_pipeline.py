# SPDX-License-Identifier: MIT
"""Цикл pipeline на фейкових клієнтах: мережа не викликається."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import random
import re
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from eth_account import Account

from hu import botconfig
from pipeline import cycle, guardians, stages
from pipeline.bitget import signed_headers
from pipeline.config import Config, clone_for_wallet
from pipeline.errors import UpstreamDown
from pipeline.redact import arm

PK = "0x" + "44" * 32
RET = "0x000000000000000000000000000000000000dEaD"
WEI = 10**18
ORDER = ["bitget", "deposit", "trade", "withdraw", "bitget_return"]
_CYR = re.compile(r"[А-Яа-яІіЇїЄєҐґ]")


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += float(seconds or 0)


def b64_sign(priv, payload: bytes) -> str:
    der = priv.sign(payload, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return base64.b64encode(raw).decode()


def install_guardians(monkeypatch, count=2):
    nodes = []
    privs = []
    for index in range(count):
        priv = ec.generate_private_key(ec.SECP256R1())
        pub = priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        ).hex()
        node_id = f"test-node-{index}"
        nodes.append({"nodeId": node_id, "publicKey": pub})
        privs.append((node_id, priv))
    monkeypatch.setattr(guardians, "MAINNET_GUARDIAN_NODES", nodes)
    return privs


def make_signer(privs, status="OK", use=2):
    def sign(destination_chain, destination_address):
        protocol = "0x" + ("ab" if destination_chain == "hyperliquid" else "cd") * 20
        signatures = {}
        for node_id, priv in privs[:use]:
            payload = guardians.payload_bytes(
                node_id,
                coin_type="ethereum",
                destination_chain=destination_chain,
                destination_address=destination_address,
                protocol_address=protocol,
            )
            signatures[node_id] = b64_sign(priv, payload)
        return {"address": protocol, "signatures": signatures, "status": status}

    return sign


class Bitget:
    def __init__(self):
        self.withdrawals = []
        self.available = 1.0

    def eth_available(self):
        return self.available

    def withdraw(self, address, size):
        self.withdrawals.append((address, size))
        return {"code": "00000"}

    def eth_ticker_usd(self):
        return 3000.0


class Unit:
    def __init__(self, signer):
        self.signer = signer
        self.deposit_calls = []
        self.withdraw_calls = []
        self.op_addresses = []
        self.environment = "mainnet"
        self.old_withdrawals = []  # завершені виводи з попередніх циклів
        self.hl = None

    def gen_deposit(self, hl_address):
        self.deposit_calls.append(hl_address)
        return self.signer("hyperliquid", hl_address)

    def gen_withdraw(self, eth_address):
        self.withdraw_calls.append(eth_address)
        return self.signer("ethereum", eth_address)

    def operations(self, address):
        self.op_addresses.append(address)
        deposit_tx = "0x" + "12" * 32
        ops = {
            "addresses": [],
            "operations": [
                {
                    "opCreatedAt": "2020-01-01T00:00:00Z",
                    "state": "failure",
                    "asset": "btc",
                    "sourceChain": "bitcoin",
                    "sourceTxHash": "0x" + "99" * 32 + ":0",
                    "protocolAddress": "0x" + "ee" * 20,
                    "destinationFeeAmount": "1",
                    "sweepFeeAmount": "1",
                },
                {
                    "opCreatedAt": "2024-06-01T00:00:00Z",
                    "state": "done",
                    "asset": "eth",
                    "sourceChain": "ethereum",
                    "sourceTxHash": deposit_tx + ":0",
                    "protocolAddress": "0x" + "ab" * 20,
                    "destinationFeeAmount": "0",
                    "sweepFeeAmount": "140761861078.125",
                },
            ],
        }
        hl = getattr(self, "hl", None)
        for n, _transfer in enumerate(list(self.old_withdrawals) + list(hl.spot_transfers if hl else [])):
            ops["operations"].append({
                "operationId": f"w{n}",
                "opCreatedAt": f"2024-06-0{2 + n}T00:00:00Z",
                "state": "done",
                "asset": "eth",
                "sourceChain": "hyperliquid",
                "protocolAddress": "0x" + "cd" * 20,
                "destinationFeeAmount": "0",
                "sweepFeeAmount": "0",
            })
        return ops


class Eth:
    def __init__(self, balance_eth=0.05):
        self.balance = int(float(balance_eth) * WEI)
        self.sent = []
        self.n = 0
        self.gas = 10**9

    def get_balance_wei(self, address):
        return self.balance

    def gas_price_wei(self):
        return self.gas

    def chain_id(self):
        return 1

    def nonce(self, address):
        return self.n

    def send_raw(self, raw):
        self.sent.append(bytes(raw))
        self.n += 1
        return "0x" + "12" * 32

    def wait_receipt(self, tx_hash):
        return {"status": 1, "gasUsed": 21000, "effectiveGasPrice": self.gas}


SPOT_PAIR = "@1"
USDC_TOKEN = "USDC:0x" + "6d" * 16


class HL:
    """Симулятор Hyperliquid: баланси споту, perp і xyz, позиції. Невідомий виклик — помилка тесту."""

    def __init__(self, ueth=0.02):
        self.calls = []
        self.spot = {"UETH": float(ueth), "USDC": 0.0}
        self.perp = {"": 0.0, "xyz": 0.0}
        self.pos: dict[str, float] = {}
        self.lev: dict[str, tuple] = {}
        self.mids = {"ETH": 3000.0, "BTC": 50000.0, "xyz:NVDA": 100.0, SPOT_PAIR: 3000.0}
        self.closed_markets: set[str] = set()
        self.spot_transfers = []
        self.abstraction = None
        self.resting = []  # відкриті ордери, що лишились з минулого запуску
        self.reject_small_close = False  # біржа не закриває позицію меншу за $10

    def _rec(self, name, args, kwargs=None):
        self.calls.append((name, args, kwargs or {}))

    @staticmethod
    def _dex(coin):
        return coin.split(":", 1)[0] if ":" in coin else ""

    @staticmethod
    def _filled(sz, px):
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"filled": {"totalSz": str(sz), "avgPx": str(px), "oid": 1}}]}}}

    def meta(self, dex=""):
        self._rec("meta", (dex,))
        if dex == "xyz":
            return {"universe": [{"name": "xyz:NVDA", "szDecimals": 2, "maxLeverage": 10}]}
        return {"universe": [
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
            {"name": "ETH", "szDecimals": 4, "maxLeverage": 50},
        ]}

    def spot_meta(self):
        self._rec("spot_meta", ())
        return {
            "tokens": [
                {"name": "UETH", "tokenId": "0x" + "ab" * 16, "index": 0, "szDecimals": 4},
                {"name": "USDC", "tokenId": "0x" + "6d" * 16, "index": 1, "szDecimals": 8},
            ],
            "universe": [{"name": SPOT_PAIR, "tokens": [0, 1], "index": 1}],
        }

    def all_mids(self, dex=""):
        self._rec("all_mids", (dex,))
        return {k: str(v) for k, v in self.mids.items()}

    def l2_snapshot(self, coin):
        self._rec("l2_snapshot", (coin,))
        mid = self.mids[coin]
        spread = 0.2 if coin in self.closed_markets else 0.0005
        return {"levels": [[{"px": str(mid * (1 - spread)), "sz": "100", "n": 1}],
                           [{"px": str(mid * (1 + spread)), "sz": "100", "n": 1}]]}

    def user_state(self, address, dex=""):
        self._rec("user_state", (address, dex))
        rows = [{"position": {"coin": c, "szi": str(s)}} for c, s in self.pos.items() if self._dex(c) == dex and s]
        return {"withdrawable": str(self.perp[dex]), "assetPositions": rows,
                "marginSummary": {"accountValue": str(self.perp[dex])}}

    def spot_user_state(self, address):
        self._rec("spot_user_state", (address,))
        return {"balances": [{"coin": c, "total": str(v), "hold": "0"} for c, v in self.spot.items()]}

    def set_abstraction_disabled(self, address):
        self._rec("set_abstraction_disabled", (address,))
        self.abstraction = "disabled"
        return {"status": "ok"}

    def usd_class_transfer(self, amount, to_perp):
        self._rec("usd_class_transfer", (amount, to_perp))
        src, dst = (self.spot, "USDC"), None
        if to_perp:
            assert self.spot["USDC"] + 1e-9 >= amount, "мало USDC на споті"
            self.spot["USDC"] -= amount
            self.perp[""] += amount
        else:
            assert self.perp[""] + 1e-9 >= amount, "мало USDC на perp"
            self.perp[""] -= amount
            self.spot["USDC"] += amount
        return {"status": "ok"}

    def send_asset(self, destination, source_dex, destination_dex, token, amount):
        self._rec("send_asset", (destination, source_dex, destination_dex, token, amount))
        assert token == USDC_TOKEN

        def take(where, amt):
            if where == "spot":
                assert self.spot["USDC"] + 1e-9 >= amt
                self.spot["USDC"] -= amt
            else:
                assert self.perp[where] + 1e-9 >= amt
                self.perp[where] -= amt

        def put(where, amt):
            if where == "spot":
                self.spot["USDC"] += amt
            else:
                self.perp[where] += amt

        take(source_dex, amount)
        put(destination_dex, amount)
        return {"status": "ok"}

    def update_leverage(self, leverage, name, is_cross=True, **kwargs):
        self._rec("update_leverage", (leverage, name, is_cross), kwargs)
        self.lev[name] = (int(leverage), bool(is_cross))
        return {"status": "ok"}

    def _fill(self, name, is_buy, sz, reduce_only=False):
        px = self.mids[name]
        if name == SPOT_PAIR:
            if is_buy:
                assert self.spot["USDC"] + 1e-9 >= sz * px, "купівля UETH понад USDC"
                self.spot["USDC"] -= sz * px
                self.spot["UETH"] += sz
            else:
                assert self.spot["UETH"] + 1e-9 >= sz, "продаж понад UETH"
                self.spot["UETH"] -= sz
                self.spot["USDC"] += sz * px
            return self._filled(sz, px)
        cur = self.pos.get(name, 0.0)
        if reduce_only:
            sz = min(sz, abs(cur))
        else:
            lev = self.lev.get(name, (1, True))[0]
            need = sz * px / lev
            assert self.perp[self._dex(name)] + 1e-9 >= need, f"немає маржі на {self._dex(name) or 'perp'} для {name}"
        new = cur + (sz if is_buy else -sz)
        self.pos[name] = 0.0 if abs(new) < 1e-12 else new
        return self._filled(sz, px)

    def order(self, name, is_buy, sz, px, order_type, reduce_only=False, **kwargs):
        self._rec("order", (name, is_buy, sz, px, order_type, reduce_only), kwargs)
        assert order_type == {"limit": {"tif": "Alo"}}
        return self._fill(name, is_buy, sz, reduce_only)

    def cancel(self, name, oid):
        self._rec("cancel", (name, oid))
        self.resting = [o for o in self.resting if o["oid"] != oid]
        return {"status": "ok"}

    def open_orders(self, address, dex=""):
        self._rec("open_orders", (address, dex))
        return [o for o in self.resting if self._dex(o["coin"]) == dex or (dex == "" and o["coin"].startswith("@"))]

    def market_open(self, name, is_buy, sz, px=None, slippage=0.05, **kwargs):
        self._rec("market_open", (name, is_buy, sz, px, slippage), kwargs)
        return self._fill(name, is_buy, sz)

    def market_close(self, coin, sz=None, px=None, slippage=0.05, **kwargs):
        self._rec("market_close", (coin, sz, px, slippage), kwargs)
        cur = self.pos.get(coin, 0.0)
        if not cur:
            return None
        if self.reject_small_close and abs(cur) * self.mids[coin] < 10:
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": [
                {"error": "Order must have minimum value of $10."}]}}}
        return self._fill(coin, cur < 0, abs(cur), True)

    def spot_transfer(self, amount, destination, token, **kwargs):
        self._rec("spot_transfer", (amount, destination, token), kwargs)
        assert self.spot["UETH"] + 1e-9 >= amount
        self.spot["UETH"] -= amount
        self.spot_transfers.append((amount, destination))
        return {"status": "ok"}

    def __getattr__(self, name):
        raise AssertionError(f"неочікуваний виклик Hyperliquid: {name}")


class Clients:
    def __init__(self, signer, balance_eth=0.05):
        clock = Clock()
        self.bitget = Bitget()
        self.unit = Unit(signer)
        self.eth = Eth(balance_eth)
        self.hl = HL()
        self.unit.hl = self.hl
        self.sleep = clock.sleep
        self.monotonic = clock.monotonic
        self.rng = random.Random(1)


def _defaults(**overrides):
    advanced = {
        "module_gap_sec": 0,
        "bitget_wait_arrival": False,
        "deposit_wait_credit": True,
        "trade_size_jitter": 0,
        "trade_reserve_usdc": 0,
        "withdraw_wait": True,
        "withdraw_poll_sec": 1,
        "bitget_return_wait": False,
        "bitget_return_wait_credit": False,
        "network_wait_max_min": 1,
        "bitget_wait_timeout_sec": 5,
        "deposit_wait_timeout_min": 1,
        "withdraw_wait_timeout_min": 1,
    }
    advanced.update(overrides.pop("advanced", {}))
    raw = {
        "bitget_amount_eth": "0.02",
        "deposit_percent": 100,
        "trade_hip3": ["NVDA"],
        "trade_perp": "pair",
        "trade_target_hip3": 1,
        "trade_target_perp": 1,
        "trade_margin_pct": 50,
        "trade_leverage": 5,
        "trade_hold_minutes": 0,
        "trade_gap_minutes": 0,
        "withdraw_amount": "all",
        "bitget_return_percent": 100,
        "advanced": advanced,
    }
    raw.update(overrides)
    return raw


def make_wallet(clients, **overrides):
    cfg = botconfig.normalize(_defaults(**overrides))
    base = Config(
        {
            "BITGET_API_KEY": "bg-key",
            "BITGET_API_SECRET": "api-secret-value",
            "BITGET_API_PASSPHRASE": "pass-phrase-value",
        },
        cfg,
    )
    wallet = clone_for_wallet(base, PK, RET, "http://user:proxy-password-zz@10.0.0.8:8080")
    wallet.clients = clients
    return wallet


def test_cycle_import_does_not_load_exchange_sdk():
    import sys
    import pipeline.cycle as loaded
    assert loaded.run_stage_list
    assert "hyperliquid" not in sys.modules


def test_five_stages_live_on_fakes(monkeypatch, tmp_path):
    monkeypatch.setenv("HU_OUTPUT_DIR", str(tmp_path))
    privs = install_guardians(monkeypatch, 3)
    clients = Clients(make_signer(privs))
    wallet = make_wallet(clients)
    buf = io.StringIO()
    with redirect_stdout(buf):
        results = cycle.run_stage_list(ORDER, wallet, True, is_cycle=True, assume_yes=True)
        cycle.print_spent_report(results, 3000)
        path = cycle.save_run_report(wallet, results, True, 3000)
    assert [row["stage"] for row in results] == ORDER
    assert all(row["ok"] for row in results)
    assert clients.unit.op_addresses
    assert set(clients.unit.op_addresses) == {wallet.address}
    assert all(_CYR.search(row["summary"] or "") for row in results)
    names = [call[0] for call in clients.hl.calls]
    banned = "approve_" + "builder_" + "fee"
    assert banned not in names
    opened = [call for call in clients.hl.calls if call[0] == "market_open"]
    closed = [call for call in clients.hl.calls if call[0] == "market_close"]
    assert opened and closed
    for name, _args, kwargs in clients.hl.calls:
        if name in ("order", "market_open", "market_close", "bulk_orders", "spot_transfer", "update_leverage"):
            assert kwargs.get("builder", None) is None
    assert any(call[0] == "spot_transfer" for call in clients.hl.calls)
    assert len(clients.eth.sent) == 2
    volumes = cycle._volumes(results, 3000)
    assert set(volumes) == {"unit", "hip3", "perp", "spot"}
    assert volumes["unit"] > 0 and volumes["hip3"] > 0 and volumes["perp"] > 0
    fees, total = cycle._totals(results, 3000)
    assert fees >= 0 and total > 0
    assert cycle._eth_price_usd(clients) == 3000.0
    hl = clients.hl
    left_usd = hl.spot["UETH"] * 3000 + hl.spot["USDC"]
    assert cycle._hl_funds_usd(PK, clients) == pytest.approx(left_usd)
    assert cycle._hl_funds_usd(wallet.address, clients) == pytest.approx(left_usd)
    # гроші пройшли повне коло: UETH продано, маржа зафондована, позиції закриті, UETH викуплено й виведено
    assert hl.abstraction == "disabled"
    assert not any(hl.pos.values())
    assert hl.perp == {"": 0.0, "xyz": 0.0}
    assert hl.lev["xyz:NVDA"][1] is False          # HIP-3 — isolated
    assert hl.lev["BTC"][1] is True and hl.lev["ETH"][1] is True
    sold = [c for c in hl.calls if c[0] == "market_open" and c[1][0] == SPOT_PAIR and c[1][1] is False]
    bought = [c for c in hl.calls if c[0] == "market_open" and c[1][0] == SPOT_PAIR and c[1][1] is True]
    assert sold and bought
    assert hl.spot_transfers and hl.spot_transfers[0][0] > 0.019  # виведено майже весь UETH
    assert hl.spot["USDC"] < 2.0
    assert volumes["spot"] > 100
    text = buf.getvalue() + Path(path).read_text(encoding="utf-8")
    assert PK[2:] not in text
    assert "api-secret-value" not in text
    assert "proxy-password-zz" not in text
    assert "pass-phrase-value" not in text


def test_guardian_failure_does_not_broadcast():
    clients = Clients(lambda chain, addr: {
        "address": "0x" + "ab" * 20,
        "status": "OK",
        "signatures": {"unit-node": "YQ==", "hl-node": "Yg==", "field-node": "Yw=="},
    })
    wallet = make_wallet(clients)
    results = cycle.run_stage_list(["deposit"], wallet, True)
    assert results[0]["ok"] is False
    assert _CYR.search(results[0]["summary"])
    assert clients.eth.sent == []


def test_single_guardian_does_not_broadcast(monkeypatch):
    privs = install_guardians(monkeypatch, 2)
    clients = Clients(make_signer(privs, use=1))
    wallet = make_wallet(clients)
    results = cycle.run_stage_list(["deposit"], wallet, True)
    assert results[0]["ok"] is False
    assert clients.eth.sent == []


def test_deposit_below_minimum_does_not_broadcast(monkeypatch):
    privs = install_guardians(monkeypatch, 2)
    clients = Clients(make_signer(privs), balance_eth=0.005)
    wallet = make_wallet(clients)
    results = cycle.run_stage_list(["deposit"], wallet, True)
    assert results[0]["ok"] is False
    assert "0.007" in results[0]["summary"]
    assert clients.eth.sent == []
    assert clients.unit.deposit_calls == []


def test_bitget_signing_matches_hmac():
    secret = "bitget-secret"
    timestamp = "1700000000123"
    path = "/api/v2/spot/account/assets?coin=ETH"
    keys = {"api_key": "key-1", "api_secret": secret, "api_passphrase": "phrase-1"}
    headers = signed_headers(keys, timestamp, "get", path, "")
    message = timestamp + "GET" + path
    expect = base64.b64encode(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()).decode()
    assert headers["ACCESS-SIGN"] == expect
    assert headers["ACCESS-KEY"] == "key-1"
    assert headers["ACCESS-TIMESTAMP"] == timestamp
    assert headers["ACCESS-PASSPHRASE"] == "phrase-1"
    body = '{"coin":"ETH","transferType":"on_chain","address":"0xabc","chain":"ETH","size":"0.02"}'
    path_post = "/api/v2/spot/wallet/withdrawal"
    posted = signed_headers(keys, timestamp, "POST", path_post, body)
    message_post = timestamp + "POST" + path_post + body
    expect_post = base64.b64encode(hmac.new(secret.encode(), message_post.encode(), hashlib.sha256).digest()).decode()
    assert posted["ACCESS-SIGN"] == expect_post


def test_report_fixture_hides_key_secret_and_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("HU_OUTPUT_DIR", str(tmp_path))
    clients = Clients(lambda chain, addr: {"address": "0x" + "ab" * 20, "status": "NO", "signatures": {}})
    wallet = make_wallet(clients)
    secret = "api-secret-value"
    password = "proxy-password-zz"
    results = [{
        "stage": "bitget",
        "ok": True,
        "summary": f"виведено 0.01 ETH {PK} {secret} {password}",
        "spent": {"eth": 0.01, "note": secret, "private_key": PK},
        "private_key": PK,
        "proxy": wallet.proxy,
    }]
    arm(wallet)
    buf = io.StringIO()
    with redirect_stdout(buf):
        cycle.print_spent_report(results, 2500)
    path = cycle.save_run_report(wallet, results, True, 2500)
    text = buf.getvalue() + Path(path).read_text(encoding="utf-8")
    assert PK[2:] not in text
    assert secret not in text
    assert password not in text
    assert wallet.address in text
    assert "bitget" in text


def test_builder_stays_disabled():
    fee_key = "builder_" + "codes"
    cfg = Config(
        {"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
        {fee_key: [{"fee": 1}], "deposit_percent": "10-20"},
    )
    assert cfg.builder == {"enabled": False}
    assert all(cfg.bitget.values())
    with pytest.raises(AttributeError):
        cfg.builder = {"enabled": True}
    assert not hasattr(cfg, fee_key)


def test_network_stop_and_halt_on_first_failure():
    clients = Clients(lambda chain, addr: {"status": "OK", "address": "0x" + "ab" * 20, "signatures": {}})

    def down():
        raise UpstreamDown("Bitget")

    clients.bitget.eth_available = down
    wallet = make_wallet(clients)
    stopped = cycle.run_stage_list(["bitget", "deposit"], wallet, True)
    assert len(stopped) == 1 and stopped[0]["ok"] is False and stopped[0]["_network_stop"] is True

    clients2 = Clients(lambda chain, addr: {"status": "OK", "address": "0x" + "ab" * 20, "signatures": {}})
    wallet2 = make_wallet(clients2, bitget_amount_eth="0")
    halted = cycle.run_stage_list(ORDER, wallet2, True)
    assert [row["stage"] for row in halted] == ["bitget"]
    assert halted[0]["ok"] is False


def test_keyboard_interrupt_is_not_swallowed():
    clients = Clients(lambda chain, addr: {"status": "OK", "address": "0x" + "ab" * 20, "signatures": {}})

    def stop():
        raise KeyboardInterrupt

    clients.bitget.eth_available = stop
    wallet = make_wallet(clients)
    with pytest.raises(KeyboardInterrupt):
        cycle.run_stage_list(["bitget"], wallet, True)


def test_price_and_funds_none_on_failure():
    class Dead:
        def all_mids(self, dex=""):
            raise ConnectionError("down")

        def spot_user_state(self, address):
            raise ConnectionError("down")

        def eth_ticker_usd(self):
            raise ConnectionError("down")

    dead = Dead()
    clients = type("C", (), {"hl": dead, "bitget": dead})()
    assert cycle._eth_price_usd(clients) is None
    assert cycle._hl_funds_usd("0x" + "ab" * 20, clients) is None


def test_pick_delay_number_and_range():
    class Rng:
        def uniform(self, a, b):
            return (a + b) / 2

    rng = Rng()
    assert cycle._pick_delay(4) == 4
    assert cycle._pick_delay(0) == 0
    assert cycle._pick_delay("1-3", rng=rng) == 2
    assert cycle._pick_delay([2, 4], rng=rng) == 3


def test_deposit_polls_wallet_and_ignores_older_done(monkeypatch):
    privs = install_guardians(monkeypatch, 2)
    clients = Clients(make_signer(privs))
    seen = []
    tx = "0x" + "12" * 32

    def matching(address):
        seen.append(address)
        return {
            "operations": [
                {
                    "state": "done",
                    "asset": "eth",
                    "sourceChain": "ethereum",
                    "sourceTxHash": "0x" + "99" * 32 + ":0",
                    "protocolAddress": "0x" + "11" * 20,
                    "destinationFeeAmount": "1000000000000000000",
                    "sweepFeeAmount": "0",
                    "opCreatedAt": "2024-01-01T00:00:00Z",
                },
                {
                    "state": "done",
                    "asset": "eth",
                    "sourceChain": "ethereum",
                    "sourceTxHash": f"{tx}:0",
                    "protocolAddress": "0x" + "ab" * 20,
                    "destinationFeeAmount": "0",
                    "sweepFeeAmount": "140761861078.125",
                    "opCreatedAt": "2024-06-01T00:00:00Z",
                },
            ]
        }

    clients.unit.operations = matching
    wallet = make_wallet(clients)
    result = stages.stage_deposit(wallet, clients, True)
    assert result["ok"] is True
    assert seen == [wallet.address]
    assert seen[0].lower() != "0x" + "ab" * 20
    assert result["spent"]["fee_eth"] < 0.001

    seen.clear()

    def older_only(address):
        seen.append(address)
        return {
            "operations": [
                {
                    "state": "done",
                    "asset": "eth",
                    "sourceChain": "ethereum",
                    "sourceTxHash": "0x" + "99" * 32 + ":0",
                    "protocolAddress": address,
                    "destinationFeeAmount": "0",
                    "sweepFeeAmount": "0",
                    "opCreatedAt": "2024-01-01T00:00:00Z",
                }
            ]
        }

    clients.unit.operations = older_only
    missed = stages.stage_deposit(wallet, clients, True)
    assert missed["ok"] is False
    assert seen
    assert all(addr == wallet.address for addr in seen)


def test_address_of_clone_matches_account():
    clients = Clients(lambda chain, addr: {"status": "NO", "signatures": {}, "address": "0x" + "ab" * 20})
    wallet = make_wallet(clients)
    assert wallet.address == Account.from_key(PK).address
    assert 90 <= float(clone_for_wallet(
        Config({"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
               {"deposit_percent": "90-95"}),
        PK, RET,
    ).deposit_cfg["percent"]) <= 95


def _trade_wallet(clients, **overrides):
    wallet = make_wallet(clients, **overrides)
    return wallet


def test_trade_limit_orders_use_post_only_and_close_flat(monkeypatch):
    clients = Clients(lambda chain, addr: {"status": "NO"})
    wallet = _trade_wallet(clients, limit_orders=True)
    result = stages.stage_trade(wallet, clients, True)
    assert result["ok"] is True, result["summary"]
    hl = clients.hl
    orders = [c for c in hl.calls if c[0] == "order"]
    assert orders and all(c[1][4] == {"limit": {"tif": "Alo"}} for c in orders)
    assert any(c[1][5] is True for c in orders)  # закриття — reduce-only
    assert not any(hl.pos.values())
    assert hl.spot["UETH"] > 0.019


def test_trade_skips_closed_hip3_market_and_still_trades_perps():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    clients.hl.closed_markets.add("xyz:NVDA")
    wallet = _trade_wallet(clients)
    result = stages.stage_trade(wallet, clients, True)
    assert result["ok"] is True
    assert result["spent"]["volume"]["hip3"] == 0
    assert result["spent"]["volume"]["perp"] > 0
    assert not any(c[0] == "update_leverage" and c[1][1] == "xyz:NVDA" for c in clients.hl.calls)


def test_trade_closes_leftover_position_from_crashed_run():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    hl.perp["xyz"] = 20.0
    hl.pos["xyz:NVDA"] = 0.5
    wallet = _trade_wallet(clients)
    result = stages.stage_trade(wallet, clients, True)
    assert result["ok"] is True
    assert not any(hl.pos.values())
    assert hl.perp == {"": 0.0, "xyz": 0.0}


def test_trade_failure_cleans_up_positions():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    real_open = hl.market_open
    count = {"n": 0}

    def flaky(name, is_buy, sz, px=None, slippage=0.05, **kw):
        if name == "ETH":
            return {"status": "err", "response": "Insufficient margin"}
        return real_open(name, is_buy, sz, px, slippage, **kw)

    hl.market_open = flaky
    wallet = _trade_wallet(clients, trade_hip3=[])
    result = stages.stage_trade(wallet, clients, True)
    assert result["ok"] is False
    assert not any(hl.pos.values())          # BTC-нога закрита при прибиранні
    assert hl.perp == {"": 0.0, "xyz": 0.0}  # USDC повернуто на спот


def test_trade_dry_run_sends_nothing():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    wallet = _trade_wallet(clients)
    result = stages.stage_trade(wallet, clients, False)
    assert result["ok"] is True
    mutating = {"order", "market_open", "market_close", "usd_class_transfer", "send_asset",
                "update_leverage", "set_abstraction_disabled", "spot_transfer"}
    assert not [c for c in clients.hl.calls if c[0] in mutating]


def test_withdraw_ignores_done_operation_from_previous_cycle(monkeypatch):
    privs = install_guardians(monkeypatch, 2)
    clients = Clients(make_signer(privs))
    clients.unit.old_withdrawals = ["previous cycle"]
    clients.hl.spot_transfer = lambda amount, destination, token, **kw: {"status": "ok"}  # Unit нічого не побачить
    wallet = make_wallet(clients)
    result = stages.stage_withdraw(wallet, clients, True)
    assert result["ok"] is False  # старий done не прийнято за свій вивід

    clients2 = Clients(make_signer(privs))
    clients2.unit.old_withdrawals = ["previous cycle"]
    ok = stages.stage_withdraw(make_wallet(clients2), clients2, True)
    assert ok["ok"] is True


def test_stop_now_mid_trade_closes_positions_and_returns_usdc():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    clock_sleep = clients.sleep
    state = {"armed": True}

    def sleep(seconds):
        if state["armed"] and any(hl.pos.values()):
            state["armed"] = False
            raise KeyboardInterrupt  # «Зупинити зараз» під час утримання позиції
        clock_sleep(seconds)

    clients.sleep = sleep
    wallet = _trade_wallet(clients, trade_hold_minutes=1)
    with pytest.raises(KeyboardInterrupt):
        stages.stage_trade(wallet, clients, True)
    assert not any(hl.pos.values())
    assert hl.perp == {"": 0.0, "xyz": 0.0}
    assert hl.spot["USDC"] > 50


def test_dust_position_does_not_fail_trade():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    hl.reject_small_close = True
    hl.perp[""] = 1.0
    hl.pos["BTC"] = 0.00005  # $2.5 — менше мінімального ордера
    wallet = _trade_wallet(clients)
    result = stages.stage_trade(wallet, clients, True)
    assert result["ok"] is True, result["summary"]
    assert "BTC" in result["summary"]


def test_trade_cancels_resting_orders_from_previous_run():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    hl.resting = [{"coin": "xyz:NVDA", "oid": 7}, {"coin": SPOT_PAIR, "oid": 8}]
    result = stages.stage_trade(_trade_wallet(clients), clients, True)
    assert result["ok"] is True
    assert hl.resting == []


def test_withdraw_unwinds_interrupted_trade_first(monkeypatch):
    privs = install_guardians(monkeypatch, 2)
    clients = Clients(make_signer(privs))
    hl = clients.hl
    hl.spot = {"UETH": 0.0, "USDC": 20.0}
    hl.perp = {"": 30.0, "xyz": 10.0}
    hl.lev["xyz:NVDA"] = (5, False)
    hl.pos["xyz:NVDA"] = 0.3
    result = stages.stage_withdraw(make_wallet(clients), clients, True)
    assert result["ok"] is True, result["summary"]
    assert not any(hl.pos.values())
    assert hl.perp == {"": 0.0, "xyz": 0.0}
    assert hl.spot["USDC"] < 2.0
    assert hl.spot_transfers and hl.spot_transfers[0][0] * 3000 > 55  # виведено ~$59 в UETH


def test_stop_now_reports_position_the_exchange_would_not_close(capsys):
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    clock_sleep = clients.sleep
    state = {"armed": True}

    def sleep(seconds):
        if state["armed"] and any(hl.pos.values()):
            state["armed"] = False
            hl.market_close = lambda coin, *a, **k: {"status": "err", "response": "exchange busy"}
            raise KeyboardInterrupt
        clock_sleep(seconds)

    clients.sleep = sleep
    wallet = _trade_wallet(clients, trade_hold_minutes=1)
    with pytest.raises(KeyboardInterrupt):
        stages.stage_trade(wallet, clients, True)
    assert wallet.leftover and wallet.leftover[0].startswith("xyz:NVDA")
    assert "xyz:NVDA" in capsys.readouterr().out


def test_failed_stage_summary_names_leftover_positions():
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl

    def flaky(name, is_buy, sz, px=None, slippage=0.05, **kw):
        if name == "ETH":
            hl.market_close = lambda coin, *a, **k: {"status": "err", "response": "exchange busy"}
            return {"status": "err", "response": "Insufficient margin"}
        return HL.market_open(hl, name, is_buy, sz, px, slippage, **kw)

    hl.market_open = flaky
    wallet = _trade_wallet(clients, trade_hip3=[])
    results = cycle.run_stage_list(["trade"], wallet, True)
    assert results[0]["ok"] is False
    assert "відкриті позиції" in results[0]["summary"] and "BTC" in results[0]["summary"]


def test_leftover_listed_even_without_price():
    from pipeline.trading import Trader
    clients = Clients(lambda chain, addr: {"status": "NO"})
    hl = clients.hl
    hl.pos["xyz:NVDA"] = 0.3
    del hl.mids["xyz:NVDA"]  # біржа не віддала ціну
    trader = Trader(_trade_wallet(clients), clients, True)
    assert trader.open_list() == ["xyz:NVDA 0.3"]
    assert trader.open_count() == 1
