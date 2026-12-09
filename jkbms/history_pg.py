"""PostgreSQL history backend (same interface as history.History).

Layout, sized for fast reads over 2+ years without extensions:

  samples      10 s rows, PARTITION BY RANGE (ts), one partition per month.
               Retention drops whole partitions (no slow DELETEs, no bloat).
  samples_1m   1-minute averages  (~0.5 M rows/year)
  samples_1h   1-hour averages    (~9 k rows/year)
  events       event log (alarms, writes, logins, comms), indexed by ts
  app_log      service log (INFO and above), so nothing is logged to the Pi's SD card

Charts are downsampled inside PostgreSQL: a query picks the coarsest table
that still gives ~max_points buckets and returns at most that many rows, so
a 2-year chart reads ~17 k hourly rows instead of 6 M raw ones.

TimescaleDB mode (automatic when the extension is installed in the database,
unless history.timescaledb = "off"):

  samples      hypertable (7-day chunks), one column per cell (cell1..cell32),
               compressed after 7 days, retention policy
  samples_1m   continuous aggregate on samples      (real-time)
  samples_1h   continuous aggregate on samples_1m   (hierarchical, real-time)
  events       regular table

The database keeps aggregates, compression and retention up to date itself.
An existing plain layout is converted once, keeping its rows.

Writes never block the poller: rows go to a queue and a background thread
inserts them. If the server is unreachable, rows are kept in memory (up to
`buffer_rows`) and written when it comes back; rollups are then recomputed
for the affected period.
"""
from __future__ import annotations

import collections
import logging
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

import psycopg
from psycopg import sql as pgsql

from .backups import PG_TABLE as BACKUPS_TABLE
from .history import MAX_CELLS, METRICS

log = logging.getLogger(__name__)

ROLLUP_EVERY = 60          # s between rollup runs
MAINT_EVERY = 6 * 3600     # s between partition/retention maintenance
RETRY_AFTER = 30           # s before reconnecting after an error

_COLS = ", ".join(f'"{m}"' for m in METRICS)
_COL_DEFS = ", ".join(f'"{m}" real' for m in METRICS)
_AVG = ", ".join(f'avg("{m}")::real AS "{m}"' for m in METRICS)
_CELLS = [f"cell{i + 1}" for i in range(MAX_CELLS)]
_CELL_COLS = ", ".join(_CELLS)


def _conninfo(pg: dict, dbname: Optional[str] = None) -> dict:
    keys = ("host", "port", "user", "password", "dbname", "sslmode", "connect_timeout")
    kw = {k: pg[k] for k in keys if pg.get(k) not in (None, "")}
    kw.setdefault("connect_timeout", 10)
    kw["application_name"] = "jk-bms"
    if dbname:
        kw["dbname"] = dbname
    return kw


def ensure_database(pg: dict) -> bool:
    """Create the database if it does not exist. Returns True if it was created."""
    name = pg["dbname"]
    with psycopg.connect(**_conninfo(pg, pg.get("maintenance_db", "postgres")), autocommit=True) as c:
        if c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            return False
        c.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(name)))
        return True


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS samples (
    ts timestamptz NOT NULL, {_COL_DEFS}, cells real[],
    PRIMARY KEY (ts)
) PARTITION BY RANGE (ts);
CREATE TABLE IF NOT EXISTS samples_1m (
    ts timestamptz PRIMARY KEY, n smallint, {_COL_DEFS}, cells real[]);
CREATE TABLE IF NOT EXISTS samples_1h (
    ts timestamptz PRIMARY KEY, n integer, {_COL_DEFS}, cells real[]);
""" + """
CREATE TABLE IF NOT EXISTS events (
    id bigserial PRIMARY KEY, ts timestamptz NOT NULL, kind text NOT NULL, tag text, message text);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_kind_ts ON events (kind, ts);
CREATE TABLE IF NOT EXISTS jkbms_meta (key text PRIMARY KEY, value text);
CREATE TABLE IF NOT EXISTS app_log (
    id bigserial PRIMARY KEY, ts timestamptz NOT NULL, level text NOT NULL, logger text, message text);
