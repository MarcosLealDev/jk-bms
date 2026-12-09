"""Live link through PostgreSQL, so the web pages can run on another computer.

    Raspberry Pi (mode "collector")              web server (mode "web")
    ---------------------------------            -----------------------------
    Poller --snapshot--> jkbms_live  ----------> RemoteBms -> WebSocket / API
    Collector <-- jkbms_commands  <------------- RemoteBms <- settings, controls,
              --> result in the same row ------>             charge limit, raw reads

jkbms_live      one row: the newest full snapshot (JSON), written every poll.
                `NOTIFY jkbms_live` wakes the web server right away.
jkbms_commands  a queue of operations the web server asks the Pi to run.
                `NOTIFY jkbms_cmd` wakes the Pi. The Pi claims a row, runs it
                and writes back status, result and error.

Safety: a command that waited longer than `link.command_timeout` seconds is
expired, never run, so a write queued while the Pi was offline cannot fire
later. Timestamps are compared with the database clock only, so the Pi's and
the web server's clocks do not need to agree.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Callable, Optional

import psycopg
from psycopg.types.json import Jsonb

from .history_pg import _conninfo
from .poller import WriteError

log = logging.getLogger(__name__)

RETRY_AFTER = 10            # s before reconnecting after a database error
KEEP_COMMANDS_DAYS = 7      # finished command rows are deleted after this
LIVE_CHANNEL, CMD_CHANNEL = "jkbms_live", "jkbms_cmd"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jkbms_live (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    ts timestamptz NOT NULL,              -- database clock when written
    snapshot jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS jkbms_commands (
    id bigserial PRIMARY KEY,
    created timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL,                   -- write | charge_limit | refresh | raw
    body jsonb NOT NULL DEFAULT '{}',
    source text,                          -- who asked (web server host / client)
    status text NOT NULL DEFAULT 'pending',   -- pending running done error expired cancelled
    started timestamptz,
    finished timestamptz,
    result jsonb,
    error text,
    http_status smallint);
CREATE INDEX IF NOT EXISTS jkbms_commands_pending ON jkbms_commands (id) WHERE status = 'pending';
"""

KINDS = ("write", "charge_limit", "refresh", "raw")


def ensure_schema(conn: psycopg.Connection) -> None:
    from .auth import SCHEMA_LOCK, TABLE as AUTH_TABLE      # web password, shared by every backend
    with conn.transaction():                  # concurrent CREATE ... IF NOT EXISTS can still collide
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        conn.execute(SCHEMA)
        conn.execute(AUTH_TABLE)


