"""PostgreSQL history backend. Runs only when JKBMS_TEST_PG is set, e.g.
   JKBMS_TEST_PG='{"host": "db", "port": 5432, "user": "me"}'  (password via PGPASSFILE/PGPASSWORD)
A temporary database is created and dropped."""
import json
import os
import time
from datetime import datetime, timezone

import pytest

CFG = os.environ.get("JKBMS_TEST_PG")
pytestmark = pytest.mark.skipif(not CFG, reason="JKBMS_TEST_PG not set")


@pytest.fixture
def pgh():
    import psycopg
    from jkbms.history_pg import PgHistory, _conninfo
    pg = {**json.loads(CFG), "dbname": f"jk_bms_test_{os.getpid()}"}
    h = PgHistory(pg, sample_interval=10, retention_days=730)
    yield h
    h.close()
    with psycopg.connect(**_conninfo(pg, "postgres"), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{pg["dbname"]}" WITH (FORCE)')


def snap(ts, soc, cells=(3.30, 3.31)):
    return {"ts": ts, "values": {"BatVol": 26.4, "BatCurrent": 1.5, "SOCStateOfcharge": soc, "TempBat3": -200.0},
            "derived": {"cells": [{"v": v} for v in cells]}}


def wait_flushed(h, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if h.ok and h.status()["queued"] == 0:
            return
        time.sleep(0.2)
    raise AssertionError(f"not flushed: {h.status()}")


def test_write_rollup_query(pgh):
    # 3 hours of 10 s samples crossing a month boundary
    t0 = datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc).timestamp()
    for k in range(3 * 360):
        pgh.add(snap(t0 + 10 * k, soc=50 + (k // 360)))
    pgh.event("write", "BatChargeEN", "Charge switch: 0 -> 1")
    wait_flushed(pgh)
    with pgh._read() as c:
        from jkbms.history_pg import rollup
        rollup(c, t0)
        n = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("samples", "samples_1m", "samples_1h")}
        parts = {r[0] for r in c.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid")}
    assert n == {"samples": 1080, "samples_1m": 180, "samples_1h": 3}
    assert {"samples_2026_11", "samples_2026_12"} <= parts
    # short range -> raw table, temps of absent sensors stored as NULL
    r = pgh.query(t0, t0 + 3599, ["SOCStateOfcharge", "TempBat3"], cells=True)
    assert r["table"] == "samples" and len(r["ts"]) == 360
    assert r["series"]["TempBat3"][0] is None and r["cells"][1][0] == pytest.approx(3.31, abs=1e-4)
    # long range -> hourly table
    r = pgh.query(t0 - 300 * 86400, t0 + 3 * 3600, ["SOCStateOfcharge"], cells=True)
    assert r["table"] == "samples_1h" and len(r["ts"]) <= 1500
    assert r["series"]["SOCStateOfcharge"] == [51] and len(r["cells"]) == 2    # 3 h fall in one ~4.8 h bucket
    # medium range -> 1-minute table
    r = pgh.query(t0, t0 + 10 * 86400, ["BatVol"])
    assert r["table"] == "samples_1m"
    ev = pgh.events(10)
    assert ev[0]["kind"] == "write" and pgh.events(10, kind="alarm") == []


def test_retention_drops_old_partitions(pgh):
    old = datetime(2023, 1, 15, tzinfo=timezone.utc).timestamp()
    pgh.add(snap(old, 40))
    pgh.add(snap(time.time(), 60))
    wait_flushed(pgh)
    pgh.prune()
    with pgh._read() as c:
        parts = {r[0] for r in c.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid")}
        assert c.execute("SELECT count(*) FROM samples").fetchone()[0] == 1
    assert "samples_2023_01" not in parts
