"""Pinned herdr-core RPC identity and one parameterized Ergo launch adapter.

Catalog membership is not a verified route. ``route_verified`` stays false for
all Core catalog harnesses until live-verified. Ordinary launches omit
permission-skip flags. Ambiguous spawn or send outcomes are not retried, and a
shell ``line`` is never used.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from herdr_master.core.catalog import (
    CORE_BYPASS_FLAGS,
    CatalogError,
    build_core_argv,
    effort_phrase,
    get_harness,
    normalize_effort,
    normalize_role,
    supported_harnesses,
)
from herdr_master.herdr.core_client import (
    CoreEndpoint,
    CoreRPCError,
    open_pinned_endpoint,
)

RPC_HELLO = "hello"
RPC_TERMINAL_RUN = "terminal.run"
RPC_TERMINAL_GET = "terminal.get"
RPC_TERMINAL_SEND = "terminal.send"
RPC_TERMINAL_WAIT = "terminal.wait"
RPC_TERMINAL_READ = "terminal.read"
RPC_TERMINAL_LIST = "terminal.list"
RPC_TERMINAL_KILL = "terminal.kill"

REQUIRED_METHODS = frozenset(
    {
        RPC_HELLO,
        RPC_TERMINAL_RUN,
        RPC_TERMINAL_GET,
        RPC_TERMINAL_SEND,
        RPC_TERMINAL_WAIT,
        RPC_TERMINAL_READ,
        RPC_TERMINAL_LIST,
        RPC_TERMINAL_KILL,
    }
)

PROMPT_SEPARATOR = "--"
PROMPT_VISIBILITY = "brief_ref"
PROMPT_STATUS_ARGV_UNCONFIRMED = "argv_unconfirmed"
PROMPT_STATUS_BRIEF_REF = "brief_ref"
LAUNCH_STATE_AWAITING_START = "awaiting_start"
SPAWN_PENDING = "spawn_pending"
FIXED_BOOTSTRAP = (
    "Follow only the run-local brief. Do not request trust or permission changes."
)
_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_TERMINAL_STATES = frozenset({"live", "finished"})
_RESERVED_LABELS = frozenset(
    {
        "herdr.kind",
        "herdr.role",
        "herdr.run",
        "herdr.task",
        "herdr.attempt",
        "herdr.policy",
        "ergo.run",
        "ergo.role",
        "ergo.attempt",
    }
)
_ROLE_POLICY = {
    "scout": "Read-only. Do not modify source files.",
    "architect": "Read-only. Do not modify source files.",
    "reviewer": "Read-only. Do not modify source files.",
    "coder": "Write only inside the worktree.",
    "master": "Read-only. Do not modify source files.",
}

ConnectFn = Callable[[CoreEndpoint], Awaitable[Any]]


class CoreTransportError(Exception):
    """Fail-closed Core transport error. ``address`` is set when a terminal exists."""

    def __init__(self, code: str, message: str, *, address: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.address = address


@dataclass(frozen=True)
class CoreRpcPin:
    """Pinned handshake. A later hello with another generation or core id is a replacement."""

    generation: int
    version: str
    core_id: str
    core_name: str
    methods: frozenset[str]
    framed: bool

    def same_core(self, other: CoreRpcPin) -> bool:
        return self.generation == other.generation and self.core_id == other.core_id


@dataclass(frozen=True)
class CoreTerminalLabels:
    """String labels observed on one terminal. An empty set is not ownership."""

    values: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, str]:
        return dict(self.values)

    def contains(self, expected: Mapping[str, str]) -> bool:
        current = self.as_dict()
        return all(current.get(key) == value for key, value in expected.items())


@dataclass(frozen=True)
class CoreTerminalIdentity:
    """Fields fixed at terminal start. Address alone is not enough after a core restart."""

    address: str
    created_ms: int
    parent: str | None
    argv: tuple[str, ...]
    cwd: str
    program_identity: str
    state: str
    labels: CoreTerminalLabels
    name: str | None = None
    reason: str | None = None
    status: object | None = None

    def matches(self, other: CoreTerminalIdentity) -> bool:
        """Incarnation match. State may change; labels are checked separately."""
        return (
            self.address == other.address
            and self.created_ms == other.created_ms
            and self.parent == other.parent
            and self.argv == other.argv
            and self.cwd == other.cwd
            and self.program_identity == other.program_identity
        )


@dataclass(frozen=True)
class CoreHarnessDescriptor:
    """Harness parameters for the single Core adapter. Not a per-harness pipeline."""

    kind: str
    executable: str
    effort_flag: str | None
    effort_config_key: str | None
    prompt_effort: bool
    permission_flags: tuple[str, ...]
    prompt_separator: str
    prompt_visibility: str
    route_verified: bool
    interactive: bool


@dataclass(frozen=True)
class FirstMessagePin:
    """Observed launch delivery. ``sent`` is not proof the agent started the task."""

    sent: bool
    reason: str | None
    started: bool | None
    turn: int | None


@dataclass(frozen=True)
class CoreLaunch:
    """One launch pinned to a core and a terminal. Prompt processing stays unconfirmed."""

    rpc: CoreRpcPin
    identity: CoreTerminalIdentity
    descriptor: CoreHarnessDescriptor
    argv: tuple[str, ...]
    prompt_status: str
    first_message: FirstMessagePin | None
    argv_fingerprint: str
    state: str


@dataclass(frozen=True)
class CoreSendReceipt:
    """A send that returned a turn. Null ``started`` is not completion or acceptance."""

    turn: int
    started: bool | None
    status: str | None
    identity: CoreTerminalIdentity


def descriptor_for(kind: str) -> CoreHarnessDescriptor:
    """Build the one descriptor type from the catalog spec. Unsupported kinds fail closed."""
    allowed = supported_harnesses(mode="core")
    try:
        spec = get_harness(kind)
    except CatalogError as exc:
        raise CoreTransportError(
            "unsupported_harness",
            f"Harness '{kind}' has no Core Ergo descriptor. "
            f"Expected one of: {', '.join(allowed)}.",
        ) from exc
    if not spec.supports_core or spec.core is None or spec.kind not in allowed:
        raise CoreTransportError(
            "unsupported_harness",
            f"Harness '{spec.kind}' has no Core Ergo descriptor. "
            f"Expected one of: {', '.join(allowed)}.",
        )
    policy = spec.core
    return CoreHarnessDescriptor(
        kind=spec.kind,
        executable=spec.kind,
        effort_flag=policy.effort_flag,
        effort_config_key=policy.effort_config_key,
        prompt_effort=policy.prompt_effort,
        permission_flags=(),
        prompt_separator=policy.prompt_separator,
        prompt_visibility=PROMPT_VISIBILITY,
        route_verified=policy.route_verified,
        interactive=policy.interactive,
    )


def core_descriptors() -> tuple[CoreHarnessDescriptor, ...]:
    """Return one descriptor per Core catalog harness, in catalog order."""
    return tuple(descriptor_for(kind) for kind in supported_harnesses(mode="core"))


def pin_rpc(hello: Mapping[str, Any]) -> CoreRpcPin:
    """Pin protocol generation, core id, and the methods this adapter may call."""
    if not isinstance(hello, Mapping):
        raise CoreTransportError("invalid_hello", "hello result must be an object.")
    generation = hello.get("generation")
    if type(generation) is not int or generation < 0:
        raise CoreTransportError(
            "invalid_hello", "hello.generation must be a non-negative integer."
        )
    version = hello.get("version")
    if not isinstance(version, str) or not version:
        raise CoreTransportError("invalid_hello", "hello.version must be a non-empty string.")
    core = hello.get("core")
    if not isinstance(core, Mapping):
        raise CoreTransportError("invalid_hello", "hello.core must be an object.")
    core_id = core.get("id")
    core_name = core.get("name")
    if not isinstance(core_id, str) or not core_id:
        raise CoreTransportError("invalid_hello", "hello.core.id must be a non-empty string.")
    if not isinstance(core_name, str) or not core_name:
        raise CoreTransportError("invalid_hello", "hello.core.name must be a non-empty string.")
    if hello.get("framed") is not False:
        raise CoreTransportError(
            "framed_unsupported",
            "Core connection must stay in plain mode; framed streams are not supported.",
        )
    methods = hello.get("methods")
    if not isinstance(methods, list) or not all(isinstance(item, str) and item for item in methods):
        raise CoreTransportError("invalid_hello", "hello.methods must be a list of method names.")
    pinned = frozenset(methods)
    missing = REQUIRED_METHODS - pinned
    if missing:
        names = ", ".join(sorted(missing))
        raise CoreTransportError(
            "missing_methods", f"Core hello is missing required methods: {names}."
        )
    if not isinstance(hello.get("features"), list):
        raise CoreTransportError("invalid_hello", "hello.features must be a list.")
    return CoreRpcPin(
        generation=generation,
        version=version,
        core_id=core_id,
        core_name=core_name,
        methods=pinned,
        framed=False,
    )


def assert_same_core(pinned: CoreRpcPin, hello: Mapping[str, Any]) -> CoreRpcPin:
    """Re-pin a hello and refuse a replaced core. Does not mutate."""
    current = pin_rpc(hello)
    if not pinned.same_core(current):
        raise CoreTransportError(
            "core_replaced",
            "Core generation or identity changed; refusing to continue on a different core.",
        )
    return current


def pin_terminal(payload: Mapping[str, Any]) -> CoreTerminalIdentity:
    """Pin the stable terminal fields from a ``terminal.run`` or ``terminal.get`` object."""
    if not isinstance(payload, Mapping):
        raise CoreTransportError("invalid_terminal", "terminal result must be an object.")
    address = _address(payload.get("address"), field="address")
    created_ms = payload.get("created_ms")
    if type(created_ms) is not int or created_ms < 0:
        raise CoreTransportError(
            "invalid_terminal",
            "created_ms must be a non-negative integer.",
            address=address,
        )
    parent = payload.get("parent")
    if parent is not None:
        parent = _address(parent, field="parent")
    argv = payload.get("argv")
    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        raise CoreTransportError(
            "invalid_terminal", "argv must be a list of strings.", address=address
        )
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        raise CoreTransportError(
            "invalid_terminal", "cwd must be a non-empty string.", address=address
        )
    state = payload.get("state")
    if state not in _TERMINAL_STATES:
        raise CoreTransportError(
            "invalid_terminal",
            f"state must be live or finished, got {state!r}.",
            address=address,
        )
    identity = payload.get("identity", "")
    if not isinstance(identity, str):
        raise CoreTransportError(
            "invalid_terminal", "identity must be a string.", address=address
        )
    name = payload.get("name")
    if name is not None and not isinstance(name, str):
        raise CoreTransportError("invalid_terminal", "name must be a string.", address=address)
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise CoreTransportError("invalid_terminal", "reason must be a string.", address=address)
    return CoreTerminalIdentity(
        address=address,
        created_ms=created_ms,
        parent=parent,
        argv=tuple(argv),
        cwd=cwd,
        program_identity=identity,
        state=state,
        labels=_typed_labels(payload.get("labels"), address=address),
        name=name,
        reason=reason,
        status=payload.get("status"),
    )


def pin_first_message(payload: Mapping[str, Any] | None) -> FirstMessagePin | None:
    """Record launch delivery. A missing object means Core did not report one."""
    if payload is None:
        return None
    if not isinstance(payload, Mapping) or type(payload.get("sent")) is not bool:
        raise CoreTransportError("invalid_terminal", "first_message.sent must be a boolean.")
    reason = payload.get("reason")
    started = payload.get("started")
    turn = payload.get("turn")
    if reason is not None and not isinstance(reason, str):
        raise CoreTransportError("invalid_terminal", "first_message.reason must be a string.")
    if started is not None and type(started) is not bool:
        raise CoreTransportError(
            "invalid_terminal", "first_message.started must be a boolean or null."
        )
    if turn is not None and (type(turn) is not int or turn < 0):
        raise CoreTransportError(
            "invalid_terminal",
            "first_message.turn must be a non-negative integer or null.",
        )
    return FirstMessagePin(sent=payload["sent"], reason=reason, started=started, turn=turn)


@dataclass(frozen=True)
class _PreparedLaunch:
    descriptor: CoreHarnessDescriptor
    argv: tuple[str, ...]
    parent: str
    name: str | None
    cwd: str
    labels: dict[str, str]
    query_path: Path | None


class CoreErgoAdapter:
    """Pinned-socket launch path. Never starts Core and never accepts caller prompt text."""

    def __init__(
        self,
        endpoint: CoreEndpoint,
        connect: ConnectFn | None = None,
        *,
        trusted_executables: Mapping[str, Path],
        timeout: float = 10.0,
    ) -> None:
        if not isinstance(endpoint, CoreEndpoint):
            raise CoreTransportError("invalid_request", "endpoint must be a pinned core socket.")
        if timeout <= 0:
            raise CoreTransportError("invalid_request", "timeout must be positive.")
        if not isinstance(trusted_executables, Mapping) or not trusted_executables:
            raise CoreTransportError("invalid_request", "trusted executables are required.")
        self._endpoint = endpoint
        self._timeout = timeout
        self._trusted = {
            str(key): Path(value) for key, value in trusted_executables.items()
        }
        if connect is None:

            async def _default(pinned: CoreEndpoint) -> Any:
                return await open_pinned_endpoint(pinned, timeout=timeout)

            self._connect = _default
        else:
            self._connect = connect

    async def launch(
        self,
        *,
        kind: str,
        model: str,
        brief_path: str | Path,
        cwd: str,
        worktree: str,
        parent: str,
        parent_created_ms: int,
        executable: str,
        run_id: str,
        task_id: str,
        attempt: int,
        role: str = "coder",
        effort: str | None = None,
        name: str | None = None,
        labels: Mapping[str, str] | None = None,
        prompt: str | None = None,
    ) -> CoreLaunch:
        """Launch one agent on the pinned socket. Does not start Core or retry."""
        if prompt is not None:
            raise CoreTransportError("prompt_rejected", "caller prompt text is not accepted.")
        prepared = self._prepare(
            kind=kind,
            model=model,
            brief_path=brief_path,
            cwd=cwd,
            worktree=worktree,
            parent=parent,
            parent_created_ms=parent_created_ms,
            executable=executable,
            run_id=run_id,
            task_id=task_id,
            attempt=attempt,
            role=role,
            effort=effort,
            name=name,
            labels=labels,
        )
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            rpc = pin_rpc(hello)
            parent_payload = await self._checked(
                conn, RPC_TERMINAL_GET, {"terminal": prepared.parent}
            )
            parent_id = pin_terminal(parent_payload)
            if (
                parent_id.address != prepared.parent
                or parent_id.created_ms != parent_created_ms
                or parent_id.state != "live"
            ):
                raise CoreTransportError(
                    "parent_mismatch",
                    "parent terminal is not the pinned live incarnation.",
                )
            run_params: dict[str, Any] = {
                "argv": list(prepared.argv),
                "cwd": prepared.cwd,
                "parent": prepared.parent,
                "labels": prepared.labels,
                "wait": False,
                "no_parent": False,
            }
            if prepared.name is not None:
                run_params["name"] = prepared.name
            spawned = await self._checked(conn, RPC_TERMINAL_RUN, run_params)
            identity = self._require_spawn(
                spawned,
                argv=prepared.argv,
                cwd=prepared.cwd,
                parent=prepared.parent,
            )
            _require_labels(spawned, prepared.labels)
            if identity.reason == SPAWN_PENDING:
                raise CoreTransportError(
                    SPAWN_PENDING,
                    "Core spawn is pending; inspect before retrying.",
                    address=identity.address,
                )
            if identity.state != "live":
                raise CoreTransportError(
                    "launch_not_live",
                    "Core terminal is not live; inspect before retrying.",
                    address=identity.address,
                )
            observed_payload = await self._checked(
                conn, RPC_TERMINAL_GET, {"terminal": identity.address}
            )
            observed = pin_terminal(observed_payload)
            if not identity.matches(observed):
                raise CoreTransportError(
                    "identity_mismatch",
                    "terminal no longer matches the pinned identity.",
                    address=identity.address,
                )
            _require_labels(observed_payload, prepared.labels)
            return CoreLaunch(
                rpc=rpc,
                identity=observed,
                descriptor=prepared.descriptor,
                argv=prepared.argv,
                prompt_status=PROMPT_STATUS_BRIEF_REF,
                first_message=pin_first_message(
                    spawned.get("first_message") if isinstance(spawned, Mapping) else None
                ),
                argv_fingerprint=argv_fingerprint(prepared.argv),
                state=LAUNCH_STATE_AWAITING_START,
            )
        finally:
            await _close_connection(conn)

    async def send(
        self,
        rpc: CoreRpcPin,
        identity: CoreTerminalIdentity,
        text: str,
    ) -> CoreSendReceipt:
        """Send only after the pinned core and terminal still match. Does not retry."""
        if not isinstance(text, str) or not text.strip():
            raise CoreTransportError("invalid_request", "send text must be a non-empty string.")
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            assert_same_core(rpc, hello)
            payload = await self._checked(
                conn, RPC_TERMINAL_GET, {"terminal": identity.address}
            )
            current = pin_terminal(payload)
            sendable = (
                identity.matches(current)
                and current.state == "live"
                and current.reason != SPAWN_PENDING
            )
            if not sendable:
                raise CoreTransportError(
                    "not_sendable",
                    "terminal is not confirmed live; inspect before sending.",
                    address=identity.address,
                )
            result = await self._checked(
                conn,
                RPC_TERMINAL_SEND,
                {"terminal": current.address, "text": text},
            )
            if not isinstance(result, Mapping) or type(result.get("turn")) is not int:
                raise CoreTransportError(
                    "send_ambiguous",
                    "terminal.send returned no turn; inspect before retrying.",
                    address=current.address,
                )
            started = result.get("started")
            status = result.get("status")
            if started is not None and type(started) is not bool:
                raise CoreTransportError(
                    "send_ambiguous",
                    "terminal.send started must be a boolean or null.",
                    address=current.address,
                )
            if status is not None and not isinstance(status, str):
                raise CoreTransportError(
                    "send_ambiguous",
                    "terminal.send status must be a string or null.",
                    address=current.address,
                )
            return CoreSendReceipt(
                turn=result["turn"],
                started=started,
                status=status,
                identity=current,
            )
        finally:
            await _close_connection(conn)

    async def get_terminal(
        self,
        rpc: CoreRpcPin,
        address: str,
    ) -> CoreTerminalIdentity | None:
        """Reconnect read-only. ``None`` only for a verified not_found result."""
        target = _address(address, field="terminal")
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            assert_same_core(rpc, hello)
            try:
                payload = await self._raw(conn, RPC_TERMINAL_GET, {"terminal": target})
            except CoreRPCError as exc:
                if isinstance(exc.data, dict) and exc.data.get("kind") == "not_found":
                    return None
                raise CoreTransportError(
                    "unknown",
                    "terminal.get outcome unknown; inspect before retrying.",
                ) from None
            except CoreTransportError:
                raise
            except Exception:
                raise CoreTransportError(
                    "unknown",
                    "terminal.get outcome unknown; inspect before retrying.",
                ) from None
            identity = pin_terminal(payload)
            if not isinstance(identity.labels, CoreTerminalLabels):
                raise CoreTransportError("invalid_terminal", "terminal labels are missing.")
            return identity
        finally:
            await _close_connection(conn)

    async def read_terminal(
        self,
        rpc: CoreRpcPin,
        address: str,
        *,
        lines: int = 200,
    ) -> dict[str, Any]:
        """Read a bounded transcript view from a terminal on the pinned core."""
        target = _address(address, field="terminal")
        if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 2000:
            raise CoreTransportError(
                "invalid_terminal",
                "terminal.read lines must be an integer between 1 and 2000.",
                address=target,
            )
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            assert_same_core(rpc, hello)
            payload = await self._checked(
                conn, RPC_TERMINAL_READ, {"terminal": target, "lines": lines}
            )
            if not isinstance(payload, Mapping) or not isinstance(payload.get("text"), str):
                raise CoreTransportError(
                    "unknown",
                    "terminal.read returned an invalid body.",
                    address=target,
                )
            return {
                "address": target,
                "lines": lines,
                "truncated": bool(payload.get("truncated")),
                "text": payload["text"],
            }
        finally:
            await _close_connection(conn)

    async def list_terminals(self, rpc: CoreRpcPin) -> tuple[CoreTerminalIdentity, ...]:
        """List terminals on the pinned core, including typed labels. Does not mutate."""
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            assert_same_core(rpc, hello)
            payload = await self._checked(conn, RPC_TERMINAL_LIST, {})
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, Mapping) and isinstance(payload.get("terminals"), list):
                rows = payload["terminals"]
            else:
                raise CoreTransportError(
                    "unknown",
                    "terminal.list outcome unknown; inspect before retrying.",
                )
            pinned = tuple(pin_terminal(row) for row in rows)
            if any(not isinstance(item.labels, CoreTerminalLabels) for item in pinned):
                raise CoreTransportError("invalid_terminal", "terminal labels are missing.")
            return pinned
        finally:
            await _close_connection(conn)

    async def kill_owned(
        self,
        rpc: CoreRpcPin,
        identity: CoreTerminalIdentity,
        *,
        parent: str,
        labels: Mapping[str, str],
    ) -> CoreTerminalIdentity | None:
        """Stop one owned live child and observe the result on the same connection.

        Returns the finished incarnation, or ``None`` only for a verified not_found.
        Does not retry or kill a replacement.
        """
        expected_parent = _address(parent, field="parent")
        expected = _owned_labels(labels)
        if identity.parent != expected_parent or not _ownership_matches(identity.labels, expected):
            raise CoreTransportError(
                "not_owned",
                "terminal is not the pinned live child.",
                address=identity.address,
            )
        conn = await self._open()
        try:
            hello = await self._checked(conn, RPC_HELLO, {"framed": False})
            assert_same_core(rpc, hello)
            payload = await self._checked(
                conn, RPC_TERMINAL_GET, {"terminal": identity.address}
            )
            current = pin_terminal(payload)
            owned = (
                identity.matches(current)
                and current.state == "live"
                and current.parent == expected_parent
                and _ownership_matches(current.labels, expected)
            )
            if not owned:
                raise CoreTransportError(
                    "not_owned",
                    "terminal is not the pinned live child.",
                    address=identity.address,
                )
            await self._checked(conn, RPC_TERMINAL_KILL, {"terminal": current.address})
            return await self._observe_kill(conn, identity)
        finally:
            await _close_connection(conn)

    async def _observe_kill(
        self,
        conn: Any,
        identity: CoreTerminalIdentity,
    ) -> CoreTerminalIdentity | None:
        try:
            payload = await self._raw(conn, RPC_TERMINAL_GET, {"terminal": identity.address})
        except CoreRPCError as exc:
            if isinstance(exc.data, dict) and exc.data.get("kind") == "not_found":
                return None
            raise CoreTransportError(
                "kill_unverified",
                "terminal.kill outcome unknown; inspect before retrying.",
                address=identity.address,
            ) from None
        except CoreTransportError:
            raise
        except Exception:
            raise CoreTransportError(
                "kill_unverified",
                "terminal.kill outcome unknown; inspect before retrying.",
                address=identity.address,
            ) from None
        try:
            observed = pin_terminal(payload)
        except CoreTransportError as exc:
            if exc.code != "invalid_terminal":
                raise
            raise CoreTransportError(
                "kill_unverified",
                "terminal.kill outcome unknown; inspect before retrying.",
                address=identity.address,
            ) from None
        if identity.matches(observed) and observed.state == "finished":
            return observed
        raise CoreTransportError(
            "kill_unverified",
            "terminal.kill outcome unknown; inspect before retrying.",
            address=identity.address,
        )

    def _prepare(
        self,
        *,
        kind: str,
        model: str,
        brief_path: str | Path,
        cwd: str,
        worktree: str,
        parent: str,
        parent_created_ms: int,
        executable: str,
        run_id: str,
        task_id: str,
        attempt: int,
        role: str,
        effort: str | None,
        name: str | None,
        labels: Mapping[str, str] | None,
    ) -> _PreparedLaunch:
        if type(parent_created_ms) is not int or parent_created_ms < 0:
            raise CoreTransportError(
                "invalid_request", "parent_created_ms must be a non-negative integer."
            )
        if type(attempt) is not int or attempt < 1:
            raise CoreTransportError("invalid_request", "attempt must be a positive integer.")
        try:
            role_key = normalize_role(role)
        except CatalogError as exc:
            raise CoreTransportError("invalid_role", "role is not supported.") from exc
        if role_key == "watcher":
            raise CoreTransportError(
                "watcher_unsupported",
                "Core watcher descriptors are not supported; use hc wait directly.",
            )
        if role_key not in _ROLE_POLICY:
            raise CoreTransportError("invalid_role", "role is not supported.")
        descriptor = descriptor_for(kind)
        if not isinstance(cwd, str) or not cwd.startswith("/") or cwd != worktree:
            raise CoreTransportError("invalid_request", "cwd must be the absolute worktree.")
        resolved_parent = _address(parent, field="parent")
        resolved_name = _name(name)
        run_token = _token(run_id, "run_id")
        task_token = _token(task_id, "task_id")
        pinned = self._pinned_executable(descriptor.kind, executable)
        brief = _private_brief(brief_path)
        bound = _bound_labels(
            descriptor.kind,
            role_key,
            run_token,
            task_token,
            attempt,
            labels,
        )
        query_path = None
        query_ref = None
        if descriptor.kind == "hermes":
            text = _bootstrap_text(
                role_key,
                os.fspath(brief),
                normalize_effort(effort),
                prefix_effort=descriptor.prompt_effort,
            )
            query_path = _write_query(brief.parent, attempt, text)
            query_ref = os.fspath(query_path)
        try:
            argv = _core_argv(
                descriptor=descriptor,
                executable=os.fspath(pinned),
                model=model,
                effort=effort,
                role=role_key,
                brief_path=os.fspath(brief),
                query_path=query_ref,
            )
        except CatalogError as exc:
            raise CoreTransportError("invalid_binding", "model binding is not allowed.") from exc
        return _PreparedLaunch(
            descriptor,
            argv,
            resolved_parent,
            resolved_name,
            cwd,
            bound,
            query_path,
        )

    def _pinned_executable(self, kind: str, executable: str) -> Path:
        if not isinstance(executable, str) or not executable.startswith("/"):
            raise CoreTransportError("unverified_executable", "executable must be an absolute pin.")
        pinned = self._trusted.get(kind)
        path = Path(executable)
        if pinned is None or path != pinned or any(part in {".", ".."} for part in path.parts):
            raise CoreTransportError("unverified_executable", "executable is not pinned.")
        try:
            linked = path.is_symlink()
            info = path.lstat()
        except OSError:
            raise CoreTransportError(
                "unverified_executable", "executable is not available."
            ) from None
        if (
            linked
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or not os.access(path, os.X_OK)
        ):
            raise CoreTransportError(
                "unverified_executable", "executable is not a private runnable file."
            )
        return path

    def _require_spawn(
        self,
        spawned: Any,
        *,
        argv: tuple[str, ...],
        cwd: str,
        parent: str,
    ) -> CoreTerminalIdentity:
        identity = pin_terminal(spawned)
        if identity.parent != parent or identity.cwd != cwd or identity.argv != argv:
            raise CoreTransportError(
                "identity_mismatch",
                "terminal does not match parent, cwd, or argv.",
                address=identity.address,
            )
        return identity

    async def _open(self) -> Any:
        try:
            return await self._connect(self._endpoint)
        except CoreTransportError:
            raise
        except Exception:
            raise CoreTransportError("unavailable", "pinned core is not reachable.") from None

    async def _raw(self, conn: Any, method: str, params: Mapping[str, Any]) -> Any:
        if method not in REQUIRED_METHODS:
            raise CoreTransportError("unexpected_method", "Refusing unpinned method.")
        return await conn.call(method, dict(params))

    async def _checked(self, conn: Any, method: str, params: Mapping[str, Any]) -> Any:
        try:
            return await self._raw(conn, method, params)
        except CoreTransportError:
            raise
        except Exception:
            raise CoreTransportError(
                "rpc_failed",
                f"{method} failed or outcome unknown; inspect before retrying.",
            ) from None


def argv_fingerprint(argv: tuple[str, ...]) -> str:
    """Fingerprint sent argv without retaining the raw command in a receipt."""
    return hashlib.sha256(b"\0".join(part.encode() for part in argv)).hexdigest()


def redacted_receipt(launch: CoreLaunch) -> dict[str, Any]:
    """Receipt safe to persist. Omits argv, brief contents, and remote error text."""
    return {
        "core_id": launch.rpc.core_id,
        "generation": launch.rpc.generation,
        "address": launch.identity.address,
        "created_ms": launch.identity.created_ms,
        "parent": launch.identity.parent,
        "argv_fingerprint": launch.argv_fingerprint,
        "state": launch.state,
        "prompt_status": launch.prompt_status,
    }


def _typed_labels(value: object, *, address: str) -> CoreTerminalLabels:
    if not isinstance(value, Mapping) or not all(
        isinstance(key, str) and key and isinstance(item, str) for key, item in value.items()
    ):
        raise CoreTransportError(
            "invalid_terminal",
            "labels must be a mapping of non-empty strings.",
            address=address,
        )
    return CoreTerminalLabels(tuple(value.items()))


def _owned_labels(value: Mapping[str, str]) -> Mapping[str, str]:
    """Ownership requires matching run and attempt labels, not a role-only subset."""
    if not isinstance(value, Mapping) or not all(
        isinstance(key, str) and key and isinstance(item, str) and item
        for key, item in value.items()
    ):
        raise CoreTransportError(
            "not_owned", "owned kill requires matching run and attempt labels."
        )
    owned = dict(value)
    for left, right in (("herdr.run", "ergo.run"), ("herdr.attempt", "ergo.attempt")):
        if not owned.get(left) or owned.get(left) != owned.get(right):
            raise CoreTransportError(
                "not_owned", "owned kill requires matching run and attempt labels."
            )
    return owned


def _ownership_matches(labels: CoreTerminalLabels, expected: Mapping[str, str]) -> bool:
    current = labels.as_dict()
    return all(
        current.get(key) == expected[key]
        for key in ("herdr.run", "ergo.run", "herdr.attempt", "ergo.attempt")
    )


def _address(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char.isspace() for char in value):
        raise CoreTransportError("invalid_terminal", f"{field} must be a non-empty address.")
    return value


def _name(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
        raise CoreTransportError(
            "invalid_request",
            "name must be 1-32 characters of a-z, 0-9, hyphen, or underscore.",
        )
    return value


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char.isspace() for char in value):
        raise CoreTransportError("invalid_request", f"{field} must be a non-empty token.")
    return value


def _bound_labels(
    kind: str,
    role: str,
    run_id: str,
    task_id: str,
    attempt: int,
    extra: Mapping[str, str] | None,
) -> dict[str, str]:
    policy = "worktree-write" if role == "coder" else "read-only"
    labels = {
        "herdr.kind": kind,
        "herdr.role": role,
        "herdr.run": run_id,
        "herdr.task": task_id,
        "herdr.attempt": str(attempt),
        "herdr.policy": policy,
        "ergo.run": run_id,
        "ergo.role": role,
        "ergo.attempt": str(attempt),
    }
    if extra is None:
        return labels
    if not isinstance(extra, Mapping) or not all(
        isinstance(key, str) and key and isinstance(item, str) for key, item in extra.items()
    ):
        raise CoreTransportError(
            "invalid_request", "labels must be a mapping of non-empty strings."
        )
    for key, item in extra.items():
        if key in _RESERVED_LABELS and labels[key] != item:
            raise CoreTransportError(
                "invalid_request", "reserved launch labels cannot be overridden."
            )
    labels.update(extra)
    return labels


def _require_labels(payload: Any, expected: Mapping[str, str]) -> None:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("labels"), Mapping):
        raise CoreTransportError("invalid_terminal", "terminal labels are missing.")
    labels = payload["labels"]
    if any(labels.get(key) != value for key, value in expected.items()):
        raise CoreTransportError("identity_mismatch", "terminal labels do not match the launch.")


def _bootstrap_text(
    role: str,
    brief_path: str,
    effort: str | None,
    *,
    prefix_effort: bool,
) -> str:
    text = f"{FIXED_BOOTSTRAP}\n{_ROLE_POLICY[role]}\n{brief_path}"
    if prefix_effort:
        phrase = effort_phrase(effort)
        if phrase:
            text = f"{phrase}\n\n{text}"
    return text


def _core_argv(
    *,
    descriptor: CoreHarnessDescriptor,
    executable: str,
    model: str,
    effort: str | None,
    role: str,
    brief_path: str,
    query_path: str | None,
) -> tuple[str, ...]:
    kind = descriptor.kind
    effort_key = normalize_effort(effort)
    try:
        if kind == "hermes":
            if not query_path:
                raise CoreTransportError("invalid_request", "Hermes query file is required.")
            argv = tuple(
                build_core_argv(
                    kind,
                    model,
                    effort_key,
                    executable=executable,
                    query_path=query_path,
                    skip_permissions=False,
                )
            )
        else:
            text = _bootstrap_text(role, brief_path, effort_key, prefix_effort=False)
            argv = tuple(
                build_core_argv(
                    kind,
                    model,
                    effort_key,
                    executable=executable,
                    prompt_text=text,
                    skip_permissions=False,
                )
            )
    except CatalogError as exc:
        if "permission-bypass" in str(exc):
            raise CoreTransportError(
                "permission_bypass", "unsafe launch flags are not allowed."
            ) from exc
        raise
    if any(item in CORE_BYPASS_FLAGS or item in {"sh", "-c"} for item in argv):
        raise CoreTransportError("permission_bypass", "unsafe launch flags are not allowed.")
    return argv


def _private_brief(path: str | Path) -> Path:
    if not isinstance(path, (str, Path)):
        raise CoreTransportError("unsafe_brief", "brief path is not private.")
    brief = Path(path)
    if not brief.is_absolute() or any(part in {".", ".."} for part in brief.parts):
        raise CoreTransportError("unsafe_brief", "brief path must be absolute and canonical.")
    current = Path(brief.anchor)
    for part in brief.parts[1:]:
        current = current / part
        try:
            linked = current.is_symlink()
        except OSError:
            raise CoreTransportError("unsafe_brief", "brief path is not available.") from None
        if linked:
            raise CoreTransportError("unsafe_brief", "brief path contains a symlink.")
    if Path(os.path.realpath(brief)) != brief:
        raise CoreTransportError("unsafe_brief", "brief path is not canonical.")
    try:
        info = brief.lstat()
        parent = brief.parent.lstat()
    except OSError:
        raise CoreTransportError("unsafe_brief", "brief path is not available.") from None
    private = (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o600
        and stat.S_ISDIR(parent.st_mode)
        and parent.st_uid == os.getuid()
        and stat.S_IMODE(parent.st_mode) == 0o700
    )
    if not private:
        raise CoreTransportError(
            "unsafe_brief", "brief must be mode 0600 in a mode 0700 directory."
        )
    return brief


def _write_query(directory: Path, attempt: int, text: str) -> Path:
    target = directory / f"hermes-query-{attempt}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(target, flags, 0o600)
    except OSError:
        raise CoreTransportError(
            "unsafe_brief", "Hermes query file could not be created."
        ) from None
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    info = target.lstat()
    if target.is_symlink() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise CoreTransportError("unsafe_brief", "Hermes query file is not private.")
    return target


async def _close_connection(conn: Any) -> None:
    closer = getattr(conn, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        return
