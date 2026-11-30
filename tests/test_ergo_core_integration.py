"""Integration recipes for Ergo's pinned Core transport."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from herdr_master.herdr.core_client import (
    CoreEndpoint,
    open_pinned_core,
    pin_endpoint,
)
from herdr_master.pipeline.ergo_core_transport import (
    REQUIRED_METHODS,
    CoreErgoAdapter,
    CoreTransportError,
    pin_rpc,
)

PARENT = "parent-1"
PARENT_CREATED_MS = 1690000000000
CWD = "/repo"
HARNESS_RECIPES = (
    ("pi", "openai-codex/gpt-6.1-sol", "high"),
    ("agy", "gemini-3.8-flash-medium", None),
    ("claude", "claude-sonnet", "high"),
    ("opencode", "openai/gpt", None),
    ("hermes", "openai/gpt", "medium"),
)
FORBIDDEN_ARGS = {
    "--yolo",
    "--dangerously-skip-permissions",
    "--auto",
}


class FakeCore:
    """Small JSON-RPC server behind the same Unix socket used by Core."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.terminals: dict[str, dict[str, Any]] = {
            PARENT: {
                "address": PARENT,
                "labels": {},
                "argv": ["/fake/coordinator"],
                "cwd": CWD,
                "state": "live",
                "created_ms": PARENT_CREATED_MS,
                "parent": None,
                "identity": "",
                "reason": None,
                "name": "coordinator",
            }
        }
        self.next_terminal = 0
        self.remove_on_kill = False

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while line := await reader.readline():
                request = json.loads(line)
                method = request["method"]
                params = request.get("params", {})
                self.calls.append((method, params))
                try:
                    result = self._dispatch(method, params)
                    response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
                except LookupError:
                    response = {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "error": {
                            "code": -32000,
                            "message": "terminal not found",
                            "data": {"kind": "not_found"},
                        },
                    }
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "hello":
            return {
                "generation": 3,
                "version": "1.2.0",
                "core": {"id": "fake-core", "name": "test"},
                "framed": False,
                "methods": sorted(REQUIRED_METHODS),
                "features": [],
            }
        if method == "terminal.run":
            self.next_terminal += 1
            address = f"child-{self.next_terminal}"
            terminal = {
                "address": address,
                "labels": params["labels"],
                "argv": params["argv"],
                "cwd": params["cwd"],
                "state": "live",
                "created_ms": 1700000000000 + self.next_terminal,
                "parent": params["parent"],
                "identity": "",
                "reason": None,
                "name": params.get("name"),
            }
            self.terminals[address] = terminal
            return terminal
        if method == "terminal.get":
            try:
                return self.terminals[params["terminal"]]
            except KeyError as exc:
                raise LookupError from exc
        if method == "terminal.send":
            return {"turn": 1, "started": True, "status": "running"}
        if method == "terminal.kill":
            try:
                terminal = self.terminals[params["terminal"]]
            except KeyError as exc:
                raise LookupError from exc
            if self.remove_on_kill:
                del self.terminals[params["terminal"]]
            else:
                terminal["state"] = "finished"
            return {"ok": True}
        raise AssertionError(f"unexpected RPC method: {method}")


@pytest_asyncio.fixture
async def fake_hc(tmp_path: Path) -> tuple[FakeCore, CoreEndpoint, dict[str, Path]]:
    """Serve fake Core RPC over a private Unix socket; the adapter uses its pinned endpoint."""
    core = FakeCore()
    socket_path = tmp_path / "c.sock"
    server = await asyncio.start_unix_server(core.handle, path=os.fspath(socket_path))
    os.chmod(socket_path, 0o700)
    try:
        endpoint = pin_endpoint(socket_path)
        yield core, endpoint, _trusted(tmp_path)
    finally:
        server.close()
        await server.wait_closed()


def _brief(tmp_path: Path) -> Path:
    directory = tmp_path / "private"
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
    path = directory / "brief.txt"
    path.write_text("secret")
    path.chmod(0o600)
    return path


def _trusted(tmp_path: Path) -> dict[str, Path]:
    trusted = {}
    for kind, _model, _effort in HARNESS_RECIPES:
        path = tmp_path / kind
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        trusted[kind] = path
    return trusted


def _adapter(endpoint: CoreEndpoint, trusted: dict[str, Path]) -> CoreErgoAdapter:
    return CoreErgoAdapter(endpoint, trusted_executables=trusted, timeout=2)


def _assert_reserved_labels(run: dict[str, Any], attempt: int) -> None:
    labels = run["labels"]
    assert labels["herdr.run"] == labels["ergo.run"] == "run-1"
    assert labels["herdr.attempt"] == labels["ergo.attempt"] == str(attempt)


@pytest.mark.parametrize(("kind", "model", "effort"), HARNESS_RECIPES)
async def test_fake_core_launch_and_send_recipe(
    tmp_path: Path,
    fake_hc: tuple[FakeCore, CoreEndpoint, dict[str, Path]],
    kind: str,
    model: str,
    effort: str | None,
) -> None:
    core, endpoint, trusted = fake_hc
    adapter = _adapter(endpoint, trusted)
    launch = await adapter.launch(
        kind=kind,
        model=model,
        brief_path=_brief(tmp_path),
        cwd=CWD,
        worktree=CWD,
        parent=PARENT,
        parent_created_ms=PARENT_CREATED_MS,
        executable=os.fspath(trusted[kind]),
        run_id="run-1",
        task_id="task-1",
        attempt=1,
        effort=effort,
        name=f"worker-{kind}",
    )
    assert launch.identity.address == "child-1"
    assert launch.prompt_status == "brief_ref"
    assert launch.state == "awaiting_start"
    receipt = await adapter.send(launch.rpc, launch.identity, "REPORT: done")
    assert receipt.turn == 1
    assert receipt.identity == launch.identity

    run = next(params for method, params in core.calls if method == "terminal.run")
    _assert_reserved_labels(run, attempt=1)
    argv = run["argv"]
    assert argv[0] == os.fspath(trusted[kind])
    assert len(argv) > 1
    assert "secret" not in json.dumps(argv)
    assert not (FORBIDDEN_ARGS & set(argv))
    assert run["parent"] == PARENT
    assert run["labels"]["herdr.kind"] == kind


