"""Cockpit cron jobs: AI-created scheduled prompts and commands.

Crons live cockpit-side in ``<auth_dir>/crons.json`` (same fs_lock + atomic
replace pattern as the reminders ledger).  hc hosts only execute the jobs.

Volatile mode (``AIHEAD_COCKPIT_CRONS_VOLATILE=1``, set by the desktop sidecar)
discards stored crons at startup so they live only while the cockpit is open.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from herdr_master.cockpit.fs_lock import file_lock

logger = logging.getLogger(__name__)

CRON_FILENAME = "crons.json"
LOCK_FILENAME = "crons.lock"
VOLATILE_ENV = "AIHEAD_COCKPIT_CRONS_VOLATILE"
SCAN_SECONDS = 30.0
DEFAULT_TIMEOUT_S = 1800
KINDS = ("prompt", "command")
SOURCES = ("ai", "user")
CRON_LABEL = "aihead.cron"

CronExecutor = Callable[[dict[str, Any]], Awaitable[str]]


class CronError(ValueError):
    """Invalid cron payload or unknown cron id (maps to HTTP 400/404)."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _now_ms() -> int:
    return int(time.time() * 1000)


def validate_schedule(expr: Any) -> str:
    """Validate a 5-field cron expression; return the trimmed string."""
    from croniter import croniter

    if not isinstance(expr, str) or not expr.strip():
        raise CronError("schedule is required")
    cleaned = " ".join(expr.split())
    if cleaned.startswith("@"):
        raise CronError("schedule must be a 5-field cron expression (min hour dom month dow)")
    if len(cleaned.split(" ")) != 5:
        raise CronError("schedule must have exactly 5 fields (min hour dom month dow)")
    try:
        croniter(cleaned)
    except Exception as exc:  # croniter raises CroniterBadCronError / ValueError
        raise CronError(f"Invalid cron schedule: {exc}") from exc
    return cleaned


