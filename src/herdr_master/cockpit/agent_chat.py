"""Cockpit AgentChat history, session discovery, and reply routing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from . import agent_chat_host
from .core_bridge import CockpitError

POLL_SECONDS = 15
HARNESS_NAMES = {"agy", "claude", "codex", "gemini", "hermes", "kilo", "opencode", "pi"}
SHELL_NAMES = {"bash", "sh", "zsh", "fish", "dash", "cmd", "powershell", "pwsh"}
EXCLUDED_NAMES = re.compile(r"(?i)\b(?:app-gate|bg-worker)\b")
HOST_READER = Path(agent_chat_host.__file__)
_PYTHON_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("python3",),
    ("python",),
    ("py", "-3"),
)
_PYTHON_PROBE_CODE = "import sys; print(sys.version_info[0])"


def _executable_basename(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    base = re.split(r"[/\\]", raw)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def terminal_session(term):
    labels = term.get("labels") or {}
    foreground = term.get("foreground") or {}
    foreground_name = _executable_basename(foreground.get("name"))
    if term.get("state") == "live" and foreground_name in SHELL_NAMES:
        return None
    kind = ""
    for value in (
        foreground.get("name"),
        (term.get("status") or {}).get("app") if isinstance(term.get("status"), dict) else None,
        labels.get("aihead.harness"),
        labels.get("herdr.kind"),
        term.get("agent"),
        (term.get("argv") or [None])[0],
    ):
        name = _executable_basename(value)
        if name in HARNESS_NAMES or name == "antigravity":
            kind = "agy" if name == "antigravity" else name
            break
    if not kind:
        return None
    address = str(term.get("address") or "")
    created = term.get("created_ms")
    if not address or not created:
        return None
    name = labels.get("aihead.name") or term.get("name") or term.get("title") or address
    if EXCLUDED_NAMES.search(str(name)) or EXCLUDED_NAMES.search(str(term.get("title") or "")):
        return None
    if labels.get("aihead.probe") or labels.get("aihead.role") == "harness-ops":
        return None
    pid = foreground.get("pid") or term.get("pid")
    raw_status = term.get("status")
    state = raw_status.get("state") if isinstance(raw_status, dict) else raw_status
    return {
        "id": f"{address}:{created}:{pid or 0}",
        "address": address,
        "created": created,
        "name": str(name),
        "kind": kind,
        "title": str(term.get("title") or ""),
        "cwd": str(foreground.get("cwd") or term.get("cwd") or ""),
        "argv": foreground.get("argv") or term.get("argv") or [],
        "pid": pid,
        "finished": term.get("finished_ms"),
        "live": term.get("state") == "live" and term.get("exit_code") is None,
        "status": str(state or term.get("state") or "idle").lower(),
        "head": labels.get("aihead.role") == "head"
        or str(term.get("name") or "").startswith("aihead-"),
        "parent": bool(term.get("parent")),
    }


class AgentChat:
    def __init__(self, bridge, state_dir: Path):
        self.bridge = bridge
        socket_path = getattr(bridge, "socket_path", None)
        connect_cmd = getattr(bridge, "connect_command", None)
        if socket_path is not None:
            key_source = str(socket_path)
        elif connect_cmd:
            key_source = " ".join(str(part) for part in connect_cmd)
        else:
            key_source = "default"
        suffix = hashlib.sha256(key_source.encode()).hexdigest()[:16]
        self.path = state_dir / f"agent-chat-{suffix}.json"
        self.lock = asyncio.Lock()
        self.sessions = {}
        self.messages = []
        self.links = {}
        self.last_poll = 0.0
        self._task: asyncio.Task | None = None
        self.error = ""
        self._python_argv: list[str] | None = None
        self._python_checked: bool = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.messages = data.get("messages", [])[: agent_chat_host.MAX_MESSAGES]
            self.links = data.get("links", {})
        except (OSError, ValueError, TypeError):
            pass

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._poll())

    async def _poll(self):
        while True:
            await self.list()
            await asyncio.sleep(max(0.1, POLL_SECONDS - (time.monotonic() - self.last_poll)))

    async def aclose(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _save(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".agent-chat-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"messages": self.messages, "links": self.links}, handle, ensure_ascii=False
                )
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    async def _discover_sessions(self):
        listing = await self.bridge.list_terminals(all_terminals=False)
        terms = listing.get("terminals", [])
        # Core's RPC list includes the full terminal metadata. Older bridges may
        # supply only summaries, in which case fetch details for those records.
        live = [term for term in terms if term.get("state") == "live"]
        sessions = {}
        for term in live:
            if not term.get("address"):
                continue
            if not term.get("created_ms"):
                try:
                    detail = await self.bridge.get_terminal(term["address"])
                except CockpitError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                term = {**term, **detail.get("terminal", detail)}
            session = terminal_session(term)
            if session and session["live"]:
                sessions[session["id"]] = session
        return sessions

    async def _detect_python(self, *, refresh: bool = False) -> list[str]:
        if not hasattr(self.bridge, "machine_exec"):
            return ["python3"]
        if self._python_checked and (self._python_argv is not None or not refresh):
            if self._python_argv is not None:
                return list(self._python_argv)
            raise CockpitError(
                "AgentChat transcript scanning is unavailable: Python 3 was not found on the "
                "target host (tried python3, python, py -3).",
                status_code=503,
                code="python_unavailable",
            )
        for candidate in _PYTHON_CANDIDATES:
            try:
                reply = await self.bridge.machine_exec(
                    argv=[*candidate, "-c", _PYTHON_PROBE_CODE],
                    timeout=5.0,
                )
            except CockpitError as exc:
                if exc.code == "core_unavailable" or exc.status_code == 503:
                    raise
                continue
            except OSError:
                continue
            if not isinstance(reply, dict) or reply.get("timed_out") or reply.get("code") != 0:
                continue
            raw_stdout = reply.get("stdout")
            if not isinstance(raw_stdout, str):
                continue
            try:
                decoded = base64.b64decode(raw_stdout, validate=True).decode(
                    "utf-8", errors="replace"
                )
            except ValueError:
                continue
            if decoded.strip().startswith("3"):
                self._python_argv = list(candidate)
                self._python_checked = True
                return list(candidate)
        self._python_argv = None
        self._python_checked = True
        raise CockpitError(
            "AgentChat transcript scanning is unavailable: Python 3 was not found on the "
            "target host (tried python3, python, py -3).",
            status_code=503,
            code="python_unavailable",
        )

    async def _refresh(self, *, refresh: bool = False):
        self.sessions = await self._discover_sessions()
        previous = {
            key: link["transcript"]
            for key, link in self.links.items()
            if key in self.sessions and link.get("pid") == self.sessions[key]["pid"]
        }
        if not self.sessions:
            return
        python_argv = await self._detect_python(refresh=refresh)
        payload = json.dumps(
            {"terminals": list(self.sessions.values()), "links": previous}
        ).encode()
        result = await self.bridge.exec_with_stdin(
            [*python_argv, "-c", HOST_READER.read_text(encoding="utf-8")], payload, timeout=12
        )
        if result.get("exit_code") != 0:
            raise CockpitError("Could not read host conversation files", status_code=502)
        try:
            scanned = json.loads(result["text"])
        except (KeyError, ValueError) as exc:
            raise CockpitError("Invalid host conversation response", status_code=502) from exc
        old_messages, old_links = self.messages, self.links
        merged = {message["id"]: message for message in old_messages}
        merged.update((message["id"], message) for message in scanned["messages"])
        self.messages = sorted(
            merged.values(),
            key=lambda message: (
                message["session_id"] in self.sessions,
                message["timestamp"],
                message["id"],
            ),
            reverse=True,
        )[: agent_chat_host.MAX_MESSAGES]
        self.links = {
            key: {"transcript": transcript, "pid": self.sessions[key]["pid"]}
            for key, transcript in scanned["links"].items()
            if key in self.sessions
        }
        if old_messages != self.messages or old_links != self.links:
            await asyncio.to_thread(self._save)

    def _payload(self):
        live = [session for session in self.sessions.values() if session["live"]]
        sessions = {
            session["id"]: {
                **{
                    field: session[field]
                    for field in ("id", "address", "name", "kind", "live", "status")
                },
                "linked": session["id"] in self.links,
            }
            for session in live
        }
        heads = [session for session in live if session["head"]]
        roots = [session for session in live if not session["parent"]]
        default = (
            heads[0] if len(heads) == 1 else roots[0] if not heads and len(roots) == 1 else None
        )
        return {
            "messages": [message for message in self.messages if message["session_id"] in sessions],
            "sessions": list(sessions.values()),
            "default_session": default["id"] if default else None,
            "error": self.error,
        }

    async def list(self, *, refresh=False):
        async with self.lock:
            if refresh or time.monotonic() - self.last_poll >= POLL_SECONDS or not self.last_poll:
                self.last_poll = time.monotonic()
                try:
                    await self._refresh(refresh=refresh)
                    self.error = ""
                except (CockpitError, OSError, ValueError, TypeError, KeyError) as exc:
                    self.error = str(exc)
            return self._payload()

    async def send(self, session_id, text):
        if not isinstance(session_id, str) or not isinstance(text, str) or not text.strip():
            raise ValueError("A session and a non-empty message are required")
        if len(text) > agent_chat_host.MAX_TEXT:
            raise ValueError("Message is too long")
        async with self.lock:
            session = self.sessions.get(session_id)
            if not session or not session["live"]:
                raise CockpitError("Choose an active session", status_code=409)
            detail = await self.bridge.get_terminal(session["address"])
            current = terminal_session(detail.get("terminal", detail))
            if (
                not current
                or not current["live"]
                or current["id"] != session_id
                or current["kind"] != session["kind"]
                or current["pid"] != session["pid"]
            ):
                raise CockpitError(
                    "Session changed. Refresh AgentChat and choose it again.", status_code=409
                )
            result = await self.bridge.send_terminal(session["address"], text.strip(), force=False)
            if result.get("sent") is False or result.get("error"):
                raise CockpitError(str(result.get("error") or "Delivery failed"), status_code=409)
            return {"sent": True, "session_id": session_id}
