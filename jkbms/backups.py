"""Settings backups: named copies of every writable BMS setting, saved on request.

A backup holds the current value of every writable setting (the Settings page:
protection, balance, calibration-free configuration, wire resistances, device
options) as last read from the BMS, plus the BMS model and firmware. One-shot
commands (calibration, presets, shutdown...) are not settings and are not saved.

Backups can be listed, viewed next to the current values, downloaded as JSON and
deleted. There is no restore: values are changed back on the Settings page.

Stored in the history database: table jkbms_settings_backups in PostgreSQL
(created by the collector, see history_pg.SCHEMA), or settings_backups in the
local SQLite file.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

from .registers import FIELDS

# every value the Settings page can change
BACKUP_TAGS = [f.tag for f in FIELDS if f.writable and not f.hidden and f.area != "commands"]
BMS_INFO = ("ManufacturerDeviceID", "HardwareVersion", "SoftwareVersion")
MAX_AGE = {"settings": 120.0, "info": 300.0}   # s: settings older than this are not "current"
MAX_NAME = 100

PG_TABLE = """
CREATE TABLE IF NOT EXISTS jkbms_settings_backups (
    id bigserial PRIMARY KEY,
    created timestamptz NOT NULL DEFAULT now(),
    name text NOT NULL,
    created_by text,
    read_at timestamptz,                   -- when the BMS settings were read
    bms jsonb,                             -- model, hardware and software version
    settings jsonb NOT NULL);              -- {tag: value}
"""


class BackupError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def capture(snapshot: dict) -> dict[str, Any]:
    """The settings to back up from a live snapshot; refuses stale or missing data."""
    comms = snapshot.get("comms") or {}
    if comms.get("linked") is False or not comms.get("ok"):
        raise BackupError(f"No current data from the BMS ({comms.get('error') or 'not connected'}); "
                          "a backup would not reflect the real settings", 503)
    ts, area_ts = snapshot.get("ts") or time.time(), comms.get("area_ts") or {}
    for area, limit in MAX_AGE.items():
        if area not in area_ts or ts - area_ts[area] > limit:
            raise BackupError(f"The {area} were not read recently; press Re-read and try again", 503)
    v = snapshot.get("values") or {}
    missing = [t for t in BACKUP_TAGS if v.get(t) is None]
    if len(missing) == len(BACKUP_TAGS):
        raise BackupError("No settings have been read from the BMS yet", 503)
    return {"settings": {t: v.get(t) for t in BACKUP_TAGS if v.get(t) is not None},
            "read_at": min(area_ts["settings"], area_ts["info"]),
            "bms": {k: v.get(k) for k in BMS_INFO}}


def clean_name(name: str) -> str:
    name = " ".join((name or "").split())[:MAX_NAME]
    if not name:
        raise BackupError("Give the backup a name")
    return name


def as_download(b: dict, version: str) -> dict:
    """Self-describing JSON file: values plus each field's name, unit and address."""
    by_tag = {f.tag: f for f in FIELDS}
    return {
        "type": "jk-bms settings backup", "app_version": version,
        "id": b["id"], "name": b["name"], "created": _iso(b["created"]), "created_by": b["created_by"],
        "read_at": _iso(b["read_at"]), "bms": b["bms"],
        "settings": b["settings"],
        "fields": {t: {"name": by_tag[t].name, "unit": by_tag[t].unit, "address": f"0x{by_tag[t].address:04X}"}
                   for t in b["settings"] if t in by_tag},
    }


def _iso(ts: Optional[float]) -> Optional[str]:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None


