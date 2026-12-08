"""Службові команди HyperUnit (запускати на сервері під користувачем hyperunit, з ~/app).

  .venv/bin/python manage.py init-key       — створити HU_MASTER_KEY у .env (якщо його ще немає); ключ не друкується
  .venv/bin/python manage.py check          — що налаштовано, а що ні (без показу секретів)
  .venv/bin/python manage.py test-telegram  — надіслати тестове повідомлення в Telegram
"""
from __future__ import annotations

import os
import sys

import httpx

from hu.config import BITGET_SLOTS, ROOT, load_settings, read_env_file
from hu import keystore
from hu.crypto import CryptoError, Vault, new_master_key
from hu.db import Database

ENV = ROOT / ".env"


def init_key() -> None:
    env = read_env_file(ENV)
    if env.get("HU_MASTER_KEY"):
        print("HU_MASTER_KEY уже є в .env — нічого не змінено (новий ключ зробив би збережені гаманці нечитабельними).")
        return
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    lines = [l for l in text.splitlines() if not l.strip().startswith("HU_MASTER_KEY")]
    lines.append(f"HU_MASTER_KEY={new_master_key()}")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(ENV, 0o600)
    print("Готово: HU_MASTER_KEY записано в .env (права 600).")
    print("ВАЖЛИВО: збережи копію .env у надійному місці — без цього ключа приватні ключі гаманців не відновити.")


def check() -> int:
    s = load_settings()
    ok = True

    def line(good: bool, text: str, required: bool = True) -> None:
        nonlocal ok
        mark = "✔" if good else ("✖" if required else "–")
        if required and not good:
            ok = False
        print(f"  {mark} {text}")

    print(f".env: {ENV}  (права {oct(ENV.stat().st_mode & 0o777) if ENV.exists() else 'файлу немає'})")
    key_ok = False
    if s.master_key:
        try:
            Vault(s.master_key)
            key_ok = True
        except CryptoError:
            pass
    line(key_ok, "HU_MASTER_KEY" + ("" if key_ok else " — немає або невалідний (створюється сам при старті, або manage.py init-key)"))
    if s.db_path.exists():
        _db, _v = Database(s.db_path), (Vault(s.master_key) if key_ok else None)
        keystore.apply(s, _db, _v)
        keystore.apply_tg(s, _db, _v)
    src = {"dashboard": " — з дашборда", "env": " — з .env"}
    for slot in BITGET_SLOTS:
        line(s.bitget_ready(slot), f"Bitget #{slot}: API key / secret / passphrase{src.get(s.bitget_source.get(slot, ''), '')}",
             required=(slot == 1))
    line(bool(s.tg_token and s.tg_chat_id), "Telegram" + {"dashboard": " — з дашборда", "env": " — з .env"}.get(s.tg_source, ""), required=False)
    line(bool(s.eth_rpc_url), "ETH_RPC_URL (необовʼязково — інакше публічні RPC)", required=False)
    print(f"  · дані: {s.data_dir}  · порт: {s.port}  · адреса: {s.public_origin}")
    print("Все потрібне налаштовано." if ok else "Є незаповнені обовʼязкові пункти (✖).")
    return 0 if ok else 1


def test_telegram() -> int:
    s = load_settings()
    if s.db_path.exists() and s.master_key:
        keystore.apply_tg(s, Database(s.db_path), Vault(s.master_key))
    if not (s.tg_token and s.tg_chat_id):
        print("TG_TOKEN / TG_CHAT_ID не заповнені в .env")
        return 1
    r = httpx.post(f"https://api.telegram.org/bot{s.tg_token}/sendMessage",
                   json={"chat_id": s.tg_chat_id, "text": "HyperUnit: тестове повідомлення ✅"}, timeout=15)
    if r.status_code == 200:
        print("Надіслано — перевір Telegram.")
        return 0
    print(f"Telegram відповів {r.status_code}: {r.json().get('description', '')}")
    return 1


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "init-key":
        init_key()
        return 0
    if cmd == "check":
        return check()
    if cmd == "test-telegram":
        return test_telegram()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
