"""Ключі Bitget із дашборда (як в OMNI): шифруються HU_MASTER_KEY, лежать у БД, назад не віддаються.

Пріоритет: ключ, збережений у дашборді, > ключ з .env. Видалення в дашборді повертає значення з .env (якщо там є).
HU_MASTER_KEY, якщо його немає, створюється автоматично при старті й дописується в .env (права 600).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path

import httpx

from .config import BITGET_SLOTS, Settings
from .crypto import CryptoError, Vault, new_master_key
from .db import Database

FIELDS = ("api_key", "api_secret", "api_passphrase")
BITGET_BASE = "https://api.bitget.com"


class KeysInvalid(ValueError):
    pass


def _kv_key(slot: int) -> str:
    return f"bitget_{slot}_enc"


def _check_slot(slot: int) -> int:
    if slot not in BITGET_SLOTS:
        raise KeysInvalid("акаунт Bitget має бути 1 або 2")
    return slot


# ---------------- майстер-ключ ----------------
def ensure_master_key(settings: Settings, env_path: Path | None) -> bool:
    """Якщо HU_MASTER_KEY порожній — створити й дописати в .env. True, якщо створено."""
    if settings.master_key or env_path is None:
        return False
    key = new_master_key()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = [l for l in text.splitlines() if not l.strip().startswith("HU_MASTER_KEY")]
    lines.append(f"HU_MASTER_KEY={key}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    settings.master_key = key
    return True


# ---------------- збереження ----------------
def save(db: Database, vault: Vault, slot: int, api_key: str, api_secret: str, api_passphrase: str) -> None:
    _check_slot(slot)
    vals = {"api_key": api_key.strip(), "api_secret": api_secret.strip(), "api_passphrase": api_passphrase.strip()}
    for f, label in (("api_key", "API key"), ("api_secret", "Secret key"), ("api_passphrase", "Passphrase")):
        v = vals[f]
        if not v:
            raise KeysInvalid(f"{label}: обовʼязкове поле")
        if len(v) > 200 or any(c.isspace() for c in v):
            raise KeysInvalid(f"{label}: схоже на помилку вставки (пробіли або задовге)")
    db.execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (_kv_key(slot), vault.encrypt(json.dumps(vals))))


def delete(db: Database, slot: int) -> None:
    db.execute("DELETE FROM kv WHERE key=?", (_kv_key(_check_slot(slot)),))


def _stored(db: Database, vault: Vault | None, slot: int) -> dict | None:
    row = db.one("SELECT value FROM kv WHERE key=?", (_kv_key(slot),))
    if not row or vault is None:
        return None
    try:
        d = json.loads(vault.decrypt(row["value"]))
    except (CryptoError, ValueError):
        return None
    return {f: str(d.get(f, "")) for f in FIELDS}


def apply(settings: Settings, db: Database, vault: Vault | None) -> None:
    """Накласти ключі з дашборда поверх .env у settings.bitget (на місці — всі, хто тримає settings, бачать зміну)."""
    if settings.bitget_env is None:
        settings.bitget_env = {s: dict(v) for s, v in settings.bitget.items()}
    for slot in BITGET_SLOTS:
        env = settings.bitget_env.get(slot) or {}
        stored = _stored(db, vault, slot)
        if stored:
            settings.bitget[slot] = stored
            settings.bitget_source[slot] = "dashboard"
        else:
            settings.bitget[slot] = dict(env)
            settings.bitget_source[slot] = "env" if all(env.get(f) for f in FIELDS) else ""


def status(settings: Settings, db: Database) -> dict[str, dict]:
    out = {}
    for slot in BITGET_SLOTS:
        b = settings.bitget.get(slot) or {}
        ready = settings.bitget_ready(slot)
        stored_row = db.one("SELECT 1 FROM kv WHERE key=?", (_kv_key(slot),))
        out[str(slot)] = {
            "configured": ready,
            "source": settings.bitget_source.get(slot, "") if ready else "",
            "key_hint": ("…" + b["api_key"][-4:]) if ready and len(b.get("api_key", "")) >= 8 else None,
            # у БД є запис, але розшифрувати не вийшло (змінився HU_MASTER_KEY)
            "unreadable": bool(stored_row) and settings.bitget_source.get(slot) != "dashboard",
        }
    return out


# ---------------- перевірка ключа на Bitget ----------------
def _signed_headers(b: dict, method: str, request_path: str, body: str = "") -> dict:
    ts = str(int(time.time() * 1000))
    sign = base64.b64encode(hmac.new(b["api_secret"].encode(), (ts + method + request_path + body).encode(),
                                     hashlib.sha256).digest()).decode()
    return {"ACCESS-KEY": b["api_key"], "ACCESS-SIGN": sign, "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": b["api_passphrase"], "Content-Type": "application/json", "locale": "en-US"}


async def check(settings: Settings, slot: int, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Підписаний запит з сервера (тобто з IP сервера): акаунт і баланс ETH. Нічого не змінює на біржі."""
    _check_slot(slot)
    if not settings.bitget_ready(slot):
        return {"ok": False, "error": "ключі не задані"}
    b = settings.bitget[slot]
    async with httpx.AsyncClient(base_url=BITGET_BASE, timeout=15, transport=transport) as c:
        async def get(path: str) -> dict:
            r = await c.get(path, headers=_signed_headers(b, "GET", path))
            try:
                data = r.json()
            except ValueError:
                data = {}
            if r.status_code != 200 or str(data.get("code")) != "00000":
                raise KeysInvalid(f"Bitget {r.status_code}: {data.get('msg') or r.text[:120]}")
            return data.get("data")

        try:
            info = await get("/api/v2/spot/account/info") or {}
            assets = await get("/api/v2/spot/account/assets?coin=ETH") or []
        except KeysInvalid as e:
            return {"ok": False, "error": str(e)}
        except httpx.HTTPError as e:
            return {"ok": False, "error": f"немає звʼязку з Bitget: {type(e).__name__}"}
    eth = next((a.get("available") for a in assets if str(a.get("coin", "")).upper() == "ETH"), "0")
    return {
        "ok": True,
        "uid_hint": "…" + str(info.get("userId", ""))[-4:],
        "authorities": info.get("authorities") or [],
        "ips": info.get("ips") or "",
        "eth_available": eth,
    }


