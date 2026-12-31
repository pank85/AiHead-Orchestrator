"""Cockpit task ledger: jobs AiHead is doing, with lifecycle status.

Tasks live cockpit-side in ``<auth_dir>/tasks.json`` (fs_lock + atomic
replace).  A task is recorded ``running`` when a session is spawned and is
moved to ``done``/``failed``/``cancelled`` by the Core ``finished`` event for
its ``session_address``.  Finished entries older than 7 days are pruned at load.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from herdr_master.cockpit.agent_chat import EXCLUDED_NAMES, _parent_address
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
OPEN_TASK_STATUSES = frozenset({"pending", "queued", "scheduled", "running"})
READY_TERMINAL_STATES = frozenset({"idle", "ready", "waiting", "done", "live"})
NOTIFY_INTERVAL_ENV = "AIHEAD_COCKPIT_TASK_NOTIFY_INTERVAL_S"
DEFAULT_NOTIFY_INTERVAL_S = 60.0
DEFAULT_NOTIFY_COOLDOWN_S = 30 * 60.0
MAX_NOTIFIED_TASKS_PER_MESSAGE = 5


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


def resolve_notify_interval(
    interval_s: float | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Resolve the open-task notifier polling interval in seconds (0 disables it)."""
    if interval_s is not None:
        return max(0.0, float(interval_s))
    env = os.environ if environ is None else environ
    raw = str(env.get(NOTIFY_INTERVAL_ENV, "")).strip()
    if not raw:
        return DEFAULT_NOTIFY_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "cockpit tasks: invalid %s=%r; using default %.1fs",
            NOTIFY_INTERVAL_ENV,
            raw,
            DEFAULT_NOTIFY_INTERVAL_S,
        )
        return DEFAULT_NOTIFY_INTERVAL_S
    return max(0.0, value)


def is_open_task(task: Mapping[str, Any]) -> bool:
    """Return True if ``task`` is an open task that should be surfaced to AiHeads."""
    if not isinstance(task, Mapping):
        return False
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False
    status = str(task.get("status") or "").strip().lower()
    if status not in OPEN_TASK_STATUSES:
        return False
    if status == RUNNING and str(task.get("session_address") or "").strip():
        return False
    return True


def is_live_aihead_terminal(term: Mapping[str, Any]) -> bool:
    """Return True iff ``term`` is a live, idle/ready root AiHead terminal."""
    if not isinstance(term, Mapping):
        return False
    address = str(term.get("address") or "").strip()
    if not address:
        return False
    if term.get("finished") is True or term.get("exit_code") is not None:
        return False
    state = term.get("state")
    if state is not None and str(state).strip().lower() != "live":
        return False

    if _parent_address(term).strip():
        return False
    raw_labels = term.get("labels")
    labels: Mapping[str, Any] = raw_labels if isinstance(raw_labels, Mapping) else {}
    if str(labels.get("aihead.parent") or "").strip():
        return False
    if labels.get("aihead.probe") or labels.get("aihead.harness_op") or labels.get("aihead.view"):
        return False
    role = str(labels.get("aihead.role") or "").strip().lower()
    if role == "harness-ops":
        return False
    if str(labels.get("herdr.role") or "").strip().lower() == "inspector":
        return False
    for text_field in (labels.get("aihead.name"), term.get("name"), term.get("title")):
        if text_field and EXCLUDED_NAMES.search(str(text_field)):
            return False

    name = str(labels.get("aihead.name") or term.get("name") or "").strip().lower()
    is_head = role == "head" or name == "aihead" or name.startswith("aihead-")
    if not is_head:
        return False

    raw_status = term.get("status")
    status_state = raw_status.get("state") if isinstance(raw_status, Mapping) else raw_status
    if status_state is not None and str(status_state).strip():
        if str(status_state).strip().lower() not in READY_TERMINAL_STATES:
            return False
    return True


