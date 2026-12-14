"""Isolated end-to-end Core workflow verification across all 8 catalog harnesses.

Every test drives the real Core layers against an in-process FakeCore Unix-socket
JSON-RPC server and fake executables in ``tmp_path``:

* a fake ``hc`` proxy executable turns ``core_client``'s ``hc connect`` subprocess
  path into a real client connection to FakeCore;
* fake harness executables satisfy catalog ``which`` lookups only — they are never
  actually run by FakeCore, so no real agent starts;
* ``CoreErgoAdapter`` connects to the pinned FakeCore socket directly.

No real Herdr workspace is launched, no user session is touched, and no user
config is read (each test passes an explicit empty project TOML).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core.catalog import core_capability_matrix, get_harness, supported_harnesses
from herdr_master.herdr import core_aihead, core_client, core_delegation
from herdr_master.pipeline.ergo_core_transport import (
    REQUIRED_METHODS,
    CoreErgoAdapter,
    CoreTransportError,
)
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import RoutingPlan, validate_route

ALL_HARNESSES = ("agy", "pi", "claude", "opencode", "codex", "gemini", "hermes", "kilo")
NATIVE_HARNESSES = frozenset({"agy", "pi", "claude", "opencode"})
HARNESS_MODELS = {
    "agy": "gemini-3.8-flash-medium",
    "pi": "xai/grok-4.7",
    "claude": "claude-sonnet-4-6",
    "opencode": "openai/gpt-5",
    "codex": "gpt-5",
    "gemini": "gemini-2.5-pro",
    "hermes": "openai/gpt-5",
    "kilo": "kilo-fast",
}
WORKFLOWS = ("ergo", "council", "herdr-master", "orchestration")
FORBIDDEN_BYPASS_FLAGS = {
    "--yolo",
    "--dangerously-skip-permissions",
    "--auto",
    "--print",
    "--oneshot",
}
PARENT_ADDR = "parent-term-1"
PARENT_CREATED_MS = 1700000000000


class _FakeCoreServer:
    """Hermetic Unix-socket JSON-RPC server simulating Herdr Core."""

    def __init__(self, cwd: str) -> None:
        self.cwd = cwd
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.terminals: dict[str, dict[str, Any]] = {
            PARENT_ADDR: {
                "address": PARENT_ADDR,
                "labels": {},
                "argv": ["/fake/coordinator"],
                "cwd": cwd,
                "state": "live",
                "created_ms": PARENT_CREATED_MS,
                "parent": None,
                "identity": "",
                "reason": None,
                "name": "coordinator",
            }
        }
        self.next_id = 0

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while line := await reader.readline():
                req = json.loads(line)
                method = req["method"]
                params = req.get("params", {})
                self.calls.append((method, params))
                try:
                    result = self._dispatch(method, params)
                    resp = {"jsonrpc": "2.0", "id": req["id"], "result": result}
                except LookupError:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "error": {
                            "code": -32000,
                            "message": "terminal not found",
                            "data": {"kind": "not_found"},
                        },
                    }
                writer.write(json.dumps(resp).encode() + b"\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "hello":
            return {
                "generation": 1,
                "version": "1.2.0",
                "core": {"id": "fake-core", "name": "e2e-test"},
                "framed": False,
                "methods": sorted(REQUIRED_METHODS),
                "features": [],
            }
        if method == "terminal.run":
            self.next_id += 1
            addr = f"child-{self.next_id}"
            term = {
                "address": addr,
                "labels": params.get("labels", {}),
                "argv": params.get("argv", []),
                "cwd": params.get("cwd", self.cwd),
                "state": "live",
                "created_ms": PARENT_CREATED_MS + self.next_id,
                "parent": params.get("parent"),
                "identity": "",
                "reason": None,
                "name": params.get("name"),
            }
            self.terminals[addr] = term
            return term
        if method == "terminal.get":
            addr = params["terminal"]
            if addr not in self.terminals:
                raise LookupError(addr)
            return self.terminals[addr]
        if method == "terminal.list":
            return {"terminals": list(self.terminals.values())}
        if method == "terminal.send":
            addr = params["terminal"]
            if addr not in self.terminals:
                raise LookupError(addr)
            return {"turn": 1, "started": True, "status": None}
        if method == "terminal.kill":
            addr = params["terminal"]
            if addr not in self.terminals:
                raise LookupError(addr)
            self.terminals[addr]["state"] = "finished"
            return {"ok": True}
        if method == "terminal.wait":
            addr = params["terminal"]
            if addr not in self.terminals:
                raise LookupError(addr)
            return {"state": self.terminals[addr]["state"]}
        raise LookupError(method)


@asynccontextmanager
async def _running_fake_core(socket_path: Path, cwd: str):
    server = _FakeCoreServer(cwd)
    srv = await asyncio.start_unix_server(server.handle, path=str(socket_path))
    os.chmod(socket_path, 0o600)  # pinned-core checks reject group/world-writable sockets
    try:
        yield server
    finally:
        srv.close()
        await srv.wait_closed()


_FAKE_HC = """#!/usr/bin/env python3
import os
import socket
import sys

