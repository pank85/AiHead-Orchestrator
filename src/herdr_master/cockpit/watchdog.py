"""Cockpit-side Session Health Watchdog & Smart Wakeup.

Monitors live AI sessions on a bounded cadence (default 30s, configured via
``AIHEAD_COCKPIT_WATCHDOG_INTERVAL_S``, ``0`` disables) and reacts to live Core
``status`` / ``finished`` events forwarded from ``CockpitServer._jobs_loop()``.

State model (per ``session_key = f"{address}:{created_ms}"``):
- ``working``: turn, status timestamp, or normalized screen hash advancing.
- ``blocked``: OSC 7501 ``status.state == "blocked"`` or screen permission/auth/
  question heuristic (15s debounce).
- ``stalled``: expected to progress but unchanged past threshold (never when
  waiting on live children).
- ``idle_finished``: cleanly ``done`` / ``idle`` / ``ready`` (never woken).

Safety invariants:
- Always ``bridge.send_terminal(addr, text, force=False)`` (never ``force=True``,
  never ``terminal.keys``, never auto-approves permissions).
- Mandatory pre-flight ``get_terminal`` + ``read_terminal(..., lines=30)`` before
  any root stall nudge.
- Episode-level deduplication persisted in ``<auth_dir>/watchdog_state.json``
  (atomic replace + ``file_lock``, capped at 500 entries).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from herdr_master.cockpit.agent_chat import (
    EXCLUDED_NAMES,
    HARNESS_NAMES,
    SHELL_NAMES,
    _executable_basename,
    _parent_address,
)
from herdr_master.cockpit.fs_lock import file_lock

logger = logging.getLogger(__name__)

WATCHDOG_STATE_FILENAME = "watchdog_state.json"
WATCHDOG_LOCK_FILENAME = "watchdog_state.lock"
MAX_PERSISTED_SESSIONS = 500

WATCHDOG_INTERVAL_ENV = "AIHEAD_COCKPIT_WATCHDOG_INTERVAL_S"
DEFAULT_WATCHDOG_INTERVAL_S = 30.0
WATCHDOG_NUDGE_TEXT_ENV = "AIHEAD_COCKPIT_WATCHDOG_NUDGE_TEXT"
DEFAULT_NUDGE_TEXT = "go"

BLOCKED_HEURISTIC_GRACE_S = 15.0
CHILD_IDLE_STALL_S = 180.0
STALL_WORKING_S = 300.0
STALL_STARTUP_S = 120.0
STARTUP_GRACE_S = 30.0

IDLE_STATUS_STATES = frozenset({"done", "idle", "ready", "waiting"})
TERMINAL_TASK_STATUSES = frozenset({"done", "failed", "cancelled"})
_HARNESS_ROLE_SIGNALS = frozenset({"head", "worker", "expert"})

# ANSI escape sequences (CSI, OSC, and 2-byte ESC sequences)
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
)
# Braille / Unicode spinner glyphs and standalone ASCII spinner frames
_SPINNER_UNICODE_RE = re.compile(r"[\u2800-\u28ff◐◓◑◒◴◷◶◵✶✸✹✺✻✼✽✾✿❀❁❂❃❇✳✴✢✣✤✥✦✧●○◉◎◌◍◔◕]")
_STANDALONE_ASCII_SPINNER_RE = re.compile(r"^\s*[|/\\-]\s*$")
# Elapsed-time counters (e.g. 12s, 12.3s, 2m 15s, 1h 2m 3s, 00:42, (1m 05s))
_ELAPSED_TIME_RE = re.compile(
    r"(?i)"
    r"\(\s*\d+(?:\.\d+)?\s*[smh](?:\s+\d+(?:\.\d+)?\s*[smh])*\s*\)"
    r"|\b\d+h\s*\d+m(?:\s*\d+s)?\b"
    r"|\b\d+m\s*\d+s\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
    r"|\b\d+(?:\.\d+)?s\b"
)

# Screen heuristics for permission / auth / confirmation prompts (checked on last 15 lines)
_PERMISSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "permission",
        re.compile(
            r"(?i)\b(?:allow|approve|confirm|permit|grant)\b.*"
            r"\b(?:tool|command|action|execution|edit|write|run|once|always|session)\b"
        ),
    ),
    (
        "permission",
        re.compile(
            r"(?i)\b(?:permission required|requires?\s+(?:approval|confirmation|permission)|"
            r"waiting for (?:user|confirmation|approval|permission))\b"
        ),
    ),
    (
        "auth",
        re.compile(
            r"(?i)\b(?:login required|sign in to|authenticate|device code|oauth|"
            r"enter (?:your )?(?:api key|token|password|passphrase|code))\b"
        ),
    ),
    (
        "question",
        re.compile(
            r"(?i)(?:\[(?:y/n|yes/no)\]|\((?:y/n|yes/no)\)|"
            r"\b(?:do you want to|would you like to|shall i proceed|proceed\?|continue\?)\b)"
        ),
    ),
)

_REPORT_MARKER_RE = re.compile(r"\bREPORT\s*:")


def resolve_watchdog_interval(
    interval_s: float | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Resolve the watchdog polling interval in seconds (0 disables it)."""
    if interval_s is not None:
        return max(0.0, float(interval_s))
    env = os.environ if environ is None else environ
    raw = str(env.get(WATCHDOG_INTERVAL_ENV, "")).strip()
    if not raw:
        return DEFAULT_WATCHDOG_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "cockpit watchdog: invalid %s=%r; using default %.1fs",
            WATCHDOG_INTERVAL_ENV,
            raw,
            DEFAULT_WATCHDOG_INTERVAL_S,
        )
        return DEFAULT_WATCHDOG_INTERVAL_S
    return max(0.0, value)


