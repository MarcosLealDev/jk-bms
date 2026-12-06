"""Live link through PostgreSQL: collector (Pi) <-> RemoteBms (web server).

Runs only when JKBMS_TEST_PG is set (see test_history_pg.py). Uses the simulator
bus, a temporary database, and both sides in one process.
"""
import asyncio
import json
import os
import time

import pytest

CFG = os.environ.get("JKBMS_TEST_PG")
pytestmark = pytest.mark.skipif(not CFG, reason="JKBMS_TEST_PG not set")


@pytest.fixture
def pg():
    import psycopg
    from jkbms.history_pg import _conninfo
    cfg = {**json.loads(CFG or "{}"), "dbname": f"jk_bms_link_{os.getpid()}_{int(time.time() * 1000) % 100000}"}
    yield cfg
    with psycopg.connect(**_conninfo(cfg, "postgres"), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{cfg["dbname"]}" WITH (FORCE)')


def _sql(pg, query, args=()):
    import psycopg
    from jkbms.history_pg import _conninfo
    with psycopg.connect(**_conninfo(pg), autocommit=True) as c:
        cur = c.execute(query, args)
        return cur.fetchall() if cur.description else None


async def _until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.1)
    return False


def _start_pi(pg, tmp_path, command_timeout=20.0):
    from jkbms.charge_limit import ChargeLimit
    from jkbms.config import DEFAULTS
    from jkbms.history_pg import PgHistory
    from jkbms.link import Collector
    from jkbms.poller import Poller
    from jkbms.simbus import SimBus
    hist = PgHistory(pg, timescaledb="off")
    poller = Poller(SimBus(), DEFAULTS, hist)
    poller.charge_limit = ChargeLimit(str(tmp_path / "cl.json"))
    link = Collector(pg, poller, command_timeout)
    poller.listeners.append(link.publish)
    link.start(asyncio.get_running_loop())
    poller.start()
    return hist, poller, link


async def _stop_pi(hist, poller, link):
    await poller.stop()
    await asyncio.to_thread(link.close)
    hist.close()


def test_live_and_commands(pg, tmp_path):
    from jkbms.link import RemoteBms
    from jkbms.poller import WriteError

    async def run():
        pi = _start_pi(pg, tmp_path)
        web = RemoteBms(pg, command_timeout=5, stale_after=3)
        web.start()
        try:
            assert await _until(lambda: len(web.snapshot.get("values", {})) > 100), web.snapshot
            assert web.snapshot["comms"]["ok"] is True

            r = await web.write("BatChargeEN", 0)
            assert r["verified"] and r["value"] == 0
            with pytest.raises(WriteError) as e:
                await web.write("NoSuchTag", 1)
            assert e.value.status == 400 and "Unknown register" in str(e.value)

            st = await web.set_charge_limit(True, 40, 80, True)
            assert st["enabled"] and st["stop_soc"] == 80
            with pytest.raises(WriteError):
                await web.set_charge_limit(True, 40, 42, True)

            masked = await web.read_raw(0x1424, 4)
            assert masked["masked"] == [2, 3] and masked["words"][2] is None
            clear = await web.read_raw(0x1424, 4, unmask=True)
            assert clear["masked"] == [] and clear["words"][2] is not None

            # Pi goes away: the page shows "link down" but keeps the last values, writes are refused
            await _stop_pi(*pi)
            assert await _until(lambda: web.snapshot["comms"].get("linked") is False, 10)
            assert "No data from the Raspberry Pi" in web.snapshot["comms"]["error"]
            assert len(web.snapshot["values"]) > 100
            with pytest.raises(WriteError) as e:
                await web.write("BatChargeEN", 1)
            assert e.value.status == 503
        finally:
            await web.stop()

    asyncio.run(run())


def test_unanswered_command_is_cancelled_and_old_command_expires(pg, tmp_path):
    from jkbms.link import RemoteBms, SCHEMA
    from jkbms.poller import WriteError

    async def run():
        hist, poller, link = _start_pi(pg, tmp_path, command_timeout=2)
        await _until(lambda: _sql(pg, "SELECT 1 FROM pg_tables WHERE tablename = 'jkbms_live'"))
        await _stop_pi(hist, poller, link)

        _sql(pg, SCHEMA)
        # a web request with no collector running: cancelled after the timeout, never run later
        web = RemoteBms(pg, command_timeout=1)
        with pytest.raises(WriteError) as e:
            await web.write("BatChargeEN", 1)
        assert e.value.status == 504
        # a command queued directly, older than the timeout when the Pi comes back: expired
        _sql(pg, "INSERT INTO jkbms_commands (kind, body, created) "
                 "VALUES ('write', '{\"tag\": \"BatChargeEN\", \"value\": 1}', now() - interval '1 minute')")
        pi = _start_pi(pg, tmp_path, command_timeout=2)
        try:
            assert await _until(lambda: _sql(pg, "SELECT 1 FROM jkbms_commands WHERE status = 'pending'") == [])
            rows = _sql(pg, "SELECT status FROM jkbms_commands ORDER BY id")
            assert [r[0] for r in rows] == ["cancelled", "expired"]
            ev = pi[0].events(50, "write")
            assert not any("BatChargeEN" == x["tag"] and "-> 1" in x["message"] for x in ev)
        finally:
            await _stop_pi(*pi)
            await web.stop()

    asyncio.run(run())


def test_web_history_does_not_manage_schema(pg):
    from jkbms.history_pg import PgHistory
    web = PgHistory(pg, manage=False)
    try:
        assert not _sql({**pg, "dbname": "postgres"}, "SELECT 1 FROM pg_database WHERE datname = %s",
                        (pg["dbname"],))
        time.sleep(0.5)
        assert web.ok is False
    finally:
        web.close()
