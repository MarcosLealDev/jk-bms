"""Web password in PostgreSQL (jkbms_auth): shared by every backend.

Runs only when JKBMS_TEST_PG is set (see test_history_pg.py).
"""
import json
import os
import threading
import time

import pytest

CFG = os.environ.get("JKBMS_TEST_PG")
pytestmark = pytest.mark.skipif(not CFG, reason="JKBMS_TEST_PG not set")


@pytest.fixture
def pg():
    import psycopg
    from jkbms.history_pg import _conninfo, ensure_database
    cfg = {**json.loads(CFG or "{}"), "dbname": f"jk_bms_auth_{os.getpid()}_{int(time.time() * 1000) % 100000}"}
    ensure_database(cfg)
    yield cfg
    with psycopg.connect(**_conninfo(cfg, "postgres"), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{cfg["dbname"]}" WITH (FORCE)')


def test_first_run_race_one_winner(pg):
    from jkbms.auth import Auth, DbStore
    backends = [Auth(DbStore(pg)) for _ in range(4)]
    assert not backends[0].configured
    results = [None] * 4

    def go(i):
        results[i] = backends[i].setup(f"password-{i}-abc", by=f"backend {i}")
    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    winner = results.index(True)
    time.sleep(0.01)
    for b in backends:
        b.store.invalidate()         # skip the cache window
        assert b.configured and b.login("x", f"password-{winner}-abc")


def test_change_on_one_backend_logs_out_the_other(pg, monkeypatch):
    import jkbms.auth as A
    monkeypatch.setattr(A, "DB_CACHE", 0.2)
    a, b = A.Auth(A.DbStore(pg)), A.Auth(A.DbStore(pg))
    assert a.setup("shared-pass-1")
    time.sleep(0.3)
    tok_b = b.make_token()
    assert b.token_expiry(tok_b)
    a.set_password("changed-pass-2", by="test")
    time.sleep(0.3)                                  # b re-reads after its cache window
    assert b.token_expiry(tok_b) is None
    assert b.login("x", "changed-pass-2") and not b.login("y", "shared-pass-1")


def test_import_existing_auth_file(pg, tmp_path):
    from jkbms.auth import Auth, DbStore, FileStore, write_auth_file
    f = tmp_path / "auth.json"
    write_auth_file(f, "kept-password-1")
    old = Auth(FileStore(f))
    token = old.make_token()                         # session made before the switch
    db = Auth(DbStore(pg, import_file=str(f)))
    assert db.configured and db.login("x", "kept-password-1")
    assert db.token_expiry(token)                    # same secret: still logged in
    assert not db.setup("someone-else-1")            # no "first visit" after the import


def test_unreachable_database_keeps_last_password(pg):
    from jkbms.auth import Auth, DbStore
    a = Auth(DbStore(pg))
    assert a.setup("offline-pass-1")
    assert a.configured
    a.store.conninfo = {**a.store.conninfo, "port": 1}      # database goes away
    a.store._conn.close()
    a.store.invalidate()
    assert a.configured and a.login("x", "offline-pass-1")
    assert a.store.error
    with pytest.raises(Exception):
        a.set_password("cannot-save-1")


def test_settings_backups_in_postgres(pg):
    from jkbms.backups import BackupError, PgBackups
    from jkbms.history_pg import PgHistory
    store = PgBackups(pg)
    with pytest.raises(BackupError) as e:                # collector has not created the table yet
        store.list()
    assert e.value.status == 503 and "collector" in str(e.value)
    h = PgHistory(pg, timescaledb="off")                 # the collector's history creates it
    try:
        for _ in range(50):
            if h.ok:
                break
            time.sleep(0.1)
        b = store.save("initial", "test", {"settings": {"VolCellOV": 3.65, "CellCount": 8},
                                           "read_at": time.time() - 3, "bms": {"SoftwareVersion": "15.41"}})
        assert b["name"] == "initial" and b["settings"]["VolCellOV"] == 3.65 and b["read_at"] < b["created"]
        assert [x["id"] for x in store.list()] == [b["id"]]
        assert store.get(b["id"])["bms"]["SoftwareVersion"] == "15.41"
        assert store.delete(b["id"]) and store.get(b["id"]) is None and not store.delete(b["id"])
    finally:
        store.close()
        h.close()
