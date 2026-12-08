# SPDX-License-Identifier: MIT
"""Стадія торгівлі на Hyperliquid.

Після депозиту через Unit на споті лежить UETH. Тут:
  1. закрити залишки позицій і зібрати USDC на спот (після збою попереднього запуску);
  2. продати UETH → USDC на споті;
  3. HIP-3 (dex xyz): USDC спот → xyz, isolated-позиції, поки не набереться ціль обсягу;
  4. перпи: USDC спот → perp, cross-позиції (пара BTC/ETH лонг+шорт або одна монета з пулу);
  5. закрити все, USDC назад на спот, купити UETH, лишивши резерв USDC для Unit.

Прогрес ордерів міряється зміною балансу чи позиції, а не розбором відповіді біржі,
тому часткове виконання лімітки і маркет-добір рахуються однаково.
Аргумент builder ніде не передається.
"""
from __future__ import annotations

import random

from .amounts import resolve_number, resolve_percent
from .errors import Rejected, UpstreamDown, is_network
from .hlutil import floor_size

DEX = "xyz"
ETH_TOKEN = "UETH"
MIN_ORDER_USD = 10.0
SPOT_SLIPPAGE = 0.01
PERP_SLIPPAGE = 0.05
CLOSE_SLIPPAGE = 0.08
MAX_SPREAD = 0.01          # ширший спред = ринок закритий (акції HIP-3 вночі / у вихідні)
MAX_EMPTY = 6              # стільки угод поспіль не відкрилось — фаза зупиняється
MAX_TRADES = 200           # запобіжник на фазу
LIMIT_TRIES = 6            # переставлянь лімітки до маркет-добору
LIMIT_WAIT_SEC = 10.0
SETTLE_SEC = 1.5


class TradeError(Exception):
    """Дія не вдалася так, що продовжувати фазу не можна. Текст — без секретів."""


def _adv(wcfg, key, default):
    data = getattr(wcfg, "advanced", None) or {}
    return data[key] if key in data else default


def _statuses(resp) -> list:
    try:
        return list(resp["response"]["data"]["statuses"])
    except Exception:
        return []


def resp_ok(resp) -> bool:
    if resp is None:
        return True  # market_close без позиції нічого не повертає
    if not isinstance(resp, dict) or str(resp.get("status") or "").lower() != "ok":
        return False
    return not any(isinstance(s, dict) and "error" in s for s in _statuses(resp))


def resting_oid(resp):
    for s in _statuses(resp):
        if isinstance(s, dict) and isinstance(s.get("resting"), dict):
            return s["resting"].get("oid")
    return None


def round_px(px: float, sz_decimals: int, spot: bool) -> float:
    """Ціна ордера Hyperliquid: 5 значущих цифр і (6 або 8) − szDecimals знаків після коми."""
    places = max(0, (8 if spot else 6) - int(sz_decimals))
    return round(float(f"{float(px):.5g}"), places)


