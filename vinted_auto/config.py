"""Configuration loading: merges config.yaml (non-secret) with .env (secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Project root = parent of the vinted_auto package directory.
ROOT = Path(__file__).resolve().parent.parent


def _resolve(path_str: str) -> Path:
    """Resolve a (possibly relative) config path against the project root."""
    p = Path(path_str)
    return p if p.is_absolute() else (ROOT / p)


@dataclass
class Config:
    raw: dict[str, Any]
    telegram_token: str
    allowed_user_ids: list[int]

    # Convenience accessors -------------------------------------------------
    def get(self, *keys: str, default: Any = None) -> Any:
        node: Any = self.raw
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node

    def path(self, *keys: str) -> Path:
        value = self.get(*keys)
        if value is None:
            raise KeyError(f"Missing path config: {'/'.join(keys)}")
        return _resolve(value)

    # Frequently used groups ------------------------------------------------
    @property
    def domain(self) -> str:
        return self.get("market", "domain", default="www.vinted.it")

    @property
    def language(self) -> str:
        return self.get("market", "language", default="Italian")

    @property
    def currency_symbol(self) -> str:
        return self.get("market", "currency_symbol", default="€")


def load_config(config_file: str | os.PathLike[str] | None = None) -> Config:
    load_dotenv(ROOT / ".env")

    cfg_path = Path(config_file) if config_file else (ROOT / "config.yaml")
    with open(cfg_path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Copy .env.example to .env and fill it in."
        )

    ids_raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    allowed = [int(x) for x in ids_raw.replace(" ", "").split(",") if x]
    if not allowed:
        raise RuntimeError(
            "TELEGRAM_ALLOWED_USER_IDS is not set. Put your numeric Telegram id in .env."
        )

    # Ensure data directories exist.
    cfg = Config(raw=raw, telegram_token=token, allowed_user_ids=allowed)
    for key in ("incoming", "processing", "done", "failed"):
        cfg.path("paths", key).mkdir(parents=True, exist_ok=True)
    cfg.path("uploader", "session_dir").mkdir(parents=True, exist_ok=True)
    log_file = _resolve(cfg.get("logging", "file", default="data/vinted_automation.log"))
    log_file.parent.mkdir(parents=True, exist_ok=True)
    return cfg
