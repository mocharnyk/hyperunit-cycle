"""Гаманці: перевірка, масовий імпорт, зберігання (ключі — зашифровані). Ключ ніколи не повертається з API."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from eth_account import Account
from eth_utils import is_address, to_checksum_address

from .crypto import Vault
from .db import Database

_PK = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


class WalletInvalid(ValueError):
    pass


def normalize_pk(pk: str) -> str:
    s = (pk or "").strip().lstrip("﻿")
    if not _PK.match(s):
        raise WalletInvalid("приватний ключ: потрібно 64 hex-символи (можна з 0x)")
    return s if s.startswith("0x") else "0x" + s


def address_of(pk: str) -> str:
    return Account.from_key(normalize_pk(pk)).address


def normalize_address(addr: str, what: str = "адреса") -> str:
    s = (addr or "").strip()
    if not is_address(s):
        raise WalletInvalid(f"{what}: це не EVM-адреса (0x + 40 hex)")
    return to_checksum_address(s)


def normalize_proxy(p: str) -> str:
    """Формати: http://user:pass@host:port | host:port:user:pass | host:port."""
    s = (p or "").strip()
    if not s:
        return ""
    if "://" in s:
        if not re.match(r"^(https?|socks5h?)://[^\s/]+:\d{2,5}/?$", s):
            raise WalletInvalid("проксі: очікую http://user:pass@host:port")
        return s.rstrip("/")
    parts = s.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{parts[0]}:{parts[1]}"
    if len(parts) == 4 and parts[1].isdigit():
        host, port, user, pw = parts
        return f"http://{user}:{pw}@{host}:{port}"
    raise WalletInvalid("проксі: формат http://user:pass@host:port, host:port:user:pass або host:port")


def mask_proxy(p: str) -> str:
    if not p:
        return ""
    m = re.match(r"^([a-z0-9]+)://(?:[^@]*@)?([^:/]+):(\d+)", p)
    if not m:
        return "задано"
    host = m.group(2)
    host = host if len(host) <= 8 else host[:3] + "…" + host[-4:]
    return f"{m.group(1)}://{host}:{m.group(3)}"


@dataclass
class NewWallet:
    pk: str
    return_address: str
    proxy: str = ""
    label: str = ""
    bitget_account: int = 1

    def validated(self) -> "NewWallet":
        pk = normalize_pk(self.pk)
        if self.bitget_account not in (1, 2):
            raise WalletInvalid("акаунт Bitget: 1 або 2")
        return NewWallet(
            pk=pk,
            return_address=normalize_address(self.return_address, "адреса повернення на Bitget"),
            proxy=normalize_proxy(self.proxy),
            label=(self.label or "").strip()[:40],
            bitget_account=self.bitget_account,
        )


def parse_bulk(text: str, default_return: str = "", default_account: int = 1) -> tuple[list[NewWallet], list[str]]:
    """Рядок = гаманець: «ключ  адреса_повернення  [проксі]  [мітка]». Роздільники: таб, ; , або пробіли.
    Можна вставити стовпці прямо з Excel (A — ключ, B — адреса Bitget, C — проксі).
    Повертає (гаманці, помилки по рядках)."""
    wallets: list[NewWallet] = []
    errors: list[str] = []
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"[\t;,]+|\s+", line) if p]
        if parts and not _PK.match(parts[0]) and n == 1:
            continue  # шапка з Excel
        try:
            if not parts:
                continue
            pk = parts[0]
            ret = parts[1] if len(parts) > 1 and is_address(parts[1]) else default_return
            rest = parts[2:] if len(parts) > 1 and is_address(parts[1]) else parts[1:]
            proxy = ""
            label = ""
            for p in rest:
                if not proxy and (":" in p):
                    proxy = p
                elif not label:
                    label = p
            if not ret:
                raise WalletInvalid("немає адреси повернення на Bitget (другий стовпець)")
            wallets.append(NewWallet(pk, ret, proxy, label, default_account).validated())
        except WalletInvalid as e:
            errors.append(f"рядок {n}: {e}")
    return wallets, errors


def add(db: Database, vault: Vault, w: NewWallet) -> tuple[int, str, bool]:
    """-> (id, address, created). Якщо гаманець уже є — оновлює адресу повернення/проксі/мітку, ключ не дублює."""
    w = w.validated()
    addr = address_of(w.pk)
    row = db.one("SELECT id FROM wallets WHERE address=?", (addr,))
    if row:
        db.execute(
            "UPDATE wallets SET return_address=?, proxy_enc=?, label=COALESCE(NULLIF(?, ''), label), bitget_account=? WHERE id=?",
            (w.return_address, vault.encrypt(w.proxy), w.label, w.bitget_account, row["id"]),
        )
        return row["id"], addr, False
    cur = db.execute(
        "INSERT INTO wallets(address, pk_enc, proxy_enc, return_address, bitget_account, label, created_at) VALUES (?,?,?,?,?,?,?)",
        (addr, vault.encrypt(w.pk), vault.encrypt(w.proxy), w.return_address, w.bitget_account, w.label, int(time.time())),
    )
    return cur.lastrowid, addr, True


def public_row(r, vault: Vault | None = None) -> dict:
    proxy = ""
    if vault and r["proxy_enc"]:
        try:
            proxy = mask_proxy(vault.decrypt(r["proxy_enc"]))
        except Exception:  # noqa: BLE001
            proxy = "?"
    return {
        "id": r["id"],
        "address": r["address"],
        "return_address": r["return_address"],
        "bitget_account": r["bitget_account"],
        "label": r["label"],
        "enabled": bool(r["enabled"]),
        "status": r["status"],
        "last_run_at": r["last_run_at"],
        "last_summary": r["last_summary"],
        "proxy": proxy,
    }