class Trader:
    def __init__(self, wcfg, clients, live: bool):
        self.wcfg = wcfg
        self.hl = clients.hl
        self.addr = wcfg.address
        self.live = bool(live)
        self._sleep_fn = getattr(clients, "sleep", None)
        self.rng = getattr(clients, "rng", None) or random
        self.limit = bool(getattr(wcfg, "limit_orders", False))
        self.manual = bool(getattr(wcfg, "disable_dex_abstraction", True))
        self.specs: dict[str, dict] = {}
        self.spot_coin = ""
        self.usdc_token = "USDC"
        self.spot_dec = 4
        self.vol = {"hip3": 0.0, "perp": 0.0, "spot": 0.0}
        self.trades = 0
        self.dust: list[str] = []

    # ---------- службове ----------
    def sleep(self, sec: float) -> None:
        if sec and sec > 0 and self._sleep_fn:
            self._sleep_fn(float(sec))

    def call(self, fn):
        try:
            return fn()
        except (UpstreamDown, Rejected, TradeError):
            raise
        except Exception as exc:
            if is_network(exc):
                raise UpstreamDown("Hyperliquid") from None
            raise Rejected("Hyperliquid відхилив дію") from None

    def load_markets(self) -> None:
        for dex in ("", DEX):
            meta = self.call(lambda dex=dex: self.hl.meta(dex))
            for row in (meta or {}).get("universe") or []:
                name = row.get("name")
                if name and not row.get("isDelisted"):
                    self.specs[name] = {
                        "dec": int(row.get("szDecimals") or 0),
                        "maxlev": int(row.get("maxLeverage") or 1),
                    }
        sm = self.call(lambda: self.hl.spot_meta()) or {}
        tokens = sm.get("tokens") or []
        base = next((t for t in tokens if t.get("name") == ETH_TOKEN), None)
        usdc = next((t for t in tokens if t.get("name") == "USDC"), None)
        if base is None or usdc is None:
            raise TradeError("у spot meta немає UETH або USDC")
        if usdc.get("tokenId"):
            self.usdc_token = f"USDC:{usdc['tokenId']}"  # sendAsset чекає назву:tokenId
        for pair in sm.get("universe") or []:
            if list(pair.get("tokens") or []) == [base.get("index"), usdc.get("index")]:
                self.spot_coin = str(pair.get("name"))
                self.spot_dec = int(base.get("szDecimals") or 4)
                return
        raise TradeError("не знайдено спот-пару UETH/USDC")

    def spot_free(self, coin: str) -> float:
        state = self.call(lambda: self.hl.spot_user_state(self.addr)) or {}
        rows = state.get("balances") if isinstance(state, dict) else state
        for row in rows or []:
            if str(row.get("coin") or "") == coin:
                return max(0.0, float(row.get("total") or 0) - float(row.get("hold") or 0))
        return 0.0

    def withdrawable(self, dex: str) -> float:
        state = self.call(lambda: self.hl.user_state(self.addr, dex)) or {}
        return max(0.0, float(state.get("withdrawable") or 0))

    def positions(self, dex: str) -> list[dict]:
        state = self.call(lambda: self.hl.user_state(self.addr, dex)) or {}
        out = []
        for item in state.get("assetPositions") or []:
            pos = item.get("position") or {}
            if float(pos.get("szi") or 0) != 0:
                out.append(pos)
        return out

    def position(self, coin: str) -> float:
        dex = coin.split(":", 1)[0] if ":" in coin else ""
        for pos in self.positions(dex):
            if pos.get("coin") == coin:
                return float(pos.get("szi") or 0)
        return 0.0

    def mid(self, coin: str) -> float:
        dex = coin.split(":", 1)[0] if ":" in coin else ""
        mids = self.call(lambda: self.hl.all_mids(dex)) or {}
        try:
            return float(mids.get(coin) or 0)
        except (TypeError, ValueError):
            return 0.0

    def top_of_book(self, coin: str):
        try:
            book = self.call(lambda: self.hl.l2_snapshot(coin)) or {}
            levels = book.get("levels") or []
            bid = float(levels[0][0]["px"])
            ask = float(levels[1][0]["px"])
        except (UpstreamDown, TradeError):
            raise
        except Exception:
            return None
        if bid <= 0 or ask <= 0 or ask < bid:
            return None
        return bid, ask

    def tradable(self, coin: str) -> bool:
        top = self.top_of_book(coin)
        if top is None:
            return False
        bid, ask = top
        return (ask - bid) / ((ask + bid) / 2.0) <= MAX_SPREAD

    # ---------- USDC між спотом, perp і xyz ----------
    def move_usdc(self, src: str, dst: str, amount: float) -> None:
        amount = int(float(amount) * 100) / 100
        if amount < 0.5:
            return
        if src == "spot" and dst == "":
            resp = self.call(lambda: self.hl.usd_class_transfer(amount, True))
        elif src == "" and dst == "spot":
            resp = self.call(lambda: self.hl.usd_class_transfer(amount, False))
        else:
            resp = self.call(lambda: self.hl.send_asset(self.addr, src, dst, self.usdc_token, amount))
        if not resp_ok(resp):
            raise TradeError(f"переказ USDC {src or 'perp'} → {dst or 'perp'} відхилено")
        self.sleep(SETTLE_SEC)

    def fund(self, dex: str, need: float) -> None:
        if not self.manual:
            return
        have = self.withdrawable(dex)
        if have >= need:
            return
        self.move_usdc("spot", dex, min(need - have, self.spot_free("USDC")))

    def sweep_to_spot(self) -> None:
        if not self.manual:
            return
        for dex in (DEX, ""):
            self.move_usdc(dex, "spot", self.withdrawable(dex))

    # ---------- ордери ----------
    def _limit_px(self, coin: str, is_buy: bool, spot: bool):
        top = self.top_of_book(coin)
        if top is None:
            return None
        bid, ask = top
        dec = self.spot_dec if spot else self.specs.get(coin, {}).get("dec", 2)
        return round_px(bid if is_buy else ask, dec, spot)

    def _limit_round(self, coin, is_buy, size, reduce_only, spot) -> None:
        px = self._limit_px(coin, is_buy, spot)
        if px is None:
            return
        resp = self.call(lambda: self.hl.order(coin, is_buy, size, px, {"limit": {"tif": "Alo"}}, reduce_only))
        oid = resting_oid(resp)
        self.sleep(LIMIT_WAIT_SEC)
        if oid is not None:
            try:
                self.call(lambda: self.hl.cancel(coin, oid))
            except Rejected:
                pass  # уже виконаний
        self.sleep(SETTLE_SEC)

    def spot_sell_all(self) -> None:
        start = self.spot_free(ETH_TOKEN)
        px = self.mid(self.spot_coin)
        if px <= 0 or start * px < MIN_ORDER_USD:
            return
        if self.limit:
            for _ in range(LIMIT_TRIES):
                left = floor_size(self.spot_free(ETH_TOKEN), self.spot_dec)
                if left * px < MIN_ORDER_USD:
                    break
                self._limit_round(self.spot_coin, False, left, False, True)
        left = floor_size(self.spot_free(ETH_TOKEN), self.spot_dec)
        if left * px >= MIN_ORDER_USD:
            resp = self.call(lambda: self.hl.market_open(self.spot_coin, False, left, None, SPOT_SLIPPAGE))
            if not resp_ok(resp):
                raise TradeError("продаж UETH відхилено")
            self.sleep(SETTLE_SEC)
        sold = start - self.spot_free(ETH_TOKEN)
        self.vol["spot"] += max(0.0, sold) * px

    def spot_buy_back(self, reserve: float) -> None:
        start = self.spot_free(ETH_TOKEN)
        px = self.mid(self.spot_coin)
        if px <= 0:
            raise TradeError("немає ціни UETH")

        def size_now(slip: float) -> float:
            spend = max(0.0, self.spot_free("USDC") - reserve)
            return floor_size(spend / (px * (1 + slip) * 1.002), self.spot_dec)

        if self.limit:
            for _ in range(LIMIT_TRIES):
                sz = size_now(0.0)
                if sz * px < MIN_ORDER_USD:
                    break
                self._limit_round(self.spot_coin, True, sz, False, True)
        sz = size_now(SPOT_SLIPPAGE)
        if sz * px >= MIN_ORDER_USD:
            resp = self.call(lambda: self.hl.market_open(self.spot_coin, True, sz, None, SPOT_SLIPPAGE))
            if not resp_ok(resp):
                raise TradeError("купівлю UETH відхилено")
            self.sleep(SETTLE_SEC)
        bought = self.spot_free(ETH_TOKEN) - start
        self.vol["spot"] += max(0.0, bought) * px

    def open_position(self, coin: str, is_buy: bool, size: float) -> float:
        """Повертає обсяг відкриття в USD (0 — не відкрилось)."""
        px = self.mid(coin)
        dec = self.specs[coin]["dec"]
        if self.limit:
            for _ in range(LIMIT_TRIES):
                rest = floor_size(size - abs(self.position(coin)), dec)
                if rest * px < MIN_ORDER_USD:
                    break
                self._limit_round(coin, is_buy, rest, False, False)
        rest = floor_size(size - abs(self.position(coin)), dec)
        if rest * px >= MIN_ORDER_USD:
            resp = self.call(lambda: self.hl.market_open(coin, is_buy, rest, None, PERP_SLIPPAGE))
            if not resp_ok(resp):
                raise TradeError(f"ордер {coin} відхилено")
            self.sleep(SETTLE_SEC)
        return abs(self.position(coin)) * px

    def close_position(self, coin: str) -> float:
        """Закрити до нуля: лімітки (reduce-only), потім маркет. Повертає обсяг закриття в USD."""
        start = abs(self.position(coin))
        if start == 0:
            return 0.0
        px = self.mid(coin)
        dec = self.specs.get(coin, {}).get("dec", 2)
        if self.limit:
            for _ in range(LIMIT_TRIES):
                szi = self.position(coin)
                if abs(szi) * px < MIN_ORDER_USD:
                    break
                self._limit_round(coin, szi < 0, floor_size(abs(szi), dec) or abs(szi), True, False)
        for _ in range(3):
            if self.position(coin) == 0:
                break
            resp = self.call(lambda: self.hl.market_close(coin, None, None, CLOSE_SLIPPAGE))
            if not resp_ok(resp):
                if abs(self.position(coin)) * px < MIN_ORDER_USD:
                    break  # біржа не бере ордер менший за мінімум — це дрібний залишок, нижче
                raise TradeError(f"закриття {coin} відхилено")
            self.sleep(SETTLE_SEC)
        left = abs(self.position(coin))
        if left:
            if left * px >= MIN_ORDER_USD:
                raise TradeError(f"позицію {coin} не вдалося закрити")
            if coin not in self.dust:
                self.dust.append(coin)  # залишок менший за мінімальний ордер — не валимо стадію
        return (start - left) * px

    def cancel_open_orders(self) -> None:
        for dex in ("", DEX):
            for order in self.call(lambda dex=dex: self.hl.open_orders(self.addr, dex)) or []:
                coin, oid = order.get("coin"), order.get("oid")
                if coin and oid is not None:
                    try:
                        self.call(lambda coin=coin, oid=oid: self.hl.cancel(coin, oid))
                    except Rejected:
                        pass

    def _significant(self, coin: str, szi: float) -> bool:
        """Позиція від $10. Якщо ціни немає (збій запиту), вважаємо значущою — краще зайве попередження."""
        try:
            px = self.mid(coin)
        except BaseException:  # noqa: BLE001
            px = 0.0
        return px <= 0 or abs(szi) * px >= MIN_ORDER_USD

    def open_count(self) -> int:
        """Позиції від мінімального ордера й більше. Дрібний залишок не рахується."""
        count = 0
        for dex in (DEX, ""):
            for pos in self.positions(dex):
                coin = pos.get("coin") or ""
                if self._significant(coin, float(pos.get("szi") or 0)):
                    count += 1
        return count

    def open_list(self) -> list[str]:
        """Назви позицій від мінімального ордера й більше, наприклад «xyz:NVDA 0.3»."""
        out = []
        for dex in (DEX, ""):
            for pos in self.positions(dex):
                coin = pos.get("coin") or ""
                szi = float(pos.get("szi") or 0)
                if self._significant(coin, szi):
                    out.append(f"{coin} {szi:g}")
        return out

    def cleanup(self) -> None:
        """Найкраща спроба після збою або «Зупинити зараз»: без відкритих ордерів і позицій, USDC на споті.

        Якщо позиції все одно лишились (біржа відхилила закриття), назви пишуться в лог
        і в wcfg.leftover — воркер додасть їх у підсумок гаманця і в Telegram.
        """
        for step in (self.cancel_open_orders, self.close_all, self.sweep_to_spot):
            try:
                step()
            except BaseException:  # noqa: BLE001 — повторний сигнал зупинки не має зірвати прибирання
                pass
        try:
            left = self.open_list()
        except BaseException:  # noqa: BLE001
            left = ["не вдалося перевірити позиції"]
        if left:
            self.wcfg.leftover = left
            print(f"  ⚠ ВІДКРИТІ ПОЗИЦІЇ ЛИШИЛИСЬ НА HYPERLIQUID: {', '.join(left)} — перевір вручну", flush=True)

    def close_all(self) -> None:
        for dex in (DEX, ""):
            for pos in self.positions(dex):
                coin = pos.get("coin")
                if coin:
                    if coin not in self.specs:
                        self.specs[coin] = {"dec": 4, "maxlev": 1}
                    self.close_position(coin)

    # ---------- угоди ----------
    def _size(self, coin: str, margin: float, lev: int):
        spec = self.specs[coin]
        eff = max(1, min(int(lev), int(spec["maxlev"])))
        px = self.mid(coin)
        if px <= 0:
            return eff, 0.0, 0.0
        size = floor_size(margin * eff / px, spec["dec"])
        return eff, size, px

    def trade_hip3(self, coin: str, margin: float, lev: int, hold: float) -> float:
        if not self.tradable(coin):
            return 0.0
        eff, size, px = self._size(coin, margin, lev)
        if size * px < MIN_ORDER_USD:
            return 0.0
        self.fund(DEX, margin * 1.15)
        resp = self.call(lambda: self.hl.update_leverage(eff, coin, not self.manual))
        if not resp_ok(resp):
            return 0.0
        vol = self.open_position(coin, True, size)
        if vol <= 0:
            return 0.0
        self.sleep(hold * 60.0)
        return vol + self.close_position(coin)

    def trade_perps(self, legs: list[tuple[str, bool]], margin_each: float, lev: int, hold: float) -> float:
        plan = []
        for coin, is_buy in legs:
            if not self.tradable(coin):
                return 0.0
            eff, size, px = self._size(coin, margin_each, lev)
            if size * px < MIN_ORDER_USD:
                return 0.0
            plan.append((coin, is_buy, eff, size))
        self.fund("", margin_each * len(plan) * 1.15)
        vol = 0.0
        for coin, is_buy, eff, size in plan:
            resp = self.call(lambda coin=coin, eff=eff: self.hl.update_leverage(eff, coin, True))
            if not resp_ok(resp):
                break
            vol += self.open_position(coin, is_buy, size)
        if vol > 0:
            self.sleep(hold * 60.0)
        for coin, _b, _e, _s in plan:
            vol += self.close_position(coin)
        return vol


