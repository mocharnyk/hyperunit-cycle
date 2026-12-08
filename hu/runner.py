"""Запуск/зупинка воркера як окремого процесу і читання його логу."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import botconfig
from .config import ROOT, Settings
from .db import Database

LOG_TAIL_MAX = 200_000  # байт за один запит логу


class RunError(Exception):
    pass


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":  # на Windows os.kill(pid, 0) ВБИВАЄ процес — лише для локального перегляду
        return pid == os.getpid()
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Runner:
    def __init__(self, settings: Settings, db: Database, spawn=None):
        self.settings = settings
        self.db = db
        self._spawn = spawn or self._spawn_process
        self._procs: dict[int, subprocess.Popen] = {}
        settings.logs_dir.mkdir(parents=True, exist_ok=True)
        settings.output_dir.mkdir(parents=True, exist_ok=True)

    def log_path(self, run_id: int) -> Path:
        return self.settings.logs_dir / f"run-{run_id}.log"

    def _spawn_process(self, run_id: int) -> int:
        log = open(self.log_path(run_id), "ab", buffering=0)  # noqa: SIM115 — живе разом із процесом
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
        proc = subprocess.Popen(
            [sys.executable, "-m", "hu.worker", str(run_id)],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
            start_new_session=True,
        )
        self._procs[run_id] = proc
        return proc.pid

    def reap(self) -> None:
        """Прибрати завершені процеси; запуск, чий процес зник без фіналу, позначити як crashed."""
        for rid, p in list(self._procs.items()):
            if p.poll() is not None:
                self._procs.pop(rid, None)
        for r in self.db.query("SELECT id, pid FROM runs WHERE status='running'"):
            p = self._procs.get(r["id"])
            alive = p.poll() is None if p else _pid_alive(r["pid"])
            if not alive:
                self.db.execute("UPDATE runs SET status='crashed', finished_at=? WHERE id=? AND status='running'",
                                (int(time.time()), r["id"]))
                self.db.execute("UPDATE wallets SET status='failed', last_summary='процес запуску зупинився' WHERE status='running'")

    def active(self):
        self.reap()
        return self.db.one("SELECT * FROM runs WHERE status='running' ORDER BY id DESC LIMIT 1")

    def start(self, scope: str, wallet_ids: list[int] | None, user: str) -> int:
        if self.active():
            raise RunError("уже йде запуск — дочекайся кінця або зупини його")
        cfg = botconfig.load(self.db)
        keys = botconfig.enabled_stages(cfg)
        if not keys:
            raise RunError("усі стадії вимкнені — увімкни хоча б одну в налаштуваннях")
        rows = self.db.query("SELECT id, status, bitget_account FROM wallets WHERE enabled=1 ORDER BY id")
        if scope == "pending":
            rows = [r for r in rows if r["status"] != "done"]
        elif scope == "failed":
            rows = [r for r in rows if r["status"] == "failed"]
        elif scope == "selected":
            want = set(wallet_ids or [])
            rows = [r for r in rows if r["id"] in want]
        elif scope != "all":
            raise RunError("невідомий обсяг запуску")
        if not rows:
            raise RunError("немає гаманців для запуску з таким вибором")
        missing = sorted({r["bitget_account"] for r in rows if not self.settings.bitget_ready(r["bitget_account"])})
        if missing:
            raise RunError(f"не задано ключі Bitget #{', #'.join(map(str, missing))} (Параметри → Bitget API)")
        if not self.settings.master_key:
            raise RunError("не задано HU_MASTER_KEY у .env")
        ids = [r["id"] for r in rows]
        if cfg.get("randomize_wallets"):
            import random
            random.shuffle(ids)
        if cfg.get("resume_failed"):
            failed = {r["id"] for r in rows if r["status"] == "failed"}
            ids.sort(key=lambda i: 0 if i in failed else 1)
        rid = self.db.execute(
            "INSERT INTO runs(started_at, status, modules, wallet_total, started_by, wallet_ids, config) VALUES (?,?,?,?,?,?,?)",
            (int(time.time()), "running", json.dumps(keys), len(ids), user, json.dumps(ids), json.dumps(cfg, ensure_ascii=False)),
        ).lastrowid
        try:
            pid = self._spawn(rid)
        except Exception as e:
            self.db.execute("UPDATE runs SET status='crashed', finished_at=?, note=? WHERE id=?",
                            (int(time.time()), f"не стартував: {e}"[:300], rid))
            raise RunError(f"воркер не стартував: {e}") from e
        self.db.execute("UPDATE runs SET pid=? WHERE id=?", (pid, rid))
        return rid

    def stop(self, mode: str) -> int:
        run = self.active()
        if not run:
            raise RunError("зараз нічого не запущено")
        if mode not in ("after_wallet", "now"):
            raise RunError("невідомий режим зупинки")
        self.db.execute("UPDATE runs SET stop_mode=? WHERE id=?", (mode, run["id"]))
        if mode == "now" and run["pid"]:
            try:
                os.kill(run["pid"], signal.SIGINT)
            except OSError:
                pass
        return run["id"]

    def read_log(self, run_id: int, offset: int) -> tuple[str, int]:
        p = self.log_path(run_id)
        if not p.exists():
            return "", 0
        size = p.stat().st_size
        offset = max(0, min(offset, size))
        if size - offset > LOG_TAIL_MAX:
            offset = size - LOG_TAIL_MAX
        with open(p, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
        return data.decode("utf-8", errors="replace"), offset + len(data)
