import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hu import botconfig, wallets as W
from hu.config import Settings
from hu.crypto import CryptoError, Vault, new_master_key
from hu.db import Database
from hu.main import create_app
from hu.worker import RedactingStream, proxy_secret

ORIGIN = "http://127.0.0.1:8820"
PK1 = "0x" + "11" * 32
PK2 = "22" * 32
RET = "0x000000000000000000000000000000000000dEaD"
H = {"x-panel-user": "tester"}
HO = {**H, "origin": ORIGIN}


def make(tmp_path, **kw) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        master_key=kw.get("master_key", new_master_key()),
        public_origin=ORIGIN,
        bitget={1: {"api_key": "k1", "api_secret": "s1", "api_passphrase": "p1"} if kw.get("bitget", True) else {}, 2: {}},
    )


@pytest.fixture
def ctx(tmp_path):
    spawned = []

    def spawn(run_id):
        spawned.append(run_id)
        return 999999  # фейковий pid — справжній воркер у тестах не стартує

    s = make(tmp_path)
    app = create_app(s, spawn=spawn, start_background=False)
    with TestClient(app) as c:
        yield c, app, s, spawned


# ---------------- шифрування ----------------
def test_vault_roundtrip_and_wrong_key():
    k = new_master_key()
    v = Vault(k)
    tok = v.encrypt(PK1)
    assert PK1 not in tok and v.decrypt(tok) == PK1
    with pytest.raises(CryptoError):
        Vault(new_master_key()).decrypt(tok)
    with pytest.raises(CryptoError):
        Vault("")


# ---------------- гаманці ----------------
def test_wallet_validation_and_proxy_formats():
    assert W.address_of(PK2) == W.address_of("0x" + PK2)
    with pytest.raises(W.WalletInvalid):
        W.normalize_pk("0x123")
    with pytest.raises(W.WalletInvalid):
        W.normalize_address("0xnothex")
    assert W.normalize_proxy("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert W.normalize_proxy("1.2.3.4:8080:u:p") == "http://u:p@1.2.3.4:8080"
    assert W.normalize_proxy("http://u:p@host.com:3128") == "http://u:p@host.com:3128"
    with pytest.raises(W.WalletInvalid):
        W.normalize_proxy("garbage")
    assert W.mask_proxy("http://user:secret@proxy.example.com:3128") == "http://pro….com:3128"


def test_bulk_parse_excel_columns_and_errors():
    text = f"Private key\tBitget\tProxy\n{PK1}\t{RET}\t1.2.3.4:8080:u:p\n{PK2};{RET};;W2\n0xbad\t{RET}\n{PK2}\n"
    ws, errs = W.parse_bulk(text)
    assert [w.proxy for w in ws] == ["http://u:p@1.2.3.4:8080", ""]
    assert ws[1].label == "W2"
    assert len(errs) == 2 and "рядок 4" in errs[0] and "адреси повернення" in errs[1]
    ws, errs = W.parse_bulk(PK2, default_return=RET)
    assert len(ws) == 1 and not errs


def test_wallet_api_never_returns_key(ctx):
    c, app, s, _ = ctx
    r = c.post("/api/wallets", json={"pk": PK1, "return_address": RET, "proxy": "1.2.3.4:80:user:pw", "label": "A"}, headers=HO)
    assert r.status_code == 200 and r.json()["created"]
    again = c.post("/api/wallets", json={"pk": PK1, "return_address": RET, "label": "B"}, headers=HO).json()
    assert not again["created"]
    st = c.get("/api/state", headers=H)
    raw = st.text
    assert PK1[2:] not in raw and "user:pw" not in raw and "pw@" not in raw
    w = st.json()["wallets"][0]
    assert w["label"] == "B" and w["proxy"] == "" and w["status"] == "new"
    db_raw = (s.db_path).read_bytes()
    assert PK1[2:].encode() not in db_raw  # у базі ключ лише зашифрований


def test_bulk_api_all_or_nothing(ctx):
    c, *_ = ctx
    bad = c.post("/api/wallets/bulk", json={"text": f"{PK1} {RET}\nnope {RET}"}, headers=HO)
    assert bad.status_code == 400 and bad.json()["added"] == 0
    ok = c.post("/api/wallets/bulk", json={"text": f"{PK1} {RET}\nnope {RET}", "skip_errors": True}, headers=HO).json()
    assert ok["added"] == 1 and len(ok["errors"]) == 1


def test_patch_delete_and_running_lock(ctx):
    c, app, *_ = ctx
    wid = c.post("/api/wallets", json={"pk": PK1, "return_address": RET}, headers=HO).json()["id"]
    assert c.patch(f"/api/wallets/{wid}", json={"bitget_account": 3}, headers=HO).status_code == 400
    assert c.patch(f"/api/wallets/{wid}", json={"enabled": False, "label": "x"}, headers=HO).status_code == 200
    app.state.db.execute("UPDATE wallets SET status='running' WHERE id=?", (wid,))
    assert c.delete(f"/api/wallets/{wid}", headers=HO).status_code == 409
    app.state.db.execute("UPDATE wallets SET status='failed' WHERE id=?", (wid,))
    assert c.delete(f"/api/wallets/{wid}", headers=HO).status_code == 200


# ---------------- доступ ----------------
def test_auth_and_csrf(ctx):
    c, *_ = ctx
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/summary").status_code == 200
    assert c.get("/api/state").status_code == 401                      # без входу панелі
    assert c.get("/").status_code == 401
    body = {"pk": PK1, "return_address": RET}
    assert c.post("/api/wallets", json=body, headers=H).status_code == 403                       # без Origin
    assert c.post("/api/wallets", json=body, headers={**H, "origin": "https://evil.com"}).status_code == 403
    assert c.post("/api/wallets", json=body, headers={**HO}).status_code == 200
    r = c.get("/", headers=H)
    assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]