log = os.environ.get("FAKE_HC_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("connect\\n")
if os.environ.get("FAKE_HC_FAIL"):
    sys.exit(3)
payload = sys.stdin.buffer.readline()
conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
conn.connect(os.environ["FAKE_HC_SOCKET"])
conn.sendall(payload)
reply = conn.makefile("rb").readline()
conn.close()
sys.stdout.buffer.write(reply)
sys.stdout.buffer.flush()
"""


def _make_fake_bin_dir(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    """Create fake harness executables and an ``hc`` proxy in a temp bin dir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    executables: dict[str, Path] = {}
    for name in ALL_HARNESSES:
        exe = bin_dir / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
        executables[name] = exe
    hc = bin_dir / "hc"
    hc.write_text(_FAKE_HC, encoding="utf-8")
    hc.chmod(0o755)
    executables["hc"] = hc
    return bin_dir, executables


def _write_empty_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "herdr-master-e2e.toml"
    cfg.write_text("", encoding="utf-8")
    return cfg


def _wire_fake_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, dict[str, Path], Path]:
    project = tmp_path / "proj"
    project.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    bin_dir, executables = _make_fake_bin_dir(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    sock_path = tmp_path / "fake-core.sock"
    monkeypatch.setenv("FAKE_HC_SOCKET", str(sock_path))
    return project, sock_path, executables, _write_empty_config(tmp_path)


def _run_call(server: _FakeCoreServer) -> dict[str, Any]:
    calls = [params for method, params in server.calls if method == "terminal.run"]
    assert calls, "expected a terminal.run call"
    return calls[-1]


@pytest.mark.parametrize("harness", ALL_HARNESSES)
def test_e2e_ensure_core_aihead_all_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    project, sock_path, executables, cfg_path = _wire_fake_core(tmp_path, monkeypatch)
    query_dir = tmp_path / "queries"

    async def _scenario():
        async with _running_fake_core(sock_path, str(project)) as server:
            result = await core_aihead.ensure_core_aihead(
                backend="core",
                config_path=cfg_path,
                cwd=project,
                kind=harness,
                model=HARNESS_MODELS[harness],
                query_dir=query_dir,
                executable=str(executables["hc"]),
            )
            return result, list(server.calls)

    result, calls = asyncio.run(_scenario())

    assert result.created is True
    assert result.state == "live"
    expected = "query_file_unconfirmed" if harness == "hermes" else "argv_unconfirmed"
    assert result.prompt_status == expected
    # One terminal.list discovery, one terminal.run spawn — no retries.
    assert [method for method, _ in calls] == ["terminal.list", "terminal.run"]

    params = calls[-1][1]
    assert params["argv"][0] == str(executables[harness].resolve())
    assert not (set(params["argv"]) & FORBIDDEN_BYPASS_FLAGS)
    assert params["labels"]["aihead.role"] == "head"
    assert params["no_parent"] is True


@pytest.mark.parametrize("harness", ALL_HARNESSES)
def test_e2e_delegate_and_send_across_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    project, sock_path, executables, cfg_path = _wire_fake_core(tmp_path, monkeypatch)
    monkeypatch.setenv("HC_TERMINAL_ID", PARENT_ADDR)
    query_dir = tmp_path / "queries"

    async def _scenario():
        async with _running_fake_core(sock_path, str(project)) as server:
            spawned = await core_delegation.delegate_core_task(
                "Implement feature X",
                cwd=project,
                harness=harness,
                model=HARNESS_MODELS[harness],
                config_path=cfg_path,
                query_dir=query_dir,
                executable=str(executables["hc"]),
            )
            send_result = await core_delegation.send_core_child(
                spawned.address, "status?", executable=str(executables["hc"])
            )
            return spawned, send_result, _run_call(server)

    spawned, send_result, params = asyncio.run(_scenario())

    assert spawned.state == "live"
    assert params["parent"] == PARENT_ADDR
    assert params["labels"]["aihead.role"] == "worker"
    assert params["labels"]["aihead.parent"] == PARENT_ADDR
    assert params["labels"]["aihead.harness"] == harness
    assert params["argv"][0] == str(executables[harness].resolve())
    assert not (set(params["argv"]) & FORBIDDEN_BYPASS_FLAGS)
    assert send_result["turn"] == 1


def test_e2e_delegate_ambiguous_spawn_does_not_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, sock_path, executables, cfg_path = _wire_fake_core(tmp_path, monkeypatch)
    monkeypatch.setenv("HC_TERMINAL_ID", PARENT_ADDR)
    log = tmp_path / "hc.log"
    monkeypatch.setenv("FAKE_HC_LOG", str(log))
    monkeypatch.setenv("FAKE_HC_FAIL", "1")

    async def _scenario():
        async with _running_fake_core(sock_path, str(project)) as server:
            with pytest.raises(core_delegation.CoreDelegationError, match="inspect before retrying"):
                await core_delegation.delegate_core_task(
                    "Implement feature Y",
                    cwd=project,
                    harness="pi",
                    model=HARNESS_MODELS["pi"],
                    config_path=cfg_path,
                    executable=str(executables["hc"]),
                )
            return list(server.calls)

    calls = asyncio.run(_scenario())

    assert calls == []
    assert log.read_text(encoding="utf-8").splitlines() == ["connect"]


@pytest.mark.parametrize("harness", ALL_HARNESSES)
@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_e2e_launch_core_workflow_across_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, workflow: str
) -> None:
    project, sock_path, executables, cfg_path = _wire_fake_core(tmp_path, monkeypatch)
    monkeypatch.setenv("HC_TERMINAL_ID", PARENT_ADDR)
    query_dir = tmp_path / "queries"

    async def _scenario():
        async with _running_fake_core(sock_path, str(project)) as server:
            result = await core_delegation.launch_core_workflow(
                workflow,
                "Test intent",
                cwd=project,
                config_path=cfg_path,
                harness=harness,
                model=HARNESS_MODELS[harness],
                query_dir=query_dir,
                executable=str(executables["hc"]),
            )
            return result, _run_call(server)

    if workflow == "orchestration" and harness not in NATIVE_HARNESSES:
        with pytest.raises(core_delegation.CoreDelegationError, match="native-subagent-capable"):
            asyncio.run(_scenario())
        return

    result, params = asyncio.run(_scenario())

    assert result.state == "live"
    assert params["parent"] == PARENT_ADDR
    assert params["labels"]["aihead.role"] == "coordinator"
    assert params["labels"]["aihead.workflow"] == workflow
    assert params["argv"][0] == str(executables[harness].resolve())
    assert not (set(params["argv"]) & FORBIDDEN_BYPASS_FLAGS)


