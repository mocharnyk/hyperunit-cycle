"""HTTP-сервіс HyperUnit: дашборд + API. Слухає лише локально.

Якщо HU_REQUIRE_PANEL_USER=1, запит без заголовка X-Panel-User відхиляється.
Зміни (POST/PUT/PATCH/DELETE) приймаються лише з Origin, що збігається з HU_PUBLIC_ORIGIN.
/healthz і /api/summary відкриті без цього заголовка і доступні лише локально.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import botconfig, keystore, wallets as W
from .config import Settings, load_settings
from .crypto import CryptoError, Vault
from .db import Database
from .notify import Notifier, enqueue
from .runner import Runner, RunError

STATIC = Path(__file__).resolve().parent / "static"
OPEN_PATHS = {"/healthz", "/api/summary"}
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def short(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}" if a and len(a) > 12 else a


def fmt_usd(v: float) -> str:
    a = abs(v)
    body = f"{a / 1e6:.2f}M" if a >= 1e6 else f"{a / 1e3:.1f}k" if a >= 1e4 else f"{a:,.0f}".replace(",", " ")
    return ("-" if v < 0 else "") + "$" + body


def create_app(settings: Settings | None = None, spawn=None, notify_transport=None, start_background: bool = True,
               bitget_transport=None) -> FastAPI:
    settings = settings or load_settings()
    db = Database(settings.db_path)
    has_secrets = db.one("SELECT (SELECT COUNT(*) FROM wallets) + (SELECT COUNT(*) FROM kv WHERE key LIKE 'bitget_%_enc') n")["n"]
    if not has_secrets and keystore.ensure_master_key(settings, settings.env_path):
        print("HU_MASTER_KEY створено й записано в .env — збережи копію .env", flush=True)
    try:
        _v = Vault(settings.master_key)
    except CryptoError:
        _v = None
    keystore.apply(settings, db, _v)
    keystore.apply_tg(settings, db, _v)
    runner = Runner(settings, db, spawn=spawn)
    notifier = Notifier(db, settings.tg_token, settings.tg_chat_id, transport=notify_transport)

    def vault() -> Vault:
        try:
            return Vault(settings.master_key)
        except CryptoError as e:
            raise HTTPException(503, str(e)) from e

    def audit(user: str, event: str, detail: str = "") -> None:
        db.execute("INSERT INTO audit(ts, user, event, detail) VALUES (?,?,?,?)", (int(time.time()), user, event, detail[:500]))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        reaper = None
        if start_background:
            notifier.start()

            async def reap_loop():
                while True:
                    try:
                        runner.reap()
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(10)
            reaper = asyncio.create_task(reap_loop())
        yield
        if reaper:
            reaper.cancel()
        await notifier.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if path not in OPEN_PATHS:
            user = request.headers.get("x-panel-user", "")
            if settings.require_panel_user and not user:
                return JSONResponse({"detail": "вхід через панель"}, status_code=401)
            if request.method in MUTATING:
                origin = request.headers.get("origin", "")
                if origin != settings.public_origin:
                    return JSONResponse({"detail": "заборонене джерело запиту"}, status_code=403)
        resp: Response = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return resp

    def user_of(request: Request) -> str:
        return request.headers.get("x-panel-user", "") or "local"

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError) as e:
            raise HTTPException(400, "очікую JSON") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "очікую JSON-обʼєкт")
        return data

    # ---------------- для панелі ----------------
    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/api/summary")
    async def summary():
        run = runner.active()
        last = db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
        agg = db.one("SELECT COALESCE(SUM(unit_usd+hip3_usd+perp_usd),0) AS vol, COALESCE(SUM(fees_usd),0) AS fees, "
                     "COALESCE(SUM(unit_usd),0) AS unit FROM run_wallets")
        counts = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) AS n FROM wallets WHERE enabled=1 GROUP BY status")}
        total = sum(counts.values())
        if run:
            status = "running"
            headline = f"Запуск #{run['id']}: {run['ok_count'] + run['fail_count']}/{run['wallet_total']} гаманців"
        elif last and last["status"] == "crashed":
            status, headline = "error", f"Запуск #{last['id']} аварійно завершився"
        else:
            status = "idle"
            headline = f"Очікує · гаманців {total}, готово {counts.get('done', 0)}, з помилками {counts.get('failed', 0)}"
        alerts = []
        if counts.get("failed"):
            alerts.append({"level": "warn", "text": f"Гаманців з помилкою: {counts['failed']}"})
        if not settings.bitget_ready(1):
            alerts.append({"level": "warn", "text": "Не задано ключі Bitget #1"})
        return {
            "status": status,
            "headline": headline,
            "metrics": [
                {"label": "Volume", "value": fmt_usd(agg["vol"])},
                {"label": "Points", "value": "—"},
                {"label": "Price/point", "value": "—"},
                {"label": "Realized PnL", "value": fmt_usd(-agg["fees"]) if agg["fees"] else "$0"},
                {"label": "Unit volume", "value": fmt_usd(agg["unit"])},
                {"label": "Гаманців", "value": f"{counts.get('done', 0)}/{total} готово"},
            ],
            "alerts": alerts,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    # ---------------- дашборд ----------------
    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    async def state(request: Request):
        v = None
        try:
            v = Vault(settings.master_key)
        except CryptoError:
            pass
        run = runner.active()
        rows = db.query("SELECT * FROM wallets ORDER BY id")
        runs = [dict(r) for r in db.query(
            "SELECT id, started_at, finished_at, status, wallet_total, ok_count, fail_count, stop_mode, started_by, note "
            "FROM runs ORDER BY id DESC LIMIT 20")]
        agg = db.one("SELECT COALESCE(SUM(unit_usd),0) unit, COALESCE(SUM(hip3_usd),0) hip3, COALESCE(SUM(perp_usd),0) perp, "
                     "COALESCE(SUM(fees_usd),0) fees, COUNT(*) n, COALESCE(SUM(ok),0) ok FROM run_wallets")
        return {
            "user": user_of(request),
            "now": int(time.time()),
            "run": dict(run) if run else None,
            "runs": runs,
            "wallets": [W.public_row(r, v) for r in rows],
            "config": botconfig.load(db),
            "stage_names": botconfig.STAGE_NAMES,
            "bitget": keystore.status(settings, db),
            "vault_ok": v is not None,
            "telegram": keystore.tg_status(settings, db),
            "totals": dict(agg),
        }

    # ---------------- гаманці ----------------
    @app.post("/api/wallets")
    async def add_wallet(request: Request):
        data = await body(request)
        try:
            w = W.NewWallet(pk=str(data.get("pk", "")), return_address=str(data.get("return_address", "")),
                            proxy=str(data.get("proxy", "")), label=str(data.get("label", "")),
                            bitget_account=int(data.get("bitget_account") or 1))
            wid, addr, created = W.add(db, vault(), w)
        except (W.WalletInvalid, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        audit(user_of(request), "wallet_add" if created else "wallet_update", addr)
        return {"id": wid, "address": addr, "created": created}

    @app.post("/api/wallets/bulk")
    async def add_bulk(request: Request):
        data = await body(request)
        try:
            default_account = int(data.get("bitget_account") or 1)
        except ValueError as e:
            raise HTTPException(400, "акаунт Bitget: 1 або 2") from e
        default_return = str(data.get("default_return", "")).strip()
        if default_return:
            try:
                default_return = W.normalize_address(default_return, "адреса повернення за замовчуванням")
            except W.WalletInvalid as e:
                raise HTTPException(400, str(e)) from e
        parsed, errors = W.parse_bulk(str(data.get("text", "")), default_return, default_account)
        if errors and not data.get("skip_errors"):
            return JSONResponse({"added": 0, "updated": 0, "errors": errors}, status_code=400)
        added = updated = 0
        v = vault()
        for w in parsed:
            _, addr, created = W.add(db, v, w)
            added += created
            updated += not created
        audit(user_of(request), "wallet_bulk", f"+{added} ~{updated} err {len(errors)}")
        return {"added": added, "updated": updated, "errors": errors}

    @app.patch("/api/wallets/{wid}")
    async def patch_wallet(request: Request, wid: int):
        data = await body(request)
        row = db.one("SELECT * FROM wallets WHERE id=?", (wid,))
        if not row:
            raise HTTPException(404, "гаманця немає")
        if row["status"] == "running":
            raise HTTPException(409, "гаманець зараз у роботі")
        sets, params = [], []
        try:
            if "enabled" in data:
                sets.append("enabled=?"); params.append(1 if data["enabled"] else 0)
            if "label" in data:
                sets.append("label=?"); params.append(str(data["label"]).strip()[:40])
            if "return_address" in data:
                sets.append("return_address=?"); params.append(W.normalize_address(str(data["return_address"]), "адреса повернення"))
            if "bitget_account" in data:
                acc = int(data["bitget_account"])
                if acc not in (1, 2):
                    raise W.WalletInvalid("акаунт Bitget: 1 або 2")
                sets.append("bitget_account=?"); params.append(acc)
            if "proxy" in data:
                sets.append("proxy_enc=?"); params.append(vault().encrypt(W.normalize_proxy(str(data["proxy"]))))
            if data.get("reset_status"):
                sets.append("status='new'")
        except (W.WalletInvalid, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        if sets:
            db.execute(f"UPDATE wallets SET {', '.join(sets)} WHERE id=?", (*params, wid))
            audit(user_of(request), "wallet_edit", f"{row['address']} {','.join(k for k in data)}")
        return {"ok": True}

    @app.delete("/api/wallets/{wid}")
    async def delete_wallet(request: Request, wid: int):
        row = db.one("SELECT * FROM wallets WHERE id=?", (wid,))
        if not row:
            raise HTTPException(404, "гаманця немає")
        if row["status"] == "running":
            raise HTTPException(409, "гаманець зараз у роботі")
        db.execute("DELETE FROM wallets WHERE id=?", (wid,))
        audit(user_of(request), "wallet_delete", row["address"])
        return {"ok": True}

    @app.get("/api/wallets/{wid}/history")
    async def wallet_history(wid: int):
        rows = db.query("SELECT * FROM run_wallets WHERE wallet_id=? ORDER BY id DESC LIMIT 20", (wid,))
        return {"items": [{**dict(r), "stages": json.loads(r["stages"])} for r in rows]}

    # ---------------- параметри ----------------
    @app.put("/api/config")
    async def put_config(request: Request):
        data = await body(request)
        try:
            cfg = botconfig.save(db, data)
        except botconfig.ConfigInvalid as e:
            raise HTTPException(400, str(e)) from e
        audit(user_of(request), "config_save", json.dumps(cfg["modules"]))
        return {"config": cfg}

    @app.post("/api/config/reset")
    async def reset_config(request: Request):
        cfg = botconfig.save(db, botconfig.DEFAULTS)
        audit(user_of(request), "config_reset")
        return {"config": cfg}

    # ---------------- ключі Bitget ----------------
    def slot_of(slot: str) -> int:
        if slot not in ("1", "2"):
            raise HTTPException(404, "акаунт Bitget має бути 1 або 2")
        return int(slot)

    def no_active_run() -> None:
        if runner.active():
            raise HTTPException(409, "йде запуск — зміни ключі Bitget після нього")

    @app.put("/api/bitget/{slot}")
    async def put_bitget(slot: str, request: Request):
        n = slot_of(slot)
        no_active_run()
        data = await body(request)
        try:
            keystore.save(db, vault(), n, str(data.get("api_key", "")), str(data.get("api_secret", "")),
                          str(data.get("api_passphrase", "")))
        except keystore.KeysInvalid as e:
            raise HTTPException(400, str(e)) from e
        keystore.apply(settings, db, vault())
        audit(user_of(request), "bitget_keys_save", f"#{n} {keystore.status(settings, db)[slot]['key_hint']}")
        return {"bitget": keystore.status(settings, db)}

    @app.delete("/api/bitget/{slot}")
    async def delete_bitget(slot: str, request: Request):
        n = slot_of(slot)
        no_active_run()
        keystore.delete(db, n)
        keystore.apply(settings, db, vault())
        audit(user_of(request), "bitget_keys_delete", f"#{n}")
        return {"bitget": keystore.status(settings, db)}

    @app.post("/api/bitget/{slot}/check")
    async def check_bitget(slot: str):
        return await keystore.check(settings, slot_of(slot), transport=bitget_transport)

    # ---------------- Telegram ----------------
    @app.put("/api/telegram")
    async def put_telegram(request: Request):
        data = await body(request)
        try:
            keystore.save_tg(db, vault(), str(data.get("token", "")), str(data.get("chat_id", "")))
        except keystore.KeysInvalid as e:
            raise HTTPException(400, str(e)) from e
        keystore.apply_tg(settings, db, vault())
        notifier.configure(settings.tg_token, settings.tg_chat_id)
        audit(user_of(request), "telegram_save", f"bot {settings.tg_token.split(':')[0]} chat {settings.tg_chat_id}")
        return {"telegram": keystore.tg_status(settings, db)}

    @app.delete("/api/telegram")
    async def delete_telegram(request: Request):
        keystore.delete_tg(db)
        keystore.apply_tg(settings, db, vault())
        notifier.configure(settings.tg_token, settings.tg_chat_id)
        audit(user_of(request), "telegram_delete")
        return {"telegram": keystore.tg_status(settings, db)}

    @app.post("/api/telegram/test")
    async def test_telegram():
        if not (settings.tg_token and settings.tg_chat_id):
            return {"ok": False, "error": "Telegram не налаштовано"}
        return await keystore.tg_send(settings.tg_token, settings.tg_chat_id,
                                      "HyperUnit: тестове повідомлення ✅", transport=notify_transport)

    @app.post("/api/telegram/chats")
    async def telegram_chats(request: Request):
        """Знайти chat id: токен з форми (ще не збережений) або збережений."""
        data = await body(request)
        token = str(data.get("token", "")).strip() or settings.tg_token
        if not token:
            return {"ok": False, "error": "спершу встав токен бота"}
        if not keystore._TOKEN_RE.match(token):
            return {"ok": False, "error": "токен бота має вигляд 123456789:AA… (з @BotFather)"}
        return await keystore.tg_chats(token, transport=notify_transport)

    # ---------------- запуски ----------------
    @app.post("/api/run/start")
    async def start(request: Request):
        data = await body(request)
        scope = str(data.get("scope") or "pending")
        ids = [int(x) for x in (data.get("wallet_ids") or []) if str(x).isdigit()]
        try:
            rid = runner.start(scope, ids, user_of(request))
        except RunError as e:
            raise HTTPException(409, str(e)) from e
        run = db.one("SELECT wallet_total FROM runs WHERE id=?", (rid,))
        enqueue(db, f"▶ HyperUnit: запуск #{rid} ({run['wallet_total']} гаманців) — {user_of(request)}")
        audit(user_of(request), "run_start", f"#{rid} {scope}")
        return {"run_id": rid}

    @app.post("/api/run/stop")
    async def stop(request: Request):
        data = await body(request)
        try:
            rid = runner.stop(str(data.get("mode") or "after_wallet"))
        except RunError as e:
            raise HTTPException(409, str(e)) from e
        audit(user_of(request), "run_stop", f"#{rid} {data.get('mode')}")
        return {"run_id": rid}

    @app.get("/api/run/{rid}/log")
    async def run_log(rid: int, offset: int = 0):
        if not db.one("SELECT id FROM runs WHERE id=?", (rid,)):
            raise HTTPException(404, "запуску немає")
        text, new_offset = runner.read_log(rid, offset)
        return {"text": text, "offset": new_offset}

    @app.get("/api/run/{rid}/wallets")
    async def run_wallets(rid: int):
        rows = db.query("SELECT * FROM run_wallets WHERE run_id=? ORDER BY id", (rid,))
        return {"items": [{**dict(r), "stages": json.loads(r["stages"])} for r in rows]}

    app.state.db = db
    app.state.runner = runner
    app.state.notifier = notifier
    return app
