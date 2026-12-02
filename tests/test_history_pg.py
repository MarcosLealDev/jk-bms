"""PostgreSQL history backend, plain and TimescaleDB layouts.

Runs only when JKBMS_TEST_PG is set, e.g.
   JKBMS_TEST_PG='{"host": "db", "port": 5432, "user": "me"}'  (password via PGPASSFILE/PGPASSWORD)
Each test creates a temporary database and drops it. TimescaleDB tests are skipped
unless new databases get the extension (CREATE EXTENSION timescaledb in template1).
"""
import json
import os
import time
from datetime import datetime, timezone

import pytest

CFG = os.environ.get("JKBMS_TEST_PG")
pytestmark = pytest.mark.skipif(not CFG, reason="JKBMS_TEST_PG not set")


@pytest.fixture
def pgdb():
    """Yields a factory: make(mode) -> PgHistory on one temporary database."""
    import psycopg
    from jkbms.history_pg import PgHistory, _conninfo
    pg = {**json.loads(CFG or "{}"), "dbname": f"jk_bms_test_{os.getpid()}_{int(time.time() * 1000) % 100000}"}
    made = []

    def make(mode="off"):
        h = PgHistory(pg, sample_interval=10, retention_days=730, timescaledb=mode)
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()
    with psycopg.connect(**_conninfo(pg, "postgres"), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{pg["dbname"]}" WITH (FORCE)')


def snap(ts, soc, cells=(3.30, 3.31)):
    return {"ts": ts, "values": {"BatVol": 26.4, "BatCurrent": 1.5, "SOCStateOfcharge": soc, "TempBat3": -200.0},
            "derived": {"cells": [{"v": v} for v in cells]}}


def wait_flushed(h, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if h.ok and h.status()["queued"] == 0:
            return
        time.sleep(0.2)
    raise AssertionError(f"not flushed: {h.status()}")


T0 = datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc).timestamp()   # crosses a month boundary


def fill(h, hours=3):
    for k in range(hours * 360):
        h.add(snap(T0 + 10 * k, soc=50 + (k // 360)))
    h.event("write", "BatChargeEN", "Charge switch: 0 -> 1")
    wait_flushed(h)


def need_ts(h):
    if not h.status()["timescaledb"]:
        h.close()
        pytest.skip("TimescaleDB extension not available in new databases")


def check_queries(h):
    r = h.query(T0, T0 + 3599, ["SOCStateOfcharge", "TempBat3"], cells=True)
    assert r["table"] == "samples" and len(r["ts"]) == 360
    assert r["series"]["TempBat3"][0] is None                      # absent sensor stored as NULL
    assert len(r["cells"]) == 2 and r["cells"][1][0] == pytest.approx(3.31, abs=1e-4)
    r = h.query(T0, T0 + 10 * 86400, ["BatVol"])
    assert r["table"] == "samples_1m" and r["series"]["BatVol"][0] == pytest.approx(26.4, abs=1e-3)
    r = h.query(T0 - 300 * 86400, T0 + 3 * 3600, ["SOCStateOfcharge"], cells=True)
    assert r["table"] == "samples_1h"
    assert r["series"]["SOCStateOfcharge"] == [51] and len(r["cells"]) == 2   # 3 h in one ~4.8 h bucket
    assert "write" in {e["kind"] for e in h.events(10)} and h.events(10, kind="alarm") == []


# ------------------------------------------------------------------- plain
def test_plain_write_rollup_query(pgdb):
    h = pgdb("off")
    fill(h)
    with h._read() as c:
        from jkbms.history_pg import rollup
        rollup(c, T0)
        n = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("samples", "samples_1m", "samples_1h")}
        parts = {r[0] for r in c.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid")}
    assert n == {"samples": 1080, "samples_1m": 180, "samples_1h": 3}
    assert {"samples_2026_11", "samples_2026_12"} <= parts
    assert h.status()["timescaledb"] is False
    check_queries(h)


def test_plain_retention_drops_old_partitions(pgdb):
    h = pgdb("off")
    h.add(snap(datetime(2023, 1, 15, tzinfo=timezone.utc).timestamp(), 40))
    h.add(snap(time.time(), 60))
    wait_flushed(h)
    h.prune()
    with h._read() as c:
        parts = {r[0] for r in c.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid")}
        assert c.execute("SELECT count(*) FROM samples").fetchone()[0] == 1
    assert "samples_2023_01" not in parts


# ------------------------------------------------------------- timescaledb
def test_timescaledb_layout_and_realtime_aggregates(pgdb):
    h = pgdb("auto")
    h.event("comms", None, "start")
    wait_flushed(h)
    need_ts(h)
    fill(h)
    with h._read() as c:
        hyper = c.execute("SELECT compression_enabled FROM timescaledb_information.hypertables "
                          "WHERE hypertable_name = 'samples'").fetchone()
        caggs = {r[0] for r in c.execute("SELECT view_name FROM timescaledb_information.continuous_aggregates")}
        jobs = {r[0] for r in c.execute("SELECT proc_name FROM timescaledb_information.jobs "
                                        "WHERE hypertable_name IS NOT NULL OR proc_name <> 'policy_telemetry'")}
    assert hyper == (True,)
    assert caggs == {"samples_1m", "samples_1h"}
    assert {"policy_compression", "policy_retention", "policy_refresh_continuous_aggregate"} <= jobs
    check_queries(h)      # aggregates are real-time: no refresh needed


def test_plain_is_converted_to_timescaledb(pgdb):
    h = pgdb("off")
    fill(h)
    h.close()
    h2 = pgdb("auto")
    h2.event("comms", None, "reconnect")
    wait_flushed(h2)
    need_ts(h2)
    with h2._read() as c:
        assert c.execute("SELECT count(*) FROM samples").fetchone()[0] == 1080
        assert c.execute("SELECT count(*) FROM samples_1m").fetchone()[0] == 180
        left = c.execute("SELECT count(*) FROM pg_class WHERE relname LIKE '%\\_plain' "
                         "OR relname LIKE 'samples\\_20%'").fetchone()[0]
        assert c.execute("SELECT value FROM jkbms_meta WHERE key = 'layout'").fetchone() == ("timescaledb",)
    assert left == 0
    check_queries(h2)
    assert len(h2.events(10)) == 2


def test_service_log_goes_to_database(pgdb):
    import logging
    from jkbms.dblog import attach, detach
    h = pgdb("off")
    handler = attach(h)
    logging.getLogger("jkbms.test").setLevel(logging.INFO)          # the app sets INFO in main()
    try:
        logging.getLogger("jkbms.test").info("hello from the test")
        logging.getLogger("jkbms.test").warning("something odd")
        logging.getLogger("jkbms.test").debug("not stored")
    finally:
        detach(handler)
    wait_flushed(h)
    msgs = [(r["level"], r["message"]) for r in h.logs(50) if r["logger"] == "jkbms.test"]
    assert msgs == [("WARNING", "something odd"), ("INFO", "hello from the test")]
    assert [r["message"] for r in h.logs(50, level="WARNING") if r["logger"] == "jkbms.test"] == ["something odd"]