def _private_brief(tmp_path: Path, name: str) -> tuple[str, Path]:
    run_dir = tmp_path / f"run-{name}"
    run_dir.mkdir(mode=0o700)
    os.chmod(run_dir, 0o700)
    brief = run_dir / "brief.md"
    brief.write_text("Isolated E2E brief.\n", encoding="utf-8")
    os.chmod(brief, 0o600)
    return str(brief), run_dir


@pytest.mark.parametrize("harness", ALL_HARNESSES)
def test_e2e_core_ergo_adapter_launch_send_kill_over_fake_core(
    tmp_path: Path, harness: str
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir, executables = _make_fake_bin_dir(tmp_path)
    sock_path = tmp_path / "adapter-core.sock"
    project_cwd = str(project.resolve())
    brief_path, _ = _private_brief(tmp_path, harness)

    async def _scenario():
        async with _running_fake_core(sock_path, project_cwd) as server:
            endpoint = core_client.pin_endpoint(sock_path)
            adapter = CoreErgoAdapter(
                endpoint,
                trusted_executables={harness: executables[harness]},
            )
            launch = await adapter.launch(
                kind=harness,
                model=HARNESS_MODELS[harness],
                brief_path=brief_path,
                cwd=project_cwd,
                worktree=project_cwd,
                parent=PARENT_ADDR,
                parent_created_ms=PARENT_CREATED_MS,
                executable=str(executables[harness]),
                run_id="run-e2e",
                task_id="task-1",
                attempt=1,
                role="coder",
                name=f"coder-{harness}",
            )
            receipt = await adapter.send(launch.rpc, launch.identity, "proceed")
            killed = await adapter.kill_owned(
                launch.rpc,
                launch.identity,
                parent=PARENT_ADDR,
                labels=launch.identity.labels.as_dict(),
            )
            return launch, receipt, killed, server

    launch, receipt, killed, server = asyncio.run(_scenario())

    address = launch.identity.address
    assert launch.prompt_status == "brief_ref"
    assert launch.state == "awaiting_start"
    assert address in server.terminals
    argv = server.terminals[address]["argv"]
    assert argv[0] == str(executables[harness].resolve())
    assert not (set(argv) & FORBIDDEN_BYPASS_FLAGS)
    assert server.terminals[address]["parent"] == PARENT_ADDR

    assert receipt.turn == 1 and receipt.started is True
    assert killed is not None and killed.state == "finished"
    assert server.terminals[address]["state"] == "finished"


@pytest.mark.parametrize(
    "plan",
    [
        RoutingPlan(workflow="direct", target_mode="core", direct_binding="pi:xai/grok-4.7:medium"),
        RoutingPlan(
            workflow="orchestration",
            target_mode="native",
            target_harness="pi",
            scout="pi:openai/gpt-6-luna:low",
            architect="pi:openai/gpt-6.1-terra:medium",
            reviewer="pi:openai/gpt-6.1-terra:medium",
        ),
        RoutingPlan(
            workflow="ergo",
            target_mode="core",
            scout="agy:gemini-4-hydrogen-low:low",
            architect="agy:gemini-4-neon-medium:medium",
            reviewer="pi:xai/grok-4.7:medium",
        ),
        RoutingPlan(
            workflow="council",
            target_mode="core",
            coordinator="agy:gemini-4-neon-medium:medium",
            scout="agy:gemini-4-hydrogen-low:low",
            council_members=["agy:gemini-4-neon-medium:medium", "pi:xai/grok-4.7:medium"],
        ),
        RoutingPlan(
            workflow="herdr-master", target_mode="core", coordinator="pi:xai/grok-4.7:medium"
        ),
    ],
    ids=["direct", "orchestration", "ergo", "council", "herdr-master"],
)
def test_e2e_validate_route_core_plans(plan: RoutingPlan) -> None:
    result = validate_route(plan, backend="core")
    assert result.valid is True, result.errors


@pytest.mark.parametrize(
    "plan",
    [
        # Prompt-only Claude models never certify an effort bound.
        RoutingPlan(workflow="direct", target_mode="core", direct_binding="claude:claude-sonnet-4-6"),
        # Flagless Codex cannot certify effort either.
        RoutingPlan(workflow="direct", target_mode="core", direct_binding="codex:gpt-6.1-codex"),
        # A configurable model without an explicit effort is not certified.
        RoutingPlan(workflow="direct", target_mode="core", direct_binding="pi:xai/grok-4.7"),
        # Native Claude is prompt-only.
        RoutingPlan(
            workflow="orchestration",
            target_mode="native",
            target_harness="claude",
            scout="sonnet",
            architect="opus",
            reviewer="sonnet",
        ),
        # Native Agy ids do not encode effort.
        RoutingPlan(
            workflow="orchestration",
            target_mode="native",
            target_harness="agy",
            scout="flash_lite",
            architect="pro",
            reviewer="flash",
        ),
    ],
    ids=["direct-claude", "direct-codex", "direct-omitted", "native-claude", "native-agy"],
)
def test_e2e_validate_route_core_rejects_uncertified_effort(plan: RoutingPlan) -> None:
    result = validate_route(plan, backend="core")
    assert result.valid is False


def test_e2e_validate_route_rejects_non_native_orchestration_target() -> None:
    plan = RoutingPlan(
        workflow="orchestration",
        target_mode="native",
        target_harness="codex",
        scout="gpt-5",
        architect="o3",
        reviewer="gpt-5",
    )
    result = validate_route(plan, backend="core")
    assert result.valid is False
    assert any("native" in error for error in result.errors)


def test_e2e_resolve_squad_core_mode_is_hermetic(tmp_path: Path) -> None:
    cfg = _write_empty_config(tmp_path)
    core_squad = resolve_squad(cfg, mode="core", inherit_ancestors=False)
    assert core_squad.mode == "core"
    assert core_squad.squad.architect.kind.value in ALL_HARNESSES
    assert core_squad.squad.architect.kind.value in supported_harnesses(mode="core")


def test_e2e_skills_and_cli_core_capabilities() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for skill_name in ("aihead", "ergo", "council", "herdr-master", "orchestration"):
        text = (repo_root / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert "Core" in text
        assert "HC_TERMINAL_ID" in text

    runner = CliRunner()
    res = runner.invoke(aihead_app, ["core", "capabilities", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert set(payload["supported_harnesses"]) == set(ALL_HARNESSES)
    assert payload["all_routes_verified"] is False
    for harness in ALL_HARNESSES:
        entry = payload["harnesses"][harness]
        assert entry["supports_core"] is True
        assert entry["head_supported"] is True
        assert entry["worker_supported"] is True
        assert entry["route_verified"] is False


def test_e2e_catalog_core_support_matches_launchable_harnesses() -> None:
    matrix = core_capability_matrix()
    assert set(matrix["supported_harnesses"]) == set(ALL_HARNESSES)
    for harness in ALL_HARNESSES:
        spec = get_harness(harness)
        assert spec.supports_core is True
        assert spec.core is not None
        assert spec.supports_native is (harness in NATIVE_HARNESSES)
