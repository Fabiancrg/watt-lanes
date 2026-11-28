"""Application configuration: config.json (or CONFIG_FILE) with computed defaults."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path

from pydantic import BaseModel, model_validator


def default_data_dir() -> str:
    if platform.system() == "Windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return str(Path(base) / "watt-lanes")
    return str(Path.home() / ".watt-lanes")


class AppConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: str | None = None  # Computed: ~/.watt-lanes (Linux/macOS), %LOCALAPPDATA%\watt-lanes (Windows)
    database_url: str | None = None  # Computed: sqlite:///{data_dir}/watt_lanes.db
    currency: str = "EUR"  # Shown next to costs (ISO code, e.g. EUR, USD, CHF)
    log_level: str = "INFO"
    session_days: int = 30  # how long a sign-in lasts
    # Re-allows username/password sign-in when single sign-on is set to be the only way in (lock-out escape)
    allow_local_login: bool = False
    audit_retention_days: int = 730  # audit log events older than this are deleted at startup (0: keep all)
    # The data sources of the houses (Home Assistant…) are read every collector_poll_seconds; the readings of a
    # minute are averaged into one sample, kept raw_retention_days (0: forever), then only as 15-minute rollups
    collector: bool = True
    collector_poll_seconds: int = 10
    raw_retention_days: int = 35
    # Day-ahead market prices (dynamic tariffs), downloaded every hour for the zones the houses use
    price_download: bool = True
    price_url: str = "https://api.energy-charts.info/price"  # Energy-Charts (Fraunhofer ISE): free, no key
    # Optional HTTPS: both must be set (no certificate is generated)
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None

    @model_validator(mode="after")
    def _computed_defaults(self) -> AppConfig:
        self.data_dir = str(Path(os.path.expanduser(self.data_dir or default_data_dir())))
        if not self.database_url:
            self.database_url = f"sqlite:///{(Path(self.data_dir) / 'watt_lanes.db').as_posix()}"
        return self

    @classmethod
    def load(cls, path: str | None = None) -> AppConfig:
        """Explicit path, then the CONFIG_FILE env var, then ./config.json; defaults if none exists."""
        cfg_path = Path(path or os.getenv("CONFIG_FILE") or Path.cwd() / "config.json")
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        if os.getenv("DATABASE_URL"):
            data["database_url"] = os.environ["DATABASE_URL"]
        if os.getenv("ALLOW_LOCAL_LOGIN") is not None:
            data["allow_local_login"] = os.environ["ALLOW_LOCAL_LOGIN"].lower() in ("1", "true", "yes")
        for name in ("collector", "price_download"):
            if os.getenv(name.upper()) is not None:
                data[name] = os.environ[name.upper()].lower() in ("1", "true", "yes")
        return cls(**data)


CONFIG = AppConfig.load()


def get_config() -> AppConfig:
    return CONFIG