def format_open_tasks_notification(tasks: list[dict[str, Any]]) -> str:
    """Format a concise open-tasks summary message for an AiHead terminal."""
    lines = [f"[Cockpit Open Tasks] {len(tasks)} open task(s) awaiting attention:"]
    for task in tasks[:MAX_NOTIFIED_TASKS_PER_MESSAGE]:
        task_id = str(task.get("id") or "")[:8]
        status = str(task.get("status") or "pending").strip().lower()
        objective = " ".join(str(task.get("objective") or "(no objective)").split())
        if len(objective) > 120:
            objective = objective[:117] + "..."
        lines.append(f"- [{status}] {task_id}: {objective}")
    remaining = len(tasks) - MAX_NOTIFIED_TASKS_PER_MESSAGE
    if remaining > 0:
        lines.append(f"- (+{remaining} more)")
    lines.append(
        "Inspect with `GET $AIHEAD_COCKPIT_URL/api/tasks` "
        "(header `X-Cockpit-Token: $AIHEAD_COCKPIT_TOKEN`)."
    )
    return "\n".join(lines)


class TaskNotifier:
    """Background runner that notifies live, idle AiHead terminals about open tasks."""

    def __init__(
        self,
        store: TaskStore,
        *,
        bridge_getter: Callable[[], Any],
        services_getter: Callable[[], Any] | None = None,
        interval_s: float | None = None,
        cooldown_s: float = DEFAULT_NOTIFY_COOLDOWN_S,
        clock: Callable[[], float] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self._bridge_getter = bridge_getter
        self._services_getter = services_getter
        self.interval_s = resolve_notify_interval(interval_s, environ=environ)
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock or time.monotonic
        self._notified: dict[tuple[str, str], float] = {}
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None

    def start(self) -> None:
        if self.interval_s <= 0.0:
            return
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("cockpit tasks: notifier tick failed: %s", exc)

    async def _list_tasks(self) -> list[dict[str, Any]]:
        services = self._services_getter() if self._services_getter is not None else None
        if services is not None and hasattr(services, "list_tasks_async"):
            return await services.list_tasks_async(self.store)
        return self.store.list()

    def _prune_notified(self, now: float, active_task_ids: set[str]) -> None:
        if not self._notified:
            return
        stale = [
            key
            for key, sent_at in self._notified.items()
            if key[1] not in active_task_ids or (now - sent_at) >= self.cooldown_s
        ]
        for key in stale:
            self._notified.pop(key, None)

    async def scan_once(self) -> int:
        """Run one scan pass; returns the number of AiHead terminals notified."""
        bridge = self._bridge_getter()
        if (
            bridge is None
            or not hasattr(bridge, "list_terminals")
            or not hasattr(bridge, "send_terminal")
        ):
            return 0

        try:
            all_tasks = await self._list_tasks()
        except Exception as exc:
            logger.debug("cockpit tasks: notifier could not load tasks: %s", exc)
            return 0

        open_tasks = [t for t in all_tasks if is_open_task(t)]
        now = self._clock()
        active_ids = {str(t["id"]) for t in open_tasks}
        self._prune_notified(now, active_ids)
        if not open_tasks:
            return 0

        try:
            listing = await bridge.list_terminals(all_terminals=False)
        except Exception as exc:
            logger.debug("cockpit tasks: notifier could not list terminals: %s", exc)
            return 0

        raw_terminals = (
            listing.get("terminals", [])
            if isinstance(listing, Mapping)
            else (listing if isinstance(listing, list) else [])
        )
        targets = [
            str(term["address"]).strip()
            for term in raw_terminals
            if is_live_aihead_terminal(term)
        ]
        if not targets:
            return 0

        notified_terminals = 0
        for address in targets:
            due_tasks = [
                task
                for task in open_tasks
                if str(task.get("session_address") or "").strip() != address
                and (
                    (address, str(task["id"])) not in self._notified
                    or (now - self._notified[(address, str(task["id"]))]) >= self.cooldown_s
                )
            ]
            if not due_tasks:
                continue
            message = format_open_tasks_notification(due_tasks)
            try:
                await bridge.send_terminal(address, message, force=False)
            except Exception as exc:
                logger.warning(
                    "cockpit tasks: failed to notify %s about %d open task(s): %s",
                    address,
                    len(due_tasks),
                    exc,
                )
                continue
            for task in due_tasks:
                self._notified[(address, str(task["id"]))] = now
            notified_terminals += 1
        return notified_terminals