# ---------------- параметри ----------------
def test_config_defaults_and_validation(ctx):
    c, *_ = ctx
    cfg = c.get("/api/state", headers=H).json()["config"]
    assert cfg["bitget_amount_eth"] == "80-100%" and cfg["trade_perp"] == "pair" and cfg["modules"]["trade"]
    fee_key = "builder_" + "codes"
    assert fee_key not in cfg
    r = c.put("/api/config", json={**cfg, "deposit_percent": "95-90"}, headers=HO)
    assert r.status_code == 400
    r = c.put("/api/config", json={**cfg, "trade_hip3": "nvda, gold", "trade_hold_minutes": "1-3", fee_key: True}, headers=HO)
    new = r.json()["config"]
    assert new["trade_hip3"] == ["NVDA", "GOLD"] and new["trade_hold_minutes"] == [1.0, 3.0] and fee_key not in new
    r = c.put("/api/config", json={**cfg, "trade_hip3": "", "trade_perp": "none"}, headers=HO)
    assert r.status_code == 400  # торгівля ввімкнена, а торгувати нічим


def test_pipeline_accepts_saved_config(tmp_path):
    """Збережені параметри мають розбиратися конфігом pipeline."""
    import pipeline.config as config_loader
    cfg = botconfig.normalize({"trade_hip3": "NVDA", "deposit_percent": "90-95"})
    c = config_loader.Config({"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"}, cfg)
    assert c.builder == {"enabled": False}
    assert all(c.bitget.values())
    w = config_loader.clone_for_wallet(c, PK1, RET)
    assert 90 <= float(w.deposit_cfg["percent"]) <= 95 and w.address == W.address_of(PK1)
    assert w.proxy == ""


def test_no_builder_fee_anywhere():
    root = Path(__file__).resolve().parent.parent
    skip = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules", "site-packages"}
    parts = []
    for path in root.rglob("*"):
        if not path.is_file() or any(part in skip for part in path.parts):
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".pyc", ".db", ".woff", ".woff2"}:
            continue
        try:
            parts.append(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, OSError):
            continue
    code = "\n".join(parts)
    for needle in (
        "approve_" + "builder_" + "fee",
        "builder_" + "codes",
    ):
        assert needle not in code


