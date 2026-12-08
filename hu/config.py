"""Налаштування сервісу HyperUnit з .env (секрети лише тут, у код і БД не потрапляють)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

BITGET_SLOTS = (1, 2)  # два акаунти Bitget: 1 — робочий, 2 — запасний (можна заповнити пізніше)


def read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


@dataclass
class Settings:
    data_dir: Path
    port: int = 8820
    master_key: str = ""
    public_origin: str = "http://127.0.0.1:8820"
    eth_rpc_url: str = ""
    tg_token: str = ""
    tg_chat_id: str = ""
    bitget: dict[int, dict[str, str]] = field(default_factory=dict)
    require_panel_user: bool = True   # запити без X-Panel-User (тобто не через Caddy+панель) відхиляються
    env_path: Path | None = None      # куди дописати HU_MASTER_KEY, якщо його немає (None = не чіпати файли)
    bitget_env: dict | None = None    # знімок ключів з .env (заповнює keystore.apply)
    bitget_source: dict = field(default_factory=dict)  # slot -> "dashboard" | "env" | ""
    tg_env: tuple | None = None       # знімок (token, chat_id) з .env
    tg_source: str = ""               # "dashboard" | "env" | ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hyperunit.db"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    def bitget_ready(self, slot: int) -> bool:
        b = self.bitget.get(slot) or {}
        return all(b.get(k) for k in ("api_key", "api_secret", "api_passphrase"))


def load_settings(env_path: Path | None = None) -> Settings:
    env_path = env_path or ROOT / ".env"
    env = {**read_env_file(env_path), **{k: v for k, v in os.environ.items() if k.startswith(("HU_", "BITGET_", "TG_", "ETH_"))}}
    bitget = {}
    for slot in BITGET_SLOTS:
        bitget[slot] = {
            "api_key": env.get(f"BITGET_{slot}_API_KEY", ""),
            "api_secret": env.get(f"BITGET_{slot}_API_SECRET", ""),
            "api_passphrase": env.get(f"BITGET_{slot}_API_PASSPHRASE", ""),
        }
    data_dir = Path(env.get("HU_DATA_DIR") or ROOT / "data")
    return Settings(
        data_dir=data_dir,
        port=int(env.get("HU_PORT") or 8820),
        master_key=env.get("HU_MASTER_KEY", ""),
        public_origin=env.get("HU_PUBLIC_ORIGIN", "http://127.0.0.1:8820").rstrip("/"),
        eth_rpc_url=env.get("ETH_RPC_URL", ""),
        tg_token=env.get("TG_TOKEN", ""),
        tg_chat_id=env.get("TG_CHAT_ID", ""),
        bitget=bitget,
        require_panel_user=env.get("HU_REQUIRE_PANEL_USER", "1") != "0",
        env_path=env_path,
    )
