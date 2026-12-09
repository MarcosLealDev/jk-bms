"""Configuration: defaults, overridden by config.json next to the package
(or the path in $JKBMS_CONFIG)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    # "all":       one machine polls the BMS and serves the web pages (default)
    # "collector": Raspberry Pi: poll the BMS, store everything in PostgreSQL, run commands
    #              queued by the web server. No web server. Needs history.backend = "postgres".
    # "web":       another computer: serve the web pages from the PostgreSQL database; settings
    #              and controls are queued for the collector. No serial port.
    "mode": "all",
    "link": {
        "enabled": True,            # all/collector + postgres: publish live data and run commands
        "command_timeout": 20.0,    # s: a command not picked up by the Pi in time is never run
        "stale_after": 15.0,        # s without a new snapshot before the web page shows "link down"
    },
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
    "http": {
        "host": "0.0.0.0", "port": 8080,
        "access_log": False,                # one line per request
        "serve_ui": True,                   # False: API only (pages served by the separate frontend)
        "forwarded_allow_ips": "127.0.0.1",  # proxies trusted for X-Forwarded-For/Proto ("*" in Docker)
    },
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
        # "auto": in the database (table jkbms_auth) with the PostgreSQL backend, else the file.
        # "database" / "file" force one. The file is also imported once into an empty database.
        "store": "auto",
        "file": str(ROOT / "data" / "auth.json"),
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
    cfg = _merge(cfg, env_overrides(os.environ))
    if cfg.get("mode") not in MODES:
        raise ValueError(f"config: mode must be one of {', '.join(MODES)} (got {cfg.get('mode')!r})")
    if cfg["mode"] != "all" and cfg["history"].get("backend") != "postgres":
        raise ValueError(f'config: mode "{cfg["mode"]}" needs history.backend = "postgres"')
    return cfg


MODES = ("all", "collector", "web")


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_overrides(env) -> dict:
    """Settings from environment variables (Docker). They win over config.json.

    JKBMS_MODE                 all | collector | web
    JKBMS_DATA_DIR             folder for auth.json, charge_limit.json and the SQLite history
    JKBMS_SERIAL_PORT          serial device (collector)
    JKBMS_HTTP_PORT            web/API port
    JKBMS_SERVE_UI             0 = API only
    JKBMS_FORWARDED_ALLOW_IPS  proxies trusted for X-Forwarded-* headers
    JKBMS_PG_HOST, JKBMS_PG_PORT, JKBMS_PG_USER, JKBMS_PG_DBNAME, JKBMS_PG_SSLMODE,
    JKBMS_PG_PASSWORD or JKBMS_PG_PASSWORD_FILE (Docker secret)
                               PostgreSQL; setting any of them selects the postgres backend
    JKBMS_TIMESCALEDB          auto | off
    """
    out: dict = {}
    if env.get("JKBMS_MODE"):
        out["mode"] = env["JKBMS_MODE"].strip()
    if env.get("JKBMS_DATA_DIR"):
        d = Path(env["JKBMS_DATA_DIR"])
        out["auth"] = {"file": str(d / "auth.json")}
        out["charge_limit"] = {"file": str(d / "charge_limit.json")}
        out["history"] = {"db": str(d / "history.sqlite3")}
    if env.get("JKBMS_SERIAL_PORT"):
        out["serial"] = {"port": env["JKBMS_SERIAL_PORT"]}
    http: dict = {}
    if env.get("JKBMS_HTTP_PORT"):
        http["port"] = int(env["JKBMS_HTTP_PORT"])
    if env.get("JKBMS_SERVE_UI"):
        http["serve_ui"] = _bool(env["JKBMS_SERVE_UI"])
    if env.get("JKBMS_FORWARDED_ALLOW_IPS"):
        http["forwarded_allow_ips"] = env["JKBMS_FORWARDED_ALLOW_IPS"]
    if http:
        out["http"] = http
    pg: dict = {}
    for key in ("host", "user", "dbname", "sslmode"):
        if env.get(f"JKBMS_PG_{key.upper()}"):
            pg[key] = env[f"JKBMS_PG_{key.upper()}"]
    if env.get("JKBMS_PG_PORT"):
        pg["port"] = int(env["JKBMS_PG_PORT"])
    if env.get("JKBMS_PG_PASSWORD_FILE"):
        pg["password"] = Path(env["JKBMS_PG_PASSWORD_FILE"]).read_text().strip()
    elif env.get("JKBMS_PG_PASSWORD"):
        pg["password"] = env["JKBMS_PG_PASSWORD"]
    hist: dict = out.get("history", {})
    if pg:
        hist.update(backend="postgres", postgres=pg)
    if env.get("JKBMS_TIMESCALEDB"):
        hist["timescaledb"] = env["JKBMS_TIMESCALEDB"]
    if hist:
        out["history"] = hist
    return out
