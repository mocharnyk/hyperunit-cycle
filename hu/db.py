"""SQLite (WAL). Приватні ключі й проксі — лише зашифровані (див. crypto.py)."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS wallets (
  id INTEGER PRIMARY KEY,
  address TEXT NOT NULL UNIQUE,          -- checksummed, виводиться з ключа
  pk_enc TEXT NOT NULL,                  -- зашифрований приватний ключ
  proxy_enc TEXT NOT NULL DEFAULT '',    -- зашифрований проксі (там бувають логін/пароль)
  return_address TEXT NOT NULL,          -- депозитна адреса ETH на Bitget (куди повертаємо)
  bitget_account INTEGER NOT NULL DEFAULT 1,
  label TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'new',    -- new | running | done | failed
  last_run_at INTEGER,
  last_summary TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  started_at INTEGER NOT NULL,
  finished_at INTEGER,
  status TEXT NOT NULL,                  -- running | finished | stopped | crashed
  modules TEXT NOT NULL,                 -- JSON список стадій
  wallet_total INTEGER NOT NULL DEFAULT 0,
  ok_count INTEGER NOT NULL DEFAULT 0,
  fail_count INTEGER NOT NULL DEFAULT 0,
  pid INTEGER,
  stop_mode TEXT NOT NULL DEFAULT '',    -- '' | after_wallet | now
  note TEXT NOT NULL DEFAULT '',
  started_by TEXT NOT NULL DEFAULT '',
  wallet_ids TEXT NOT NULL DEFAULT '[]',  -- JSON: кого проганяємо в цьому запуску
  config TEXT NOT NULL DEFAULT '{}'       -- знімок параметрів на момент старту
);
CREATE TABLE IF NOT EXISTS run_wallets (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL,
  wallet_id INTEGER,
  address TEXT NOT NULL,
  started_at INTEGER NOT NULL,
  finished_at INTEGER,
  ok INTEGER,
  stages TEXT NOT NULL DEFAULT '[]',     -- JSON [{stage, ok, summary}]
  unit_usd REAL NOT NULL DEFAULT 0,
  hip3_usd REAL NOT NULL DEFAULT 0,
  perp_usd REAL NOT NULL DEFAULT 0,
  spot_usd REAL NOT NULL DEFAULT 0,
  fees_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rw_run ON run_wallets(run_id);
CREATE INDEX IF NOT EXISTS idx_rw_wallet ON run_wallets(wallet_id);
CREATE TABLE IF NOT EXISTS tg_outbox (
  id INTEGER PRIMARY KEY,
  created_at INTEGER NOT NULL,
  text TEXT NOT NULL,
  tries INTEGER NOT NULL DEFAULT 0,
  sent_at INTEGER
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL,
  user TEXT NOT NULL DEFAULT '',
  event TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()
