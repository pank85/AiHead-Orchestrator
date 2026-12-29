"""Cockpit AgentChat history, session discovery, and reply routing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from . import agent_chat_host
from .core_bridge import CockpitError

POLL_SECONDS = 15
HARNESS_NAMES = {"agy", "claude", "codex", "gemini", "hermes", "kilo", "opencode", "pi"}
SHELL_NAMES = {"bash", "sh", "zsh", "fish", "dash", "cmd", "powershell", "pwsh"}
EXCLUDED_NAMES = re.compile(r"(?i)\b(?:app-gate|bg-worker)\b")
_PYTHON_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("python3",),
    ("python",),
    ("py", "-3"),
)
_PYTHON_PROBE_CODE = "import sys; print(sys.version_info[0])"
_EXEC_MISSING_MARKERS = (
    "executable file not found",
    "program not found",
    "no such file or directory",
    "cannot find the file",
    "is not recognized as an internal or external command",
    "enoent",
)
_NON_EXEC_MISSING_MARKERS = (
    "timed out",
    "timeout",
    "machine",
    "peer",
    "unreachable",
    "unavailable",
    "connection",
    "disconnect",
    "rpc",
)
_HOST_BOOTSTRAP = (
    "import io,json,sys;"
    "p=json.loads(sys.stdin.buffer.read().decode('utf-8','replace'));"
    "sys.stdin=io.StringIO(json.dumps(p['payload']));"
    "exec(compile(p['code'],'agent_chat_host.py','exec'),{'__name__':'__main__'})"
)


def _resolve_host_reader_path() -> Path | None:
    """Locate ``agent_chat_host.py`` source file, including in frozen PyInstaller bundles."""
    candidates: list[Path] = []
    raw_file = getattr(agent_chat_host, "__file__", None)
    if raw_file:
        path = Path(raw_file)
        if path.suffix.lower() == ".py":
            candidates.append(path)
        else:
            candidates.append(path.with_suffix(".py"))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "herdr_master" / "cockpit" / "agent_chat_host.py")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _load_host_reader_source() -> str:
    """Return the UTF-8 Python source of ``agent_chat_host`` safely in dev and frozen builds."""
    path = _resolve_host_reader_path()
    if path is not None:
        return path.read_text(encoding="utf-8")
    try:
        return inspect.getsource(agent_chat_host)
    except (OSError, TypeError) as exc:
        raise CockpitError(
            "Could not locate agent_chat_host.py source", status_code=500
        ) from exc


HOST_READER: Path | None = _resolve_host_reader_path()


def _is_executable_missing_error(exc: CockpitError) -> bool:
    """Return True only when a CockpitError indicates the target executable is absent."""
    if exc.code in {"core_unavailable", "probe_timeout"} or exc.status_code in {503, 504}:
        return False
    message = str(exc).lower()
    if any(marker in message for marker in _NON_EXEC_MISSING_MARKERS):
        return False
    return any(marker in message for marker in _EXEC_MISSING_MARKERS)


def _executable_basename(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    base = re.split(r"[/\\]", raw)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _parent_address(term) -> str:
    parent = term.get("parent")
    if isinstance(parent, dict):
        return str(parent.get("address") or "")
    return str(parent or "")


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
    raw_status = term.get("status")
    status_title = raw_status.get("title") if isinstance(raw_status, dict) else None
    raw_title = term.get("title")
    title = str(raw_title if str(raw_title or "").strip() else (status_title or ""))
    name = labels.get("aihead.name") or term.get("name") or title or address
    if EXCLUDED_NAMES.search(str(name)) or EXCLUDED_NAMES.search(title):
        return None
    if labels.get("aihead.probe") or labels.get("aihead.role") == "harness-ops":
        return None
    pid = foreground.get("pid") or term.get("pid")
    state = raw_status.get("state") if isinstance(raw_status, dict) else raw_status
    raw_machine = term.get("machine")
    machine = raw_machine.strip() if isinstance(raw_machine, str) and raw_machine.strip() else None
    if machine is None and "/" in address:
        prefix = address.split("/", 1)[0].strip()
        if prefix:
            machine = prefix
    return {
        "id": f"{address}:{created}:{pid or 0}",
        "address": address,
        "machine": machine,
        "created": created,
        "name": str(name),
        "kind": kind,
        "title": title,
        "cwd": str(foreground.get("cwd") or term.get("cwd") or ""),
        "argv": foreground.get("argv") or term.get("argv") or [],
        "pid": pid,
        "finished": term.get("finished_ms"),
        "live": term.get("state") == "live" and term.get("exit_code") is None,
        "status": str(state or term.get("state") or "idle").lower(),
        "head": labels.get("aihead.role") == "head"
        or str(term.get("name") or "").startswith("aihead-"),
        "parent": _parent_address(term),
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
        self._python_argv_by_machine: dict[str | None, list[str]] = {}
        self._python_unavailable_machines: set[str | None] = set()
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

    async def _detect_python(
        self, *, on: str | None = None, refresh: bool = False
    ) -> list[str]:
        if not hasattr(self.bridge, "machine_exec"):
            return ["python3"]
        if on in self._python_argv_by_machine:
            return list(self._python_argv_by_machine[on])
        host_label = f" on {on}" if on else ""
        if not refresh and on in self._python_unavailable_machines:
            raise CockpitError(
                f"AgentChat transcript scanning is unavailable{host_label}: Python 3 was not "
                "found on the target host (tried python3, python, py -3).",
                status_code=503,
                code="python_unavailable",
            )
        for candidate in _PYTHON_CANDIDATES:
            probe_kwargs: dict[str, object] = {"timeout": 8.0}
            if on is not None:
                probe_kwargs["on"] = on
            try:
                reply = await self.bridge.machine_exec(
                    argv=[*candidate, "-c", _PYTHON_PROBE_CODE],
                    **probe_kwargs,
                )
            except CockpitError as exc:
                if _is_executable_missing_error(exc):
                    continue
                raise
            except FileNotFoundError:
                continue
            except TimeoutError as exc:
                raise CockpitError(
                    f"Timed out probing Python 3{host_label}: {exc}",
                    status_code=504,
                    code="probe_timeout",
                ) from exc
            except OSError as exc:
                raise CockpitError(
                    f"Failed probing Python 3{host_label}: {exc}",
                    status_code=502,
                    code="core_rpc_error",
                ) from exc
            if not isinstance(reply, dict):
                raise CockpitError(
                    f"Invalid response probing Python 3{host_label}",
                    status_code=502,
                    code="core_rpc_error",
                )
            if reply.get("timed_out"):
                raise CockpitError(
                    f"Timed out probing Python 3{host_label}",
                    status_code=504,
                    code="probe_timeout",
                )
            if reply.get("code") != 0:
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
                self._python_argv_by_machine[on] = list(candidate)
                self._python_unavailable_machines.discard(on)
                return list(candidate)
        self._python_unavailable_machines.add(on)
        raise CockpitError(
            f"AgentChat transcript scanning is unavailable{host_label}: Python 3 was not "
            "found on the target host (tried python3, python, py -3).",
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
        grouped: dict[str | None, list[dict]] = {}
        for session in self.sessions.values():
            grouped.setdefault(session.get("machine") or None, []).append(session)

        host_code = _load_host_reader_source()
        scanned_messages: list[dict] = []
        scanned_links: dict[str, str] = {}
        succeeded_machines: set[str | None] = set()
        errors: list[tuple[str | None, Exception]] = []

        def _format_error(machine: str | None, exc: Exception) -> str:
            if machine:
                return f"[{machine}] {exc}"
            if len(grouped) > 1:
                return f"[local] {exc}"
            return str(exc)

        for machine, machine_sessions in grouped.items():
            machine_ids = {session["id"] for session in machine_sessions}
            machine_previous = {k: v for k, v in previous.items() if k in machine_ids}
            try:
                python_argv = await self._detect_python(on=machine, refresh=refresh)
                payload = json.dumps(
                    {
                        "code": host_code,
                        "payload": {"terminals": machine_sessions, "links": machine_previous},
                    }
                ).encode("utf-8")
                exec_kwargs: dict[str, object] = {"timeout": 20}
                if machine is not None:
                    exec_kwargs["on"] = machine
                result = await self.bridge.exec_with_stdin(
                    [*python_argv, "-c", _HOST_BOOTSTRAP],
                    payload,
                    **exec_kwargs,
                )
                if result.get("exit_code") != 0:
                    stderr_hint = str(result.get("stderr") or "").strip()
                    detail = f": {stderr_hint}" if stderr_hint else ""
                    raise CockpitError(
                        f"Could not read host conversation files{detail}", status_code=502
                    )
                try:
                    scanned = json.loads(result["text"])
                except (KeyError, ValueError) as exc:
                    raise CockpitError(
                        "Invalid host conversation response", status_code=502
                    ) from exc
                scanned_messages.extend(scanned["messages"])
                scanned_links.update(scanned["links"])
                succeeded_machines.add(machine)
            except (CockpitError, OSError, ValueError, TypeError, KeyError) as exc:
                errors.append((machine, exc))

        if errors and not succeeded_machines:
            if len(errors) == 1:
                raise errors[0][1]
            summary = "; ".join(_format_error(machine, exc) for machine, exc in errors)
            raise CockpitError(summary, status_code=502)

        old_messages, old_links = self.messages, self.links
        merged = {message["id"]: message for message in old_messages}
        merged.update((message["id"], message) for message in scanned_messages)
        self.messages = sorted(
            merged.values(),
            key=lambda message: (
                message["session_id"] in self.sessions,
                message["timestamp"],
                message["id"],
            ),
            reverse=True,
        )[: agent_chat_host.MAX_MESSAGES]
        new_links = {
            key: {"transcript": transcript, "pid": self.sessions[key]["pid"]}
            for key, transcript in scanned_links.items()
            if key in self.sessions
        }
        for key, link in old_links.items():
            if (
                key in self.sessions
                and key not in new_links
                and (self.sessions[key].get("machine") or None) not in succeeded_machines
                and link.get("pid") == self.sessions[key]["pid"]
            ):
                new_links[key] = link
        self.links = new_links
        if old_messages != self.messages or old_links != self.links:
            await asyncio.to_thread(self._save)
        if errors:
            summary = "; ".join(_format_error(machine, exc) for machine, exc in errors)
            raise CockpitError(summary, status_code=502)

    def _payload(self):
        live = [session for session in self.sessions.values() if session["live"]]
        sessions = {
            session["id"]: {
                **{
                    field: session[field]
                    for field in (
                        "id",
                        "address",
                        "name",
                        "kind",
                        "live",
                        "status",
                        "parent",
                        "head",
                    )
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
            # Serve-time filter: legacy entries that leaked hc deliveries disappear without
            # rewriting the store file (the prune will remove them eventually). Mirrors the
            # ingest path: the answer and the prompt are each judged on their human text.
            "messages": [
                {**message, "text": answer, "user_text": prompt}
                for message in self.messages
                if message["session_id"] in sessions
                for answer in [agent_chat_host.human_text(message["text"])]
                for prompt in [agent_chat_host.human_text(message.get("user_text", ""))]
                if answer or prompt
            ],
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
