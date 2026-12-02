"""Configuration: defaults, overridden by config.json next to the package
(or the path in $JKBMS_CONFIG)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "serial": {
        "port": "/dev/ttyUSB0",
        "baudrate": 115200,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "unit": 1,
        "timeout": 0.3,         # seconds to wait for an answer
        "frame_gap": 0.04,       # JK needs >= 20 ms silence between frames
        "retries": 2,
    },
    "poll": {
        "live_interval": 1.0,       # seconds
        "settings_interval": 30.0,
        "info_interval": 60.0,
        "backoff_max": 30.0,        # seconds between retries when the port is unavailable
    },
    "http": {"host": "0.0.0.0", "port": 8080, "access_log": False},   # access_log: one line per request
    "history": {
        "db": str(ROOT / "data" / "history.sqlite3"),
        "sample_interval": 10,      # seconds
        "raw_days": 30,
        "minute_days": 365,
        # "sqlite" (default, local file) or "postgres" (see history.postgres)
        "backend": "sqlite",
        "retention_days": 730,
        "timescaledb": "auto",      # postgres: use TimescaleDB when the extension is installed ("off" to disable)      # postgres: keep everything (10 s, 1 min, 1 h, events) this long
        "postgres": {"host": "", "port": 5432, "user": "", "password": "", "dbname": "jk_bms"},
    },
    "auth": {
        "file": str(ROOT / "data" / "auth.json"),   # created by: ~/jk-bms/set-password.sh
        "session_hours": 12,
    },
    "charge_limit": {"file": str(ROOT / "data" / "charge_limit.json")},
    "simulate": False,              # serve tests/fixtures/dump.json instead of the serial port
}


def _merge(a: dict, b: dict) -> dict:
    out = copy.deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | None = None) -> dict:
    path = path or os.environ.get("JKBMS_CONFIG") or str(ROOT / "config.json")
    cfg = DEFAULTS
    if os.path.exists(path):
        with open(path) as fh:
            cfg = _merge(DEFAULTS, json.load(fh))
    if os.environ.get("JKBMS_SIMULATE"):
        cfg = _merge(cfg, {"simulate": True})
    return cfg
