"""Set or change the password that protects settings and controls.

    ~/jk-bms/set-password.sh

Takes effect immediately (no restart) and logs out existing sessions.
"""
from __future__ import annotations

import getpass
import sys
from pathlib import Path

from .auth import write_auth_file
from .config import load_config

MIN_LEN = 8


def main() -> None:
    path = Path(load_config()["auth"]["file"])
    print(f"Setting the JK-BMS web password ({path})")
    pw = getpass.getpass("New password: ")
    if len(pw) < MIN_LEN:
        sys.exit(f"Password must be at least {MIN_LEN} characters.")
    if getpass.getpass("Repeat password: ") != pw:
        sys.exit("Passwords do not match.")
    write_auth_file(path, pw)
    print("Password saved. Existing sessions are logged out.")


if __name__ == "__main__":
    main()