def _optional_str(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise CronError(f"{key} must be a string")
    return value.strip()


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
    return {"crons": [], "revision": 0}


def _read_document(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_document()
    except OSError as exc:
        raise CronError(f"Cannot read cron store: {exc}", status_code=500) from exc
    if not raw.strip():
        return _empty_document()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CronError(f"Cron store is corrupt: {exc}", status_code=500) from exc
    if not isinstance(data, dict) or not isinstance(data.get("crons"), list):
        raise CronError("Cron store is corrupt", status_code=500)
    crons = [c for c in data["crons"] if isinstance(c, dict) and isinstance(c.get("id"), str)]
    return {"crons": crons, "revision": int(data.get("revision", 0) or 0)}


def normalize_cron(
    data: dict[str, Any], *, existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Validate a create (``existing=None``) or patch payload and return the cron record."""
    if not isinstance(data, dict):
        raise CronError("Payload must be an object")
    allowed = {
        "name", "schedule", "kind", "prompt", "line", "enabled", "on", "cwd",
        "harness", "model", "effort", "timeout_s", "source",
    }
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise CronError(f"Unknown cron field(s): {', '.join(unknown)}")
    base = dict(existing or {})
    merged = {**base, **data}

    kind = merged.get("kind", "prompt")
    if kind not in KINDS:
        raise CronError(f"kind must be one of: {', '.join(KINDS)}")
    prompt = _optional_str(merged, "prompt")
    line = _optional_str(merged, "line")
    if kind == "prompt" and not prompt:
        raise CronError("prompt is required for kind=prompt")
    if kind == "command" and not line:
        raise CronError("line is required for kind=command")
    schedule = validate_schedule(merged.get("schedule"))
    enabled = merged.get("enabled", True)
    if not isinstance(enabled, bool):
        raise CronError("enabled must be a boolean")
    timeout_s = merged.get("timeout_s", DEFAULT_TIMEOUT_S)
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, int)
        or not 1 <= timeout_s <= 7 * 86400
    ):
        raise CronError("timeout_s must be an integer between 1 and 604800")
    source = merged.get("source", "user")
    if source not in SOURCES:
        raise CronError(f"source must be one of: {', '.join(SOURCES)}")
    name = _optional_str(merged, "name") or (prompt or line or "")[:60]
    on = _optional_str(merged, "on")
    host = on or "local"
    cron: dict[str, Any] = {
        "id": base.get("id") or uuid.uuid4().hex,
        "name": name,
        "schedule": schedule,
        "kind": kind,
        "enabled": enabled,
        "on": host,
        "cwd": _optional_str(merged, "cwd"),
        "harness": _optional_str(merged, "harness"),
        "model": _optional_str(merged, "model"),
        "effort": _optional_str(merged, "effort"),
        "timeout_s": timeout_s,
        "source": source,
        "created_ms": base.get("created_ms") or _now_ms(),
        "last_run_ms": base.get("last_run_ms"),
        "last_status": base.get("last_status"),
        "run_count": int(base.get("run_count") or 0),
    }
    if kind == "prompt":
        cron["prompt"] = prompt
    else:
        cron["line"] = line
    return cron


def is_volatile_mode() -> bool:
    return os.environ.get(VOLATILE_ENV, "").strip() == "1"


class CronStore:
    """JSON cron ledger rooted at the cockpit auth directory."""

    def __init__(self, auth_dir: str | Path, *, volatile: bool | None = None) -> None:
        self.directory = Path(auth_dir)
        self.path = self.directory / CRON_FILENAME
        self.lock_path = self.directory / LOCK_FILENAME
        self.volatile = is_volatile_mode() if volatile is None else bool(volatile)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        if self.volatile:
            discarded = len(self.load()["crons"])
            if discarded:
                logger.warning(
                    "cockpit crons: volatile mode (%s=1), discarding %d stored cron(s)",
                    VOLATILE_ENV, discarded,
                )
                self.mutate(lambda data: data.update(crons=[]))

    def load(self) -> dict[str, Any]:
        with file_lock(self.lock_path, shared=True):
            return _read_document(self.path)

    def list(self) -> list[dict[str, Any]]:
        return list(self.load()["crons"])

    def get(self, cron_id: str) -> dict[str, Any] | None:
        if not isinstance(cron_id, str):
            return None
        for cron in self.list():
            if cron.get("id") == cron_id:
                return cron
        return None

    def mutate(self, mutator: Callable[[dict[str, Any]], Any]) -> Any:
        with file_lock(self.lock_path):
            data = _read_document(self.path)
            result = mutator(data)
            data["revision"] = int(data.get("revision", 0)) + 1
            _write_document(self.path, data)
            return result

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        cron = normalize_cron(data)
        self.mutate(lambda doc: doc["crons"].append(cron))
        return cron

    def update(self, cron_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        existing = self.get(cron_id)
        if existing is None:
            raise CronError("Cron not found", status_code=404, code="not_found")
        updated = normalize_cron(patch, existing=existing)

        def apply(doc: dict[str, Any]) -> None:
            doc["crons"] = [updated if c.get("id") == cron_id else c for c in doc["crons"]]

        self.mutate(apply)
        return updated

    def delete(self, cron_id: str) -> bool:
        found = False

        def apply(doc: dict[str, Any]) -> None:
            nonlocal found
            kept = []
            for cron in doc["crons"]:
                if cron.get("id") == cron_id:
                    found = True
                else:
                    kept.append(cron)
            doc["crons"] = kept

        self.mutate(apply)
        return found

    def mark_run(self, cron_id: str, status: str) -> None:
        def apply(doc: dict[str, Any]) -> None:
            for cron in doc["crons"]:
                if cron.get("id") == cron_id:
                    cron["last_run_ms"] = _now_ms()
                    cron["last_status"] = status
                    cron["run_count"] = int(cron.get("run_count") or 0) + (
                        1 if status == "running" else 0
                    )

        self.mutate(apply)


class CronScheduler:
    """Asyncio scan loop that fires due crons (match-fire; missed fires skipped)."""

    def __init__(
        self,
        store: CronStore,
        execute: CronExecutor,
        *,
        tick: float = SCAN_SECONDS,
        clock: Callable[[], datetime] | None = None,
        grace: float | None = None,
    ) -> None:
        from croniter import croniter

        self._croniter = croniter
        self.store = store
        self._execute = execute
        self.tick = float(tick)
        self.grace = float(grace if grace is not None else max(tick * 3, 90.0))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.live: dict[str, str] = {}
        self._last_tick: datetime | None = None
        self._task: asyncio.Task | None = None
        self.fired: list[tuple[str, str]] = []

    @property
    def running(self) -> bool:
        return self._task is not None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let one bad tick kill the loop
                logger.warning("cockpit crons: scan failed: %s", exc)
            await asyncio.sleep(self.tick)

    def due(self, cron: dict[str, Any], start: datetime, now: datetime) -> datetime | None:
        """Return the most recent fire time in (start, now] for ``cron``, or None."""
        try:
            it = self._croniter(cron["schedule"], start)
            latest = None
            for fire_at in it.all_next():
                if isinstance(fire_at, (int, float)):  # some croniter builds yield epoch floats
                    fire_at = datetime.fromtimestamp(fire_at, tz=timezone.utc)
                elif fire_at.tzinfo is None:
                    fire_at = fire_at.replace(tzinfo=timezone.utc)
                if fire_at > now:
                    break
                latest = fire_at
            return latest
        except Exception as exc:
            logger.warning(
                "cockpit crons: bad schedule %r for %s: %s",
                cron.get("schedule"), cron.get("id"), exc,
            )
            return None

    async def scan(self) -> list[str]:
        """One tick: fire due crons, skipping missed (>grace late) and still-live ones."""
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        start = self._last_tick or now
        self._last_tick = now
        fired: list[str] = []
        for cron in self.store.list():
            if not cron.get("enabled", True):
                continue
            fire_at = self.due(cron, start, now)
            if fire_at is None:
                continue
            late = (now - fire_at).total_seconds()
            if late > self.grace:
                logger.info(
                    "cockpit crons: missed fire %s (%s) at %s; skipping (no catch-up)",
                    cron.get("name"), cron.get("schedule"), fire_at.isoformat(),
                )
                continue
            if (await self.fire(cron)) is not None:
                fired.append(cron["id"])
        return fired

    def is_live(self, cron_id: str) -> bool:
        return cron_id in self.live

    async def fire(self, cron: dict[str, Any]) -> str | None:
        """Run a cron now; returns the session address ('' if none), or None if
        the previous run is still live (logged, skipped)."""
        cron_id = cron["id"]
        if cron_id in self.live:
            logger.info(
                "cockpit crons: %s (%s) previous run %s still live; skipping",
                cron.get("name"), cron_id, self.live[cron_id],
            )
            return None
        self.store.mark_run(cron_id, "running")
        # Reserve the slot BEFORE awaiting the launch so the event consumer can
        # never observe a run that is not registered (a fast-exiting terminal
        # emits ``finished`` before ``_execute`` returns).  The address is bound
        # once known; ``finish()`` releases the slot either way.
        self.live[cron_id] = ""
        try:
            address = await self._execute(cron)
        except Exception as exc:
            self.live.pop(cron_id, None)
            self.store.mark_run(cron_id, "failed")
            logger.warning("cockpit crons: launch failed for %s: %s", cron_id, exc)
            raise
        address = str(address or "") or None
        if cron_id not in self.live:
            pass  # already completed by the post-launch reconcile (fast exit)
        elif address:
            self.live[cron_id] = address
        else:
            self.live.pop(cron_id, None)
            self.store.mark_run(cron_id, "done")
        self.fired.append((cron_id, address or ""))
        logger.info("cockpit crons: fired %s (%s) -> %s", cron.get("name"), cron_id, address)
        return address or ""

    def handle_event(self, event: dict[str, Any]) -> str | None:
        """Release a cron whose terminal finished; returns the cron id or None."""
        if not isinstance(event, dict) or event.get("type") != "finished":
            return None
        address = event.get("terminal")
        for cron_id, live_address in list(self.live.items()):
            if live_address != address:
                continue
            return self.finish(cron_id, terminal_status(_event_data(event)))
        return None

    def finish(self, cron_id: str, status: str) -> str | None:
        """Release a live run and record its terminal ``status``.

        Used by ``handle_event`` and by the post-launch reconcile for a
        ``finished`` event that raced past registration.  Returns the cron id,
        or None if it is not live.
        """
        if cron_id not in self.live:
            return None
        del self.live[cron_id]
        try:
            self.store.mark_run(cron_id, status)
        except Exception as exc:  # pragma: no cover
            logger.warning("cockpit crons: cannot record status for %s: %s", cron_id, exc)
        return cron_id


def _event_data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def terminal_status(data: dict[str, Any]) -> str:
    """Map a Core ``finished`` event payload to done/failed/cancelled."""
    reason = data.get("reason")
    exit_code = data.get("exit_code")
    if reason == "killed" or data.get("signal") not in (None, 0):
        return "cancelled"
    if exit_code in (None, 0):
        return "done"
    return "failed"
