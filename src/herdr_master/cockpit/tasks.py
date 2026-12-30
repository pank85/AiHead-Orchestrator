"""Cockpit task ledger: jobs AiHead is doing, with lifecycle status.

Tasks live cockpit-side in ``<auth_dir>/tasks.json`` (fs_lock + atomic
replace).  A task is recorded ``running`` when a session is spawned and is
moved to ``done``/``failed``/``cancelled`` by the Core ``finished`` event for
its ``session_address``.  Finished entries older than 7 days are pruned at load.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from herdr_master.cockpit.crons import terminal_status
from herdr_master.cockpit.fs_lock import file_lock

logger = logging.getLogger(__name__)

TASKS_FILENAME = "tasks.json"
LOCK_FILENAME = "tasks.lock"
PRUNE_MS = 7 * 24 * 3600 * 1000
RUNNING = "running"
PENDING = "pending"
FINISHED = ("done", "failed", "cancelled")
STATUSES = (RUNNING, PENDING, *FINISHED)
ORIGINS = ("ai", "cron", "user", "expert", "manual")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(os.fspath(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_document(path: Path, data: dict[str, Any]) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    payload = (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=os.fspath(directory))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(directory)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def _empty_document() -> dict[str, Any]:
    return {"tasks": [], "revision": 0}


def _read_document(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_document()
    except OSError as exc:
        raise OSError(f"Cannot read task store: {exc}") from exc
    if not raw.strip():
        return _empty_document()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("cockpit tasks: store corrupt (%s); starting empty", exc)
        return _empty_document()
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return _empty_document()
    tasks = [t for t in data["tasks"] if isinstance(t, dict)]
    return {"tasks": tasks, "revision": int(data.get("revision", 0) or 0)}


def _newest_first(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(tasks, key=lambda t: -(t.get("created_ms") or 0))


class TaskStore:
    """JSON task ledger rooted at the cockpit auth directory."""

    def __init__(self, auth_dir: str | Path, *, now_ms: int | None = None) -> None:
        self.directory = Path(auth_dir)
        self.path = self.directory / TASKS_FILENAME
        self.lock_path = self.directory / LOCK_FILENAME
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        self._prune(now_ms if now_ms is not None else _now_ms())

    def _prune(self, now_ms: int) -> int:
        cutoff = now_ms - PRUNE_MS
        removed = 0

        def apply(doc: dict[str, Any]) -> None:
            nonlocal removed
            kept = []
            for task in doc["tasks"]:
                if task.get("status") in FINISHED and (task.get("updated_ms") or 0) < cutoff:
                    removed += 1
                else:
                    kept.append(task)
            doc["tasks"] = kept

        if self.load()["tasks"]:
            self.mutate(apply)
        return removed

    def load(self) -> dict[str, Any]:
        with file_lock(self.lock_path, shared=True):
            return _read_document(self.path)

    def mutate(self, mutator):
        with file_lock(self.lock_path):
            data = _read_document(self.path)
            result = mutator(data)
            data["revision"] = int(data.get("revision", 0)) + 1
            _write_document(self.path, data)
            return result

    def list(self) -> list[dict[str, Any]]:
        return _newest_first(self.load()["tasks"])

    def get(self, task_id: str) -> dict[str, Any] | None:
        for task in self.load()["tasks"]:
            if task.get("id") == task_id:
                return dict(task)
        return None

    def record(
        self,
        objective: Any,
        *,
        session_address: str | None = None,
        origin: str = "manual",
        host: str | None = None,
        status: str | None = None,
        info: str | None = None,
        verdict: str | None = None,
    ) -> dict[str, Any]:
        """Record a task in the ledger (``running`` by default for spawned sessions)."""
        if origin not in ORIGINS:
            origin = "user"
        task_status = status if status in STATUSES else RUNNING
        now = _now_ms()
        info_text = str(info).strip()[:2000] if info is not None else ""
        verdict_text = str(verdict).strip()[:1000] if verdict is not None else ""
        task = {
            "id": uuid.uuid4().hex,
            "objective": str(objective or "")[:500],
            "info": info_text or None,
            "verdict": verdict_text or None,
            "status": task_status,
            "session_address": session_address or None,
            "origin": origin,
            "host": host or "local",
            "created_ms": now,
            "updated_ms": now,
        }

        def apply(doc: dict[str, Any]) -> None:
            doc["tasks"].insert(0, task)
            # cap the ledger so it cannot grow without bound between prunes
            doc["tasks"] = _newest_first(doc["tasks"])[:500]

        self.mutate(apply)
        return task

    def delete(self, task_id: str) -> bool:
        """Remove a task by id. Returns True if removed, False if not found."""
        removed = False

        def apply(doc: dict[str, Any]) -> None:
            nonlocal removed
            before = len(doc["tasks"])
            doc["tasks"] = [t for t in doc["tasks"] if t.get("id") != task_id]
            removed = len(doc["tasks"]) < before

        self.mutate(apply)
        return removed

    def finish(
        self, task_id: str, status: str, *, verdict: str | None = None
    ) -> dict[str, Any] | None:
        if status not in FINISHED:
            raise ValueError(f"status must be one of: {', '.join(FINISHED)}")
        updated: dict[str, Any] | None = None

        def apply(doc: dict[str, Any]) -> None:
            nonlocal updated
            for task in doc["tasks"]:
                if task.get("id") == task_id:
                    task["status"] = status
                    if verdict is not None:
                        task["verdict"] = str(verdict).strip()[:1000] or None
                    task["updated_ms"] = _now_ms()
                    updated = dict(task)

        self.mutate(apply)
        return updated

    def handle_event(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply a Core ``finished`` event to any running task with that address."""
        if not isinstance(event, dict) or event.get("type") != "finished":
            return []
        address = event.get("terminal")
        if not address:
            return []
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        status = terminal_status(data)
        matches = [
            t["id"]
            for t in self.load()["tasks"]
            if t.get("status") == RUNNING and t.get("session_address") == address
        ]
        finished = []
        for task_id in matches:
            result = self.finish(task_id, status)
            if result is not None:
                finished.append(result)
        return finished
