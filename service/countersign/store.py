"""SQLite persistence: audit entries, runs, approvals, receipts by idempotency key, chain head.

The runtime hands over one Batch per public mutation and it is written in a single
transaction, so an audit entry and the state change it records are committed together
or not at all.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical import canonical_json

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, ts INTEGER NOT NULL, case_id TEXT, type TEXT NOT NULL,
    data TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    case_id TEXT PRIMARY KEY, position INTEGER NOT NULL, status TEXT NOT NULL, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, status TEXT NOT NULL,
    approver TEXT, note TEXT, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_sessions (case_id TEXT PRIMARY KEY, doc TEXT NOT NULL);
"""


@dataclass
class Batch:
    """Everything one runtime mutation changed."""

    entries: list[dict]               # new audit entries, in seq order
    runs: list[tuple[int, dict]]      # (position, run document) of every run touched
    state: dict                       # ERP state, clock, breaker, counters
    chain_head: str
    receipt_ops: list[tuple]          # ("clear",) | ("put", key, receipt)
    approval_ops: list[tuple]         # ("request", pending) | ("status", id, status, approver, note)
    config: dict | None = None        # written once, when the database is created


class StoreBusy(RuntimeError):
    """Another process has the database open."""


def _lock(path: str) -> Any:
    """Hold an operating-system lock next to the database for as long as the process lives.
    The system releases it when the process ends, however it ends, so no stale lock is left."""
    handle = open(path + ".lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise StoreBusy(f"{path} is in use by another Countersign process; two servers must not share one database") from None
    return handle


def _unlock(handle: Any) -> None:
    """Release the lock explicitly, then close. Closing alone also releases it, but Windows does
    not say when, and a process that reopens the database at once must not find it still locked."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


class Store:
    def __init__(self, path: str | Path) -> None:
        self._held = _lock(str(path))
        self._lock = threading.Lock()
        try:
            # One connection, used from the server's worker threads one at a time.
            self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
            try:
                self._db.executescript(_SCHEMA)
                self._db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
                found = self._meta("schema_version")
                if found != SCHEMA_VERSION:
                    raise ValueError(f"database schema version {found} is not supported (expected {SCHEMA_VERSION})")
            except BaseException:
                self._db.close()
                raise
        except BaseException:
            _unlock(self._held)
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()
            if not self._held.closed:
                _unlock(self._held)

    def _meta(self, key: str) -> Any:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def _set_meta(self, key: str, value: Any) -> None:
        self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, canonical_json(value)))

    def _entries(self) -> list[dict]:
        rows = self._db.execute("SELECT seq, ts, case_id, type, data, prev, hash FROM audit ORDER BY seq")
        return [
            {"seq": seq, "ts": ts, "case_id": case_id, "type": kind, "data": json.loads(data), "prev": prev, "hash": digest}
            for seq, ts, case_id, kind, data, prev, digest in rows
        ]

    def load(self) -> dict | None:
        """The stored runtime, or None for a new database."""
        with self._lock:
            config = self._meta("config")
            if config is None:
                return None
            return {
                "config": config,
                "state": self._meta("state"),
                "chain_head": self._meta("chain_head"),
                "entries": self._entries(),
                "runs": [json.loads(doc) for (doc,) in self._db.execute("SELECT doc FROM runs ORDER BY position")],
                "receipts": {key: json.loads(doc) for key, doc in self._db.execute("SELECT key, doc FROM receipts")},
                "approvals": {
                    approval_id: {"case_id": case_id, "status": status}
                    for approval_id, case_id, status in self._db.execute("SELECT approval_id, case_id, status FROM approvals")
                },
            }

    def commit(self, batch: Batch) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._write(batch)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _write(self, batch: Batch) -> None:
        db = self._db
        if batch.config is not None:
            self._set_meta("config", batch.config)
        db.executemany(
            "INSERT INTO audit VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(e["seq"], e["ts"], e["case_id"], e["type"], canonical_json(e["data"]), e["prev"], e["hash"]) for e in batch.entries],
        )
        db.executemany(
            "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?)",
            [(doc["case_id"], position, doc["status"], canonical_json(doc)) for position, doc in batch.runs],
        )
        for op in batch.receipt_ops:
            if op[0] == "clear":
                db.execute("DELETE FROM receipts")
            else:
                db.execute("INSERT OR REPLACE INTO receipts VALUES (?, ?, ?)", (op[1], op[2]["receipt_id"], canonical_json(op[2])))
        for op in batch.approval_ops:
            if op[0] == "request":
                pending = op[1]
                db.execute(
                    "INSERT INTO approvals VALUES (?, ?, 'pending', NULL, NULL, ?)",
                    (pending["approval_id"], pending["case_id"], canonical_json(pending)),
                )
            else:
                db.execute("UPDATE approvals SET status = ?, approver = ?, note = ? WHERE approval_id = ?", (op[2], op[3], op[4], op[1]))
        self._set_meta("state", batch.state)
        self._set_meta("chain_head", batch.chain_head)

    def read_audit(self) -> tuple[list[dict], str | None]:
        """The log as it is on disk, with the stored head, for verification."""
        with self._lock:
            return self._entries(), self._meta("chain_head")

    def load_session(self, case_id: str) -> dict | None:
        """A live model's conversation for one case."""
        with self._lock:
            row = self._db.execute("SELECT doc FROM model_sessions WHERE case_id = ?", (case_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_session(self, case_id: str, doc: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO model_sessions VALUES (?, ?)", (case_id, json.dumps(doc)))