CREATE INDEX IF NOT EXISTS app_log_ts ON app_log (ts);
""" + BACKUPS_TABLE
EVENTS_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS events"):]


def _month(dt: datetime, add: int = 0) -> datetime:
    m = dt.month - 1 + add
    return datetime(dt.year + m // 12, m % 12 + 1, 1, tzinfo=timezone.utc)


class PgHistory:
    def __init__(self, pg: dict, sample_interval: int = 10, retention_days: int = 730,
                 buffer_rows: int = 20000, timescaledb: str = "auto", manage: bool = True):
        self.pg = pg
        # manage=False (web server in "web" mode): use the tables the collector created,
        # never create, convert or prune anything.
        self.manage = manage
        self.use_ts = str(timescaledb).lower() not in ("off", "false", "no", "0")
        self.ts = False                     # True once the TimescaleDB layout is active
        self.ncells = 0                     # cells seen in live data (limits per-cell queries)
        self.sample_interval = sample_interval
        self.retention_days = retention_days
        self._last_sample = 0.0
        self._q: queue.Queue = queue.Queue()
        self._pending: collections.deque = collections.deque(maxlen=buffer_rows)
        self._dirty_since: Optional[float] = None
        self._stop = threading.Event()
        self._rlock = threading.Lock()
        self._reader: Optional[psycopg.Connection] = None
        self.ok = False
        self.error: Optional[str] = None
        self.dropped = 0
        try:
            if manage and ensure_database(pg):
                log.info("created PostgreSQL database %s", pg["dbname"])
        except Exception as e:  # noqa: BLE001 - keep running; the writer retries
            log.warning("PostgreSQL: cannot check/create database: %s", e)
        self._thread = threading.Thread(target=self._writer, name="pg-history", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ public API
    def add(self, snap: dict[str, Any]) -> None:
        now = snap["ts"]
        if now - self._last_sample < self.sample_interval - 0.5:
            return
        self._last_sample = now
        v = snap["values"]
        row = [v.get(m) for m in METRICS]
        row = [None if (m.startswith("TempBat") and x is not None and x <= -100) else x
               for m, x in zip(METRICS, row)]
        cells = [c["v"] for c in snap.get("derived", {}).get("cells", [])][:MAX_CELLS]
        self.ncells = max(self.ncells, len(cells))
        self._q.put(("s", float(int(now)), row, cells))

    def event(self, kind: str, tag: Optional[str], message: str) -> None:
        self._q.put(("e", time.time(), kind, tag, message))

    def log_record(self, ts: float, level: str, logger: str, message: str) -> None:
        """Queue a service-log line (called by dblog.DbLogHandler; never blocks)."""
        self._q.put(("l", ts, level, logger, message))

    def logs(self, limit: int = 200, level: Optional[str] = None) -> list[dict]:
        levels = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        q = "SELECT extract(epoch FROM ts)::float8, level, logger, message FROM app_log"
        args: list = []
        if level and level.upper() in levels:
            wanted = [k for k, v in levels.items() if v >= levels[level.upper()]]
            q += " WHERE level = ANY(%s)"
            args.append(wanted)
        q += " ORDER BY ts DESC, id DESC LIMIT %s"
        args.append(limit)
        with self._read() as c:
            rows = c.execute(q, args).fetchall()
        return [{"ts": r[0], "level": r[1], "logger": r[2], "message": r[3]} for r in rows]

    def prune(self) -> None:
        with self._read() as c:
            self._maintain(c)

    def query(self, start: float, end: float, metrics: list[str], cells: bool = False,
              max_points: int = 1500) -> dict[str, Any]:
        metrics = [m for m in metrics if m in METRICS]
        span = max(1.0, end - start)
        bucket = max(1, int(span // max_points) or 1)
        table = "samples" if bucket < 60 else "samples_1m" if bucket < 3600 else "samples_1h"
        bucket = max(bucket, {"samples": 1, "samples_1m": 60, "samples_1h": 3600}[table])
        avg_cols = "".join(f', round(avg("{m}")::numeric, 4)::float8' for m in metrics)
        b = "floor(extract(epoch FROM ts) / %(b)s)"
        args = {"b": bucket, "s": start, "e": end}
        where = "WHERE ts BETWEEN to_timestamp(%(s)s) AND to_timestamp(%(e)s)"
        with self._read() as c:
            if self._layout(c) == "timescaledb":
                used = _CELLS[:self.ncells] if self.ncells else _CELLS
                cell_cols = "".join(f", round(avg({x})::numeric, 4)::float8" for x in used) if cells else ""
                rows = c.execute(f"SELECT {b} AS b, max(extract(epoch FROM ts))::bigint{avg_cols}{cell_cols} "
                                 f"FROM {table} {where} GROUP BY 1 ORDER BY 1", args).fetchall()
                return _result(table, bucket, metrics, rows, cells)
            sql = (f"SELECT {b} AS b, max(extract(epoch FROM ts))::bigint{avg_cols} FROM {table} "
                   f"{where} GROUP BY 1 ORDER BY 1")
            rows = c.execute(sql, args).fetchall()
            crow = []
            if cells:
                crow = c.execute(
                    f"SELECT b, array_agg(av ORDER BY i) FROM ("
                    f" SELECT {b} AS b, i, round(avg(v)::numeric, 4)::float8 AS av FROM {table},"
                    f" unnest(cells) WITH ORDINALITY u(v, i)"
                    f" WHERE ts BETWEEN to_timestamp(%(s)s) AND to_timestamp(%(e)s) GROUP BY 1, 2) x"
                    f" GROUP BY b ORDER BY b", args).fetchall()
        res: dict[str, Any] = {"table": table, "bucket": bucket, "ts": [r[1] for r in rows],
                               "series": {m: [r[2 + i] for r in rows] for i, m in enumerate(metrics)}}
        if cells:
            by_b = dict(crow)
            series = [by_b.get(r[0]) or [] for r in rows]
            width = max((len(x) for x in series), default=0)
            res["cells"] = [[x[i] if i < len(x) else None for x in series] for i in range(width)]
        return res

    def events(self, limit: int = 200, kind: Optional[str] = None) -> list[dict]:
        q = "SELECT extract(epoch FROM ts)::float8, kind, tag, message FROM events"
        args: list = []
        if kind:
            q += " WHERE kind LIKE %s"
            args.append(kind + "%")
        q += " ORDER BY ts DESC, id DESC LIMIT %s"
        args.append(limit)
        with self._read() as c:
            rows = c.execute(q, args).fetchall()
        return [{"ts": r[0], "kind": r[1], "tag": r[2], "message": r[3]} for r in rows]

    def status(self) -> dict:
        return {"backend": "postgres", "timescaledb": self.ts, "ok": self.ok, "error": self.error,
                "queued": self._q.qsize() + len(self._pending), "dropped": self.dropped}

    def _layout(self, c: psycopg.Connection) -> str:
        if self.ts:
            return "timescaledb"
        return layout(c)

    def close(self) -> None:
        self._stop.set()
        self._q.put(None)
        self._thread.join(timeout=15)
        with self._rlock:
            if self._reader is not None:
                self._reader.close()

    # -------------------------------------------------------------- readers
    class _ReadCtx:
        def __init__(self, h: "PgHistory"):
            self.h = h

        def __enter__(self) -> psycopg.Connection:
            self.h._rlock.acquire()
            try:
                if self.h._reader is None or self.h._reader.closed:
                    self.h._reader = psycopg.connect(**_conninfo(self.h.pg), autocommit=True)
                return self.h._reader
            except Exception:
                self.h._rlock.release()
                raise

        def __exit__(self, exc_type, exc, tb):
            if exc_type is not None and isinstance(exc, psycopg.OperationalError) and self.h._reader:
                self.h._reader.close()
                self.h._reader = None
            self.h._rlock.release()
            return False

    def _read(self) -> "_ReadCtx":
        return PgHistory._ReadCtx(self)

    # --------------------------------------------------------------- writer
    def _writer(self) -> None:
        conn: Optional[psycopg.Connection] = None
        next_try = 0.0
        last_rollup = last_maint = 0.0
        while True:
            try:
                item = self._q.get(timeout=2)
            except queue.Empty:
                item = False
            if item is None or self._stop.is_set():
                self._drain_queue()
                if conn is not None:
                    try:
                        self._flush(conn)
                        self._rollup(conn)
                    except Exception as e:  # noqa: BLE001
                        log.warning("PostgreSQL: final flush failed: %s", e)
                    conn.close()
                return
            if item:
                self._pending.append(item)
            self._drain_queue()
            now = time.time()
            if conn is None:
                if now < next_try:
                    continue
                try:
                    conn = psycopg.connect(**_conninfo(self.pg), autocommit=True)
                    if not self.manage:
                        lay = layout(conn)
                        if lay == "none":
                            raise RuntimeError("history tables not created yet: start the collector first")
                        self.ts = lay == "timescaledb"
                    elif self.use_ts and has_timescaledb(conn):
                        setup_timescaledb(conn, self.retention_days)
                        self.ts = True
                    elif layout(conn) == "timescaledb":
                        raise RuntimeError("database uses the TimescaleDB layout but the extension "
                                           "is not available (or history.timescaledb is off)")
                    else:
                        conn.execute(SCHEMA)
                        self.ts = False
                    if self.manage:
                        self._maintain(conn)
                    last_maint = now
                    if not self.ok:
                        log.info("PostgreSQL history connected (%s)", self.pg.get("host"))
                    self.ok, self.error = True, None
                except Exception as e:  # noqa: BLE001
                    self._fail(e)
                    conn, next_try = None, now + RETRY_AFTER
                    continue
            try:
                self._flush(conn)
                if self._dirty_since is not None and now - last_rollup >= ROLLUP_EVERY:
                    self._rollup(conn)
                    last_rollup = now
                if self.manage and now - last_maint >= MAINT_EVERY:
                    self._maintain(conn)
                    last_maint = now
            except Exception as e:  # noqa: BLE001
                self._fail(e)
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn, next_try = None, now + RETRY_AFTER

    def _drain_queue(self) -> None:
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                return
            if item is None:
                self._q.put(None)      # keep the stop marker for the main loop
                return
            if len(self._pending) == self._pending.maxlen:
                self.dropped += 1
            self._pending.append(item)

    def _fail(self, e: Exception) -> None:
        if self.ok or self.error != str(e):
            log.warning("PostgreSQL history unavailable (%d rows buffered): %s", len(self._pending), e)
        self.ok, self.error = False, str(e)

    def _flush(self, conn: psycopg.Connection) -> None:
        if not self._pending:
            return
        items = list(self._pending)
        samples = [(i[1], *i[2], i[3]) for i in items if i[0] == "s"]
        events = [(i[1], i[2], i[3], i[4]) for i in items if i[0] == "e"]
        logs = [(i[1], i[2], i[3], i[4]) for i in items if i[0] == "l"]
        with conn.transaction():
            with conn.cursor() as cur:
                if samples:
                    if not self.ts:
                        self._ensure_partitions(conn, min(s[0] for s in samples), max(s[0] for s in samples))
                    insert_samples(cur, "timescaledb" if self.ts else "plain", samples)
                if events:
                    cur.executemany("INSERT INTO events (ts, kind, tag, message) "
                                    "VALUES (to_timestamp(%s), %s, %s, %s)", events)
                if logs:
                    cur.executemany("INSERT INTO app_log (ts, level, logger, message) "
                                    "VALUES (to_timestamp(%s), %s, %s, %s)", logs)
        for _ in items:
            self._pending.popleft()
        if samples and not self.ts:          # TimescaleDB refreshes its own aggregates
            first = min(s[0] for s in samples)
            self._dirty_since = first if self._dirty_since is None else min(self._dirty_since, first)
        self.ok, self.error = True, None

    # --------------------------------------------------- rollups/maintenance
    def _rollup(self, conn: psycopg.Connection) -> None:
        if self.ts:                          # continuous aggregates refresh themselves
            self._dirty_since = None
        if self._dirty_since is None:
            return
        since = self._dirty_since
        self._dirty_since = None
        rollup(conn, since)

    def _ensure_partitions(self, conn: psycopg.Connection, t0: float, t1: float) -> None:
        d = _month(datetime.fromtimestamp(t0, timezone.utc))
        end = _month(datetime.fromtimestamp(t1, timezone.utc), 1)
        while d < end:
            ensure_partition(conn, d)
            d = _month(d, 1)

    def _maintain(self, conn: psycopg.Connection) -> None:
        cutoff = time.time() - self.retention_days * 86400
        conn.execute("DELETE FROM app_log WHERE ts < to_timestamp(%s)", (cutoff,))
        if self.ts:                              # samples/aggregates: TimescaleDB policies
            conn.execute("DELETE FROM events WHERE ts < to_timestamp(%s)", (cutoff,))
            return
        now = datetime.now(timezone.utc)
        for k in range(0, 3):                   # this month and the next two
            ensure_partition(conn, _month(now, k))
        drop_old_partitions(conn, cutoff)
        conn.execute("DELETE FROM samples_1m WHERE ts < to_timestamp(%s)", (cutoff,))
        conn.execute("DELETE FROM samples_1h WHERE ts < to_timestamp(%s)", (cutoff,))
        conn.execute("DELETE FROM events WHERE ts < to_timestamp(%s)", (cutoff,))


def ensure_partition(conn: psycopg.Connection, month: datetime) -> None:
    name = f"samples_{month:%Y_%m}"
    nxt = _month(month, 1)
    conn.execute(f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF samples "
                 f"FOR VALUES FROM ('{month.isoformat()}') TO ('{nxt.isoformat()}')")


def drop_old_partitions(conn: psycopg.Connection, cutoff: float) -> None:
    """Drop monthly partitions whose whole month is older than the cutoff."""
    rows = conn.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                        "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'samples'").fetchall()
    for (name,) in rows:
        try:
            y, m = int(name[8:12]), int(name[13:15])
        except ValueError:
            continue
        month_end = _month(datetime(y, m, 1, tzinfo=timezone.utc), 1)
        if month_end.timestamp() <= cutoff:
            conn.execute(f"DROP TABLE {name}")
            log.info("dropped partition %s (older than retention)", name)


def rollup(conn: psycopg.Connection, since: float) -> None:
    """(Re)compute 1-minute and 1-hour averages from `since` onwards (idempotent)."""
    upd = ", ".join(f'"{m}" = EXCLUDED."{m}"' for m in METRICS)
    for src, dst, unit, ncol in (("samples", "samples_1m", "minute", "count(*)"),
                                 ("samples_1m", "samples_1h", "hour", "sum(n)")):
        conn.execute(
            f"""INSERT INTO {dst} (ts, n, {_COLS}, cells)
                SELECT a.ts, a.n, {", ".join(f'a."{m}"' for m in METRICS)}, c.cells
                FROM (SELECT date_trunc('{unit}', ts) AS ts, {ncol} AS n, {_AVG}
                      FROM {src} WHERE ts >= date_trunc('{unit}', to_timestamp(%(s)s)) GROUP BY 1) a
                LEFT JOIN (SELECT ts, array_agg(av ORDER BY i) AS cells FROM (
                             SELECT date_trunc('{unit}', ts) AS ts, i, avg(v)::real AS av
                             FROM {src}, unnest(cells) WITH ORDINALITY u(v, i)
                             WHERE ts >= date_trunc('{unit}', to_timestamp(%(s)s)) GROUP BY 1, 2) x
                           GROUP BY ts) c ON c.ts = a.ts
                ON CONFLICT (ts) DO UPDATE SET n = EXCLUDED.n, {upd}, cells = EXCLUDED.cells""",
            {"s": since})


# ------------------------------------------------------------------ helpers
def _result(table: str, bucket: int, metrics: list, rows: list, cells: bool) -> dict[str, Any]:
    """Build the API result from rows: (b, ts, *metrics, *cell1..cell32)."""
    n = len(metrics)
    res: dict[str, Any] = {"table": table, "bucket": bucket, "ts": [r[1] for r in rows],
                           "series": {m: [r[2 + i] for r in rows] for i, m in enumerate(metrics)}}
    if cells:
        width = (len(rows[0]) - 2 - n) if rows else 0
        cols = [[r[2 + n + i] for r in rows] for i in range(width)]
        while cols and all(v is None for v in cols[-1]):   # drop cells that are not fitted
            cols.pop()
        res["cells"] = cols
    return res


def layout(conn: psycopg.Connection) -> str:
    """'timescaledb', 'plain' or 'none' (no samples table yet)."""
    row = conn.execute("SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE n.nspname = current_schema() AND c.relname = 'samples'").fetchone()
    if row is None:
        return "none"
    return "plain" if row[0] == "p" else "timescaledb"


def has_timescaledb(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'").fetchone() is not None


def insert_samples(cur, lay: str, samples: list) -> None:
    """samples: (epoch, *METRICS values, cells list)."""
    ph = ", ".join(["%s"] * len(METRICS))
    if lay == "timescaledb":
        rows = [(s[0], *s[1:-1], *(list(s[-1][:MAX_CELLS]) + [None] * (MAX_CELLS - len(s[-1][:MAX_CELLS]))))
                for s in samples]
        cph = ", ".join(["%s"] * MAX_CELLS)
        cur.executemany(f"INSERT INTO samples (ts, {_COLS}, {_CELL_COLS}) "
                        f"VALUES (to_timestamp(%s), {ph}, {cph}) ON CONFLICT (ts) DO NOTHING", rows)
    else:
        cur.executemany(f"INSERT INTO samples (ts, {_COLS}, cells) "
                        f"VALUES (to_timestamp(%s), {ph}, %s) ON CONFLICT (ts) DO NOTHING", samples)


def _cagg_sql(name: str, src: str, unit: str, n_expr: str) -> str:
    avgs = ", ".join(f'avg("{m}")::real AS "{m}"' for m in METRICS)
    cavgs = ", ".join(f"avg({x})::real AS {x}" for x in _CELLS)
    return (f"CREATE MATERIALIZED VIEW IF NOT EXISTS {name} "
            f"WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS "
            f"SELECT time_bucket(INTERVAL '1 {unit}', ts) AS ts, {n_expr} AS n, {avgs}, {cavgs} "
            f"FROM {src} GROUP BY 1 WITH NO DATA")


def setup_timescaledb(conn: psycopg.Connection, retention_days: int) -> None:
    """Create (or convert to) the TimescaleDB layout. Idempotent; needs the extension installed."""
    lay = layout(conn)
    converted = False
    if lay != "timescaledb":
        cols = ", ".join(f'"{m}" real' for m in METRICS) + ", " + ", ".join(f"{x} real" for x in _CELLS)
        with conn.transaction():
            if lay == "plain":
                for t in ("samples", "samples_1m", "samples_1h"):
                    conn.execute(f"ALTER TABLE IF EXISTS {t} RENAME TO {t}_plain")
            conn.execute(f"CREATE TABLE samples (ts timestamptz NOT NULL, {cols}, PRIMARY KEY (ts))")
            conn.execute("SELECT create_hypertable('samples', by_range('ts', INTERVAL '7 days'))")
            if lay == "plain":
                cells = ", ".join(f"cells[{i + 1}]" for i in range(MAX_CELLS))
                conn.execute(f"INSERT INTO samples (ts, {_COLS}, {_CELL_COLS}) "
                             f"SELECT ts, {_COLS}, {cells} FROM samples_plain ON CONFLICT DO NOTHING")
                converted = True
    conn.execute(EVENTS_SCHEMA)
    hyper = conn.execute("SELECT compression_enabled FROM timescaledb_information.hypertables "
                         "WHERE hypertable_name = 'samples'").fetchone()
    if hyper and not hyper[0]:
        conn.execute("ALTER TABLE samples SET (timescaledb.compress, timescaledb.compress_orderby = 'ts DESC')")
    conn.execute(_cagg_sql("samples_1m", "samples", "minute", "count(*)::integer"))
    conn.execute(_cagg_sql("samples_1h", "samples_1m", "hour", "sum(n)::integer"))
    conn.execute("SELECT add_compression_policy('samples', INTERVAL '7 days', if_not_exists => true)")
    conn.execute("SELECT add_continuous_aggregate_policy('samples_1m', start_offset => INTERVAL '3 days', "
                 "end_offset => INTERVAL '1 minute', schedule_interval => INTERVAL '5 minutes', "
                 "if_not_exists => true)")
    conn.execute("SELECT add_continuous_aggregate_policy('samples_1h', start_offset => INTERVAL '7 days', "
                 "end_offset => INTERVAL '1 hour', schedule_interval => INTERVAL '30 minutes', "
                 "if_not_exists => true)")
    keep = f"{int(retention_days)} days"
    for rel in ("samples", "samples_1m", "samples_1h"):     # re-create so a changed retention applies
        conn.execute("SELECT remove_retention_policy(%s, if_exists => true)", (rel,))
        conn.execute("SELECT add_retention_policy(%s, %s::interval)", (rel, keep))
    if converted:
        conn.execute("CALL refresh_continuous_aggregate('samples_1m', NULL, NULL)")
        conn.execute("CALL refresh_continuous_aggregate('samples_1h', NULL, NULL)")
    for t in ("samples_1h_plain", "samples_1m_plain", "samples_plain"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.execute("INSERT INTO jkbms_meta VALUES ('layout', 'timescaledb') "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    if converted:
        log.info("converted history to the TimescaleDB layout")
