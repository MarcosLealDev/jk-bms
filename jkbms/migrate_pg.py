"""Copy the SQLite history (samples, 1-minute averages, events) into PostgreSQL.

    .venv/bin/python -m jkbms.migrate_pg [--sqlite data/history.sqlite3]

Uses history.postgres from config.json. Safe to run more than once:
samples are de-duplicated by timestamp, and only events older than the
first event already in PostgreSQL are copied.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

import psycopg

from .config import load_config
from .history import METRICS
from .history_pg import (SCHEMA, _conninfo, _month, ensure_database, ensure_partition, has_timescaledb,
                         insert_samples, layout, rollup, setup_timescaledb)
from datetime import datetime, timezone

COLS = ", ".join(f'"{m}"' for m in METRICS)
BATCH = 5000


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sqlite", default=cfg["history"]["db"])
    args = ap.parse_args()
    pg = cfg["history"].get("postgres") or {}
    if not pg.get("host"):
        print("history.postgres is not configured in config.json", file=sys.stderr)
        return 1
    if ensure_database(pg):
        print(f"created database {pg['dbname']}")
    src = sqlite3.connect(f"file:{args.sqlite}?mode=ro", uri=True)
    use_ts = str(cfg["history"].get("timescaledb", "auto")).lower() not in ("off", "false", "no", "0")
    with psycopg.connect(**_conninfo(pg), autocommit=True) as c:
        if use_ts and has_timescaledb(c):
            setup_timescaledb(c, cfg["history"].get("retention_days", 730))
        else:
            c.execute(SCHEMA)
        lay = layout(c)
        lo, hi = src.execute("SELECT min(ts), max(ts) FROM (SELECT ts FROM samples UNION ALL "
                             "SELECT ts FROM samples_1m)").fetchone()
        if lo is not None and lay == "plain":
            d = _month(datetime.fromtimestamp(lo, timezone.utc))
            while d.timestamp() <= hi:
                ensure_partition(c, d)
                d = _month(d, 1)
        ph = ", ".join(["%s"] * (len(METRICS) + 1))

        def copy(table: str, where: str = "", wargs=()) -> int:
            n = 0
            cur = src.execute(f"SELECT ts, {COLS}, cells FROM {table} {where} ORDER BY ts", wargs)
            while True:
                rows = cur.fetchmany(BATCH)
                if not rows:
                    return n
                data = [(r[0], *r[1:-1], json.loads(r[-1] or "[]")) for r in rows]
                if table == "samples":
                    with c.transaction(), c.cursor() as k:
                        insert_samples(k, lay, data)
                    n += len(rows)
                    continue
                extra = ", n" if table == "samples_1m" else ""
                vals = f"to_timestamp(%s), {ph}" + (", 1" if extra else "")
                with c.transaction(), c.cursor() as k:
                    k.executemany(f"INSERT INTO {table} (ts, {COLS}, cells{extra}) VALUES ({vals}) "
                                  f"ON CONFLICT (ts) DO NOTHING", data)
                n += len(rows)

        n_raw = copy("samples")
        first_raw = src.execute("SELECT min(ts) FROM samples").fetchone()[0]
        # 1-minute rows only for periods no longer covered by raw samples
        n_1m = 0
        if lay == "plain":     # TimescaleDB aggregates are computed from the raw samples
            n_1m = copy("samples_1m", "WHERE ts < ?", (first_raw if first_raw is not None else 1e12,))
        pg_first = c.execute("SELECT extract(epoch FROM min(ts))::float8 FROM events").fetchone()[0]
        ev = src.execute("SELECT ts, kind, tag, message FROM events WHERE ts < ? ORDER BY ts",
                         (pg_first if pg_first is not None else 1e12,)).fetchall()
        with c.transaction(), c.cursor() as k:
            k.executemany("INSERT INTO events (ts, kind, tag, message) VALUES (to_timestamp(%s), %s, %s, %s)", ev)
        if lo is not None and lay == "plain":
            rollup(c, lo)
        elif lo is not None:
            c.execute("CALL refresh_continuous_aggregate('samples_1m', NULL, NULL)")
            c.execute("CALL refresh_continuous_aggregate('samples_1h', NULL, NULL)")
        counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("samples", "samples_1m", "samples_1h", "events")}
    print(f"copied {n_raw} samples, {n_1m} older 1-minute rows, {len(ev)} events")
    print("PostgreSQL now has:", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