async def test_mixed_squad_uses_distinct_pinned_terminals(
    tmp_path: Path,
    fake_hc: tuple[FakeCore, CoreEndpoint, dict[str, Path]],
) -> None:
    core, endpoint, trusted = fake_hc
    adapter = _adapter(endpoint, trusted)
    brief = _brief(tmp_path)
    launches = []
    for index, (kind, model, effort) in enumerate(HARNESS_RECIPES):
        launches.append(
            await adapter.launch(
                kind=kind,
                model=model,
                brief_path=brief,
                cwd=CWD,
                worktree=CWD,
                parent=PARENT,
                parent_created_ms=PARENT_CREATED_MS,
                executable=os.fspath(trusted[kind]),
                run_id="run-1",
                task_id=f"task-{index}",
                attempt=index + 1,
                role="coder",
                effort=effort,
                name=f"worker-{index}",
            )
        )

    assert len(launches) == len(HARNESS_RECIPES)
    assert [launch.descriptor.kind for launch in launches] == [row[0] for row in HARNESS_RECIPES]
    addresses = [launch.identity.address for launch in launches]
    assert len(set(addresses)) == len(HARNESS_RECIPES)
    runs = [params for method, params in core.calls if method == "terminal.run"]
    for attempt, run in enumerate(runs, start=1):
        _assert_reserved_labels(run, attempt)
    assert [run["argv"][0] for run in runs] == [
        os.fspath(trusted[row[0]]) for row in HARNESS_RECIPES
    ]
    assert all(run["parent"] == PARENT and run["wait"] is False for run in runs)
    assert all(not (FORBIDDEN_ARGS & set(run["argv"])) for run in runs)


async def test_kill_owned_returns_finished_child(
    tmp_path: Path,
    fake_hc: tuple[FakeCore, CoreEndpoint, dict[str, Path]],
) -> None:
    _core, endpoint, trusted = fake_hc
    adapter = _adapter(endpoint, trusted)
    launch = await adapter.launch(
        kind="pi",
        model=HARNESS_RECIPES[0][1],
        brief_path=_brief(tmp_path),
        cwd=CWD,
        worktree=CWD,
        parent=PARENT,
        parent_created_ms=PARENT_CREATED_MS,
        executable=os.fspath(trusted["pi"]),
        run_id="run-1",
        task_id="task-kill",
        attempt=1,
    )
    observed = await adapter.kill_owned(
        launch.rpc,
        launch.identity,
        parent=PARENT,
        labels=launch.identity.labels.as_dict(),
    )
    assert observed is not None and observed.state == "finished"


async def test_kill_owned_accepts_verified_not_found(
    tmp_path: Path,
    fake_hc: tuple[FakeCore, CoreEndpoint, dict[str, Path]],
) -> None:
    core, endpoint, trusted = fake_hc
    core.remove_on_kill = True
    adapter = _adapter(endpoint, trusted)
    launch = await adapter.launch(
        kind="pi",
        model=HARNESS_RECIPES[0][1],
        brief_path=_brief(tmp_path),
        cwd=CWD,
        worktree=CWD,
        parent=PARENT,
        parent_created_ms=PARENT_CREATED_MS,
        executable=os.fspath(trusted["pi"]),
        run_id="run-1",
        task_id="task-kill",
        attempt=1,
    )
    observed = await adapter.kill_owned(
        launch.rpc,
        launch.identity,
        parent=PARENT,
        labels=launch.identity.labels.as_dict(),
    )
    assert observed is None


async def test_kill_owned_rejects_wrong_owner_without_killing(
    tmp_path: Path,
    fake_hc: tuple[FakeCore, CoreEndpoint, dict[str, Path]],
) -> None:
    core, endpoint, trusted = fake_hc
    adapter = _adapter(endpoint, trusted)
    launch = await adapter.launch(
        kind="pi",
        model=HARNESS_RECIPES[0][1],
        brief_path=_brief(tmp_path),
        cwd=CWD,
        worktree=CWD,
        parent=PARENT,
        parent_created_ms=PARENT_CREATED_MS,
        executable=os.fspath(trusted["pi"]),
        run_id="run-1",
        task_id="task-owner",
        attempt=1,
    )
    with pytest.raises(CoreTransportError) as caught:
        await adapter.kill_owned(
            launch.rpc,
            launch.identity,
            parent="other-parent",
            labels=launch.identity.labels.as_dict(),
        )
    assert caught.value.code == "not_owned"
    assert not any(method == "terminal.kill" for method, _params in core.calls)


@pytest.mark.asyncio
async def test_real_core_smoke_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    socket_name = os.environ.get("AIHEAD_CORE_SOCKET")
    if not socket_name:
        pytest.skip("set AIHEAD_CORE_SOCKET to an explicit local Core socket")
    if not Path(socket_name).is_absolute():
        pytest.fail("AIHEAD_CORE_SOCKET must be an explicit absolute socket path")

    def forbid_autostart(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("real Core smoke must not autostart Core")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbid_autostart)
    conn = await open_pinned_core(Path(socket_name), timeout=5)
    try:
        hello = await conn.call("hello", {"framed": False})
        assert pin_rpc(hello).core_id
    finally:
        await conn.aclose()