def resolve_nudge_text(
    nudge_text: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the bounded root-stall nudge text (default ``go``)."""
    if nudge_text is not None:
        cleaned = str(nudge_text).strip()
        return cleaned or DEFAULT_NUDGE_TEXT
    env = os.environ if environ is None else environ
    cleaned = str(env.get(WATCHDOG_NUDGE_TEXT_ENV, "")).strip()
    return cleaned or DEFAULT_NUDGE_TEXT


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences and normalize line endings."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    return _ANSI_RE.sub("", cleaned)


def normalize_screen_lines(text: str, *, max_lines: int = 40) -> list[str]:
    """Strip ANSI, spinner glyphs, and elapsed-time counters; return last ``max_lines`` non-empty lines."""
    plain = strip_ansi(text)
    normalized: list[str] = []
    for raw_line in plain.split("\n"):
        if _STANDALONE_ASCII_SPINNER_RE.match(raw_line):
            continue
        line = _SPINNER_UNICODE_RE.sub("", raw_line)
        line = _ELAPSED_TIME_RE.sub("", line)
        line = " ".join(line.split())
        if line:
            normalized.append(line)
    if max_lines > 0 and len(normalized) > max_lines:
        return normalized[-max_lines:]
    return normalized


def compute_screen_hash(text: str) -> str:
    """SHA-256 hex digest of the last 40 normalized non-empty lines."""
    lines = normalize_screen_lines(text, max_lines=40)
    payload = "\n".join(lines).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def detect_blocked_prompt(text: str) -> tuple[str, str] | None:
    """Inspect the last 15 non-empty lines for permission/auth/question prompts.

    Returns ``(kind, matched_line)`` or ``None``.
    """
    plain = strip_ansi(text)
    lines = [line.strip() for line in plain.split("\n") if line.strip()]
    tail = lines[-15:]
    for line in reversed(tail):
        for kind, pattern in _PERMISSION_PATTERNS:
            if pattern.search(line):
                return kind, line[:160]
    return None


def screen_shows_child_report(text: str, parent_addr: str) -> bool:
    """Return True if screen text shows a ``REPORT:`` or ``hc send <parent>``."""
    if not text:
        return False
    plain = strip_ansi(text)
    if _REPORT_MARKER_RE.search(plain):
        return True
    if parent_addr:
        if re.search(rf"\bhc\s+send\s+{re.escape(parent_addr)}\b", plain):
            return True
    return False


def _unwrap_terminal_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    nested = payload.get("terminal")
    if isinstance(nested, Mapping):
        return dict(nested)
    return dict(payload)


def _extract_screen_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        for key in ("text", "output", "content", "screen"):
            val = payload.get(key)
            if isinstance(val, str):
                return val
    return ""


def _extract_event_address(event: Mapping[str, Any]) -> str:
    term = event.get("terminal")
    if isinstance(term, str) and term.strip():
        return term.strip()
    if isinstance(term, Mapping):
        addr = term.get("address")
        if isinstance(addr, str) and addr.strip():
            return addr.strip()
    addr = event.get("address")
    if isinstance(addr, str) and addr.strip():
        return addr.strip()
    data = event.get("data")
    if isinstance(data, Mapping):
        for key in ("address", "terminal"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _is_live_terminal(term: Mapping[str, Any]) -> bool:
    if not isinstance(term, Mapping):
        return False
    if not str(term.get("address") or "").strip():
        return False
    if term.get("finished") is True or term.get("exit_code") is not None:
        return False
    state = term.get("state")
    if state is not None and str(state).strip().lower() != "live":
        return False
    return True


def _terminal_parent(term: Mapping[str, Any]) -> str:
    parent = _parent_address(term).strip()
    if parent:
        return parent
    labels = term.get("labels")
    if isinstance(labels, Mapping):
        return str(labels.get("aihead.parent") or "").strip()
    return ""


def _terminal_display_name(term: Mapping[str, Any]) -> str:
    labels = term.get("labels")
    if isinstance(labels, Mapping):
        name = str(labels.get("aihead.name") or "").strip()
        if name:
            return name
    name = str(term.get("name") or "").strip()
    if name:
        return name
    return str(term.get("address") or "").strip()


def _terminal_session_key(term: Mapping[str, Any]) -> str:
    addr = str(term.get("address") or "").strip()
    created_ms = term.get("created_ms")
    if created_ms is None:
        created_ms = 0
    return f"{addr}:{created_ms}"


def _extract_status_fields(
    term: Mapping[str, Any],
    reactive_status: Mapping[str, Any] | None = None,
) -> tuple[str, str, str, int, float]:
    """Return ``(state, kind, message, turn, status_ms)`` merging terminal + reactive status."""
    raw = term.get("status")
    status: dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {}
    if isinstance(reactive_status, Mapping):
        r_ms = float(
            reactive_status.get("updated_ms")
            or reactive_status.get("status_ms")
            or reactive_status.get("ms")
            or 0
        )
        t_ms = float(
            status.get("updated_ms") or status.get("status_ms") or status.get("ms") or 0
        )
        if not status or r_ms >= t_ms:
            status.update({k: v for k, v in reactive_status.items() if v is not None})

    state = str(status.get("state") or "").strip().lower()
    kind = str(status.get("kind") or "").strip().lower()
    msg = str(status.get("message") or status.get("msg") or "").strip()
    raw_turn = status.get("turn", term.get("turn"))
    try:
        turn = int(raw_turn) if raw_turn is not None else 0
    except (TypeError, ValueError):
        turn = 0
    raw_ms = status.get("updated_ms") or status.get("status_ms") or status.get("ms") or 0
    try:
        status_ms = float(raw_ms)
    except (TypeError, ValueError):
        status_ms = 0.0
    return state, kind, msg, turn, status_ms


def is_monitored_session(term: Mapping[str, Any]) -> bool:
    """Return True iff ``term`` is a live AI session monitored by SessionWatchdog."""
    if not _is_live_terminal(term):
        return False

    raw_labels = term.get("labels")
    labels: Mapping[str, Any] = raw_labels if isinstance(raw_labels, Mapping) else {}

    if labels.get("aihead.probe"):
        return False
    role = str(labels.get("aihead.role") or "").strip().lower()
    if role == "harness-ops" or labels.get("aihead.harness_op"):
        return False
    if str(labels.get("herdr.role") or "").strip().lower() == "inspector":
        return False
    if labels.get("aihead.view"):
        return False

    for text_field in (labels.get("aihead.name"), term.get("name"), term.get("title")):
        if text_field and EXCLUDED_NAMES.search(str(text_field)):
            return False

    harness_label = str(labels.get("aihead.harness") or "").strip()
    herdr_kind = _executable_basename(labels.get("herdr.kind"))
    agent_name = _executable_basename(term.get("agent"))
    has_harness_signal = bool(
        harness_label
        or herdr_kind in (HARNESS_NAMES | {"antigravity"})
        or agent_name in (HARNESS_NAMES | {"antigravity"})
        or role in _HARNESS_ROLE_SIGNALS
    )

    foreground = term.get("foreground")
    if isinstance(foreground, Mapping):
        fg_name = _executable_basename(foreground.get("name"))
        if fg_name in SHELL_NAMES and not has_harness_signal:
            return False

    argv = term.get("argv")
    if isinstance(argv, (list, tuple)) and argv:
        argv0 = _executable_basename(argv[0])
        if argv0 in SHELL_NAMES and not has_harness_signal:
            return False

    line = term.get("line")
    if isinstance(line, str) and line.strip() and not has_harness_signal:
        first_token = line.strip().split(None, 1)[0]
        if _executable_basename(first_token) in SHELL_NAMES:
            return False

    return True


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


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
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


def _empty_state_doc() -> dict[str, Any]:
    return {"sessions": {}, "revision": 0}


def _read_state_doc(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_state_doc()
    except OSError as exc:
        logger.warning("cockpit watchdog: cannot read %s (%s)", path, exc)
        return _empty_state_doc()
    if not raw.strip():
        return _empty_state_doc()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("cockpit watchdog: store corrupt (%s); starting empty", exc)
        return _empty_state_doc()
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        return _empty_state_doc()
    sessions = {
        str(k): dict(v)
        for k, v in data["sessions"].items()
        if isinstance(k, str) and isinstance(v, dict)
    }
    return {"sessions": sessions, "revision": int(data.get("revision", 0) or 0)}


def _cap_sessions(sessions: dict[str, dict[str, Any]], cap: int = MAX_PERSISTED_SESSIONS) -> dict[str, dict[str, Any]]:
    if len(sessions) <= cap:
        return sessions
    ordered = sorted(
        sessions.items(),
        key=lambda item: float(item[1].get("last_progress_ts") or 0.0),
        reverse=True,
    )
    return dict(ordered[:cap])


class WatchdogStateStore:
    """Persistent watchdog dedup/progress store rooted at ``<auth_dir>/watchdog_state.json``."""

    def __init__(
        self,
        auth_dir: str | Path,
        *,
        max_entries: int = MAX_PERSISTED_SESSIONS,
    ) -> None:
        self.directory = Path(auth_dir)
        self.path = self.directory / WATCHDOG_STATE_FILENAME
        self.lock_path = self.directory / WATCHDOG_LOCK_FILENAME
        self.max_entries = max(1, int(max_entries))
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass

    def load(self) -> dict[str, dict[str, Any]]:
        with file_lock(self.lock_path, shared=True):
            return dict(_read_state_doc(self.path)["sessions"])

    def _mutate(self, fn: Callable[[dict[str, dict[str, Any]]], Any]) -> Any:
        with file_lock(self.lock_path):
            doc = _read_state_doc(self.path)
            sessions = doc["sessions"]
            result = fn(sessions)
            doc["sessions"] = _cap_sessions(sessions, self.max_entries)
            doc["revision"] = int(doc.get("revision", 0)) + 1
            _write_json_atomic(self.path, doc)
            return result

    def upsert(self, session_key: str, entry: Mapping[str, Any]) -> None:
        def apply(sessions: dict[str, dict[str, Any]]) -> None:
            sessions[session_key] = {
                "acted_episode_id": entry.get("acted_episode_id"),
                "last_progress_ts": float(entry.get("last_progress_ts") or 0.0),
                "last_turn": int(entry.get("last_turn") or 0),
                "last_screen_hash": str(entry.get("last_screen_hash") or ""),
            }

        self._mutate(apply)

    def save_many(
        self,
        updates: Mapping[str, Mapping[str, Any]],
        *,
        prune_to_keys: set[str] | None = None,
    ) -> None:
        def apply(sessions: dict[str, dict[str, Any]]) -> None:
            if prune_to_keys is not None:
                for key in list(sessions.keys()):
                    if key not in prune_to_keys:
                        sessions.pop(key, None)
            for key, entry in updates.items():
                sessions[key] = {
                    "acted_episode_id": entry.get("acted_episode_id"),
                    "last_progress_ts": float(entry.get("last_progress_ts") or 0.0),
                    "last_turn": int(entry.get("last_turn") or 0),
                    "last_screen_hash": str(entry.get("last_screen_hash") or ""),
                }

        self._mutate(apply)

    def remove_by_address(self, address: str) -> int:
        prefix = f"{address}:"

        def apply(sessions: dict[str, dict[str, Any]]) -> int:
            keys = [k for k in sessions if k.startswith(prefix) or k == address]
            for k in keys:
                sessions.pop(k, None)
            return len(keys)

        return int(self._mutate(apply))


class SessionWatchdog:
    """Background health monitor and smart wakeup controller for Cockpit AI sessions."""

    def __init__(
        self,
        auth_dir: str | Path,
        *,
        bridge_getter: Callable[[], Any],
        services_getter: Callable[[], Any] | None = None,
        task_store: Any = None,
        interval_s: float | None = None,
        nudge_text: str | None = None,
        clock: Callable[[], float] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.store = WatchdogStateStore(auth_dir)
        self._bridge_getter = bridge_getter
        self._services_getter = services_getter
        self._task_store = task_store
        self.interval_s = resolve_watchdog_interval(interval_s, environ=environ)
        self.nudge_text = resolve_nudge_text(nudge_text, environ=environ)
        self._clock = clock or time.time
        self._task: asyncio.Task | None = None

        # Persisted per-session state loaded on startup (survives Cockpit restarts)
        self._sessions: dict[str, dict[str, Any]] = self.store.load()
        # Ephemeral per-session runtime state (debounce timers, status_ms, first_seen_ts)
        self._runtime: dict[str, dict[str, Any]] = {}
        # Latest reactive OSC 7501 status events keyed by terminal address
        self._reactive_status: dict[str, dict[str, Any]] = {}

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
                logger.warning("cockpit watchdog: tick failed: %s", exc)

    def handle_event(self, event: Mapping[str, Any]) -> None:
        """Process live Core ``status`` / ``finished`` events from ``_jobs_loop``."""
        if not isinstance(event, Mapping):
            return
        event_type = str(event.get("type") or "").strip().lower()
        address = _extract_event_address(event)
        if not address:
            return

        if event_type == "finished":
            self._reactive_status.pop(address, None)
            prefix = f"{address}:"
            for key in [k for k in self._sessions if k.startswith(prefix) or k == address]:
                self._sessions.pop(key, None)
                self._runtime.pop(key, None)
            try:
                self.store.remove_by_address(address)
            except OSError as exc:
                logger.warning("cockpit watchdog: failed to prune %s: %s", address, exc)
            return

        if event_type in {"status", "terminal.status"}:
            data = event.get("data")
            payload = dict(data) if isinstance(data, Mapping) else {}
            nested = event.get("status")
            if isinstance(nested, Mapping):
                payload.update(nested)
            if payload:
                self._reactive_status[address] = payload

    def _is_child_task_terminal(self, address: str) -> bool:
        if self._task_store is None or not hasattr(self._task_store, "list"):
            return False
        try:
            tasks = self._task_store.list()
        except Exception:
            return False
        for task in tasks:
            if not isinstance(task, Mapping):
                continue
            if str(task.get("session_address") or "").strip() == address:
                status = str(task.get("status") or "").strip().lower()
                return status in TERMINAL_TASK_STATUSES
        return False

    async def _post_inbox_blocker(
        self,
        *,
        address: str,
        display_name: str,
        title: str,
        body: str,
        source_role: str,
    ) -> bool:
        services = self._services_getter() if self._services_getter is not None else None
        if services is None or not hasattr(services, "create_inbox"):
            return False
        try:
            await services.create_inbox(
                {
                    "kind": "blocker",
                    "title": title,
                    "body": body,
                    "source_role": source_role,
                    "source_terminal": address,
                    "source_name": display_name,
                }
            )
            return True
        except Exception as exc:
            logger.warning("cockpit watchdog: failed to create inbox blocker for %s: %s", address, exc)
            return False

    async def _preflight_root_nudge(
        self,
        bridge: Any,
        address: str,
        *,
        expected_turn: int,
        scan_norm_lines: list[str],
    ) -> bool:
        """Mandatory pre-flight check before sending a root stall nudge.

        Returns True iff it is still safe to nudge ``address``.
        """
        if not hasattr(bridge, "get_terminal") or not hasattr(bridge, "read_terminal"):
            return False
        try:
            fresh_term = _unwrap_terminal_payload(await bridge.get_terminal(address))
        except Exception as exc:
            logger.debug("cockpit watchdog: pre-flight get_terminal(%s) failed: %s", address, exc)
            return False

        if fresh_term and not _is_live_terminal(fresh_term):
            return False

        fresh_state, _, _, fresh_turn, _ = _extract_status_fields(fresh_term)
        if fresh_state == "blocked" or fresh_state in IDLE_STATUS_STATES:
            return False
        if fresh_turn != expected_turn:
            return False

        try:
            fresh_read = await bridge.read_terminal(address, lines=30)
        except Exception as exc:
            logger.debug("cockpit watchdog: pre-flight read_terminal(%s) failed: %s", address, exc)
            return False

        fresh_text = _extract_screen_text(fresh_read)
        if detect_blocked_prompt(fresh_text) is not None:
            return False

        fresh_norm_lines = normalize_screen_lines(fresh_text, max_lines=30)
        if scan_norm_lines and fresh_norm_lines:
            tail = scan_norm_lines[-len(fresh_norm_lines) :]
            if fresh_norm_lines != tail:
                return False
        elif scan_norm_lines != fresh_norm_lines:
            return False

        return True

    async def scan_once(self) -> int:
        """Run one watchdog scan pass; returns the number of actions delivered."""
        bridge = self._bridge_getter()
        if (
            bridge is None
            or not hasattr(bridge, "list_terminals")
            or not hasattr(bridge, "send_terminal")
        ):
            return 0

        try:
            listing = await bridge.list_terminals(all_terminals=False)
        except Exception as exc:
            logger.debug("cockpit watchdog: list_terminals failed: %s", exc)
            return 0

        raw_terminals = (
            listing.get("terminals", [])
            if isinstance(listing, Mapping)
            else (listing if isinstance(listing, list) else [])
        )
        live_terminals = [t for t in raw_terminals if _is_live_terminal(t)]
        live_addrs = {str(t["address"]).strip() for t in live_terminals}
        parents_with_live_children = {
            _terminal_parent(t) for t in live_terminals if _terminal_parent(t)
        }

        monitored = [t for t in live_terminals if is_monitored_session(t)]
        live_session_keys = {_terminal_session_key(t) for t in monitored}

        # Prune absent sessions from memory
        for key in list(self._sessions.keys()):
            if key not in live_session_keys:
                self._sessions.pop(key, None)
                self._runtime.pop(key, None)
        for addr in list(self._reactive_status.keys()):
            if addr not in live_addrs:
                self._reactive_status.pop(addr, None)

        now = float(self._clock())
        actions = 0

        for term in monitored:
            address = str(term["address"]).strip()
            session_key = _terminal_session_key(term)
            parent_addr = _terminal_parent(term)
            display_name = _terminal_display_name(term)
            has_live_children = address in parents_with_live_children

            status_state, status_kind, status_msg, turn, status_ms = _extract_status_fields(
                term, self._reactive_status.get(address)
            )
            has_osc_status = bool(status_state)

            state = self._sessions.get(session_key)
            if state is None:
                state = {
                    "acted_episode_id": None,
                    "last_progress_ts": now,
                    "last_turn": turn,
                    "last_screen_hash": "",
                }
                self._sessions[session_key] = state
            runtime = self._runtime.setdefault(
                session_key,
                {
                    "first_seen_ts": float(state.get("last_progress_ts") or now),
                    "last_status_ms": status_ms,
                    "heuristic_blocked_since": None,
                },
            )

            # 1. Check turn / status_ms progress
            prev_turn = int(state.get("last_turn") or 0)
            if turn > prev_turn:
                state["last_turn"] = turn
                state["last_progress_ts"] = now
                state["acted_episode_id"] = None
                runtime["heuristic_blocked_since"] = None
            elif turn != prev_turn:
                state["last_turn"] = turn

            prev_status_ms = float(runtime.get("last_status_ms") or 0.0)
            if status_ms > prev_status_ms:
                runtime["last_status_ms"] = status_ms
                if status_state not in ({"blocked"} | IDLE_STATUS_STATES):
                    state["last_progress_ts"] = now

            elapsed = max(0.0, now - float(state.get("last_progress_ts") or now))
            since_first_seen = max(0.0, now - float(runtime.get("first_seen_ts") or now))

            # 2. Classify health & lazily read screen only when needed
            health = "working"
            blocked_source = ""
            blocked_kind = status_kind or "blocked"
            blocked_msg = status_msg
            screen_text: str | None = None
            screen_hash = str(state.get("last_screen_hash") or "")
            scan_norm_lines: list[str] = []

            async def _read_screen() -> tuple[str, str, list[str]]:
                nonlocal screen_text, screen_hash, scan_norm_lines
                if screen_text is not None:
                    return screen_text, screen_hash, scan_norm_lines
                if not hasattr(bridge, "read_terminal"):
                    screen_text = ""
                    screen_hash = compute_screen_hash("")
                    scan_norm_lines = []
                    return screen_text, screen_hash, scan_norm_lines
                try:
                    payload = await bridge.read_terminal(address, lines=60)
                    screen_text = _extract_screen_text(payload)
                except Exception as exc:
                    logger.debug("cockpit watchdog: read_terminal(%s) failed: %s", address, exc)
                    screen_text = ""
                scan_norm_lines = normalize_screen_lines(screen_text, max_lines=40)
                screen_hash = compute_screen_hash(screen_text)
                return screen_text, screen_hash, scan_norm_lines

            if status_state == "blocked":
                health = "blocked"
                blocked_source = "osc"
                blocked_kind = status_kind or "blocked"
                blocked_msg = status_msg or "Session reported blocked status"
                _, screen_hash, _ = await _read_screen()
                state["last_screen_hash"] = screen_hash
                runtime["heuristic_blocked_since"] = None
            elif status_state in IDLE_STATUS_STATES:
                runtime["heuristic_blocked_since"] = None
                if not parent_addr:
                    health = "idle_finished"
                elif self._is_child_task_terminal(address):
                    health = "idle_finished"
                elif has_live_children:
                    health = "working"
                elif elapsed >= CHILD_IDLE_STALL_S:
                    text, new_hash, _ = await _read_screen()
                    prev_hash = str(state.get("last_screen_hash") or "")
                    state["last_screen_hash"] = new_hash
                    if screen_shows_child_report(text, parent_addr):
                        health = "idle_finished"
                    elif prev_hash and new_hash != prev_hash:
                        state["last_progress_ts"] = now
                        state["acted_episode_id"] = None
                        health = "working"
                    else:
                        health = "stalled"
                else:
                    health = "idle_finished"
            else:
                # working or unknown (no OSC 7501 status)
                stall_threshold = STALL_STARTUP_S if turn == 0 else STALL_WORKING_S
                startup_ready = (turn > 0) or (since_first_seen >= STARTUP_GRACE_S)
                is_stall_candidate = (
                    not has_live_children and startup_ready and elapsed >= stall_threshold
                )

                if not has_osc_status or is_stall_candidate:
                    text, new_hash, _ = await _read_screen()
                    prev_hash = str(state.get("last_screen_hash") or "")
                    screen_changed = bool(prev_hash) and new_hash != prev_hash
                    state["last_screen_hash"] = new_hash

                    if screen_changed:
                        state["last_progress_ts"] = now
                        state["acted_episode_id"] = None
                        elapsed = 0.0
                        is_stall_candidate = False

                    prompt_hit = detect_blocked_prompt(text)
                    if prompt_hit is not None:
                        p_kind, p_line = prompt_hit
                        if runtime.get("heuristic_blocked_since") is None:
                            runtime["heuristic_blocked_since"] = now
                        if (now - float(runtime["heuristic_blocked_since"])) >= BLOCKED_HEURISTIC_GRACE_S:
                            health = "blocked"
                            blocked_source = "heuristic"
                            blocked_kind = p_kind
                            blocked_msg = p_line
                        else:
                            # Debouncing permission prompt: never treat as stalled
                            health = "working"
                    else:
                        runtime["heuristic_blocked_since"] = None
                        if is_stall_candidate and elapsed >= stall_threshold:
                            health = "stalled"
                        else:
                            health = "working"
                else:
                    runtime["heuristic_blocked_since"] = None
                    health = "working"

            # 3. Act only on blocked / stalled with a new episode_id
            if health not in {"blocked", "stalled"}:
                continue

            if health == "blocked":
                episode_id = f"blocked:{turn}:{blocked_kind}:{screen_hash[:12]}"
            else:
                episode_id = f"stalled:{turn}:{screen_hash[:12]}"

            if episode_id == state.get("acted_episode_id"):
                continue

            delivered = False
            if parent_addr:
                if parent_addr in live_addrs:
                    if health == "blocked":
                        msg = (
                            f"[Watchdog] Child {address} ({display_name}) is blocked "
                            f"({blocked_kind}: {blocked_msg}). Inspect with hc read {address}."
                        )
                    else:
                        minutes = max(1, int(round(elapsed / 60.0)))
                        msg = (
                            f"[Watchdog] Child {address} ({display_name}) appears stalled "
                            f"(no progress for {minutes}m, turn={turn}). Inspect with hc read {address}."
                        )
                    try:
                        await bridge.send_terminal(parent_addr, msg, force=False)
                        delivered = True
                    except Exception as exc:
                        logger.warning(
                            "cockpit watchdog: failed to notify parent %s for child %s: %s",
                            parent_addr,
                            address,
                            exc,
                        )
                else:
                    # Dead/missing parent -> Cockpit inbox fallback (never grandparent)
                    if health == "blocked":
                        title = f"Blocked child session: {display_name} ({address})"
                        body = (
                            f"Child session {address} ({display_name}) is blocked "
                            f"({blocked_kind}: {blocked_msg}), and its direct parent "
                            f"{parent_addr} is no longer live. Inspect with `hc read {address}`."
                        )
                    else:
                        minutes = max(1, int(round(elapsed / 60.0)))
                        title = f"Stalled child session: {display_name} ({address})"
                        body = (
                            f"Child session {address} ({display_name}) appears stalled "
                            f"(no progress for {minutes}m, turn={turn}), and its direct parent "
                            f"{parent_addr} is no longer live. Inspect with `hc read {address}`."
                        )
                    delivered = await self._post_inbox_blocker(
                        address=address,
                        display_name=display_name,
                        title=title,
                        body=body,
                        source_role="worker",
                    )
            else:
                # Root session (no parent)
                if health == "blocked":
                    # NEVER nudge a blocked root session
                    if blocked_source == "heuristic":
                        delivered = await self._post_inbox_blocker(
                            address=address,
                            display_name=display_name,
                            title=f"Blocked session: {display_name} ({address})",
                            body=(
                                f"Session {address} ({display_name}) appears blocked awaiting "
                                f"{blocked_kind}: {blocked_msg}. Inspect with `hc read {address}`."
                            ),
                            source_role="aihead",
                        )
                    else:
                        # OSC 7501 blocked is already surfaced in Cockpit live inbox
                        state["acted_episode_id"] = episode_id
                else:
                    # Root stalled -> mandatory pre-flight + single bounded nudge
                    safe = await self._preflight_root_nudge(
                        bridge,
                        address,
                        expected_turn=turn,
                        scan_norm_lines=scan_norm_lines,
                    )
                    if safe:
                        try:
                            await bridge.send_terminal(address, self.nudge_text, force=False)
                            delivered = True
                        except Exception as exc:
                            logger.warning(
                                "cockpit watchdog: failed to nudge root %s: %s", address, exc
                            )

            if delivered:
                state["acted_episode_id"] = episode_id
                actions += 1

        try:
            self.store.save_many(self._sessions, prune_to_keys=live_session_keys)
        except OSError as exc:
            logger.warning("cockpit watchdog: failed to persist state: %s", exc)

        return actions
