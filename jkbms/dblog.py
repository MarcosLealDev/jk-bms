"""Logging handler that stores service-log lines in the PostgreSQL history database.

Records are queued to the history writer thread, so logging never blocks and
lines are kept in memory while the database is unreachable.
"""
from __future__ import annotations

import logging

# loggers whose records go to the database
LOGGERS = ("", "uvicorn")          # uvicorn.error propagates to uvicorn (which does not propagate)


class DbLogHandler(logging.Handler):
    def __init__(self, history, level: int = logging.INFO, prefix: str = ""):
        super().__init__(level)
        self.history = history
        self.prefix = prefix        # e.g. "web/" so the web server's lines stand apart from the Pi's

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            self.history.log_record(record.created, record.levelname, self.prefix + record.name, msg[:4000])
        except Exception:  # noqa: BLE001 - never let logging break the app
            self.handleError(record)


def attach(history, level: int = logging.INFO, prefix: str = "") -> DbLogHandler:
    h = DbLogHandler(history, level, prefix)
    for name in LOGGERS:
        logging.getLogger(name).addHandler(h)
    return h


def detach(h: DbLogHandler) -> None:
    for name in LOGGERS:
        logging.getLogger(name).removeHandler(h)
