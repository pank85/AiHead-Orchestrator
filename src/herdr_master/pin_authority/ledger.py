"""Durable SQLite ledger. Acknowledgements happen only after commit.

The ledger does not launch, and a reservation row is not evidence of launch.
Corrupt files are not replaced. Missing parent directories are not created.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from herdr_master.pin_authority.errors import (
    AuthorityError,
    authority_unavailable,
    corrupt_record,
)
from herdr_master.pin_authority.provisioning import LEDGER_MODE

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS enrollments (
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    contract_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    peer_uid INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, revision)
);
CREATE TABLE IF NOT EXISTS approval_previews (
    preview_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    display_json TEXT NOT NULL,
    display_digest TEXT NOT NULL,
    request_json TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    preview_id TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    snapshot_digest TEXT NOT NULL,
    run_policy_digest TEXT NOT NULL,
    display_digest TEXT NOT NULL,
    display_json TEXT NOT NULL,
    external_attestation_ref TEXT,
    state TEXT NOT NULL,
    peer_uid INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    task_digest TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    binding_json TEXT NOT NULL,
    state TEXT NOT NULL,
    backend_identity TEXT,
    peer_uid INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    body_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_OPEN_ATTEMPT_STATES = (
    "reserved",
    "held_ambiguous",
    "uncertain",
    "accepted_observed",
    "superseded_hold",
    "invalidated",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class Ledger:
    """One authority process owns the write lock. A second writer fails closed."""

    path: Path
    connection: sqlite3.Connection
    healthy: bool = True
    recovery_note: str = ""

    def close(self) -> None:
        self.connection.close()

    def require_healthy(self) -> None:
        if not self.healthy:
            raise corrupt_record(self.recovery_note or "Ledger failed integrity check.")

    def transaction(self) -> "_Txn":
        self.require_healthy()
        return _Txn(self)


class _Txn:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def __enter__(self) -> sqlite3.Connection:
        self.ledger.connection.execute("BEGIN IMMEDIATE")
        return self.ledger.connection

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self.ledger.connection.commit()
        else:
            self.ledger.connection.rollback()


def open_ledger(path: Path, *, create: bool = False) -> Ledger:
    """Open an existing ledger, or create the file only when ``create`` is set.

    Parent directories are never created. A failed integrity check does not
    delete or replace the file.
    """
    path = Path(path)
    parent = path.parent
    if not parent.is_dir():
        raise authority_unavailable(
            f"State directory {parent} does not exist. This package does not provision it."
        )
    existed = path.exists()
    if existed and not path.is_file():
        raise corrupt_record(f"{path} is not a ledger file.")
    if not existed and not create:
        raise authority_unavailable(f"Ledger {path} is missing. Refusing to invent pin authority.")
    try:
        conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    except sqlite3.Error as exc:
        raise authority_unavailable(f"Cannot open ledger: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA journal_mode=WAL")
        if not existed:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
                ("schema", "1"),
            )
            conn.commit()
            os_chmod(path)
        else:
            _require_schema(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            detail = integrity[0] if integrity else "empty"
            note = f"SQLite integrity_check failed for {path}: {detail}"
            ledger = Ledger(path=path, connection=conn, healthy=False, recovery_note=note)
            return ledger
        quick = conn.execute("PRAGMA quick_check").fetchone()
        if quick is None or quick[0] != "ok":
            note = f"SQLite quick_check failed for {path}."
            return Ledger(path=path, connection=conn, healthy=False, recovery_note=note)
    except AuthorityError:
        conn.close()
        raise
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise corrupt_record(f"Ledger {path} cannot be read: {exc}") from exc
    os_chmod(path)
    return Ledger(path=path, connection=conn, healthy=True)


def os_chmod(path: Path) -> None:
    path.chmod(LEDGER_MODE)


def _require_schema(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = ?",
        ("schema",),
    ).fetchone()
    if row is None or row["value"] != "1":
        raise corrupt_record("Ledger schema is missing or not version 1.")
    required = {
        "enrollments",
        "approval_previews",
        "approvals",
        "attempts",
        "audit_events",
        "schema_meta",
    }
    found = {
        item["name"]
        for item in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if not required <= found:
        raise corrupt_record("Ledger is missing tables: " + ", ".join(sorted(required - found)))


def audit(conn: sqlite3.Connection, kind: str, body_json: str) -> None:
    conn.execute(
        "INSERT INTO audit_events(kind, body_json, created_at) VALUES (?, ?, ?)",
        (kind, body_json, utc_now()),
    )


def fetch_enrollment(
    conn: sqlite3.Connection,
    run_id: str,
    revision: int,
) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT run_id, revision, payload_json, contract_digest, state, peer_uid, created_at
        FROM enrollments WHERE run_id = ? AND revision = ?
        """,
        (run_id, revision),
    ).fetchone()


def latest_revision(conn: sqlite3.Connection, run_id: str) -> Optional[int]:
    row = conn.execute(
        "SELECT MAX(revision) AS revision FROM enrollments WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None or row["revision"] is None:
        return None
    return int(row["revision"])


def open_attempts(
    conn: sqlite3.Connection,
    run_id: str,
    revision: int,
    task_id: str,
) -> list[sqlite3.Row]:
    marks = ",".join("?" for _ in _OPEN_ATTEMPT_STATES)
    return list(
        conn.execute(
            f"""
            SELECT * FROM attempts
            WHERE run_id = ? AND revision = ? AND task_id = ? AND state IN ({marks})
            ORDER BY created_at
            """,
            (run_id, revision, task_id, *_OPEN_ATTEMPT_STATES),
        ).fetchall()
    )


def unresolved_attempts(conn: sqlite3.Connection) -> Iterable[sqlite3.Row]:
    marks = ",".join(
        "?" for _ in ("reserved", "held_ambiguous", "uncertain", "superseded_hold", "invalidated")
    )
    return conn.execute(
        f"""
        SELECT * FROM attempts
        WHERE state IN ({marks})
        ORDER BY created_at
        """,
        ("reserved", "held_ambiguous", "uncertain", "superseded_hold", "invalidated"),
    ).fetchall()
