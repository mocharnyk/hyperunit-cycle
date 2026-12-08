"""Telegram через чергу tg_outbox: воркер і API лише кладуть повідомлення, відправляє сервіс."""
from __future__ import annotations

import asyncio
import time

import httpx

from .db import Database

MAX_TRIES = 5


def enqueue(db: Database, text: str) -> None:
    db.execute("INSERT INTO tg_outbox(created_at, text) VALUES (?, ?)", (int(time.time()), text[:3500]))


class Notifier:
    def __init__(self, db: Database, token: str, chat_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.db = db
        self.token = token
        self.chat_id = chat_id
        self._client = httpx.AsyncClient(timeout=10.0, transport=transport)
        self._task: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    async def flush(self) -> int:
        if not self.enabled:
            return 0
        sent = 0
        rows = self.db.query("SELECT id, text FROM tg_outbox WHERE sent_at IS NULL AND tries<? ORDER BY id LIMIT 10",
                             (MAX_TRIES,))
        for r in rows:
            try:
                resp = await self._client.post(
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    json={"chat_id": self.chat_id, "text": r["text"], "disable_web_page_preview": True},
                )
                ok = resp.status_code == 200
            except httpx.HTTPError:
                ok = False
            if ok:
                self.db.execute("UPDATE tg_outbox SET sent_at=? WHERE id=?", (int(time.time()), r["id"]))
                sent += 1
            else:
                self.db.execute("UPDATE tg_outbox SET tries=tries+1 WHERE id=?", (r["id"],))
        self.db.execute("DELETE FROM tg_outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (int(time.time()) - 7 * 86400,))
        return sent

    async def _loop(self) -> None:
        while True:
            try:
                await self.flush()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(3)

    def configure(self, token: str, chat_id: str) -> None:
        self.token, self.chat_id = token, chat_id

    def start(self) -> None:
        # цикл іде завжди: токен можуть додати пізніше з дашборда (flush без токена нічого не робить)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._client.aclose()
