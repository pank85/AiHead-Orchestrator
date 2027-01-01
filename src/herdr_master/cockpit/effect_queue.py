"""Durable per-terminal command/effect queue for outbound ``hc`` actions.

Provides:
- Per-terminal FIFO ordering for normal outbound actions (send, keys, label,
  keep, put, launch, sync, etc.).
- Priority/bypass lane for ``kill``/``stop``/``interrupt``/``remove`` actions so
  a hung provider or SSH call never blocks teardown.
- Timeout guard via ``asyncio.wait_for`` so stuck calls fail cleanly.
- Minimal JSON persistence in ``<state_dir>/effects.json`` with atomic writes
  and ``file_lock`` so stale in-flight effects can be retired on startup/restart.
- Status helper exposing ``pending``/``running``/``done``/``failed``/``retired``
  entries and their recent error messages.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from .fs_lock import file_lock

T = TypeVar("T")

PRIORITY_ACTIONS = frozenset({"kill", "stop", "interrupt", "remove"})
IN_FLIGHT_STATUSES = frozenset({"pending", "running"})
VALID_STATUSES = frozenset({"pending", "running", "done", "failed", "retired"})
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_HISTORY = 200


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EffectQueue:
    """Durable per-terminal ordered queue for outbound ``hc`` actions."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        *,
        default_timeout: float = DEFAULT_TIMEOUT,
        max_history: int = DEFAULT_MAX_HISTORY,
        retire_on_init: bool = True,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.state_path = (
            self.state_dir / "effects.json" if self.state_dir is not None else None
        )
        self.lock_path = (
            self.state_dir / "effects.json.lock" if self.state_dir is not None else None
        )
        self.default_timeout = default_timeout
        self.max_history = max_history
        self._terminal_locks: dict[str, asyncio.Lock] = {}
        self._persist_lock: asyncio.Lock | None = None
        self._effects: list[dict[str, Any]] = []
        self._load()
        if retire_on_init:
            self.retire_stale_effects()

    def _get_persist_lock(self) -> asyncio.Lock:
        if self._persist_lock is None:
            self._persist_lock = asyncio.Lock()
        return self._persist_lock

    def _get_lock(self, terminal: str) -> asyncio.Lock:
        lock = self._terminal_locks.get(terminal)
        if lock is None:
            lock = asyncio.Lock()
            self._terminal_locks[terminal] = lock
        return lock

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            self._effects = []
            return
        with file_lock(self.lock_path, shared=True):
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._effects = []
                return
        if isinstance(raw, dict) and isinstance(raw.get("effects"), list):
            self._effects = [e for e in raw["effects"] if isinstance(e, dict)]
        elif isinstance(raw, list):
            self._effects = [e for e in raw if isinstance(e, dict)]
        else:
            self._effects = []

    def _persist_snapshot(self, snapshot: list[dict[str, Any]]) -> None:
        if self.state_path is None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"effects": snapshot}, indent=2, sort_keys=True)
        with file_lock(self.lock_path):
            fd, tmp_name = tempfile.mkstemp(
                prefix=".effects-", suffix=".tmp", dir=os.fspath(self.state_dir)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, self.state_path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def _persist(self) -> None:
        if self.state_path is None:
            return
        # Keep only the most recent max_history entries.
        if len(self._effects) > self.max_history:
            self._effects = self._effects[-self.max_history :]
        snapshot = [dict(e) for e in self._effects]
        self._persist_snapshot(snapshot)

    async def _persist_async(self) -> None:
        if self.state_path is None:
            return
        async with self._get_persist_lock():
            if len(self._effects) > self.max_history:
                self._effects = self._effects[-self.max_history :]
            snapshot = [dict(e) for e in self._effects]
            await asyncio.to_thread(self._persist_snapshot, snapshot)

    def _record(
        self,
        terminal: str,
        action: str,
        *,
        priority: bool,
        timeout: float | None,
        persist: bool = True,
    ) -> dict[str, Any]:
        now = _now_iso()
        entry: dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "terminal": str(terminal),
            "action": str(action),
            "status": "pending",
            "priority": bool(priority),
            "timeout": timeout,
            "error": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
        }
        self._effects.append(entry)
        if persist:
            self._persist()
        return entry

    def _update(
        self,
        entry: dict[str, Any],
        *,
        status: str,
        error: str | None = None,
        persist: bool = True,
    ) -> None:
        now = _now_iso()
        entry["status"] = status
        entry["updated_at"] = now
        if status == "running" and entry.get("started_at") is None:
            entry["started_at"] = now
        if status in {"done", "failed", "retired"}:
            entry["finished_at"] = now
        if error is not None:
            entry["error"] = error
        if persist:
            self._persist()

    def retire_stale_effects(self, reason: str = "retired on startup/restart") -> int:
        """Mark any leftover ``pending``/``running`` effects as ``retired``."""
        retired = 0
        now = _now_iso()
        for entry in self._effects:
            if entry.get("status") in IN_FLIGHT_STATUSES:
                entry["status"] = "retired"
                entry["error"] = entry.get("error") or reason
                entry["updated_at"] = now
                entry["finished_at"] = now
                retired += 1
        if retired:
            self._persist()
        return retired

    async def run(
        self,
        terminal: str,
        action: str,
        coro_factory: Callable[[], Awaitable[T]],
        *,
        priority: bool | None = None,
        timeout: float | None = None,
    ) -> T:
        """Execute an outbound ``hc`` action with ordering, timeout, and persistence.

        - Normal actions acquire the per-terminal ``asyncio.Lock`` so effects for
          the same terminal run strictly in FIFO order.
        - Priority actions (``kill``, ``stop``, ``interrupt``, ``remove``, or
          ``priority=True``) bypass the lock so teardown is never blocked by a
          hung command.
        """
        norm_action = str(action).strip().lower()
        is_priority = (norm_action in PRIORITY_ACTIONS) if priority is None else bool(priority)
        eff_timeout = self.default_timeout if timeout is None else timeout
        entry = self._record(
            terminal,
            action,
            priority=is_priority,
            timeout=eff_timeout,
            persist=False,
        )
        await self._persist_async()

        async def _execute() -> T:
            self._update(entry, status="running", persist=False)
            await self._persist_async()
            try:
                if eff_timeout is not None and eff_timeout > 0:
                    result = await asyncio.wait_for(coro_factory(), timeout=eff_timeout)
                else:
                    result = await coro_factory()
            except asyncio.TimeoutError:
                self._update(
                    entry,
                    status="failed",
                    error=f"timeout after {eff_timeout}s",
                    persist=False,
                )
                await self._persist_async()
                raise
            except asyncio.CancelledError:
                self._update(entry, status="failed", error="cancelled", persist=False)
                await self._persist_async()
                raise
            except Exception as exc:
                self._update(
                    entry,
                    status="failed",
                    error=str(exc) or exc.__class__.__name__,
                    persist=False,
                )
                await self._persist_async()
                raise
            self._update(entry, status="done", persist=False)
            await self._persist_async()
            return result

        if is_priority:
            return await _execute()
        async with self._get_lock(str(terminal)):
            return await _execute()

    def get_effect(self, effect_id: str) -> dict[str, Any] | None:
        """Return a copy of the effect record with ``effect_id``, or ``None``."""
        for entry in self._effects:
            if entry.get("id") == effect_id:
                return dict(entry)
        return None

    def status(
        self,
        terminal: str | None = None,
        *,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return summary counts and recent effects (optionally for one terminal)."""
        items = self._effects
        if terminal is not None:
            t_str = str(terminal)
            items = [e for e in items if e.get("terminal") == t_str]
        counts = {s: 0 for s in sorted(VALID_STATUSES)}
        last_error: str | None = None
        for entry in items:
            st = entry.get("status")
            if st in counts:
                counts[st] += 1
            if entry.get("error"):
                last_error = str(entry["error"])
        recent = [dict(e) for e in items[-limit:]] if limit > 0 else []
        return {
            "terminal": terminal,
            "counts": counts,
            "last_error": last_error,
            "effects": recent,
        }