# ---------------- запуски ----------------
def test_run_start_stop_flow(ctx):
    c, app, s, spawned = ctx
    assert c.post("/api/run/start", json={"scope": "pending"}, headers=HO).status_code == 409  # немає гаманців
    w1 = c.post("/api/wallets", json={"pk": PK1, "return_address": RET}, headers=HO).json()["id"]
    w2 = c.post("/api/wallets", json={"pk": PK2, "return_address": RET, "bitget_account": 2}, headers=HO).json()["id"]
    r = c.post("/api/run/start", json={"scope": "pending"}, headers=HO)
    assert r.status_code == 409 and "Bitget #2" in r.json()["detail"]  # другий акаунт не налаштовано
    c.patch(f"/api/wallets/{w2}", json={"enabled": False}, headers=HO)
    app.state.runner.reap = lambda: None  # фейковий pid «живий»
    rid = c.post("/api/run/start", json={"scope": "pending"}, headers=HO).json()["run_id"]
    assert spawned == [rid]
    run = app.state.db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert json.loads(run["wallet_ids"]) == [w1] and json.loads(run["modules"])[0] == "bitget"
    assert c.post("/api/run/start", json={"scope": "all"}, headers=HO).status_code == 409  # уже йде
    assert c.post("/api/run/stop", json={"mode": "after_wallet"}, headers=HO).json()["run_id"] == rid
    assert app.state.db.one("SELECT stop_mode FROM runs WHERE id=?", (rid,))["stop_mode"] == "after_wallet"
    summ = c.get("/api/summary").json()
    assert summ["status"] == "running" and [m["label"] for m in summ["metrics"]][:4] == ["Volume", "Points", "Price/point", "Realized PnL"]


def test_reap_marks_dead_run_crashed(ctx):
    c, app, *_ = ctx
    db = app.state.db
    c.post("/api/wallets", json={"pk": PK1, "return_address": RET}, headers=HO)
    db.execute("UPDATE wallets SET status='running'")
    rid = db.execute("INSERT INTO runs(started_at, status, modules, pid) VALUES (?,?,?,?)", (int(time.time()), "running", "[]", 999999)).lastrowid
    app.state.runner.reap()
    assert db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "crashed"
    assert db.one("SELECT status FROM wallets")["status"] == "failed"
    assert c.get("/api/summary").json()["status"] == "error"


def test_log_read_with_offset(ctx):
    c, app, s, _ = ctx
    rid = app.state.db.execute("INSERT INTO runs(started_at, status, modules) VALUES (?,?,?)", (1, "finished", "[]")).lastrowid
    p = app.state.runner.log_path(rid)
    p.write_text("рядок 1\nрядок 2\n", encoding="utf-8")
    j = c.get(f"/api/run/{rid}/log?offset=0", headers=H).json()
    assert j["text"].startswith("рядок 1") and j["offset"] == p.stat().st_size
    assert c.get(f"/api/run/{rid}/log?offset={j['offset']}", headers=H).json()["text"] == ""


def test_redacting_stream_hides_secrets():
    import io
    buf = io.StringIO()
    r = RedactingStream(buf)
    r.add(PK1, proxy_secret("http://bob:hunter22@1.2.3.4:80"), "apisecret123")
    r.write(f"key {PK1} raw {PK1[2:]} proxy http://bob:hunter22@1.2.3.4:80 sig apisecret123\n")
    out = buf.getvalue()
    assert PK1[2:] not in out and "hunter22" not in out and "apisecret123" not in out and out.count("***") == 4


