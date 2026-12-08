"""Окремий процес одного запуску: `python -m hu.worker <run_id>`.

Цикл pipeline по гаманцях з БД: стадії, очікування, звіти. Гаманці й параметри з БД,
ключі розшифровуються лише тут, у памʼяті, результати пишуться в БД і в Telegram.
Вивід (stdout) сервіс пише в лог-файл запуску.

Зупинка:
  after_wallet — дочекатися кінця поточного гаманця (безпечно);
  now — SIGINT: торгівля закриває позиції й повертає USDC на спот, гаманець позначається failed.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import traceback

from . import botconfig
from .config import Settings, load_settings
from . import keystore
from .crypto import Vault
from .db import Database
from .notify import enqueue

_stop_now = False


class RedactingStream:
    """Обгортка stdout: секрети (ключ, пароль проксі, ключі Bitget) ніколи не потрапляють у лог."""

    def __init__(self, inner):
        self.inner = inner
        self.secrets: set[str] = set()

    def add(self, *values: str) -> None:
        for v in values:
            v = (v or "").strip()
            if len(v) >= 6:
                self.secrets.add(v)
                if v.startswith("0x"):
                    self.secrets.add(v[2:])

    def write(self, text: str) -> int:
        for sec in sorted(self.secrets, key=len, reverse=True):
            if sec in text:
                text = text.replace(sec, "***")
        return self.inner.write(text)

    def flush(self) -> None:
        self.inner.flush()

    def __getattr__(self, name):
        return getattr(self.inner, name)


def proxy_secret(proxy: str) -> str:
    """user:pass з http://user:pass@host:port."""
    if "@" in proxy and "://" in proxy:
        return proxy.split("://", 1)[1].rsplit("@", 1)[0]
    return ""


def _on_sigint(signum, frame):  # noqa: ARG001
    global _stop_now
    _stop_now = True
    raise KeyboardInterrupt


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if addr and len(addr) > 12 else (addr or "?")