# ====================================================================== stores
class SqliteBackups:
    """Table settings_backups in the local SQLite history file."""

    def __init__(self, history):
        self.db, self.lock = history.db, history.lock
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS settings_backups (id INTEGER PRIMARY KEY, created REAL, "
                            "name TEXT, created_by TEXT, read_at REAL, bms TEXT, settings TEXT)")

    def save(self, name: str, created_by: str, data: dict) -> dict:
        with self.lock:
            cur = self.db.execute("INSERT INTO settings_backups (created, name, created_by, read_at, bms, settings) "
                                  "VALUES (?,?,?,?,?,?)", (time.time(), name, created_by, data["read_at"],
                                                          json.dumps(data["bms"]), json.dumps(data["settings"])))
        return self.get(cur.lastrowid)

    def list(self, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, created, name, created_by, read_at, bms, settings "
                                   "FROM settings_backups ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def get(self, bid: int) -> Optional[dict]:
        with self.lock:
            r = self.db.execute("SELECT id, created, name, created_by, read_at, bms, settings "
                                "FROM settings_backups WHERE id = ?", (bid,)).fetchone()
        return self._row(r) if r else None

    def delete(self, bid: int) -> bool:
        with self.lock:
            return self.db.execute("DELETE FROM settings_backups WHERE id = ?", (bid,)).rowcount > 0

    @staticmethod
    def _row(r) -> dict:
        return {"id": r[0], "created": r[1], "name": r[2], "created_by": r[3], "read_at": r[4],
                "bms": json.loads(r[5] or "{}"), "settings": json.loads(r[6] or "{}")}


class PgBackups:
    """Table jkbms_settings_backups in PostgreSQL (created by the collector)."""

    COLS = ("id, extract(epoch FROM created)::float8, name, created_by, "
            "extract(epoch FROM read_at)::float8, bms, settings")

    def __init__(self, pg: dict):
        from .history_pg import _conninfo
        self.conninfo = {**_conninfo(pg), "connect_timeout": 5}
        self._lock = threading.Lock()
        self._conn = None

    def _q(self, query: str, args: tuple = (), many: bool = False):
        import psycopg
        with self._lock:
            try:
                if self._conn is None or self._conn.closed:
                    self._conn = psycopg.connect(**self.conninfo, autocommit=True)
                cur = self._conn.execute(query, args)
                if not cur.description:
                    return cur.rowcount
                return cur.fetchall() if many else cur.fetchone()
            except psycopg.errors.UndefinedTable:
                raise BackupError("The backups table does not exist yet: update the collector "
                                  "(it creates jkbms_settings_backups)", 503) from None
            except psycopg.errors.InsufficientPrivilege as e:
                raise BackupError(f"The database user may not use the backups table ({e}); "
                                  "see the grant SQL in the README", 503) from None
            except psycopg.OperationalError as e:
                if self._conn is not None:
                    self._conn.close()
                self._conn = None
                raise BackupError(f"Database unavailable: {e}", 503) from None

    def save(self, name: str, created_by: str, data: dict) -> dict:
        from psycopg.types.json import Jsonb
        row = self._q(f"INSERT INTO jkbms_settings_backups (name, created_by, read_at, bms, settings) "
                      f"VALUES (%s, %s, to_timestamp(%s), %s, %s) RETURNING {self.COLS}",
                      (name, created_by, data["read_at"], Jsonb(data["bms"]), Jsonb(data["settings"])))
        return self._row(row)

    def list(self, limit: int = 200) -> list[dict]:
        return [self._row(r) for r in self._q(f"SELECT {self.COLS} FROM jkbms_settings_backups "
                                               f"ORDER BY id DESC LIMIT %s", (limit,), many=True)]

    def get(self, bid: int) -> Optional[dict]:
        r = self._q(f"SELECT {self.COLS} FROM jkbms_settings_backups WHERE id = %s", (bid,))
        return self._row(r) if r else None

    def delete(self, bid: int) -> bool:
        return self._q("DELETE FROM jkbms_settings_backups WHERE id = %s", (bid,)) > 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()

    @staticmethod
    def _row(r) -> dict:
        return {"id": r[0], "created": r[1], "name": r[2], "created_by": r[3], "read_at": r[4],
                "bms": r[5] or {}, "settings": r[6] or {}}


def make_backups(cfg: dict, history):
    if cfg["history"].get("backend") == "postgres":
        return PgBackups(cfg["history"]["postgres"])
    return SqliteBackups(history)