def test_worker_loop_with_fake_pipeline(tmp_path, monkeypatch):
    """Воркер: проганяє гаманці, пише результати/статуси/Telegram, зупиняється after_wallet."""
    import sys
    import types
    from decimal import Decimal
    from hu import worker
    import pipeline.config as config_loader
    from contextlib import contextmanager

    s = make(tmp_path)
    db = Database(s.db_path)
    v = Vault(s.master_key)
    ids = [W.add(db, v, W.NewWallet(pk, RET, "1.2.3.4:80:u:secretpw", f"W{i}"))[0] for i, pk in enumerate([PK1, PK2, "0x" + "33" * 32])]
    cfg = botconfig.normalize({"advanced": {"module_gap_sec": 0}})
    rid = db.execute("INSERT INTO runs(started_at, status, modules, wallet_total, wallet_ids, config) VALUES (?,?,?,?,?,?)",
                     (1, "running", json.dumps(["bitget", "deposit"]), 3, json.dumps(ids), json.dumps(cfg))).lastrowid
    calls = []

    def run_stage_list(keys, wcfg, live, is_cycle, assume_yes):
        calls.append((wcfg.address, wcfg.private_key, wcfg.proxy, keys))
        if len(calls) == 1:
            return [{"stage": "bitget", "ok": True, "spent": {"eth": "0.0001"}, "raw": {}},
                    {"stage": "deposit", "ok": True, "spent": {}, "raw": {"amount_eth": "0.01"}}]
        db.execute("UPDATE runs SET stop_mode='after_wallet' WHERE id=?", (rid,))  # просимо зупинку під час 2-го
        return [{"stage": "bitget", "ok": False, "summary": "40938 not in addressBook", "spent": {}}]

    fake_main = types.SimpleNamespace(
        run_stage_list=run_stage_list, _eth_price_usd=lambda: Decimal("3000"),
        print_spent_report=lambda *a: None, save_run_report=lambda *a: None, _pick_delay=lambda spec: 0,
        _hl_funds_usd=lambda pk: None,
        _totals=lambda res, p: (Decimal("0.3"), Decimal(0)),
        _volumes=lambda res, p: {"unit": Decimal("30"), "hip3": Decimal(0), "perp": Decimal(0), "spot": Decimal(0)},
    )

    @contextmanager
    def account_proxy(proxy, bitget_through_proxy=False):
        yield bool(proxy)

    fake_proxy = types.SimpleNamespace(normalize_proxy=lambda p: p, mask_proxy=lambda p: "masked", account_proxy=account_proxy)
    fake_bitget = types.SimpleNamespace(use_keys=lambda c: None, sweep_all_subs_to_main=lambda *a, **k: Decimal(0))
    monkeypatch.setattr(worker, "load_pipeline", lambda settings: (fake_main, config_loader, fake_proxy, fake_bitget))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    assert worker.run(rid, s) == 0

    assert len(calls) == 2                                       # третій не почався — зупинка after_wallet
    assert calls[0][1] == PK1 and calls[0][2] == "http://u:secretpw@1.2.3.4:80"
    run = db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert (run["status"], run["ok_count"], run["fail_count"]) == ("stopped", 1, 1)
    st = {r["id"]: r["status"] for r in db.query("SELECT id, status FROM wallets")}
    assert st == {ids[0]: "done", ids[1]: "failed", ids[2]: "new"}
    assert "addressBook" in db.one("SELECT last_summary FROM wallets WHERE id=?", (ids[1],))["last_summary"]
    rw = db.query("SELECT * FROM run_wallets WHERE run_id=? ORDER BY id", (rid,))
    assert rw[0]["ok"] == 1 and rw[0]["unit_usd"] == 30 and rw[0]["fees_usd"] == pytest.approx(0.3)
    msgs = [r["text"] for r in db.query("SELECT text FROM tg_outbox ORDER BY id")]
    assert msgs[0].startswith("✅") and msgs[1].startswith("❌") and "зупинено" in msgs[-1]
    assert not any("secretpw" in m or PK1[2:] in m for m in msgs)


def test_worker_stop_now_reports_leftover_positions_in_telegram(tmp_path, monkeypatch):
    import types
    from decimal import Decimal
    from contextlib import contextmanager
    from hu import worker
    import pipeline.config as config_loader

    s = make(tmp_path)
    db = Database(s.db_path)
    v = Vault(s.master_key)
    wid = W.add(db, v, W.NewWallet(PK1, RET, "", "W0"))[0]
    cfg = botconfig.normalize({"advanced": {"module_gap_sec": 0}})
    rid = db.execute("INSERT INTO runs(started_at, status, modules, wallet_total, wallet_ids, config) VALUES (?,?,?,?,?,?)",
                     (1, "running", json.dumps(["trade"]), 1, json.dumps([wid]), json.dumps(cfg))).lastrowid

    def run_stage_list(keys, wcfg, live, is_cycle, assume_yes):
        wcfg.leftover = ["xyz:NVDA 0.3"]
        raise KeyboardInterrupt

    fake_main = types.SimpleNamespace(
        run_stage_list=run_stage_list, _eth_price_usd=lambda: Decimal("3000"),
        print_spent_report=lambda *a: None, save_run_report=lambda *a: None, _pick_delay=lambda spec: 0,
        _hl_funds_usd=lambda pk: None, _totals=lambda res, p: (Decimal(0), Decimal(0)),
        _volumes=lambda res, p: {"unit": Decimal(0), "hip3": Decimal(0), "perp": Decimal(0), "spot": Decimal(0)},
    )

    @contextmanager
    def account_proxy(proxy, bitget_through_proxy=False):
        yield bool(proxy)

    fake_proxy = types.SimpleNamespace(normalize_proxy=lambda p: p, mask_proxy=lambda p: "masked", account_proxy=account_proxy)
    fake_bitget = types.SimpleNamespace(use_keys=lambda c: None, sweep_all_subs_to_main=lambda *a, **k: Decimal(0))
    monkeypatch.setattr(worker, "load_pipeline", lambda settings: (fake_main, config_loader, fake_proxy, fake_bitget))
    worker.run(rid, s)
    msgs = [r["text"] for r in db.query("SELECT text FROM tg_outbox ORDER BY id")]
    assert any(m.startswith("❌") and "xyz:NVDA 0.3" in m for m in msgs)
    assert "xyz:NVDA" in db.one("SELECT last_summary FROM wallets WHERE id=?", (wid,))["last_summary"]


