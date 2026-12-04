"""Bounded SQLite setup retries and deterministic transaction connection lifetime."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path


class ClosingConnection(sqlite3.Connection):
    """SQLite's default context manager commits but does not close the handle."""

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def is_transient_sqlite_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and (
        getattr(exc, "sqlite_errorcode", 0) & 0xFF
    ) in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def connect_state(path: Path, *, create: bool = True, wal: bool = True,
                  timeout: float = 15.0) -> sqlite3.Connection:
    uri = f"{path.as_uri()}?mode={'rwc' if create else 'rw'}"
    for delay in (0.05, 0.15, 0.4, 1.0, None):
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=timeout, factory=ClosingConnection)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            if wal and conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            if wal:
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        except BaseException as exc:
            if conn is not None:
                conn.close()
            if delay is None or not is_transient_sqlite_error(exc):
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")