# ---------------- Telegram ----------------
TG_KV = "telegram_enc"
TG_API = "https://api.telegram.org"
_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,60}$")
_CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{5,32})$")


def normalize_tg(token: str, chat_id: str) -> tuple[str, str]:
    token, chat_id = token.strip(), chat_id.strip()
    if not _TOKEN_RE.match(token):
        raise KeysInvalid("токен бота має вигляд 123456789:AA… (з @BotFather)")
    if not _CHAT_RE.match(chat_id):
        raise KeysInvalid("chat id — число (напр. 123456789 або -100…) або @канал")
    return token, chat_id


def save_tg(db: Database, vault: Vault, token: str, chat_id: str) -> None:
    token, chat_id = normalize_tg(token, chat_id)
    db.execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (TG_KV, vault.encrypt(json.dumps({"token": token, "chat_id": chat_id}))))


def delete_tg(db: Database) -> None:
    db.execute("DELETE FROM kv WHERE key=?", (TG_KV,))


def apply_tg(settings: Settings, db: Database, vault: Vault | None) -> None:
    if settings.tg_env is None:
        settings.tg_env = (settings.tg_token, settings.tg_chat_id)
    row = db.one("SELECT value FROM kv WHERE key=?", (TG_KV,))
    stored = None
    if row and vault is not None:
        try:
            stored = json.loads(vault.decrypt(row["value"]))
        except (CryptoError, ValueError):
            stored = None
    if stored:
        settings.tg_token, settings.tg_chat_id = str(stored.get("token", "")), str(stored.get("chat_id", ""))
        settings.tg_source = "dashboard"
    else:
        settings.tg_token, settings.tg_chat_id = settings.tg_env
        settings.tg_source = "env" if all(settings.tg_env) else ""


def tg_status(settings: Settings, db: Database) -> dict:
    ok = bool(settings.tg_token and settings.tg_chat_id)
    stored_row = db.one("SELECT 1 FROM kv WHERE key=?", (TG_KV,))
    return {
        "configured": ok,
        "source": settings.tg_source if ok else "",
        "bot_id": settings.tg_token.split(":")[0] if ok else None,   # номер бота — не секрет, токен після «:» — секрет
        "chat_id": settings.tg_chat_id if ok else None,
        "unreadable": bool(stored_row) and settings.tg_source != "dashboard",
    }


def _tg_error(r: httpx.Response) -> str:
    try:
        d = r.json().get("description", "")
    except ValueError:
        d = ""
    return f"Telegram {r.status_code}: {d or 'помилка'}"


async def tg_send(token: str, chat_id: str, text: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as c:
            r = await c.post(f"{TG_API}/bot{token}/sendMessage", json={"chat_id": chat_id, "text": text})
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"немає звʼязку з Telegram: {type(e).__name__}"}
    return {"ok": True} if r.status_code == 200 else {"ok": False, "error": _tg_error(r)}


async def tg_chats(token: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Останні чати, що писали боту (getUpdates) — щоб не шукати chat id руками."""
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as c:
            r = await c.get(f"{TG_API}/bot{token}/getUpdates")
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"немає звʼязку з Telegram: {type(e).__name__}"}
    if r.status_code != 200:
        return {"ok": False, "error": _tg_error(r)}
    seen: dict[str, str] = {}
    for u in r.json().get("result", []):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            title = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or ""
            seen[str(chat["id"])] = title
    return {"ok": True, "chats": [{"id": k, "title": v} for k, v in seen.items()]}
