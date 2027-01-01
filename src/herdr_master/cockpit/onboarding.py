"""Automatic one-time onboarding for newly opened root live Cockpit sessions.

Watches Core terminal events (hooked into ``CockpitServer._jobs_loop`` alongside
``CronScheduler`` and ``TaskStore``). When a newly opened root live session is
detected, sends a concise onboarding reference once per terminal address via
``bridge.send_terminal`` (the Cockpit ``hc send`` helper).

Skips:
- Child sessions (non-empty ``parent`` field or ``aihead.parent`` label)
- Non-live / finished sessions
- Plain shells, probes, harness-ops, inspector/view, and excluded internal terminals
- Terminals already seen in an initial ``snapshot`` or already onboarded
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Mapping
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

ONBOARDED_FILENAME = "onboarded.json"
LOCK_FILENAME = "onboarded.lock"
MAX_PERSISTED_ADDRESSES = 500

NEW_SESSION_EVENT_TYPES = frozenset(
    {"created", "started", "terminal.created", "terminal.started"}
)

_HARNESS_ROLE_SIGNALS = frozenset({"head", "worker", "expert"})
_SEND_RETRY_DELAYS = (0.25, 0.5, 1.0)


def _is_transient_send_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "still starting" in msg or "not settled" in msg

ONBOARDING_MESSAGE = (
    "[Cockpit Onboarding — one-time reference]\n"
    "You are running in a live AiHead Cockpit session (no local skills required).\n"
    "- Cockpit MCP (`aihead-cockpit`, preferred when connected): use MCP tools directly for "
    "skills (`skills_list`, `skills_read` — e.g. `skills_read(\"aihead\")` or workflow skills "
    "on demand), experts (`experts_list`, `experts_get`), inbox (`inbox_list`, `inbox_post`), "
    "plans (`plans_list`, `plan_post`), tasks (`tasks_list`, `tasks_add`, `tasks_delete`), "
    "and memory (`memory_search`, `memory_add`, pull-on-demand).\n"
    "- CLI/HTTP fallback (if MCP is unavailable or for Crons/Vault):\n"
    "  - Skills: list with `aihead cockpit skill-list` and read with "
    "`aihead cockpit skill-read <name>`.\n"
    "  - Plans: publish saved plans with "
    "`aihead cockpit plan-post --terminal $HC_TERMINAL_ID --title <title> --plan <path>`.\n"
    "  - Inbox: post decisions, questions, or updates with "
    "`aihead cockpit inbox-post --terminal $HC_TERMINAL_ID --kind question|blocker|update "
    "--title <title> --body <details> [-o <option> --recommended <option>]`. "
    "Do NOT spam the inbox with play-by-play updates; post only when something important is found "
    "or a job is completed, and always include (a) what the user request was, (b) what you did, "
    "and (c) why.\n"
    "  - Experts: query saved specialists with `aihead cockpit expert-list --json` and "
    "`aihead cockpit expert-show <id> --json`.\n"
    "  - Crons: list schedules with `aihead cockpit cron-list [--json]` or use the `/crons` skill "
    "(`$AIHEAD_COCKPIT_URL/api/crons` with `-H \"X-Cockpit-Token: $AIHEAD_COCKPIT_TOKEN\"` "
    "for create/patch/delete/run).\n"
    "  - Tasks: inspect running and recent Cockpit tasks via "
    "`GET $AIHEAD_COCKPIT_URL/api/tasks` with `-H \"X-Cockpit-Token: $AIHEAD_COCKPIT_TOKEN\"`.\n"
    "  - Vault (secrets & API keys): list available keys with `aihead cockpit vault list` "
    "and fetch a value with `aihead cockpit vault get <key>` (never log or commit secrets).\n"
    "- Persona (`human-architect`, parent/standalone sessions only — NOT delegated child "
    "workers): consult before escalating questions or decisions to the user via "
    "`aihead persona run human-architect --task \"<question>\" --cwd <dir>`.\n"
    "- Inline fallback when no local skills are installed (for AiHead / coordinator sessions): "
    "delegate implementation and broad investigations via `aihead core work` / `hc` (never do "
    "the job inline in the coordinator chat), pass the concrete expanded `$HC_TERMINAL_ID` for "
    "direct-parent `hc send` reports, inspect before retrying uncertain launches, verify results "
    "independently, and clean up only owned finished children (`hc kill <child-address>`).\n"
    "No reply needed; continue with your task."
)


def _write_json(path: Path, data: dict[str, Any]) -> None:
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
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def _read_persisted_addresses(path: Path) -> list[str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("cockpit onboarding: cannot read %s (%s)", path, exc)
        return []
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("cockpit onboarding: store corrupt (%s); starting empty", exc)
        return []
    if not isinstance(data, dict) or not isinstance(data.get("addresses"), list):
        return []
    return [addr for addr in data["addresses"] if isinstance(addr, str) and addr.strip()]


def _extract_address(event: Mapping[str, Any]) -> str:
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


def _extract_event_terminal_meta(event: Mapping[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    data = event.get("data")
    if isinstance(data, Mapping):
        meta.update(data)
    term = event.get("terminal")
    if isinstance(term, Mapping):
        meta.update(term)
    for key in (
        "address",
        "state",
        "parent",
        "labels",
        "argv",
        "line",
        "foreground",
        "agent",
        "name",
        "title",
        "finished",
        "exit_code",
    ):
        if key in event and event[key] is not None:
            meta[key] = event[key]
    return meta


def _unwrap_terminal_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    nested = payload.get("terminal")
    if isinstance(nested, Mapping):
        return dict(nested)
    return dict(payload)


def should_onboard_terminal(term: Mapping[str, Any]) -> bool:
    """Return True iff ``term`` describes an eligible newly opened root live session."""
    if not isinstance(term, Mapping):
        return False

    # Must be live (not finished / exited).
    if term.get("finished") is True or term.get("exit_code") is not None:
        return False
    state = term.get("state")
    if state is not None and str(state).strip().lower() != "live":
        return False

    # Skip child sessions (parent field or aihead.parent label).
    if _parent_address(term).strip():
        return False
    raw_labels = term.get("labels")
    labels: Mapping[str, Any] = raw_labels if isinstance(raw_labels, Mapping) else {}
    if str(labels.get("aihead.parent") or "").strip():
        return False

    # Skip probes, harness-ops, inspectors/views, and excluded internal sessions.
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

    # Determine whether we have an explicit AI harness signal.
    harness_label = str(labels.get("aihead.harness") or "").strip()
    herdr_kind = _executable_basename(labels.get("herdr.kind"))
    agent_name = _executable_basename(term.get("agent"))
    has_harness_signal = bool(
        harness_label
        or herdr_kind in (HARNESS_NAMES | {"antigravity"})
        or agent_name in (HARNESS_NAMES | {"antigravity"})
        or role in _HARNESS_ROLE_SIGNALS
    )

    # Skip distinguishable plain shell sessions (unless explicitly tagged as an AI harness).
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


class SessionOnboarder:
    """Tracks seen/onboarded terminal addresses and sends one-time onboarding messages."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        *,
        message: str = ONBOARDING_MESSAGE,
    ) -> None:
        self.message = message
        self.directory = Path(state_dir) if state_dir is not None else None
        self.path = (self.directory / ONBOARDED_FILENAME) if self.directory is not None else None
        self.lock_path = (
            (self.directory / LOCK_FILENAME) if self.directory is not None else None
        )
        self._seen: set[str] = set()
        self._onboarded: list[str] = []
        if self.directory is not None and self.path is not None and self.lock_path is not None:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with file_lock(self.lock_path, shared=True):
                persisted = _read_persisted_addresses(self.path)
            self._onboarded = persisted[-MAX_PERSISTED_ADDRESSES:]
            self._seen.update(self._onboarded)

    def _persist_onboarded(self, address: str) -> None:
        if address not in self._onboarded:
            self._onboarded.append(address)
            if len(self._onboarded) > MAX_PERSISTED_ADDRESSES:
                self._onboarded = self._onboarded[-MAX_PERSISTED_ADDRESSES:]
        if self.path is None or self.lock_path is None:
            return
        try:
            with file_lock(self.lock_path):
                existing = _read_persisted_addresses(self.path)
                if address not in existing:
                    existing.append(address)
                merged = existing[-MAX_PERSISTED_ADDRESSES:]
                _write_json(self.path, {"addresses": merged})
        except OSError as exc:
            logger.warning("cockpit onboarding: failed to persist %s: %s", address, exc)

    def record_snapshot(self, event: Mapping[str, Any]) -> int:
        """Mark already-open terminals from a Core ``snapshot`` as seen (no spam on restart)."""
        if not isinstance(event, Mapping) or event.get("type") != "snapshot":
            return 0
        terminals = event.get("terminals")
        if not isinstance(terminals, list):
            return 0
        added = 0
        for item in terminals:
            addr = ""
            if isinstance(item, Mapping):
                raw = item.get("address") or item.get("terminal")
                if isinstance(raw, str):
                    addr = raw.strip()
            elif isinstance(item, str):
                addr = item.strip()
            if addr and addr not in self._seen:
                self._seen.add(addr)
                added += 1
        return added

    @staticmethod
    def is_new_session_event(event: Any) -> bool:
        return isinstance(event, Mapping) and event.get("type") in NEW_SESSION_EVENT_TYPES

    async def handle_event(self, event: Mapping[str, Any], *, bridge: Any) -> bool:
        """Inspect a Core event and onboard a newly opened root live session once.

        Returns True if an onboarding message was sent, False otherwise.
        """
        if not isinstance(event, Mapping):
            return False
        event_type = event.get("type")
        if event_type == "snapshot":
            self.record_snapshot(event)
            return False
        if event_type not in NEW_SESSION_EVENT_TYPES:
            return False

        address = _extract_address(event)
        if not address or address in self._seen:
            return False
        # Claim synchronously before any await so duplicate/replayed events cannot race.
        self._seen.add(address)

        meta = _extract_event_terminal_meta(event)
        # Fast-path reject if the event itself already shows a non-eligible terminal.
        if not should_onboard_terminal(meta):
            return False

        # Enrich from Core when the event omits full terminal metadata.
        if bridge is not None and hasattr(bridge, "get_terminal"):
            has_core_fields = all(k in meta for k in ("state", "labels", "parent"))
            if not has_core_fields:
                try:
                    fetched = _unwrap_terminal_payload(await bridge.get_terminal(address))
                except Exception as exc:
                    logger.debug("cockpit onboarding: cannot inspect %s: %s", address, exc)
                    fetched = {}
                if fetched:
                    merged = dict(fetched)
                    merged.update({k: v for k, v in meta.items() if v is not None})
                    meta = merged
                    if not should_onboard_terminal(meta):
                        return False

        if bridge is None or not hasattr(bridge, "send_terminal"):
            return False
        for attempt in range(len(_SEND_RETRY_DELAYS) + 1):
            try:
                await bridge.send_terminal(address, self.message, force=False)
                break
            except Exception as exc:
                if _is_transient_send_error(exc):
                    if attempt < len(_SEND_RETRY_DELAYS):
                        await asyncio.sleep(_SEND_RETRY_DELAYS[attempt])
                        continue
                    self._seen.discard(address)
                    logger.warning(
                        "cockpit onboarding: transient send failure to %s after %d attempts; "
                        "releasing for retry: %s",
                        address,
                        attempt + 1,
                        exc,
                    )
                    return False
                logger.warning("cockpit onboarding: failed to send to %s: %s", address, exc)
                return False

        self._persist_onboarded(address)
        logger.info("cockpit onboarding: sent one-time onboarding to %s", address)
        return True
