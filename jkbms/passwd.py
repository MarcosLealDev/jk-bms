"""Set, change or reset the password that protects settings and controls.

    ~/jk-bms/set-password.sh
    docker compose exec backend python -m jkbms.passwd      (Docker)

Writes to the configured store (the database with PostgreSQL, else data/auth.json).
Takes effect immediately (no restart) and logs out existing sessions.
Normally the password is created on the web page at first visit and changed
there; this command is the reset when it is forgotten.
"""
from __future__ import annotations

import getpass
import sys

from .auth import MIN_LEN, DbStore, make_auth
from .config import load_config


def main() -> None:
    cfg = load_config()
    auth = make_auth(cfg)
    where = "the database (table jkbms_auth)" if isinstance(auth.store, DbStore) else str(auth.store.path)
    print(f"Setting the JK-BMS web password in {where}")
    pw = getpass.getpass("New password: ")
    if len(pw) < MIN_LEN:
        sys.exit(f"Password must be at least {MIN_LEN} characters.")
    if getpass.getpass("Repeat password: ") != pw:
        sys.exit("Passwords do not match.")
    try:
        auth.set_password(pw, by="command line")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Could not save the password: {e}")
    print("Password saved. Existing sessions are logged out.")


if __name__ == "__main__":
    main()