# ---------------- ключі Bitget з дашборда ----------------
def test_bitget_keys_saved_encrypted_override_env_and_never_returned(ctx):
    c, app, s, _ = ctx
    st = c.get("/api/state", headers=H).json()["bitget"]
    assert st["1"]["configured"] and st["1"]["source"] == "env" and not st["2"]["configured"]
    # без Origin (CSRF) — відмова
    assert c.put("/api/bitget/2", json={"api_key": "x"}, headers=H).status_code == 403
    # порожні поля
    assert c.put("/api/bitget/2", json={"api_key": "bg_abcdef123456", "api_secret": "", "api_passphrase": "p"}, headers=HO).status_code == 400
    assert c.put("/api/bitget/3", json={}, headers=HO).status_code == 404
    keys = {"api_key": "bg_KEY_abcd9876", "api_secret": "SECRET_zz_123", "api_passphrase": "Pass_phrase_7"}
    r = c.put("/api/bitget/2", json=keys, headers=HO)
    assert r.status_code == 200
    assert r.json()["bitget"]["2"] == {"configured": True, "source": "dashboard", "key_hint": "…9876", "unreadable": False}
    # у БД лише шифротекст, у відповідях і аудиті — жодного секрету
    raw = app.state.db.one("SELECT value FROM kv WHERE key='bitget_2_enc'")["value"]
    state = c.get("/api/state", headers=H).text
    audit = json.dumps([dict(x) for x in app.state.db.query("SELECT * FROM audit")])
    for v in keys.values():
        assert v not in raw and v not in state and v not in audit
    assert s.bitget[2]["api_secret"] == "SECRET_zz_123"  # воркер/раннер бачать ключ
    # дашборд перекриває .env; видалення повертає .env
    c.put("/api/bitget/1", json=keys, headers=HO)
    assert s.bitget[1]["api_key"] == "bg_KEY_abcd9876" and s.bitget_source[1] == "dashboard"
    r = c.delete("/api/bitget/1", headers=HO).json()["bitget"]
    assert r["1"]["source"] == "env" and s.bitget[1]["api_key"] == "k1"


def test_bitget_keys_locked_during_run(ctx):
    c, app, *_ = ctx
    c.post("/api/wallets", json={"pk": PK1, "return_address": RET}, headers=HO)
    app.state.runner.reap = lambda: None
    assert c.post("/api/run/start", json={"scope": "pending"}, headers=HO).status_code == 200
    r = c.put("/api/bitget/1", json={"api_key": "bg_abcdef12", "api_secret": "s", "api_passphrase": "p"}, headers=HO)
    assert r.status_code == 409


def test_worker_sees_dashboard_keys(tmp_path):
    from hu import keystore
    s = make(tmp_path, bitget=False)
    db = Database(s.db_path)
    keystore.save(db, Vault(s.master_key), 1, "bg_worker_key1", "wsecret", "wpass")
    fresh = make(tmp_path, bitget=False, master_key=s.master_key)  # як load_settings() у підпроцесі
    keystore.apply(fresh, db, Vault(fresh.master_key))
    assert fresh.bitget_ready(1) and fresh.bitget[1]["api_secret"] == "wsecret"
    # інший майстер-ключ — не розшифровується, позначається як unreadable
    other = make(tmp_path, bitget=False, master_key=new_master_key())
    keystore.apply(other, db, Vault(other.master_key))
    assert not other.bitget_ready(1) and keystore.status(other, db)["1"]["unreadable"]