def _f(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def load_pipeline(settings: Settings):
    os.environ["HU_OUTPUT_DIR"] = str(settings.output_dir)
    from pipeline import bitget as bitget_api
    from pipeline import config as config_loader
    from pipeline import cycle as cycle_mod
    from pipeline import proxy as net_proxy
    return cycle_mod, config_loader, net_proxy, bitget_api


def pipeline_env(settings: Settings, slot: int) -> dict:
    b = settings.bitget.get(slot) or {}
    return {
        "BITGET_API_KEY": b.get("api_key", ""),
        "BITGET_API_SECRET": b.get("api_secret", ""),
        "BITGET_API_PASSPHRASE": b.get("api_passphrase", ""),
        "ETH_RPC_URL": settings.eth_rpc_url,
    }


def stop_requested(db: Database, run_id: int) -> str:
    row = db.one("SELECT stop_mode FROM runs WHERE id=?", (run_id,))
    return (row["stop_mode"] if row else "") or ""


def wallet_report(cycle_mod, results: list[dict], price) -> dict:
    fees, _vol = cycle_mod._totals(results, price)
    v = cycle_mod._volumes(results, price)
    return {
        "unit": float(v["unit"]), "hip3": float(v["hip3"]), "perp": float(v["perp"]),
        "spot": float(v["spot"]), "fees": float(fees),
    }


def sweep(cycle_mod, bitget_api, cfg, label: str) -> None:
    if not all(cfg.bitget.values()):
        return
    print(f"\n{label}: перевіряю субакаунти Bitget…", flush=True)
    bitget_api.use_keys(cfg)
    try:
        moved = bitget_api.sweep_all_subs_to_main("ETH", log=lambda m: print(m, flush=True))
        print(f"  переведено на мейн: {moved} ETH" if moved > 0 else "  на субакаунтах порожньо", flush=True)
    except KeyboardInterrupt:
        print("  ⏸ переказ із субакаунтів перервано", flush=True)
        raise
    except Exception as e:  # noqa: BLE001
        print(f"  ⚠ перевірка субакаунтів не вдалася: {e}", flush=True)


def run(run_id: int, settings: Settings | None = None) -> int:
    settings = settings or load_settings()
    db = Database(settings.db_path)
    vault = Vault(settings.master_key)
    keystore.apply(settings, db, vault)  # ключі Bitget з дашборда поверх .env
    run_row = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    if not run_row:
        print(f"run {run_id} не знайдено", flush=True)
        return 2
    cfg_json = json.loads(run_row["config"])
    keys = json.loads(run_row["modules"])
    wallet_ids = json.loads(run_row["wallet_ids"])
    out = RedactingStream(sys.stdout)
    sys.stdout = out
    sys.stderr = RedactingStream(sys.stderr)
    sys.stderr.secrets = out.secrets
    for b in settings.bitget.values():
        out.add(b.get("api_key", ""), b.get("api_secret", ""), b.get("api_passphrase", ""))
    signal.signal(signal.SIGINT, _on_sigint)
    signal.signal(signal.SIGTERM, _on_sigint)

    cycle_mod, config_loader, net_proxy, bitget_api = load_pipeline(settings)
    names = " → ".join(botconfig.STAGE_NAMES[k] for k in keys)
    print(f"▶ ЗАПУСК #{run_id}: гаманців {len(wallet_ids)} | стадії: {names}", flush=True)

    ok_count = fail_count = 0
    status = "finished"
    totals = {"unit": 0.0, "hip3": 0.0, "perp": 0.0, "fees": 0.0}
    swept: set[int] = set()
    try:
        for idx, wid in enumerate(wallet_ids, 1):
            mode = stop_requested(db, run_id)
            if mode or _stop_now:
                status = "stopped"
                print("\n⏹ Зупинка за запитом — далі не йду.", flush=True)
                break
            w = db.one("SELECT * FROM wallets WHERE id=?", (wid,))
            if not w or not w["enabled"]:
                continue
            slot = int(w["bitget_account"])
            if not settings.bitget_ready(slot):
                msg = f"акаунт Bitget #{slot} не налаштовано в .env"
                print(f"\n✗ {short(w['address'])}: {msg} — пропускаю", flush=True)
                db.execute("UPDATE wallets SET status='failed', last_summary=?, last_run_at=? WHERE id=?",
                           (msg, int(time.time()), wid))
                fail_count += 1
                continue
            base = config_loader.Config(pipeline_env(settings, slot), cfg_json)
            if slot not in swept:
                sweep(cycle_mod, bitget_api, base, f"Bitget #{slot}")
                swept.add(slot)
            pk = vault.decrypt(w["pk_enc"])
            proxy = net_proxy.normalize_proxy(vault.decrypt(w["proxy_enc"]))
            out.add(pk, proxy_secret(proxy))
            wcfg = config_loader.clone_for_wallet(base, pk, w["return_address"], proxy)
            pk = None  # noqa: F841 — далі ключ живе лише в wcfg
            if (wcfg.address or "").lower() != w["address"].lower():
                print(f"\n✗ ключ не відповідає адресі {short(w['address'])} — пропускаю", flush=True)
                fail_count += 1
                continue
            print("\n" + "#" * 64, flush=True)
            print(f"#  ГАМАНЕЦЬ {idx}/{len(wallet_ids)}: {wcfg.address}", flush=True)
            print(f"#  повернення на Bitget #{slot}: {w['return_address']}", flush=True)
            print(f"#  проксі: {net_proxy.mask_proxy(proxy)}", flush=True)
            print("#" * 64, flush=True)
            now = int(time.time())
            db.execute("UPDATE wallets SET status='running' WHERE id=?", (wid,))
            rw = db.execute("INSERT INTO run_wallets(run_id, wallet_id, address, started_at) VALUES (?,?,?,?)",
                            (run_id, wid, w["address"], now)).lastrowid
            results: list[dict] = []
            price = None
            try:
                with net_proxy.account_proxy(proxy, bitget_through_proxy=bool(cfg_json.get("proxy_bitget"))):
                    account_keys = keys
                    if cfg_json.get("resume_failed") and w["status"] == "failed":
                        hl_usd = cycle_mod._hl_funds_usd(wcfg.private_key)
                        only = [k for k in keys if k in ("withdraw", "bitget_return")]
                        if hl_usd is not None and hl_usd >= 5.0 and only:
                            account_keys = only
                            print(f"  💡 на Hyperliquid уже ~${hl_usd:.0f} — лише вивід + повернення", flush=True)
                    results = cycle_mod.run_stage_list(account_keys, wcfg, True,
                                                         is_cycle=len(account_keys) > 1, assume_yes=True)
                    price = cycle_mod._eth_price_usd()
                    cycle_mod.print_spent_report(results, price)
                    cycle_mod.save_run_report(wcfg, results, True, price)
            except KeyboardInterrupt:
                text = "перервано зупинкою «зараз»"
                leftover = getattr(wcfg, "leftover", None)
                if leftover:
                    text += f"; ⚠ відкриті позиції на Hyperliquid: {', '.join(leftover)} — перевір вручну"
                results.append({"stage": "stop", "ok": False, "summary": text, "spent": {}})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                results.append({"stage": "error", "ok": False, "summary": f"виняток: {e}", "spent": {}})
            ok = bool(results) and all(r.get("ok") for r in results)
            try:
                rep = wallet_report(cycle_mod, results, price)
            except Exception:  # noqa: BLE001 — звіт не має валити запуск
                rep = {"unit": 0.0, "hip3": 0.0, "perp": 0.0, "spot": 0.0, "fees": 0.0}
            stages = [{"stage": r.get("stage"), "ok": bool(r.get("ok")), "summary": str(r.get("summary", ""))[:300]}
                      for r in results]
            failed = next((s for s in stages if not s["ok"]), None)
            summary = (f"Unit ${rep['unit']:.0f} · HIP-3 ${rep['hip3']:.0f} · perps ${rep['perp']:.0f} · комісії ${rep['fees']:.2f}"
                       if ok else f"{botconfig.STAGE_NAMES.get(failed['stage'], failed['stage'])}: {failed['summary']}"
                       if failed else "без результату")
            db.execute("UPDATE run_wallets SET finished_at=?, ok=?, stages=?, unit_usd=?, hip3_usd=?, perp_usd=?, spot_usd=?, fees_usd=? WHERE id=?",
                       (int(time.time()), 1 if ok else 0, json.dumps(stages, ensure_ascii=False), rep["unit"], rep["hip3"],
                        rep["perp"], rep["spot"], rep["fees"], rw))
            db.execute("UPDATE wallets SET status=?, last_summary=?, last_run_at=? WHERE id=?",
                       ("done" if ok else "failed", summary[:300], int(time.time()), wid))
            for k in totals:
                totals[k] += rep[k]
            label = f" ({w['label']})" if w["label"] else ""
            if ok:
                ok_count += 1
                enqueue(db, f"✅ HyperUnit {short(w['address'])}{label}\n{summary}")
            else:
                fail_count += 1
                enqueue(db, f"❌ HyperUnit {short(w['address'])}{label}\n{summary[:400]}")
            db.execute("UPDATE runs SET ok_count=?, fail_count=? WHERE id=?", (ok_count, fail_count, run_id))
            if any(r.get("_network_stop") for r in results):
                status = "stopped"
                enqueue(db, "⛔ HyperUnit: Hyperliquid недоступний — запуск зупинено. Кошти могли лишитися на HL; "
                            "увімкни «Дотягувати впалі» і запусти знову, коли мережа повернеться.")
                break
            if _stop_now:
                status = "stopped"
                break
            if idx < len(wallet_ids) and not stop_requested(db, run_id):
                d = cycle_mod._pick_delay(base.module_gap_sec)
                if d > 0:
                    print(f"\n  ⏳ пауза {d:.0f}с перед наступним гаманцем…", flush=True)
                    time.sleep(d)
        if status == "finished":
            for slot in sorted(swept):
                base = config_loader.Config(pipeline_env(settings, slot), cfg_json)
                sweep(cycle_mod, bitget_api, base, f"Bitget #{slot}, фінал")
    except KeyboardInterrupt:
        status = "stopped"
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        status = "crashed"
        enqueue(db, f"💥 HyperUnit: запуск #{run_id} впав: {str(e)[:300]}")
    finally:
        db.execute("UPDATE wallets SET status='failed', last_summary='перервано' WHERE status='running'")
        db.execute("UPDATE runs SET status=?, finished_at=?, ok_count=?, fail_count=? WHERE id=?",
                   (status, int(time.time()), ok_count, fail_count, run_id))
        word = {"finished": "завершено", "stopped": "зупинено", "crashed": "аварійно завершено"}[status]
        enqueue(db, f"🏁 HyperUnit: запуск #{run_id} {word}. Успішно {ok_count}, з помилками {fail_count}. "
                    f"Unit ${totals['unit']:.0f} · HIP-3 ${totals['hip3']:.0f} · perps ${totals['perp']:.0f} · "
                    f"комісії ${totals['fees']:.2f}")
        print(f"\n■ Запуск #{run_id}: {word}. OK {ok_count}, помилок {fail_count}.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run(int(sys.argv[1])))
