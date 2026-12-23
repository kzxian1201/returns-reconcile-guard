"""Pluggable append-only record store for ledger, approvals, workflow and audit state.

Components write ahead: a record is appended to the store BEFORE the in-memory
state changes, so a failed write leaves memory unchanged and the operation fails
closed. On startup a component replays its streams to rebuild state, and replay
re-validates every ledger transition (a corrupted history refuses to load).

Implementations
---------------
MemoryStore  default, process lifetime only.
SqliteStore  local file (stdlib sqlite3, WAL, synchronous=FULL). It takes an
             EXCLUSIVE lock on open: a second process (or a second store object on
             the same file) cannot open it, because two writers with separate
             in-memory views could both spend the same balance. Single-writer only;
             this is not a distributed store.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from core.errors import GuardError
from core.money import Money


class StoreError(GuardError):
    default_code = "STORE_ERROR"


class RecordStore(Protocol):
    def append(self, stream: str, record: dict[str, Any]) -> None: ...

    def read(self, stream: str) -> list[dict[str, Any]]: ...


# ---- value encoding ----------------------------------------------------------


def encode(value: Any) -> Any:
    """JSON-safe encoding with tags for Money, datetime and timedelta. Floats are refused."""
    if isinstance(value, Money):
        return {"$money": [value.minor, value.currency]}
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise StoreError("naive datetime cannot be stored", code="STORE_BAD_VALUE")
        return {"$dt": value.isoformat()}
    if isinstance(value, timedelta):
        return {"$td": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        raise StoreError("floats are never stored (money is integer minor units)", code="STORE_BAD_VALUE")
    if isinstance(value, dict):
        if any(not isinstance(k, str) or k.startswith("$") for k in value):
            raise StoreError("store keys must be strings and must not start with '$'", code="STORE_BAD_VALUE")
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if hasattr(value, "value") and isinstance(getattr(value, "value"), str):  # str-valued Enum
        return value.value
    raise StoreError(f"cannot store {type(value).__name__}", code="STORE_BAD_VALUE")


def decode(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$money"}:
            minor, cur = value["$money"]
            return Money(minor, cur)
        if set(value) == {"$dt"}:
            return datetime.fromisoformat(value["$dt"])
        if set(value) == {"$td"}:
            d, s, us = value["$td"]
            return timedelta(days=d, seconds=s, microseconds=us)
        return {k: decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode(v) for v in value]
    return value


# ---- implementations ---------------------------------------------------------


class MemoryStore:
    def __init__(self) -> None:
        self._streams: dict[str, list[str]] = {}
        self._lock = threading.Lock()

    def append(self, stream: str, record: dict[str, Any]) -> None:
        body = json.dumps(encode(record), sort_keys=True)
        with self._lock:
            self._streams.setdefault(stream, []).append(body)

    def read(self, stream: str) -> list[dict[str, Any]]:
        with self._lock:
            return [decode(json.loads(b)) for b in self._streams.get(stream, [])]


class SqliteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            self._db = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False, timeout=0)
            self._db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS records (seq INTEGER PRIMARY KEY AUTOINCREMENT, stream TEXT NOT NULL, body TEXT NOT NULL)"
            )
            self._db.execute("BEGIN EXCLUSIVE")  # acquire and keep the file lock
            self._db.execute("COMMIT")
        except sqlite3.OperationalError as e:
            raise StoreError(f"store {self.path.name} is locked or unusable: {e}", code="STORE_LOCKED") from None
        self._closed = False

    def append(self, stream: str, record: dict[str, Any]) -> None:
        body = json.dumps(encode(record), sort_keys=True)
        with self._lock:
            if self._closed:
                raise StoreError("store is closed", code="STORE_CLOSED")
            try:
                self._db.execute("INSERT INTO records (stream, body) VALUES (?, ?)", (stream, body))
            except sqlite3.Error as e:
                raise StoreError(f"write failed: {e}", code="STORE_WRITE_FAILED") from None

    def read(self, stream: str) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise StoreError("store is closed", code="STORE_CLOSED")
            rows = self._db.execute("SELECT body FROM records WHERE stream = ? ORDER BY seq", (stream,)).fetchall()
        return [decode(json.loads(r[0])) for r in rows]

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True
