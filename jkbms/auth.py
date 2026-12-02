"""Password protection for writes (settings, switches, commands).

* One admin password, stored as a PBKDF2-SHA256 hash in data/auth.json (mode 600),
  set with:  ~/jk-bms/set-password.sh
* Login gives an HMAC-signed session cookie (HttpOnly, SameSite=Strict).
  The signing key includes the password hash, so changing the password logs
  everyone out.
* Fails closed: with no password configured, every write is refused.
* Failed logins are rate limited per client address.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

ITERATIONS = 300_000
COOKIE = "jkbms_session"
MAX_FAILS = 5          # per client within FAIL_WINDOW
FAIL_WINDOW = 300      # seconds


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


def write_auth_file(path: Path, password: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"password": hash_password(password), "secret": secrets.token_hex(32), "updated": int(time.time())}
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


class Auth:
    def __init__(self, path: str, session_hours: float = 12):
        self.path = Path(path)
        self.ttl = int(session_hours * 3600)
        self._mtime = None
        self._data: dict = {}
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    # -------------------------------------------------------------- storage
    def _load(self) -> dict:
        """Reload when the file changes, so `jkbms.passwd` applies without a restart."""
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

    @property
    def configured(self) -> bool:
        return bool(self._load().get("password"))

    def _key(self) -> bytes:
        d = self._load()
        return hashlib.sha256((d.get("secret", "") + d.get("password", "")).encode()).digest()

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
        ok = self.configured and check_password(password, self._load()["password"])
        with self._lock:
            if ok:
                self._fails.pop(client, None)
            else:
                self._fails.setdefault(client, []).append(time.time())
        return ok
