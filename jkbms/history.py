"""SQLite history: 10 s samples (raw_days), 1-minute averages (minute_days), events."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Optional

METRICS = ["BatVol", "BatCurrent", "BatWatt", "SOCStateOfcharge", "SOCCapRemain", "CellVolAve", "CellVdifMax",
           "BalanCurrent", "TempMos", "TempBat1", "TempBat2", "TempBat3", "TempBat4", "TempBat5"]
MAX_CELLS = 32
RAW_MAX_SPAN = 2 * 86400      # use the 10 s table for ranges up to 2 days


class History:
    def __init__(self, path: str, sample_interval: int = 10, raw_days: int = 30, minute_days: int = 365):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.sample_interval = sample_interval
        self.raw_days = raw_days
        self.minute_days = minute_days
        self._last_sample = 0.0
        self._acc: dict[str, list] = {}
        self._acc_minute: Optional[int] = None
        self._last_prune = 0.0
        cols = ", ".join(f'"{m}" REAL' for m in METRICS)
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            for t in ("samples", "samples_1m"):
                self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} (ts INTEGER PRIMARY KEY, {cols}, cells TEXT)")
            self.db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, "
                            "tag TEXT, message TEXT)")
            self.db.execute("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")

    # ----------------------------------------------------------------- write
    def add(self, snap: dict[str, Any]) -> None:
        now = snap["ts"]
        if now - self._last_sample < self.sample_interval - 0.5:
            return
        self._last_sample = now
        v = snap["values"]
        row = [v.get(m) for m in METRICS]
        row = [None if (m.startswith("TempBat") and x is not None and x <= -100) else x
               for m, x in zip(METRICS, row)]
        cells = [c["v"] for c in snap.get("derived", {}).get("cells", [])]
        ts = int(now)
        self._insert("samples", ts, row, cells)
        self._accumulate(ts, row, cells)
        if now - self._last_prune > 3600:
            self._last_prune = now
            self.prune()

    def _insert(self, table: str, ts: int, row: list, cells: list) -> None:
        q = f"INSERT OR REPLACE INTO {table} VALUES ({', '.join(['?'] * (len(METRICS) + 2))})"
        with self.lock:
            self.db.execute(q, [ts, *row, json.dumps(cells)])

    def _accumulate(self, ts: int, row: list, cells: list) -> None:
        minute = ts // 60 * 60
        if self._acc_minute is not None and minute != self._acc_minute and self._acc.get("n"):
            self._flush_minute()
        if self._acc_minute != minute:
            self._acc_minute = minute
            self._acc = {"n": 0, "rows": [], "cells": []}
        self._acc["n"] += 1
        self._acc["rows"].append(row)
        self._acc["cells"].append(cells)

    def _flush_minute(self) -> None:
        rows, cells_list = self._acc["rows"], self._acc["cells"]
        avg = []
        for i in range(len(METRICS)):
            xs = [r[i] for r in rows if r[i] is not None]
            avg.append(round(sum(xs) / len(xs), 4) if xs else None)
        width = max((len(c) for c in cells_list), default=0)
        cavg = []
        for i in range(width):
            xs = [c[i] for c in cells_list if i < len(c) and c[i] is not None]
            cavg.append(round(sum(xs) / len(xs), 4) if xs else None)
        self._insert("samples_1m", self._acc_minute, avg, cavg)

    def prune(self) -> None:
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (now - self.raw_days * 86400,))
            self.db.execute("DELETE FROM samples_1m WHERE ts < ?", (now - self.minute_days * 86400,))
            self.db.execute("DELETE FROM events WHERE ts < ?", (now - self.minute_days * 86400,))

    def event(self, kind: str, tag: Optional[str], message: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO events (ts, kind, tag, message) VALUES (?,?,?,?)",
                            (time.time(), kind, tag, message))

    # ------------------------------------------------------------------ read
    def query(self, start: float, end: float, metrics: list[str], cells: bool = False,
              max_points: int = 1500) -> dict[str, Any]:
        metrics = [m for m in metrics if m in METRICS]
        table = "samples" if end - start <= RAW_MAX_SPAN else "samples_1m"
        cols = ", ".join(f'"{m}"' for m in metrics)
        sel = "ts" + (", " + cols if cols else "") + (", cells" if cells else "")
        with self.lock:
            rows = self.db.execute(f"SELECT {sel} FROM {table} WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                   (int(start), int(end))).fetchall()
            if not rows and table == "samples_1m":   # young database: fall back to raw samples
                table = "samples"
                rows = self.db.execute(f"SELECT {sel} FROM {table} WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                       (int(start), int(end))).fetchall()
        # bucket-average down to max_points
        bucket = max(1, int((end - start) / max_points))
        out_ts: list[int] = []
        series: dict[str, list] = {m: [] for m in metrics}
        cell_series: list[list] = []
        group: list = []
        cur_b = None

        def flush():
            if not group:
                return
            out_ts.append(group[-1][0])
            for i, m in enumerate(metrics):
                xs = [g[1 + i] for g in group if g[1 + i] is not None]
                series[m].append(round(sum(xs) / len(xs), 4) if xs else None)
            if cells:
                cl = [json.loads(g[-1] or "[]") for g in group]
                width = max((len(c) for c in cl), default=0)
                avg = []
                for i in range(width):
                    xs = [c[i] for c in cl if i < len(c) and c[i] is not None]
                    avg.append(round(sum(xs) / len(xs), 4) if xs else None)
                cell_series.append(avg)

        for r in rows:
            b = r[0] // bucket
            if cur_b is not None and b != cur_b:
                flush()
                group = []
            cur_b = b
            group.append(r)
        flush()
        res: dict[str, Any] = {"table": table, "ts": out_ts, "series": series}
        if cells:
            width = max((len(c) for c in cell_series), default=0)
            res["cells"] = [[c[i] if i < len(c) else None for c in cell_series] for i in range(width)]
        return res

    def events(self, limit: int = 200, kind: Optional[str] = None) -> list[dict]:
        q = "SELECT ts, kind, tag, message FROM events"
        args: list = []
        if kind:
            q += " WHERE kind LIKE ?"
            args.append(kind + "%")
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        return [{"ts": r[0], "kind": r[1], "tag": r[2], "message": r[3]} for r in rows]

    def close(self) -> None:
        if self._acc.get("n"):
            self._flush_minute()
        with self.lock:
            self.db.close()