def _jitter(rng, base: float, jitter: float) -> float:
    if jitter > 0:
        return base * float(rng.uniform(max(0.05, 1.0 - jitter), 1.0))
    return base


def plan_coins(wcfg, specs: dict):
    hip3 = []
    for t in getattr(wcfg, "trade_hip3", None) or []:
        name = str(t).strip()
        coin = name if ":" in name else f"{DEX}:{name.upper()}"
        if coin in specs:
            hip3.append(coin)
    mode = str(getattr(wcfg, "trade_perp", "none") or "none").lower()
    perps: list[str] = []
    if mode == "pair":
        perps = [c for c in ("BTC", "ETH") if c in specs]
        if len(perps) != 2:
            perps = []
    elif mode == "single":
        perps = [str(c).upper() for c in (getattr(wcfg, "trade_single_coin", None) or []) if str(c).upper() in specs]
    return hip3, mode if perps else "none", perps


def run_trade(wcfg, clients, live: bool) -> dict:
    t = Trader(wcfg, clients, live)
    t.load_markets()
    hip3, perp_mode, perps = plan_coins(wcfg, t.specs)
    if not hip3 and perp_mode == "none":
        raise TradeError("не вибрано жодної монети, що є на Hyperliquid")
    rng = t.rng
    pct = resolve_percent(getattr(wcfg, "trade_margin_pct", 50), rng)
    lev = max(1, int(round(resolve_number(getattr(wcfg, "trade_leverage", 1), rng))))
    target_hip3 = max(0.0, resolve_number(getattr(wcfg, "trade_target_hip3", 0), rng))
    target_perp = max(0.0, resolve_number(getattr(wcfg, "trade_target_perp", 0), rng))
    reserve = max(0.0, float(_adv(wcfg, "trade_reserve_usdc", 1.0) or 0))
    jitter = abs(float(_adv(wcfg, "trade_size_jitter", 0) or 0))

    def hold():
        return max(0.0, resolve_number(getattr(wcfg, "trade_hold_minutes", 0), rng))

    def gap():
        return max(0.0, resolve_number(getattr(wcfg, "trade_gap_minutes", 0), rng))

    ueth = t.spot_free(ETH_TOKEN)
    usdc = t.spot_free("USDC")
    px = t.mid(t.spot_coin)
    if not live:
        budget = ueth * px + usdc
        return {"dry": True, "budget": budget, "hip3": hip3, "perps": perps, "pct": pct, "lev": lev}

    if t.manual:
        try:
            t.call(lambda: t.hl.set_abstraction_disabled(t.addr))
        except Rejected:
            pass  # уже вимкнено або старий акаунт — не критично
    # Залишки після збою: спершу скасувати ордери, закрити позиції й зібрати USDC.
    t.cancel_open_orders()
    t.close_all()
    t.sweep_to_spot()
    t.spot_sell_all()
    t.sleep(gap() * 60.0)

    try:
        budget = max(0.0, t.spot_free("USDC") - reserve)
        margin = min(budget * pct / 100.0, budget * 0.97)

        if hip3 and margin * lev >= MIN_ORDER_USD:
            empty = 0
            for _ in range(MAX_TRADES):
                coin = rng.choice(hip3)
                got = t.trade_hip3(coin, _jitter(rng, margin, jitter), lev, hold())
                t.vol["hip3"] += got
                t.trades += 1 if got > 0 else 0
                empty = 0 if got > 0 else empty + 1
                if empty >= MAX_EMPTY or t.vol["hip3"] >= target_hip3:
                    break
                t.sleep(gap() * 60.0)
            t.sweep_to_spot()

        if perp_mode != "none":
            empty = 0
            for _ in range(MAX_TRADES):
                budget = max(0.0, t.spot_free("USDC") - reserve)
                m = _jitter(rng, min(budget * pct / 100.0, budget * 0.97), jitter)
                if perp_mode == "pair":
                    long_coin, short_coin = perps if rng.random() < 0.5 else list(reversed(perps))
                    legs = [(long_coin, True), (short_coin, False)]
                    each = m / 2.0
                else:
                    legs = [(rng.choice(perps), True)]
                    each = m
                if each * lev < MIN_ORDER_USD:
                    break
                got = t.trade_perps(legs, each, lev, hold())
                t.vol["perp"] += got
                t.trades += 1 if got > 0 else 0
                empty = 0 if got > 0 else empty + 1
                if empty >= MAX_EMPTY or t.vol["perp"] >= target_perp:
                    break
                t.sleep(gap() * 60.0)

        t.close_all()
        t.sweep_to_spot()
        t.sleep(gap() * 60.0)
        t.spot_buy_back(reserve)
    except BaseException:
        # Збій посеред торгівлі або «Зупинити зараз» (KeyboardInterrupt): не лишати позицій
        # з плечем і повернути USDC на спот. UETH докупить наступна стадія виводу (unwind).
        t.cleanup()
        raise
    left = t.open_count()
    if left:
        raise TradeError(f"лишились відкриті позиції: {left}")
    return {"dry": False, "volume": dict(t.vol), "trades": t.trades, "dust": list(t.dust),
            "ueth_after": t.spot_free(ETH_TOKEN), "usdc_left": t.spot_free("USDC")}


def unwind(wcfg, clients) -> None:
    """Перед виводом: скасувати ордери, закрити позиції, зібрати USDC на спот і купити UETH.

    Потрібно, коли попередній запуск зупинили посеред торгівлі, а наступний («Лише з помилками»)
    іде одразу на вивід: інакше USDC лишився б на Hyperliquid.
    """
    t = Trader(wcfg, clients, True)
    t.load_markets()
    t.cancel_open_orders()
    t.close_all()
    t.sweep_to_spot()
    t.spot_buy_back(max(0.0, float(_adv(wcfg, "trade_reserve_usdc", 1.0) or 0)))
    if t.open_count():
        raise TradeError("перед виводом лишились відкриті позиції")
