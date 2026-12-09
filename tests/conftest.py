"""Keep tests away from the real data files.

The defaults point at ~/jk-bms/data (password, charge limit, SQLite history).
install.sh runs the tests on the live machine, so any test that forgot to override
a path would change real state (it once flipped the saved charge-limit phase).
Redirect every default data path to a temporary folder for the whole session.
"""
import tempfile
from pathlib import Path

from jkbms.config import DEFAULTS

_TMP = Path(tempfile.mkdtemp(prefix="jkbms-tests-"))
DEFAULTS["auth"]["file"] = str(_TMP / "auth.json")
DEFAULTS["charge_limit"]["file"] = str(_TMP / "charge_limit.json")
DEFAULTS["history"]["db"] = str(_TMP / "history.sqlite3")