# =====================================================================
#  Raspberry Pi side
# =====================================================================
class Collector:
    """Publishes poller snapshots to jkbms_live and runs queued commands.

    Two threads, each with its own connection: the publisher (only the newest
    snapshot is written; older ones are skipped if the database is slow) and the
    command runner (LISTEN jkbms_cmd, claim a row, run it on the asyncio loop).
    """

    def __init__(self, pg: dict, poller, command_timeout: float = 20.0):
        self.pg = pg
        self.poller = poller
        self.command_timeout = command_timeout
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._latest: Optional[dict] = None
        self._have = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.ok = False
        self.error: Optional[str] = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        for name, fn in (("link-publish", self._publisher), ("link-commands", self._runner)):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def close(self) -> None:
        self._stop.set()
        self._have.set()
        for t in self._threads:
            t.join(timeout=5)

    def publish(self, snap: dict) -> None:
        """Poller listener: called on the event loop for every new snapshot."""
        self._latest = snap
        self._have.set()

    # ------------------------------------------------------------ publisher
    def _publisher(self) -> None:
        conn: Optional[psycopg.Connection] = None
        while not self._stop.is_set():
            self._have.wait(timeout=5)
            if self._stop.is_set():
                break
            self._have.clear()
            snap = self._latest
            if snap is None:
                continue
            try:
                if conn is None:
                    conn = psycopg.connect(**_conninfo(self.pg), autocommit=True)
                    ensure_schema(conn)
                    log.info("live link: publishing snapshots to PostgreSQL (%s)", self.pg.get("host"))
                body = json.dumps(snap, default=str, allow_nan=False)
                with conn.transaction():
                    conn.execute("INSERT INTO jkbms_live (id, ts, snapshot) VALUES (1, now(), %s::jsonb) "
                                 "ON CONFLICT (id) DO UPDATE SET ts = EXCLUDED.ts, snapshot = EXCLUDED.snapshot",
                                 (body,))
                    conn.execute(f"NOTIFY {LIVE_CHANNEL}")
                self._set_ok()
            except ValueError as e:                 # NaN in a value: skip this snapshot only
                log.warning("live link: snapshot not serialisable: %s", e)
            except Exception as e:  # noqa: BLE001
                self._fail(e)
                conn = _close(conn)
                self._stop.wait(RETRY_AFTER)
        _close(conn)

    # --------------------------------------------------------------- runner
    def _runner(self) -> None:
        conn: Optional[psycopg.Connection] = None
        last_cleanup = 0.0
        while not self._stop.is_set():
            try:
                if conn is None:
                    conn = psycopg.connect(**_conninfo(self.pg), autocommit=True)
                    ensure_schema(conn)
                    conn.execute(f"LISTEN {CMD_CHANNEL}")
                    # a command left 'running' by a crash or restart never finished
                    conn.execute("UPDATE jkbms_commands SET status = 'error', finished = now(), "
                                 "error = 'Interrupted: the collector restarted', http_status = 503 "
                                 "WHERE status = 'running'")
                if time.time() - last_cleanup > 3600:
                    conn.execute("DELETE FROM jkbms_commands WHERE created < now() - %s::interval",
                                 (f"{KEEP_COMMANDS_DAYS} days",))
                    last_cleanup = time.time()
                while self._run_one(conn):
                    pass
                for _ in conn.notifies(timeout=2.0):   # wake on NOTIFY, or re-check every 2 s
                    break
            except Exception as e:  # noqa: BLE001
                self._fail(e)
                conn = _close(conn)
                self._stop.wait(RETRY_AFTER)
        _close(conn)

    def _run_one(self, conn: psycopg.Connection) -> bool:
        """Claim and run the oldest pending command. False when none is waiting."""
        row = conn.execute(
            "UPDATE jkbms_commands SET status = 'running', started = now() WHERE id = ("
            " SELECT id FROM jkbms_commands WHERE status = 'pending' ORDER BY id"
            " LIMIT 1 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, kind, body, extract(epoch FROM now() - created)::float8, source").fetchone()
        if row is None:
            return False
        cid, kind, body, age, source = row
        if age > self.command_timeout:
            log.warning("command %s (%s) expired after %.0f s, not run", cid, kind, age)
            _finish(conn, cid, "expired", None, f"Expired: waited {age:.0f} s for the Raspberry Pi", 504)
            return True
        try:
            fut = asyncio.run_coroutine_threadsafe(self._execute(kind, body or {}), self.loop)
            result = fut.result(timeout=max(30.0, self.command_timeout * 2))
            _finish(conn, cid, "done", result, None, 200)
        except WriteError as e:
            _finish(conn, cid, "error", None, str(e), e.status)
        except Exception as e:  # noqa: BLE001
            log.warning("command %s (%s) failed: %s", cid, kind, e)
            _finish(conn, cid, "error", None, f"{type(e).__name__}: {e}", 500)
        log.info("command %s %s %s from %s", cid, kind, body.get("tag", "") if body else "", source or "?")
        return True

    async def _execute(self, kind: str, b: dict) -> Any:
        p = self.poller
        if kind == "write":
            return await p.write(str(b.get("tag")), b.get("value"), b.get("confirm"))
        if kind == "charge_limit":
            return await p.set_charge_limit(bool(b["enabled"]), int(b["start_soc"]), int(b["stop_soc"]),
                                            bool(b.get("charge_on", True)))
        if kind == "refresh":
            p.refresh(*(b.get("areas") or ("live", "settings", "info")))
            return {"ok": True}
        if kind == "raw":
            return await p.read_raw(int(b["address"]), int(b["count"]), bool(b.get("unmask")))
        raise WriteError(f"Unknown command {kind!r}")

    def _set_ok(self) -> None:
        if not self.ok:
            self.ok, self.error = True, None

    def _fail(self, e: Exception) -> None:
        if self.ok or self.error != str(e):
            log.warning("live link: PostgreSQL unavailable: %s", e)
        self.ok, self.error = False, str(e)


