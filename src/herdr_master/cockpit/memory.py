"""Cross-harness persistent SQLite memory store for AiHead Cockpit.

Zero external dependencies: pure stdlib sqlite3 + FTS5 (with safe query
sanitization), WAL journal mode (falling back to DELETE), per-(wing, room)
content-hash deduplication, 16 KB drawer cap, and write-time secret rejection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

MEMORY_DB_FILENAME = "memory.db"
MAX_DRAWER_BYTES = 16 * 1024
DEFAULT_WING = "general"
DEFAULT_ROOM = "notes"
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 200

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("AWS secret key", re.compile(r"\bASIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("OpenAI API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    (
        "PEM private key block",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    ),
)

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


class MemoryError(ValueError):
    """Base error raised for memory validation or storage issues."""


class MemorySecretError(MemoryError):
    """Raised when a drawer appears to contain a secret or credential."""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _normalize_scope(value: str | None, default: str) -> str:
    if value is None:
        return default
    cleaned = str(value).strip()
    if not cleaned:
        return default
    return cleaned[:128]


def _normalize_tags(tags: Sequence[str] | None) -> list[str]:
    if not tags:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item[:64])
        if len(out) >= 32:
            break
    return out


def _check_for_secrets(text: str) -> None:
    if not text:
        return
    cockpit_token = os.environ.get("AIHEAD_COCKPIT_TOKEN", "").strip()
    if cockpit_token and len(cockpit_token) >= 8 and cockpit_token in text:
        raise MemorySecretError(
            "Refusing to store value matching AIHEAD_COCKPIT_TOKEN in memory. "
            "Store secrets in 'aihead cockpit vault' instead."
        )
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise MemorySecretError(
                f"Refusing to store potential {label} in memory. "
                "Store secrets in 'aihead cockpit vault' instead."
            )


def _sanitize_fts_query(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return ""
    return " AND ".join(f'"{tok}"' for tok in tokens)


@runtime_checkable
class MemoryBackend(Protocol):
    """Protocol for pluggable cross-harness memory backends."""

    def add_drawer(
        self,
        *,
        content: str,
        title: str = "",
        wing: str = DEFAULT_WING,
        room: str = DEFAULT_ROOM,
        source: str = "",
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    def get_drawer(self, drawer_id: str) -> dict[str, Any] | None: ...

    def search_drawers(
        self,
        query: str = "",
        *,
        wing: str | None = None,
        room: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> list[dict[str, Any]]: ...

    def list_rooms(self, *, wing: str | None = None) -> list[dict[str, Any]]: ...

    def delete_drawer(self, drawer_id: str) -> bool: ...

    def status(self) -> dict[str, Any]: ...


class SqliteMemoryStore:
    """SQLite + FTS5 persistent cross-harness memory store."""

    def __init__(self, memory_dir: Path | str | None = None) -> None:
        base = (
            Path(memory_dir)
            if memory_dir is not None
            else Path.home() / ".herdr-master" / "cockpit" / "memory"
        )
        self.memory_dir = base
        self.db_path = base / MEMORY_DB_FILENAME
        self._lock = threading.RLock()
        self._journal_mode = "unknown"
        self._init_db()

    def _ensure_permissions(self) -> None:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.memory_dir, 0o700)
        except OSError:
            pass
        if self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        self._ensure_permissions()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            self._ensure_permissions()
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                try:
                    row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                    mode = str(row[0]).upper() if row else "DELETE"
                except sqlite3.OperationalError:
                    logger.warning("SQLite WAL mode failed for %s; falling back to DELETE", self.db_path)
                    row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
                    mode = str(row[0]).upper() if row else "DELETE"
                self._journal_mode = mode

                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS drawers (
                        id TEXT PRIMARY KEY,
                        wing TEXT NOT NULL,
                        room TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT '',
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        content_hash TEXT NOT NULL,
                        created_ms INTEGER NOT NULL,
                        updated_ms INTEGER NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_drawers_wing_room_updated
                        ON drawers (wing, room, updated_ms DESC);

                    CREATE VIRTUAL TABLE IF NOT EXISTS drawers_fts USING fts5(
                        title,
                        content,
                        tags_json,
                        wing,
                        room,
                        content='drawers',
                        content_rowid='rowid',
                        tokenize='porter unicode61'
                    );

                    CREATE TRIGGER IF NOT EXISTS drawers_ai AFTER INSERT ON drawers BEGIN
                        INSERT INTO drawers_fts(rowid, title, content, tags_json, wing, room)
                        VALUES (new.rowid, new.title, new.content, new.tags_json, new.wing, new.room);
                    END;

                    CREATE TRIGGER IF NOT EXISTS drawers_ad AFTER DELETE ON drawers BEGIN
                        INSERT INTO drawers_fts(drawers_fts, rowid, title, content, tags_json, wing, room)
                        VALUES ('delete', old.rowid, old.title, old.content, old.tags_json, old.wing, old.room);
                    END;

                    CREATE TRIGGER IF NOT EXISTS drawers_au AFTER UPDATE ON drawers BEGIN
                        INSERT INTO drawers_fts(drawers_fts, rowid, title, content, tags_json, wing, room)
                        VALUES ('delete', old.rowid, old.title, old.content, old.tags_json, old.wing, old.room);
                        INSERT INTO drawers_fts(rowid, title, content, tags_json, wing, room)
                        VALUES (new.rowid, new.title, new.content, new.tags_json, new.wing, new.room);
                    END;
                    """
                )
                conn.commit()
            finally:
                conn.close()
            self._ensure_permissions()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
        tags_raw = row["tags_json"]
        try:
            tags = json.loads(tags_raw) if tags_raw else []
        except (TypeError, ValueError):
            tags = []
        if not isinstance(tags, list):
            tags = []
        return {
            "id": row["id"],
            "wing": row["wing"],
            "room": row["room"],
            "title": row["title"],
            "content": row["content"],
            "source": row["source"],
            "tags": tags,
            "content_hash": row["content_hash"],
            "created_ms": int(row["created_ms"]),
            "updated_ms": int(row["updated_ms"]),
        }

    def add_drawer(
        self,
        *,
        content: str,
        title: str = "",
        wing: str = DEFAULT_WING,
        room: str = DEFAULT_ROOM,
        source: str = "",
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise MemoryError("content must be a non-empty string")
        content_bytes = content.encode("utf-8")
        if len(content_bytes) > MAX_DRAWER_BYTES:
            raise MemoryError(
                f"Drawer content exceeds {MAX_DRAWER_BYTES} bytes limit "
                f"(got {len(content_bytes)} bytes)."
            )
        clean_title = str(title or "").strip()[:256]
        clean_wing = _normalize_scope(wing, DEFAULT_WING)
        clean_room = _normalize_scope(room, DEFAULT_ROOM)
        clean_source = str(source or "").strip()[:256]
        clean_tags = _normalize_tags(tags)

        _check_for_secrets(content)
        _check_for_secrets(clean_title)

        content_hash = hashlib.sha256(content_bytes).hexdigest()
        now = _now_ms()
        tags_json = json.dumps(clean_tags, ensure_ascii=False)

        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT * FROM drawers WHERE wing = ? AND room = ? AND content_hash = ? LIMIT 1",
                    (clean_wing, clean_room, content_hash),
                ).fetchone()
                if existing is not None:
                    result = self._row_to_dict(existing)
                    result["deduplicated"] = True
                    return result

                drawer_id = uuid.uuid4().hex[:16]
                conn.execute(
                    """
                    INSERT INTO drawers (
                        id, wing, room, title, content, source,
                        tags_json, content_hash, created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        drawer_id,
                        clean_wing,
                        clean_room,
                        clean_title,
                        content,
                        clean_source,
                        tags_json,
                        content_hash,
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM drawers WHERE id = ?",
                    (drawer_id,),
                ).fetchone()
            finally:
                conn.close()
            assert row is not None
            result = self._row_to_dict(row)
            result["deduplicated"] = False
            return result

    def get_drawer(self, drawer_id: str) -> dict[str, Any] | None:
        cleaned = str(drawer_id or "").strip()
        if not cleaned:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM drawers WHERE id = ?",
                    (cleaned,),
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(row) if row is not None else None

    def _query_recent(
        self,
        conn: sqlite3.Connection,
        *,
        wing: str | None,
        room: str | None,
        limit: int,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if wing:
            clauses.append("wing = ?")
            params.append(wing.strip())
        if room:
            clauses.append("room = ?")
            params.append(room.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return conn.execute(
            f"SELECT * FROM drawers {where} ORDER BY updated_ms DESC LIMIT ?",
            params,
        ).fetchall()

    def _query_fts(
        self,
        conn: sqlite3.Connection,
        match_expr: str,
        *,
        wing: str | None,
        room: str | None,
        limit: int,
    ) -> list[sqlite3.Row]:
        clauses = ["drawers_fts MATCH ?"]
        params: list[Any] = [match_expr]
        if wing:
            clauses.append("d.wing = ?")
            params.append(wing.strip())
        if room:
            clauses.append("d.room = ?")
            params.append(room.strip())
        params.append(limit)
        where = " AND ".join(clauses)
        return conn.execute(
            f"""
            SELECT d.*
            FROM drawers_fts
            JOIN drawers d ON d.rowid = drawers_fts.rowid
            WHERE {where}
            ORDER BY bm25(drawers_fts), d.updated_ms DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    def search_drawers(
        self,
        query: str = "",
        *,
        wing: str | None = None,
        room: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        cleaned_query = str(query or "").strip()
        clean_wing = wing.strip() if isinstance(wing, str) and wing.strip() else None
        clean_room = room.strip() if isinstance(room, str) and room.strip() else None

        with self._lock:
            conn = self._connect()
            try:
                if not cleaned_query:
                    rows = self._query_recent(
                        conn, wing=clean_wing, room=clean_room, limit=safe_limit
                    )
                else:
                    try:
                        rows = self._query_fts(
                            conn,
                            cleaned_query,
                            wing=clean_wing,
                            room=clean_room,
                            limit=safe_limit,
                        )
                    except sqlite3.OperationalError:
                        sanitized = _sanitize_fts_query(cleaned_query)
                        if not sanitized:
                            return []
                        rows = self._query_fts(
                            conn,
                            sanitized,
                            wing=clean_wing,
                            room=clean_room,
                            limit=safe_limit,
                        )
            finally:
                conn.close()
        return [self._row_to_dict(row) for row in rows]

    def list_rooms(self, *, wing: str | None = None) -> list[dict[str, Any]]:
        clean_wing = wing.strip() if isinstance(wing, str) and wing.strip() else None
        with self._lock:
            conn = self._connect()
            try:
                if clean_wing:
                    rows = conn.execute(
                        """
                        SELECT wing, room, COUNT(*) AS count, MAX(updated_ms) AS updated_ms
                        FROM drawers
                        WHERE wing = ?
                        GROUP BY wing, room
                        ORDER BY wing ASC, room ASC
                        """,
                        (clean_wing,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT wing, room, COUNT(*) AS count, MAX(updated_ms) AS updated_ms
                        FROM drawers
                        GROUP BY wing, room
                        ORDER BY wing ASC, room ASC
                        """
                    ).fetchall()
            finally:
                conn.close()
        return [
            {
                "wing": row["wing"],
                "room": row["room"],
                "count": int(row["count"]),
                "updated_ms": int(row["updated_ms"]),
            }
            for row in rows
        ]

    def delete_drawer(self, drawer_id: str) -> bool:
        cleaned = str(drawer_id or "").strip()
        if not cleaned:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM drawers WHERE id = ?", (cleaned,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def status(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS drawer_count,
                        COUNT(DISTINCT wing) AS wing_count,
                        COUNT(DISTINCT wing || '\x1f' || room) AS room_count
                    FROM drawers
                    """
                ).fetchone()
            finally:
                conn.close()
        size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "backend": "sqlite-fts5",
            "db_path": str(self.db_path),
            "journal_mode": self._journal_mode,
            "drawer_count": int(row["drawer_count"]) if row else 0,
            "wing_count": int(row["wing_count"]) if row else 0,
            "room_count": int(row["room_count"]) if row else 0,
            "size_bytes": size_bytes,
            "max_drawer_bytes": MAX_DRAWER_BYTES,
        }
