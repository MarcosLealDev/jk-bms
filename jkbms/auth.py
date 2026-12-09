"""Password protection for writes (settings, switches, commands).

* One admin password, stored as a salted PBKDF2-SHA256 hash, either
    - in the database (table jkbms_auth) when history is in PostgreSQL, so every
      backend shares one login and nothing lives in a container volume, or
    - in data/auth.json (mode 600) on a standalone machine.
* First run: while no password exists, the page offers "Create password"
  (whoever opens it first sets it). It can be changed on the page, or reset with
  ~/jk-bms/set-password.sh (Docker: docker compose exec backend python -m jkbms.passwd).
* Login gives an HMAC-signed session cookie (HttpOnly, SameSite=Strict).
  The signing key includes the password hash and a random secret, so changing
  the password logs everyone out, on every backend.
* Fails closed: with no password configured, every write is refused.
* Failed logins are rate limited per client address.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

ITERATIONS = 300_000
COOKIE = "jkbms_session"
MAX_FAILS = 5          # per client within FAIL_WINDOW
FAIL_WINDOW = 300      # seconds
MIN_LEN = 8            # minimum password length
DB_CACHE = 5.0         # s: how long the database store trusts its cached row
SCHEMA_LOCK = 7426001  # pg_advisory_xact_lock key: serialises table creation across processes


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
    return hmac.compare_digest(dk.hex(), digest)


def validate_new(password: str) -> None:
    if len(password) < MIN_LEN:
        raise ValueError(f"Password must be at least {MIN_LEN} characters")


# ====================================================================== stores
class FileStore:
    """data/auth.json: {"password": <hash>, "secret": <hex>, "updated": <epoch>}."""

    def __init__(self, path):
        self.path = Path(path)
        self._mtime = None
        self._data: dict = {}

    def load(self) -> dict:
        """Reload when the file changes, so set-password.sh applies without a restart."""
        try:
            m = self.path.stat().st_mtime
        except FileNotFoundError:
            self._data, self._mtime = {}, None
            return self._data
        if m != self._mtime:
            with open(self.path) as fh:
                self._data = json.load(fh)
            self._mtime = m
        return self._data

    def save(self, password_hash: str, secret: str, by: str = "") -> None:
        self._write(password_hash, secret, exclusive=False)

    def create(self, password_hash: str, secret: str, by: str = "") -> bool:
        """First-run set: only if no password exists yet (atomic). False if one does."""
        if self.load().get("password"):
            return False
        try:
            self._write(password_hash, secret, exclusive=True)
        except FileExistsError:
            return False
        return True

    def _write(self, password_hash: str, secret: str, exclusive: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"password": password_hash, "secret": secret, "updated": int(time.time())}
        if exclusive:
            # an empty/invalid leftover file does not block the first run
            if self.path.exists() and not self.load().get("password"):
                self.path.unlink()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
            return
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.path)


TABLE = """CREATE TABLE IF NOT EXISTS jkbms_auth (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    password_hash text NOT NULL,
    secret text NOT NULL,
    updated timestamptz NOT NULL DEFAULT now(),
    updated_by text)"""


class DbStore:
    """One row in jkbms_auth, shared by every backend on the database.

    The row is cached for DB_CACHE seconds (every request checks the session).
    If the database is unreachable, the last row read keeps sessions working;
    changes fail.
    """

    def __init__(self, pg: dict, import_file: Optional[str] = None):
        from .history_pg import _conninfo
        self.conninfo = {**_conninfo(pg), "connect_timeout": 3, "options": "-c statement_timeout=3000"}
        self.import_file = import_file
        self._lock = threading.Lock()
        self._conn = None
        self._data: dict = {}
        self._loaded = float("-inf")      # time.monotonic() of the last read
        self._ready = False
        self.error: Optional[str] = None

    def _db(self):
        import psycopg
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(**self.conninfo, autocommit=True)
        if not self._ready:
            self._ensure_table(self._conn)
            self._ready = True
        return self._conn

    def _ensure_table(self, conn) -> None:
        import psycopg
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))   # one creator at a time
            if conn.execute("SELECT to_regclass('jkbms_auth')").fetchone()[0] is None:
                try:
                    conn.execute(TABLE)
                    log.info("created table jkbms_auth")
                except psycopg.errors.InsufficientPrivilege:
                    raise RuntimeError("table jkbms_auth is missing and this database user may not create it: "
                                       "start the collector (v2.1+) or run the grant SQL from the README") from None
            self._import_file(conn)

    def _import_file(self, conn) -> None:
        """Carry an existing data/auth.json password over (once), so nothing changes for the user."""
        if not self.import_file:
            return
        try:
            data = json.loads(Path(self.import_file).read_text())
        except (FileNotFoundError, ValueError):
            return
        if not data.get("password") or not data.get("secret"):
            return
        row = conn.execute("INSERT INTO jkbms_auth (id, password_hash, secret, updated_by) "
                           "VALUES (1, %s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING id",
                           (data["password"], data["secret"], f"imported from {self.import_file}")).fetchone()
        if row:
            log.info("imported the web password from %s into the database", self.import_file)

    def _run(self, query: str, args: tuple = ()):
        import psycopg
        with self._lock:
            try:
                cur = self._db().execute(query, args)
                return cur.fetchone() if cur.description else None
            except psycopg.OperationalError:
                if self._conn is not None:
                    self._conn.close()
                self._conn = None
                raise

    def invalidate(self) -> None:
        """Re-read the row on the next check."""
        self._loaded = float("-inf")

    def load(self) -> dict:
        if time.monotonic() - self._loaded < DB_CACHE:
            return self._data
        try:
            row = self._run("SELECT password_hash, secret FROM jkbms_auth WHERE id = 1")
            self._data = {"password": row[0], "secret": row[1]} if row else {}
            if self.error:
                log.info("password store reachable again")
            self.error = None
        except Exception as e:  # noqa: BLE001 - keep the last known row
            if self.error != str(e):
                log.warning("password store unavailable (using the last known password): %s", e)
            self.error = str(e)
        self._loaded = time.monotonic()
        return self._data

    def save(self, password_hash: str, secret: str, by: str = "") -> None:
        self._run("INSERT INTO jkbms_auth (id, password_hash, secret, updated, updated_by) "
                  "VALUES (1, %s, %s, now(), %s) ON CONFLICT (id) DO UPDATE SET "
                  "password_hash = EXCLUDED.password_hash, secret = EXCLUDED.secret, "
                  "updated = now(), updated_by = EXCLUDED.updated_by", (password_hash, secret, by))
        self.invalidate()

    def create(self, password_hash: str, secret: str, by: str = "") -> bool:
        row = self._run("INSERT INTO jkbms_auth (id, password_hash, secret, updated_by) "
                        "VALUES (1, %s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING id",
                        (password_hash, secret, by))
        self.invalidate()
        return row is not None


def make_auth(cfg: dict) -> "Auth":
    """Auth with the store chosen by auth.store: auto (database with PostgreSQL), database or file."""
    a = cfg["auth"]
    store = a.get("store", "auto")
    if store == "auto":
        store = "database" if cfg["history"].get("backend") == "postgres" else "file"
    if store == "database":
        return Auth(DbStore(cfg["history"]["postgres"], import_file=a["file"]), a["session_hours"])
    return Auth(FileStore(a["file"]), a["session_hours"])


def write_auth_file(path: Path, password: str) -> None:
    """Set the password in a file store (tests, standalone tools)."""
    FileStore(path).save(hash_password(password), secrets.token_hex(32))


# ======================================================================= auth
class Auth:
    def __init__(self, store, session_hours: float = 12):
        self.store = FileStore(store) if isinstance(store, (str, Path)) else store
        self.ttl = int(session_hours * 3600)
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _load(self) -> dict:
        return self.store.load()

    @property
    def configured(self) -> bool:
        return bool(self._load().get("password"))

    def _key(self) -> bytes:
        d = self._load()
        return hashlib.sha256((d.get("secret", "") + d.get("password", "")).encode()).digest()

    # ------------------------------------------------------------- password
    def setup(self, password: str, by: str = "") -> bool:
        """First run: set the password if none exists. False if one already does."""
        validate_new(password)
        return self.store.create(hash_password(password), secrets.token_hex(32), by)

    def set_password(self, password: str, by: str = "") -> None:
        """Change (or reset) the password; a new secret logs every session out."""
        validate_new(password)
        self.store.save(hash_password(password), secrets.token_hex(32), by)

    # ------------------------------------------------------------- sessions
    def make_token(self) -> str:
        exp = int(time.time()) + self.ttl
        nonce = secrets.token_hex(8)
        payload = f"{exp}.{nonce}"
        sig = base64.urlsafe_b64encode(hmac.new(self._key(), payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return f"{payload}.{sig}"

    def token_expiry(self, token: Optional[str]) -> Optional[int]:
        """Expiry timestamp of a valid token, else None."""
        if not token or not self.configured:
            return None
        try:
            exp_s, nonce, sig = token.split(".")
            exp = int(exp_s)
        except ValueError:
            return None
        good = base64.urlsafe_b64encode(hmac.new(self._key(), f"{exp_s}.{nonce}".encode(), hashlib.sha256).digest()).decode().rstrip("=")
        if not hmac.compare_digest(good, sig) or exp < time.time():
            return None
        return exp

    # ---------------------------------------------------------------- login
    def retry_after(self, client: str) -> int:
        now = time.time()
        with self._lock:
            fails = [t for t in self._fails.get(client, []) if now - t < FAIL_WINDOW]
            self._fails[client] = fails
            if len(fails) >= MAX_FAILS:
                return int(FAIL_WINDOW - (now - fails[0])) + 1
        return 0

    def login(self, client: str, password: str) -> bool:
        """Check the password; failures count toward the rate limit."""
        ok = self.configured and check_password(password, self._load()["password"])
        with self._lock:
            if ok:
                self._fails.pop(client, None)
            else:
                self._fails.setdefault(client, []).append(time.time())
        return ok