def _finish(conn, cid: int, status: str, result: Any, error: Optional[str], http_status: int) -> None:
    conn.execute("UPDATE jkbms_commands SET status = %s, finished = now(), result = %s, error = %s, "
                 "http_status = %s WHERE id = %s",
                 (status, Jsonb(result) if result is not None else None, error, http_status, cid))


def _close(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return None


# =====================================================================
#  Web server side
# =====================================================================
class RemoteBms:
    """Same interface the API uses on a local Poller, backed by the database."""

    def __init__(self, pg: dict, command_timeout: float = 20.0, stale_after: float = 15.0,
                 source: str = "web"):
        self.pg = pg
        self.command_timeout = command_timeout
        self.stale_after = stale_after
        self.source = source
        self.snapshot: dict[str, Any] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._conn: Optional[psycopg.Connection] = None
        self.db_error: Optional[str] = None

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._follow, name="link-follow", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._thread:
            await asyncio.to_thread(self._thread.join, 5)
        with self._lock:
            self._conn = _close(self._conn)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def build_snapshot(self) -> dict[str, Any]:
        return self.snapshot or _offline(self.db_error or "Waiting for data from the Raspberry Pi")

    # ------------------------------------------------- live snapshot follower
    def _follow(self) -> None:
        conn: Optional[psycopg.Connection] = None
        seen = None
        while not self._stop.is_set():
            try:
                if conn is None:
                    conn = psycopg.connect(**_conninfo(self.pg), autocommit=True)
                    conn.execute(f"LISTEN {LIVE_CHANNEL}")
                row = conn.execute("SELECT extract(epoch FROM ts)::float8, "
                                   "extract(epoch FROM now() - ts)::float8, snapshot::text "
                                   "FROM jkbms_live WHERE id = 1").fetchone()
                self.db_error = None
                if row is None:
                    self._push(_offline("No data yet: start the collector on the Raspberry Pi"))
                else:
                    ts, age, body = row
                    if age > self.stale_after:
                        self._push(_stale(json.loads(body), age))
                    elif ts != seen:
                        self._push(json.loads(body))
                    seen = ts
                for _ in conn.notifies(timeout=1.0):
                    break
            except psycopg.errors.UndefinedTable:
                conn = _close(conn)
                self._push(_offline("No data yet: start the collector on the Raspberry Pi"))
                self._stop.wait(2)
            except Exception as e:  # noqa: BLE001
                if self.db_error != str(e):
                    log.warning("live link: PostgreSQL unavailable: %s", e)
                self.db_error = str(e)
                conn = _close(conn)
                self._push(_offline(f"Database unreachable: {e}"))
                self._stop.wait(RETRY_AFTER)
        _close(conn)

    def _push(self, snap: dict) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._deliver, snap)

    def _deliver(self, snap: dict) -> None:
        if not snap.get("values") and self.snapshot.get("values"):
            snap = {**self.snapshot, "comms": snap["comms"]}      # keep showing the last known values
        self.snapshot = snap
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(snap)

    # ------------------------------------------------------------- commands
    def values(self) -> dict[str, Any]:
        return self.snapshot.get("values") or {}

    def charge_limit_status(self) -> Optional[dict]:
        return self.snapshot.get("charge_limit")

    async def write(self, tag: str, value: Any, confirm: Optional[str] = None) -> dict:
        return await self._command("write", {"tag": tag, "value": value, "confirm": confirm})

    async def set_charge_limit(self, enabled: bool, start_soc: int, stop_soc: int,
                               charge_on: bool = True) -> dict:
        return await self._command("charge_limit", {"enabled": enabled, "start_soc": start_soc,
                                                    "stop_soc": stop_soc, "charge_on": charge_on})

    def refresh(self, *areas: str) -> None:
        asyncio.get_running_loop().create_task(self._refresh(areas))

    async def _refresh(self, areas) -> None:
        try:
            await self._command("refresh", {"areas": list(areas)}, wait=False)
        except WriteError as e:
            log.warning("refresh request failed: %s", e)

    async def read_raw(self, address: int, count: int, unmask: bool = False) -> dict:
        return await self._command("raw", {"address": address, "count": count, "unmask": unmask})

    async def _command(self, kind: str, body: dict, wait: bool = True) -> Any:
        return await asyncio.to_thread(self._command_sync, kind, body, wait)

    def _command_sync(self, kind: str, body: dict, wait: bool) -> Any:
        if not self.snapshot.get("comms", {}).get("linked", True):
            raise WriteError("The Raspberry Pi is not sending data; try again when it is back", 503)
        try:
            cid = self._db("INSERT INTO jkbms_commands (kind, body, source) VALUES (%s, %s, %s) RETURNING id",
                           (kind, Jsonb(body), self.source))[0]
            self._db(f"NOTIFY {CMD_CHANNEL}")
        except Exception as e:  # noqa: BLE001
            raise WriteError(f"Database unavailable: {e}", 503) from None
        if not wait:
            return None
        deadline = time.monotonic() + self.command_timeout
        grace = deadline + 30           # the Pi claimed it just before the deadline: let it finish
        delay = 0.05
        while True:
            time.sleep(delay)
            delay = min(delay * 1.5, 0.3)
            try:
                status, result, error, http = self._db(
                    "SELECT status, result, error, http_status FROM jkbms_commands WHERE id = %s", (cid,))
            except Exception as e:  # noqa: BLE001
                raise WriteError(f"Database unavailable: {e}", 503) from None
            if status == "done":
                return result
            if status in ("error", "expired", "cancelled"):
                raise WriteError(error or status, http or 400)
            now = time.monotonic()
            if status == "pending" and now > deadline:
                n = self._db("UPDATE jkbms_commands SET status = 'cancelled', finished = now(), "
                             "error = 'No answer from the Raspberry Pi', http_status = 504 "
                             "WHERE id = %s AND status = 'pending' RETURNING id", (cid,))
                if n:
                    raise WriteError("No answer from the Raspberry Pi (is the collector running?)", 504)
            if now > grace:
                raise WriteError("The Raspberry Pi did not finish the operation in time; "
                                 "check the event log for the outcome", 504)

    def _db(self, query: str, args: tuple = ()) -> Optional[tuple]:
        with self._lock:
            try:
                if self._conn is None or self._conn.closed:
                    self._conn = psycopg.connect(**_conninfo(self.pg), autocommit=True)
                cur = self._conn.execute(query, args)
                return cur.fetchone() if cur.description else None
            except psycopg.OperationalError:
                self._conn = _close(self._conn)
                raise


def _offline(reason: str) -> dict[str, Any]:
    return {"ts": time.time(), "values": {}, "derived": {}, "charge_limit": None, "history": None,
            "comms": {"ok": False, "linked": False, "error": reason, "port": "remote", "area_ts": {},
                      "stats": {}}}


def _stale(snap: dict, age: float) -> dict[str, Any]:
    snap = dict(snap)
    mins = f"{age / 60:.0f} min" if age >= 120 else f"{age:.0f} s"
    snap["comms"] = {**snap.get("comms", {}), "ok": False, "linked": False,
                     "error": f"No data from the Raspberry Pi for {mins}"}
    return snap