def test_master_key_autocreated_only_when_nothing_encrypted(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TG_TOKEN=\n", encoding="utf-8")
    s = make(tmp_path, master_key="")
    s.env_path = env
    create_app(s, start_background=False)
    assert s.master_key and f"HU_MASTER_KEY={s.master_key}" in env.read_text(encoding="utf-8")
    Vault(s.master_key)
    # ключ зник з .env, а гаманці вже є — новий НЕ створюється (інакше старі не розшифрувати)
    W.add(Database(s.db_path), Vault(s.master_key), W.NewWallet(pk=PK1, return_address=RET))
    env.write_text("", encoding="utf-8")
    s2 = make(tmp_path, master_key="")
    s2.env_path = env
    create_app(s2, start_background=False)
    assert s2.master_key == "" and "HU_MASTER_KEY" not in env.read_text(encoding="utf-8")


def test_bitget_check_signs_request(ctx, tmp_path):
    import base64, hashlib, hmac
    import httpx
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        h = req.headers
        path = req.url.raw_path.decode()
        exp = base64.b64encode(hmac.new(b"s1", (h["ACCESS-TIMESTAMP"] + "GET" + path).encode(), hashlib.sha256).digest()).decode()
        assert h["ACCESS-KEY"] == "k1" and h["ACCESS-PASSPHRASE"] == "p1" and h["ACCESS-SIGN"] == exp
        if path.startswith("/api/v2/spot/account/info"):
            return httpx.Response(200, json={"code": "00000", "data": {"userId": "1234567890", "authorities": ["stor", "wdr"], "ips": "203.0.113.10"}})
        return httpx.Response(200, json={"code": "00000", "data": [{"coin": "ETH", "available": "0.25"}]})

    s = make(tmp_path)
    app = create_app(s, start_background=False, bitget_transport=httpx.MockTransport(handler))
    with TestClient(app) as c2:
        r = c2.post("/api/bitget/1/check", headers=HO).json()
    assert r == {"ok": True, "uid_hint": "…7890", "authorities": ["stor", "wdr"], "ips": "203.0.113.10", "eth_available": "0.25"}
    assert len(seen) == 2

    def bad(req):
        return httpx.Response(400, json={"code": "40037", "msg": "Apikey does not exist"})
    app2 = create_app(make(tmp_path / "b"), start_background=False, bitget_transport=httpx.MockTransport(bad))
    with TestClient(app2) as c3:
        r = c3.post("/api/bitget/1/check", headers=HO).json()
    assert r["ok"] is False and "Apikey does not exist" in r["error"]


# ---------------- Telegram з дашборда ----------------
TG_TOKEN_OK = "123456789:AAH" + "x" * 32


def test_telegram_from_dashboard_encrypted_and_notifier_live(tmp_path):
    import httpx
    sent = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [
                {"message": {"chat": {"id": 555000111, "first_name": "Ev", "type": "private"}}},
                {"my_chat_member": {"chat": {"id": -1001234, "title": "Alerts"}}}]})
        sent.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"ok": True})

    s = make(tmp_path)
    app = create_app(s, start_background=False, notify_transport=httpx.MockTransport(handler))
    with TestClient(app) as c:
        st = c.get("/api/state", headers=H).json()["telegram"]
        assert st["configured"] is False
        assert c.put("/api/telegram", json={"token": "nope", "chat_id": "1"}, headers=HO).status_code == 400
        assert c.put("/api/telegram", json={"token": TG_TOKEN_OK, "chat_id": "abc"}, headers=HO).status_code == 400
        assert c.put("/api/telegram", json={"token": TG_TOKEN_OK, "chat_id": "5"}, headers=H).status_code == 403
        # пошук chat id з ще не збереженим токеном
        r = c.post("/api/telegram/chats", json={"token": TG_TOKEN_OK}, headers=HO).json()
        assert r == {"ok": True, "chats": [{"id": "555000111", "title": "Ev"}, {"id": "-1001234", "title": "Alerts"}]}
        r = c.put("/api/telegram", json={"token": TG_TOKEN_OK, "chat_id": "555000111"}, headers=HO).json()["telegram"]
        assert r == {"configured": True, "source": "dashboard", "bot_id": "123456789", "chat_id": "555000111", "unreadable": False}
        raw = app.state.db.one("SELECT value FROM kv WHERE key='telegram_enc'")["value"]
        secret_part = TG_TOKEN_OK.split(":")[1]
        assert secret_part not in raw and secret_part not in c.get("/api/state", headers=H).text
        assert secret_part not in json.dumps([dict(x) for x in app.state.db.query("SELECT * FROM audit")])
        assert c.post("/api/telegram/test", headers=HO).json() == {"ok": True}
        # сповіщення з черги тепер ідуть без перезапуску
        from hu.notify import enqueue
        import asyncio
        enqueue(app.state.db, "привіт")
        asyncio.run(app.state.notifier.flush())
        assert sent[-1][1]["text"] == "привіт" and sent[-1][1]["chat_id"] == "555000111"
        assert TG_TOKEN_OK in sent[-1][0]
        r = c.delete("/api/telegram", headers=HO).json()["telegram"]
        assert r["configured"] is False and app.state.notifier.enabled is False
