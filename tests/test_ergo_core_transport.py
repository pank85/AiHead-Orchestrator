"""Unit tests for the pinned Core socket and the private-brief Ergo adapter."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from herdr_master.core.catalog import build_agent_args, effort_phrase, supported_harnesses
from herdr_master.herdr import core_client
from herdr_master.herdr.core_client import (
    CoreClientError,
    CoreRPCError,
    open_pinned_core,
    pin_endpoint,
    resolve_pinned_socket,
    resolve_session_socket,
)
from herdr_master.pipeline.ergo_core_transport import (
    FIXED_BOOTSTRAP,
    LAUNCH_STATE_AWAITING_START,
    PROMPT_STATUS_BRIEF_REF,
    REQUIRED_METHODS,
    CoreEndpoint,
    CoreErgoAdapter,
    CoreRpcPin,
    CoreTerminalIdentity,
    CoreTerminalLabels,
    CoreTransportError,
    argv_fingerprint,
    assert_same_core,
    core_descriptors,
    descriptor_for,
    pin_rpc,
    pin_terminal,
    redacted_receipt,
)

PARENT = "t1"
CWD = "/repo"
_OWNED_LABELS = {
    "herdr.run": "run-1",
    "ergo.run": "run-1",
    "herdr.attempt": "1",
    "ergo.attempt": "1",
}
PARENT_CREATED = 1690000000000
CHILD_CREATED = 1700000000000
SECRET = "brief-secret-do-not-leak"
SEPARATORS = {
    "pi": "--",
    "claude": "--",
    "agy": "--prompt-interactive",
    "opencode": "--prompt",
    "hermes": "--query-file",
    "codex": "--",
    "gemini": "--prompt-interactive",
    "kilo": "--",
}
RECIPES = (
    ("pi", "openai-codex/gpt-6.1-sol", "high"),
    ("agy", "gemini-3.8-flash-medium", None),
    ("claude", "claude-sonnet", "high"),
    ("opencode", "openai/gpt", "low"),
    ("hermes", "openai/gpt", "medium"),
    ("codex", "o3", None),
    ("gemini", "gemini-2.5-pro", None),
    ("kilo", "kilo/kilo-auto/free", "high"),
)
ROLES = ("scout", "architect", "coder", "reviewer")


def _hello(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "generation": 3,
        "version": "1.2.0",
        "core": {"id": "core-a", "name": "local"},
        "framed": False,
        "methods": sorted(REQUIRED_METHODS),
        "features": [],
    }
    payload.update(overrides)
    return payload


def _parent() -> dict[str, Any]:
    return {
        "address": PARENT,
        "labels": {},
        "argv": ["coordinator"],
        "cwd": CWD,
        "state": "live",
        "created_ms": PARENT_CREATED,
        "parent": None,
        "identity": "",
        "reason": None,
        "name": "coordinator",
    }


def _terminal(argv: list[str], **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "address": "t7",
        "labels": {"herdr.kind": "pi", "herdr.role": "coder"},
        "argv": argv,
        "cwd": CWD,
        "state": "live",
        "created_ms": CHILD_CREATED,
        "parent": PARENT,
        "identity": "",
        "reason": None,
        "name": "coder-1",
    }
    payload.update(overrides)
    return payload


class ScriptedCore:
    def __init__(self, script: list[tuple[str, Any]]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = 0

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((method, {} if params is None else params))
        if not self.script:
            raise RuntimeError(SECRET)
        expected, result = self.script.pop(0)
        if expected != method:
            raise RuntimeError(SECRET)
        if isinstance(result, Exception):
            raise result
        return result

    async def aclose(self) -> None:
        self.closed += 1


class ConnectingCore(ScriptedCore):
    def __init__(self, script: list[tuple[str, Any]], connects: list[int]) -> None:
        super().__init__(script)
        self._connects = connects

    async def __call__(self, _endpoint: CoreEndpoint) -> ScriptedCore:
        self._connects.append(1)
        return self


def _policy(role: str) -> str:
    if role == "coder":
        return "Write only inside the worktree."
    return "Read-only. Do not modify source files."


def _bootstrap(role: str, brief: str, *, prefix: str | None = None) -> str:
    text = f"{FIXED_BOOTSTRAP}\n{_policy(role)}\n{brief}"
    if prefix:
        return f"{prefix}\n\n{text}"
    return text


def _private_brief(tmp_path: Path, name: str = "brief.txt") -> Path:
    directory = tmp_path / "private"
    directory.mkdir()
    directory.chmod(0o700)
    path = directory / name
    path.write_text(SECRET)
    path.chmod(0o600)
    return path


def _executable(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / kind
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _adapter(
    tmp_path: Path,
    script: list[tuple[str, Any]],
    *,
    kinds: tuple[str, ...] = ("pi", "agy", "claude", "opencode", "hermes", "codex", "gemini", "kilo"),
) -> tuple[CoreErgoAdapter, ConnectingCore, list[int]]:
    connects: list[int] = []
    conn = ConnectingCore(script, connects)
    trusted = {kind: _executable(tmp_path, kind) for kind in kinds}
    adapter = CoreErgoAdapter(
        CoreEndpoint(Path("/tmp/pinned.sock"), 1, 2),
        conn,
        trusted_executables=trusted,
        timeout=2.0,
    )
    return adapter, conn, connects


def _launch_script(
    argv: list[str], labels: dict[str, str], **overrides: Any
) -> list[tuple[str, Any]]:
    spawned = _terminal(argv, labels=labels, **overrides)
    return [
        ("hello", _hello()),
        ("terminal.get", _parent()),
        ("terminal.run", spawned),
        ("terminal.get", spawned),
    ]


async def _launch(adapter: CoreErgoAdapter, kind: str, brief: Path, **overrides: Any):
    trusted = adapter._trusted[kind]
    params = {
        "kind": kind,
        "model": dict((item[0], item[1]) for item in RECIPES)[kind],
        "brief_path": brief,
        "cwd": CWD,
        "worktree": CWD,
        "parent": PARENT,
        "parent_created_ms": PARENT_CREATED,
        "executable": os.fspath(trusted),
        "run_id": "run-1",
        "task_id": "task-1",
        "attempt": 1,
        "role": "coder",
        "effort": dict((item[0], item[2]) for item in RECIPES)[kind],
        "name": "coder-1",
    }
    params.update(overrides)
    return await adapter.launch(**params)


@pytest.mark.parametrize(
    "kind", ["agy", "pi", "claude", "opencode", "codex", "gemini", "hermes", "kilo"]
)
def test_one_descriptor_type_for_each_core_harness(kind: str) -> None:
    descriptor = descriptor_for(kind)
    assert type(descriptor) is type(core_descriptors()[0])
    assert descriptor.kind == kind
    assert descriptor.route_verified is False
    assert descriptor.interactive is True
    assert descriptor.prompt_separator == SEPARATORS[kind]
    assert descriptor.prompt_visibility == "brief_ref"
    assert descriptor.permission_flags == ()


def test_descriptors_follow_catalog_order_and_reject_unknown_kinds() -> None:
    assert [item.kind for item in core_descriptors()] == supported_harnesses(mode="core")
    assert len(core_descriptors()) == 8
    for kind in ("codex", "gemini", "kilo"):
        descriptor = descriptor_for(kind)
        assert descriptor.kind == kind
        assert descriptor.route_verified is False
        assert descriptor.permission_flags == ()
    with pytest.raises(CoreTransportError) as caught:
        descriptor_for("unknown-harness")
    assert caught.value.code == "unsupported_harness"


def test_pin_rpc_requires_generation_core_id_plain_mode_and_methods() -> None:
    pinned = pin_rpc(_hello())
    assert pinned == CoreRpcPin(3, "1.2.0", "core-a", "local", REQUIRED_METHODS, False)
    with pytest.raises(CoreTransportError) as framed:
        pin_rpc(_hello(framed=True))
    assert framed.value.code == "framed_unsupported"
    with pytest.raises(CoreTransportError) as missing:
        pin_rpc(_hello(methods=["hello", "terminal.run"]))
    assert missing.value.code == "missing_methods"
    with pytest.raises(CoreTransportError):
        pin_rpc(_hello(generation=True))
    with pytest.raises(CoreTransportError):
        pin_rpc(_hello(core={"id": "", "name": "local"}))


def test_replaced_core_is_refused() -> None:
    pinned = pin_rpc(_hello())
    assert assert_same_core(pinned, _hello(version="9")).core_id == "core-a"
    with pytest.raises(CoreTransportError) as replaced:
        assert_same_core(pinned, _hello(generation=4))
    assert replaced.value.code == "core_replaced"
    with pytest.raises(CoreTransportError):
        assert_same_core(pinned, _hello(core={"id": "core-b", "name": "local"}))


def test_terminal_pin_keeps_fixed_start_fields() -> None:
    identity = pin_terminal(_terminal(["/bin/pi", "--", "task"]))
    assert identity.labels.as_dict() == {"herdr.kind": "pi", "herdr.role": "coder"}
    assert identity == CoreTerminalIdentity(
        address="t7",
        created_ms=CHILD_CREATED,
        parent=PARENT,
        argv=("/bin/pi", "--", "task"),
        cwd=CWD,
        program_identity="",
        state="live",
        labels=CoreTerminalLabels((("herdr.kind", "pi"), ("herdr.role", "coder"))),
        name="coder-1",
        reason=None,
    )
    with pytest.raises(CoreTransportError):
        pin_terminal(_terminal(["/bin/pi"], state="starting"))


def test_launch_cannot_enable_permission_bypass() -> None:
    assert "skip_permissions" not in CoreErgoAdapter.launch.__annotations__
    for kind in ("agy", "claude", "hermes", "pi", "opencode", "codex", "gemini", "kilo"):
        assert descriptor_for(kind).permission_flags == ()
        argv = build_agent_args(kind, "openai/gpt", None, skip_permissions=False)
        assert "--yolo" not in argv
        assert "--dangerously-skip-permissions" not in argv
        assert "--auto" not in argv


@pytest.mark.parametrize(("kind", "model", "effort"), RECIPES)
@pytest.mark.parametrize("role", ROLES)
async def test_matrix_uses_private_brief_ref_and_one_connection(
    tmp_path: Path, kind: str, model: str, effort: str | None, role: str
) -> None:
    brief = _private_brief(tmp_path, "brief $HOME.txt")
    adapter, conn, connects = _adapter(tmp_path, [])
    labels = {
        "herdr.kind": kind,
        "herdr.role": role,
        "herdr.run": "run-1",
        "herdr.task": "task-1",
        "herdr.attempt": "1",
        "herdr.policy": "worktree-write" if role == "coder" else "read-only",
        "ergo.run": "run-1",
        "ergo.role": role,
        "ergo.attempt": "1",
    }
    descriptor = descriptor_for(kind)
    prefix = effort_phrase(effort) if descriptor.prompt_effort else None
    text = _bootstrap(role, os.fspath(brief), prefix=prefix)
    agent_args = list(build_agent_args(kind, model, effort, skip_permissions=False))
    if descriptor.effort_flag and effort and descriptor.effort_flag not in agent_args:
        agent_args.extend([descriptor.effort_flag, effort])
    executable = os.fspath(adapter._trusted[kind])
    if kind == "hermes":
        query = os.fspath(brief.parent / "hermes-query-1")
        argv = [executable, "chat", *agent_args, "--query-file", query]
    elif kind in {"agy", "gemini"}:
        argv = [executable, *agent_args, "--prompt-interactive", text]
    elif kind == "opencode":
        argv = [executable, *agent_args, "--prompt", text]
    else:
        argv = [executable, *agent_args, "--", text]
    assert "--effort" not in argv or descriptor.effort_flag == "--effort"
    conn.script = _launch_script(argv, labels)
    launch = await _launch(adapter, kind, brief, role=role, effort=effort, model=model)
    assert connects == [1]
    assert conn.closed == 1
    assert [call[0] for call in conn.calls] == [
        "hello",
        "terminal.get",
        "terminal.run",
        "terminal.get",
    ]
    sent = conn.calls[2][1]["argv"]
    assert sent == argv
    assert SECRET not in json.dumps(sent)
    assert SECRET not in json.dumps(conn.calls[2][1]["labels"])
    assert "sh" not in sent and "-c" not in sent
    assert (
        "--yolo" not in sent
        and "--dangerously-skip-permissions" not in sent
        and "--auto" not in sent
    )
    assert launch.state == LAUNCH_STATE_AWAITING_START
    assert launch.prompt_status == PROMPT_STATUS_BRIEF_REF
    assert launch.descriptor.route_verified is False
    receipt = redacted_receipt(launch)
    assert "argv" not in receipt
    assert receipt["argv_fingerprint"] == argv_fingerprint(tuple(argv))
    assert SECRET not in json.dumps(receipt)
    if kind == "hermes":
        query_path = Path(sent[-1])
        assert sent[-2] == "--query-file"
        assert query_path.read_text() == text
        assert stat.S_IMODE(query_path.stat().st_mode) == 0o600
        assert SECRET not in query_path.read_text()
        assert os.fspath(brief) in query_path.read_text()
    else:
        assert sent[-1] == text
        assert os.fspath(brief) in sent[-1]


async def test_core_run_state_labels_merge_identity_and_keep_token(tmp_path: Path) -> None:
    brief = _private_brief(tmp_path)
    adapter, conn, connects = _adapter(tmp_path, [])
    bound = {
        "herdr.kind": "pi",
        "herdr.role": "coder",
        "herdr.run": "run-1",
        "herdr.task": "task-1",
        "herdr.attempt": "1",
        "herdr.policy": "worktree-write",
        "ergo.run": "run-1",
        "ergo.role": "coder",
        "ergo.attempt": "1",
    }
    executable = os.fspath(adapter._trusted["pi"])
    text = _bootstrap("coder", os.fspath(brief))
    argv = [
        executable,
        *build_agent_args("pi", "openai-codex/gpt-6.1-sol", "high", skip_permissions=False),
        "--",
        text,
    ]
    conn.script = _launch_script(argv, {**bound, "ergo.token": "tok-1"})
    launch = await _launch(
        adapter,
        "pi",
        brief,
        labels={
            "ergo.run": "run-1",
            "ergo.role": "coder",
            "ergo.attempt": "1",
            "ergo.token": "tok-1",
        },
    )
    assert connects == [1]
    assert launch.state == LAUNCH_STATE_AWAITING_START
    sent = conn.calls[2][1]["labels"]
    assert sent["ergo.token"] == "tok-1"
    assert sent["herdr.run"] == "run-1"


async def test_conflicting_reserved_label_is_still_rejected(tmp_path: Path) -> None:
    brief = _private_brief(tmp_path)
    adapter, conn, connects = _adapter(tmp_path, [])
    with pytest.raises(CoreTransportError) as caught:
        await _launch(adapter, "pi", brief, labels={"ergo.run": "run-2"})
    assert caught.value.code == "invalid_request"
    assert "reserved launch labels" in str(caught.value)
    assert connects == []


async def test_caller_prompt_and_bad_executable_do_not_connect(tmp_path: Path) -> None:
    brief = _private_brief(tmp_path)
    adapter, conn, connects = _adapter(tmp_path, [])
    with pytest.raises(CoreTransportError) as rejected:
        await _launch(adapter, "pi", brief, prompt=SECRET)
    assert rejected.value.code == "prompt_rejected"
    assert SECRET not in str(rejected.value)
    assert connects == []
    with pytest.raises(CoreTransportError) as unverified:
        await _launch(adapter, "pi", brief, executable="/tmp/not-pinned")
    assert unverified.value.code == "unverified_executable"
    assert connects == []


async def test_rpc_failure_is_redacted_and_not_retried(tmp_path: Path) -> None:
    brief = _private_brief(tmp_path)
    adapter, conn, connects = _adapter(
        tmp_path, [("hello", RuntimeError(SECRET))]
    )
    with pytest.raises(CoreTransportError) as caught:
        await _launch(adapter, "pi", brief)
    assert caught.value.code == "rpc_failed"
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert connects == [1]
    assert [call[0] for call in conn.calls] == ["hello"]
    assert conn.closed == 1


async def test_spawn_pending_does_not_retry_or_confirm(tmp_path: Path) -> None:
    brief = _private_brief(tmp_path)
    adapter, conn, connects = _adapter(tmp_path, [])
    labels = {
        "herdr.kind": "pi",
        "herdr.role": "coder",
        "herdr.run": "run-1",
        "herdr.task": "task-1",
        "herdr.attempt": "1",
        "herdr.policy": "worktree-write",
        "ergo.run": "run-1",
        "ergo.role": "coder",
        "ergo.attempt": "1",
    }
    executable = os.fspath(adapter._trusted["pi"])
    text = _bootstrap("coder", os.fspath(brief))
    argv = [
        executable,
        *build_agent_args("pi", "openai-codex/gpt-6.1-sol", "high", skip_permissions=False),
        "--",
        text,
    ]
    spawned = _terminal(argv, labels=labels, reason="spawn_pending", state="live")
    conn.script = [("hello", _hello()), ("terminal.get", _parent()), ("terminal.run", spawned)]
    with pytest.raises(CoreTransportError) as caught:
        await _launch(adapter, "pi", brief)
    assert caught.value.code == "spawn_pending"
    assert connects == [1]
    assert [call[0] for call in conn.calls] == ["hello", "terminal.get", "terminal.run"]


async def test_not_found_is_absence_and_other_errors_are_unknown(tmp_path: Path) -> None:
    adapter, conn, _connects = _adapter(tmp_path, [])
    rpc = pin_rpc(_hello())
    conn.script = [
        ("hello", _hello()),
        ("terminal.get", CoreRPCError(-32000, SECRET, {"kind": "not_found"})),
    ]
    assert await adapter.get_terminal(rpc, "missing") is None
    conn.script = [
        ("hello", _hello()),
        ("terminal.get", CoreRPCError(-32000, SECRET, {"kind": "boom"})),
    ]
    with pytest.raises(CoreTransportError) as caught:
        await adapter.get_terminal(rpc, "missing")
    assert caught.value.code == "unknown"
    assert SECRET not in str(caught.value)


def _owned_terminal(argv: list[str], **overrides: Any) -> dict[str, Any]:
    labels = {
        "herdr.kind": "pi",
        "herdr.role": "coder",
        **_OWNED_LABELS,
    }
    labels.update(overrides.pop("labels", {}))
    return _terminal(argv, labels=labels, **overrides)


async def test_send_and_kill_use_one_connection_and_do_not_repeat(tmp_path: Path) -> None:
    adapter, conn, connects = _adapter(tmp_path, [])
    identity = pin_terminal(_owned_terminal(["/bin/pi"]))
    rpc = pin_rpc(_hello())
    conn.script = [
        ("hello", _hello()),
        ("terminal.get", _terminal(["/bin/pi"])),
        ("terminal.send", {"turn": 2, "started": None, "status": "running"}),
    ]
    receipt = await adapter.send(rpc, identity, "continue")
    assert receipt.turn == 2
    assert receipt.started is None
    assert connects == [1]
    assert conn.closed == 1
    conn.script = [
        ("hello", _hello()),
        ("terminal.get", _owned_terminal(["/bin/pi"])),
        ("terminal.kill", {}),
    ]
    finished = _owned_terminal(["/bin/pi"], state="finished")
    conn.script.append(("terminal.get", finished))
    observed = await adapter.kill_owned(
        rpc,
        identity,
        parent=PARENT,
        labels=_OWNED_LABELS,
    )
    assert observed is not None and observed.state == "finished"
    assert [call[0] for call in conn.calls] == [
        "hello",
        "terminal.get",
        "terminal.send",
        "hello",
        "terminal.get",
        "terminal.kill",
        "terminal.get",
    ]
    assert connects == [1, 1]


async def test_get_and_list_keep_typed_labels(tmp_path: Path) -> None:
    child = _terminal(["/bin/pi"])
    adapter, conn, _connects = _adapter(
        tmp_path,
        [
            ("hello", _hello()),
            ("terminal.get", child),
            ("hello", _hello()),
            ("terminal.list", [child]),
        ],
    )
    rpc = pin_rpc(_hello())
    got = await adapter.get_terminal(rpc, "t7")
    listed = await adapter.list_terminals(rpc)
    assert got is not None and got.labels.as_dict()["herdr.role"] == "coder"
    assert listed[0].labels == got.labels
    assert conn.closed == 2


async def test_kill_owned_accepts_verified_not_found(tmp_path: Path) -> None:
    identity = pin_terminal(_owned_terminal(["/bin/pi"]))
    adapter, conn, connects = _adapter(
        tmp_path,
        [
            ("hello", _hello()),
            ("terminal.get", _owned_terminal(["/bin/pi"])),
            ("terminal.kill", {"ok": True}),
            ("terminal.get", CoreRPCError(-32000, "missing", {"kind": "not_found"})),
        ],
    )
    assert await adapter.kill_owned(
        pin_rpc(_hello()),
        identity,
        parent=PARENT,
        labels=_OWNED_LABELS,
    ) is None
    assert [call[0] for call in conn.calls] == [
        "hello", "terminal.get", "terminal.kill", "terminal.get"
    ]
    assert connects == [1]


async def test_kill_owned_refuses_wrong_owner_without_killing(tmp_path: Path) -> None:
    identity = pin_terminal(_owned_terminal(["/bin/pi"]))
    adapter, conn, connects = _adapter(tmp_path, [])
    with pytest.raises(CoreTransportError, match="not the pinned live child"):
        await adapter.kill_owned(
            pin_rpc(_hello()),
            identity,
            parent="t-other",
            labels=_OWNED_LABELS,
        )
    assert conn.calls == [] and connects == []
    with pytest.raises(CoreTransportError, match="matching run and attempt"):
        await adapter.kill_owned(
            pin_rpc(_hello()),
            identity,
            parent=PARENT,
            labels={"herdr.role": "coder"},
        )
    assert conn.calls == [] and connects == []
    conn.script = [
        ("hello", _hello()),
        ("terminal.get", _terminal(["/bin/pi"], labels={"herdr.role": "coder"})),
    ]
    with pytest.raises(CoreTransportError, match="not the pinned live child"):
        await adapter.kill_owned(
            pin_rpc(_hello()),
            identity,
            parent=PARENT,
            labels=_OWNED_LABELS,
        )
    assert [call[0] for call in conn.calls] == ["hello", "terminal.get"]
    assert connects == [1]


async def test_unverified_kill_is_not_retried(tmp_path: Path) -> None:
    identity = pin_terminal(_owned_terminal(["/bin/pi"]))
    adapter, conn, connects = _adapter(
        tmp_path,
        [
            ("hello", _hello()),
            ("terminal.get", _owned_terminal(["/bin/pi"])),
            ("terminal.kill", {"ok": True}),
            ("terminal.get", _owned_terminal(["/bin/pi"], state="live")),
        ],
    )
    with pytest.raises(CoreTransportError, match="outcome unknown") as caught:
        await adapter.kill_owned(
            pin_rpc(_hello()),
            identity,
            parent=PARENT,
            labels=_OWNED_LABELS,
        )
    assert caught.value.code == "kill_unverified"
    assert [call[0] for call in conn.calls].count("terminal.kill") == 1
    assert connects == [1]


def test_session_mapping_never_uses_hc_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("HC_SESSION", "default")
    monkeypatch.delenv("HC_SOCKET", raising=False)
    assert resolve_session_socket() == Path("/run/user/1000/herdr-core/default.sock")
    monkeypatch.setenv("HC_SOCKET", "/tmp/other.sock")
    with pytest.raises(CoreClientError, match="explicit socket"):
        resolve_session_socket("default")
    with pytest.raises(CoreClientError, match="explicit socket"):
        resolve_session_socket("../escape")


def test_resolve_pinned_socket_accepts_hc_terminal_socket_and_matching_env() -> None:
    sock = "/run/user/1000/herdr-core/default.sock"
    assert resolve_pinned_socket(environ={"HC_TERMINAL_SOCKET": sock}) == Path(sock)
    assert (
        resolve_pinned_socket(
            environ={"HC_TERMINAL_SOCKET": sock, "HC_SOCKET": sock},
        )
        == Path(sock)
    )
    assert (
        resolve_pinned_socket(
            environ={
                "HC_TERMINAL_SOCKET": sock,
                "HC_SESSION": "default",
                "XDG_RUNTIME_DIR": "/run/user/1000",
            },
        )
        == Path(sock)
    )


def test_resolve_pinned_socket_explicit_socket_and_conflict_checks() -> None:
    sock = "/run/user/1000/herdr-core/default.sock"
    other = "/run/user/1000/herdr-core/other.sock"

    assert resolve_pinned_socket(Path(sock), environ={}) == Path(sock)
    assert resolve_pinned_socket(Path(sock), environ={"HC_SOCKET": other}) == Path(sock)
    assert (
        resolve_pinned_socket(
            Path(sock),
            environ={"HC_TERMINAL_SOCKET": sock, "HC_SOCKET": other},
        )
        == Path(sock)
    )

    with pytest.raises(CoreClientError, match="conflicting socket"):
        resolve_pinned_socket(Path(other), environ={"HC_TERMINAL_SOCKET": sock})
    with pytest.raises(CoreClientError, match="ambiguous endpoint"):
        resolve_pinned_socket(environ={"HC_TERMINAL_SOCKET": sock, "HC_SOCKET": other})
    with pytest.raises(CoreClientError, match="ambiguous endpoint"):
        resolve_pinned_socket(
            environ={
                "HC_TERMINAL_SOCKET": sock,
                "HC_SESSION": "other",
                "XDG_RUNTIME_DIR": "/run/user/1000",
            }
        )
    with pytest.raises(CoreClientError, match="ambiguous endpoint"):
        resolve_pinned_socket(environ={"HC_SOCKET": sock})
    with pytest.raises(CoreClientError, match="explicit socket required"):
        resolve_pinned_socket(environ={})
    with pytest.raises(CoreClientError, match="must be absolute"):
        resolve_pinned_socket(environ={"HC_TERMINAL_SOCKET": "default.sock"})
    with pytest.raises(CoreClientError, match="must be canonical"):
        resolve_pinned_socket(environ={"HC_TERMINAL_SOCKET": "/run/user/1000/../default.sock"})
    with pytest.raises(CoreClientError, match="must be absolute"):
        resolve_pinned_socket(Path("relative.sock"), environ={})


async def _serve(path: Path) -> tuple[asyncio.AbstractServer, list[int]]:
    seen: list[int] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(1)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                request = json.loads(line)
                result = _hello()
                writer.write(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": request["id"], "result": result}
                    ).encode()
                    + b"\n"
                )
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_unix_server(handle, path=os.fspath(path))
    os.chmod(path, 0o700)
    return server, seen


async def test_open_pinned_core_ignores_env_and_does_not_autostart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "core.sock"
    server, seen = await _serve(path)
    monkeypatch.setenv("HC_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("HC_SESSION", "default")

    def explode(*_args, **_kwargs):
        raise AssertionError("autostart")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", explode)
    try:
        conn = await open_pinned_core(path, timeout=2)
        result = await conn.call("hello", {})
        await conn.aclose()
    finally:
        server.close()
        await server.wait_closed()
    assert result["core"]["id"] == "core-a"
    assert seen == [1]


@pytest.mark.parametrize(
    "mutate",
    ["missing", "file", "symlink", "writable", "relative", "parent"],
)
async def test_open_pinned_core_rejects_unsafe_sockets(
    tmp_path: Path, mutate: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError())
    )
    path = tmp_path / "core.sock"
    if mutate == "missing":
        target = path
    elif mutate == "file":
        path.write_text("nope")
        target = path
    elif mutate == "relative":
        target = Path("core.sock")
    elif mutate == "parent":
        target = path.parent / ".." / path.name
    else:
        server, _seen = await _serve(path)
        try:
            if mutate == "symlink":
                link = tmp_path / "link.sock"
                link.symlink_to(path)
                target = link
            else:
                os.chmod(path, 0o666)
                target = path
            with pytest.raises(CoreClientError):
                await open_pinned_core(target, timeout=1)
        finally:
            server.close()
            await server.wait_closed()
        return
    with pytest.raises(CoreClientError):
        await open_pinned_core(target, timeout=1)


async def test_replaced_socket_and_peer_mismatch_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "core.sock"
    server, _seen = await _serve(path)
    live = pin_endpoint(path)
    stale = CoreEndpoint(live.socket_path, live.dev, live.ino + 1)
    try:
        with pytest.raises(CoreClientError, match="replaced"):
            await core_client.open_pinned_endpoint(stale, timeout=1)
        monkeypatch.setattr(core_client, "_peer_uid", lambda _sock: os.getuid() + 1)
        with pytest.raises(CoreClientError, match="peer"):
            await open_pinned_core(path, timeout=1)
    finally:
        server.close()
        await server.wait_closed()


def test_request_still_uses_subprocess() -> None:
    source = Path(core_client.__file__).read_text()
    start = source.index("async def request")
    body = source[start:source.index("async def terminal_list")]
    assert "create_subprocess_exec" in body
    assert "open_pinned_core" not in body


def _pi_transcript(line: str) -> str:
    """Pi main-screen bytes for one prompt followed by a final assistant report."""
    reset = "\x1b[0m\x1b]8;;\x07"
    bg, bg_end = "\x1b[48;5;24m", "\x1b[49m"  # theme userMessageBg
    zone_start, zone_end = "\x1b]133;A\x07", "\x1b]133;B\x07\x1b]133;C\x07"
    rows = (
        zone_start + bg + " finish the task " + bg_end,
        zone_end + bg + "   " + bg_end,
        "context 12k tok · sonnet",  # tool echo / chrome rows carry no markers
        zone_start + "Report follows.",
        zone_end + line,
        "\x1b[7m \x1b[27m",
    )
    return "".join(row + reset + "\r\n" for row in rows)


async def test_read_terminal_production_shape_qualifies_final_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CoreErgoAdapter.read_terminal -> ergo_core._verify_report over real adapter bytes."""
    import hashlib
    from types import SimpleNamespace

    from herdr_master.cli import ergo_core
    from herdr_master.pipeline import final_report

    run_id = "a" * 32
    nonce = "b" * 32
    artifact = b"final report body\n"
    report_dir = tmp_path / "reports"
    report_dir.mkdir(mode=0o700)
    report_path = report_dir / "coder-task-1.md"
    report_path.write_bytes(artifact)
    report_path.chmod(0o600)
    digest = hashlib.sha256(artifact).hexdigest()
    line = final_report.build_final_report_line(
        run_id=run_id, role="coder", task_id="task", attempt=1, nonce=nonce, report_digest=digest
    )
    rpc = pin_rpc(_hello())
    transport_key = (rpc.version, "pi", "pi-v")
    assert transport_key == ("1.2.0", "pi", "pi-v")
    assert transport_key not in final_report.QUALIFIED_TRANSPORTS
    monkeypatch.setitem(final_report.QUALIFIED_TRANSPORTS, transport_key, final_report.PI_ON_CORE_ADAPTER)
    labels = {"ergo.run": run_id, "ergo.role": "coder", "ergo.attempt": "1"}
    binding = SimpleNamespace(
        run_id=run_id, parent=PARENT, parent_generation=str(PARENT_CREATED),
        squad={"squad": {"coder": {"kind": "pi", "harness_version": "pi-v"}}},
    )
    state = SimpleNamespace(directory=tmp_path, binding=binding, labels=lambda _record: labels)
    record = SimpleNamespace(
        schema_version=1, correlation_nonce=nonce, role="coder", task_id="task", attempt=1,
        address="t7", generation=str(CHILD_CREATED),
    )
    child = _terminal(["/bin/pi"], labels={"herdr.kind": "pi", **labels})
    transcript = _pi_transcript(line)
    adapter, conn, connects = _adapter(tmp_path, [
        ("hello", _hello()),
        ("terminal.get", child),
        ("hello", _hello()),
        ("terminal.read", {"text": transcript, "truncated": False}),
    ])
    parent_identity = pin_terminal(_parent())

    public, evidence = await ergo_core._verify_report(
        state, binding, record, adapter, rpc, parent_identity=parent_identity
    )

    assert [call[0] for call in conn.calls] == ["hello", "terminal.get", "hello", "terminal.read"]
    assert conn.calls[3][1] == {"terminal": "t7", "lines": 2000}
    assert len(connects) == 2 and conn.script == []
    assert public == {
        "provenance": "qualified",
        "reason": f"{final_report.PI_ON_CORE_ADAPTER}:exact_final_report",
        "nonce_match": True,
        "digest_match": True,
        "truncated": False,
        "report_path": str(report_path),
        "report_digest": digest,
    }
    assert evidence == {
        "provenance": "qualified",
        "nonce": nonce,
        "run_id": run_id,
        "role": "coder",
        "task_id": "task",
        "attempt": 1,
        "report_digest": digest,
        "core_identity": "core-a:local",
        "parent_address": PARENT,
        "parent_generation": str(PARENT_CREATED),
        "child_address": "t7",
        "child_generation": str(CHILD_CREATED),
    }

    # A clipped Core read is unavailable through the same production path.
    adapter, conn, _connects = _adapter(tmp_path, [
        ("hello", _hello()),
        ("terminal.get", child),
        ("hello", _hello()),
        ("terminal.read", {"text": transcript, "truncated": True}),
    ])
    public, evidence = await ergo_core._verify_report(
        state, binding, record, adapter, rpc, parent_identity=parent_identity
    )
    assert (public["provenance"], public["reason"], public["truncated"]) == (
        "unavailable", "transcript_clipped", True
    )
    assert public["nonce_match"] is None and public["digest_match"] is None
    assert evidence is None
