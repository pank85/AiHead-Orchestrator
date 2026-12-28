import os
import pty
import select
import subprocess
import termios
from pathlib import Path

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core import skill_resources


def test_preflight_rejects_missing_core_context_without_writes(monkeypatch, tmp_path):
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    squad = tmp_path / "squad.toml"
    squad.write_text("")
    result = CliRunner().invoke(
        aihead_app, ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad)]
    )
    assert result.exit_code != 0
    assert "HC_TERMINAL_ID" in result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == ["squad.toml"]


def test_preflight_fails_closed_if_pinned_endpoint_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("HC_TERMINAL_ID", "core1:1")
    monkeypatch.setenv("HC_SESSION", "test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    squad = tmp_path / "squad.toml"
    squad.write_text("")
    result = CliRunner().invoke(
        aihead_app, ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad)]
    )
    assert result.exit_code != 0
    assert "socket" in result.output.lower()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["squad.toml"]


def test_preflight_uses_pinned_socket_without_launch(monkeypatch, tmp_path):
    from herdr_master.herdr import core_client

    events = []

    class Connection:
        async def call(self, method, params=None):
            events.append(method)
            return {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    async def connect(path, *, timeout):
        events.append(str(path))
        return Connection()

    monkeypatch.setattr(core_client, "open_pinned_core", connect)
    monkeypatch.setenv("HC_TERMINAL_ID", "core1:1")
    monkeypatch.setenv("HC_SESSION", "test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    squad = tmp_path / "squad.toml"
    squad.write_text("")
    result = CliRunner().invoke(
        aihead_app, ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad)]
    )
    assert result.exit_code != 0
    assert events == [str(tmp_path / "herdr-core/test.sock"), "hello"]


def test_status_rejects_replaced_parent_before_reading_attempts(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from herdr_master.pipeline import core_run_state, ergo_core_transport

    state = SimpleNamespace(binding=SimpleNamespace(
        endpoint={"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        rpc={"generation": 1, "version": "1", "core_id": "a", "core_name": "a",
             "methods": [], "framed": False},
        parent="core:1", parent_generation="1", run_id="a" * 32,
    ))
    state.attempts = lambda: pytest.fail("unverified parent read attempts")
    monkeypatch.setattr(core_run_state.CoreRunState, "load_for_coordinator", lambda path: state)

    async def replaced(self, rpc, address):
        return SimpleNamespace(state="live", created_ms=2)

    monkeypatch.setattr(ergo_core_transport.CoreErgoAdapter, "get_terminal", replaced)
    result = CliRunner().invoke(aihead_app, ["core", "ergo", "status", "--run-dir", str(tmp_path)])
    assert result.exit_code != 0
    assert "parent" in result.output.lower()


def test_reconcile_adopts_only_unique_child_and_never_discloses_launch_token(monkeypatch, tmp_path):
    import json

    from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState
    from herdr_master.pipeline.ergo_core_transport import (
        CoreErgoAdapter,
        CoreTerminalIdentity,
        CoreTerminalLabels,
    )

    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent", "1", "/work", "branch",
        {"generation": 1, "version": "1", "core_id": "core", "core_name": "core",
         "methods": [], "framed": False},
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity(
        "child", 2, "parent", (), "/work", "worker", "live",
        CoreTerminalLabels(tuple(sorted(state.labels(attempt).items()))),
    )

    async def get_terminal(self, rpc, address):
        return parent if address == "parent" else child

    async def list_terminals(self, rpc):
        return (child,)

    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    monkeypatch.setattr(CoreErgoAdapter, "get_terminal", get_terminal)
    monkeypatch.setattr(CoreErgoAdapter, "list_terminals", list_terminals)
    result = CliRunner().invoke(
        aihead_app, ["core", "ergo", "reconcile", "--run-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["adopted"][0]["address"] == "child"
    assert attempt.launch_token not in result.output
    assert state.attempts()[0].state == "awaiting_start"


def test_instructions_returns_packaged_core_overlay(monkeypatch):
    monkeypatch.setattr(
        skill_resources, "load_ergo_core_overlay", lambda: "core overlay contents", raising=False
    )
    result = CliRunner().invoke(aihead_app, ["core", "ergo", "instructions"])
    assert result.exit_code == 0
    assert "core overlay contents" in result.stdout


def test_instructions_fails_closed_when_overlay_missing(monkeypatch):
    def missing():
        raise FileNotFoundError("missing Core overlay")

    monkeypatch.setattr(skill_resources, "load_ergo_core_overlay", missing, raising=False)
    result = CliRunner().invoke(aihead_app, ["core", "ergo", "instructions"])
    assert result.exit_code != 0
    assert "missing Core overlay" in result.output


def test_core_inspection_does_not_render_terminal_control_bytes(tmp_path):
    message = tmp_path / "plan.md"
    message.write_bytes(b"Plan\x1b]0;injected\x07\n")
    stub = tmp_path / "hc"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    script = Path(__file__).resolve().parents[1] / "scripts/herdr-ask.sh"
    result = subprocess.run(
        ["bash", str(script), "--file", str(message), "--to", "terminal", "--tag", "tag",
         "--backend", "core", "--answer", "ack"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
    )
    assert result.returncode == 0
    assert b"\x1b]0;injected\x07" not in result.stdout
    assert b"Plan" in result.stdout


@pytest.mark.skip(reason="Separate Greek input investigation; implementation not in Core CLI scope")
@pytest.mark.parametrize("backend,command,arg", [("herdr", "herdr", "6"), ("core", "hc", "3")])
def test_greek_input_erase_preserves_utf8_on_terminal(tmp_path, backend, command, arg):
    message = tmp_path / "message.md"
    message.write_text("message")
    result_file = tmp_path / "payload"
    stub = tmp_path / command
    stub.write_text(f'#!/bin/sh\nprintf %s "${arg}" > "$RESULT_FILE"\n')
    stub.chmod(0o755)
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[0] &= ~0x4000  # Linux IUTF8: reproduce a terminal without UTF-8 erase.
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    script = Path(__file__).resolve().parents[1] / "scripts/herdr-ask.sh"
    proc = subprocess.Popen(
        ["bash", str(script), "--file", str(message), "--to", "terminal", "--tag", "tag",
         "--backend", backend],
        stdin=slave, stdout=subprocess.DEVNULL, stderr=slave,
        env={**os.environ, "LC_ALL": "C", "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "RESULT_FILE": str(result_file)},
    )
    try:
        assert select.select([master], [], [], 5)[0]
        os.read(master, 4096)
        os.write(master, "αβ".encode() + b"\x7f\n")
        assert proc.wait(timeout=5) == 0
        assert result_file.read_bytes().decode("utf-8") == "tag: α"
        assert not termios.tcgetattr(slave)[0] & 0x4000
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
        os.close(slave)


def test_cleanup_delegates_to_owned_state(monkeypatch, tmp_path):
    import json

    from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState

    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent", "1", "/work", "branch",
        {"generation": 1, "version": "1", "core_id": "core", "core_name": "core",
         "methods": [], "framed": False},
    )
    CoreRunState.create(tmp_path, binding)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")

    async def cleanup(self, adapter, rpc):
        assert self.binding == binding
        return ["child"]

    monkeypatch.setattr(CoreRunState, "cleanup_owned", cleanup)
    result = CliRunner().invoke(
        aihead_app, ["core", "ergo", "cleanup", "--run-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "run_id": binding.run_id,
        "cleaned": ["child"],
        "abandoned": [],
    }


HELLO = {
    "generation": 1,
    "version": "1",
    "core": {"id": "core", "name": "core"},
    "methods": [
        "hello", "terminal.run", "terminal.get", "terminal.send",
        "terminal.wait", "terminal.read", "terminal.list", "terminal.kill",
    ],
    "features": [],
    "framed": False,
}
SQUAD = {
    "schema_version": 1,
    "mode": "herdr",
    "native_harness": None,
    "worker_mode": "balanced",
    "sources": {},
    "advisories": [],
    "squad": {
        "scout": {"kind": "pi", "model": "m", "effort": None, "label": None,
                  "description": None, "enabled": True, "order": 1},
        "architect": {"kind": "pi", "model": "m", "effort": None, "label": None,
                      "description": None, "enabled": True, "order": 2},
        "reviewer": {"kind": "pi", "model": "m", "effort": None, "label": None,
                     "description": None, "enabled": True, "order": 3},
        "worker_pool": [],
    },
    "roles": {},
    "workers": [],
    "allowed_coder_models": "",
}


def _terminal(address, created_ms, parent, *, state="live", labels=None, argv=None, cwd="/work"):
    return {
        "address": address,
        "created_ms": created_ms,
        "parent": parent,
        "argv": list(argv or ()),
        "cwd": cwd,
        "identity": "agent",
        "state": state,
        "labels": dict(labels or {}),
    }


def _binding(tmp_path, **overrides):
    from herdr_master.pipeline.core_run_state import CoreRunBinding

    data = {
        "run_id": "a" * 32,
        "endpoint": {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent": "parent",
        "parent_generation": "1",
        "worktree": "/work",
        "branch": "branch",
        "rpc": {"generation": 1, "version": "1", "core_id": "core", "core_name": "core",
                "methods": [], "framed": False},
        "squad": SQUAD,
        "phase_recipes": {"phases": ["scout", "architect", "reviewer"]},
    }
    data.update(overrides)
    return CoreRunBinding(
        data["run_id"], data["endpoint"], data["parent"], data["parent_generation"],
        data["worktree"], data["branch"], data["rpc"], data["squad"],
        data["phase_recipes"], data.get("project"), data.get("brief_paths"),
        data.get("report_paths"),
    )


def _create_run(tmp_path, **overrides):
    from herdr_master.pipeline.core_run_state import CoreRunState

    tmp_path.chmod(0o700)
    return CoreRunState.create(tmp_path, _binding(tmp_path, **overrides))


class _Conn:
    """Minimal pinned connection double: records calls and replays canned results."""

    def __init__(self, results):
        self.results = results
        self.calls = []

    async def call(self, method, params=None):
        self.calls.append((method, params))
        result = self.results[method]
        return result(params) if callable(result) else result

    async def aclose(self):
        pass


def test_preflight_reports_binding_and_launch_separately_without_writes(monkeypatch, tmp_path):
    import json

    from herdr_master.cli import ergo_core
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client
    from herdr_master.pipeline import squad as squad_module
    from herdr_master.pipeline import worker_dispatch

    script = tmp_path / "herdr-ask.sh"
    script.write_text("#!/bin/sh\n")
    conn = _Conn({
        "hello": HELLO,
        "terminal.get": _terminal("parent", 1, None),
    })

    async def connect(path, *, timeout):
        conn.calls.append(("connect", str(path)))
        return conn

    class Resolved:
        def to_dict(self):
            return SQUAD

    monkeypatch.setattr(core_client, "open_pinned_core", connect)
    monkeypatch.setattr(core_client, "resolve_session_socket", lambda: tmp_path / "core.sock")
    monkeypatch.setattr(squad_module, "resolve_squad", lambda *a, **k: Resolved())
    monkeypatch.setattr(worker_dispatch, "resolve_core_executable", lambda kind: "/bin/bash")
    monkeypatch.setattr(
        worker_dispatch, "core_launch_fingerprint", lambda *a: "f" * 64
    )
    monkeypatch.setattr(skill_resources, "get_herdr_ask_script", lambda: script)
    monkeypatch.setattr(ergo_core.shutil, "which", lambda name: "/bin/hc")
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")

    squad_file = tmp_path / "squad.toml"
    squad_file.write_text("")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["parent"] == {"address": "parent", "generation": "1"}
    assert report["binding"]["scout"]["kind"] == "pi"
    assert report["launch"]["scout"] == {
        "executable": "/bin/bash", "model": "m", "effort": None, "fingerprint": "f" * 64,
    }
    assert report["helpers"]["ask_script"] == str(script)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["herdr-ask.sh", "squad.toml"]


def _invoke_preflight(monkeypatch, tmp_path, squad_doc):
    import json

    from herdr_master.cli import ergo_core
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client
    from herdr_master.pipeline import squad as squad_module
    from herdr_master.pipeline import worker_dispatch

    script = tmp_path / "herdr-ask.sh"
    script.write_text("#!/bin/sh\n")
    conn = _Conn({
        "hello": HELLO,
        "terminal.get": _terminal("parent", 1, None),
    })

    async def connect(path, *, timeout):
        return conn

    class Resolved:
        def to_dict(self):
            return squad_doc

    monkeypatch.setattr(core_client, "open_pinned_core", connect)
    monkeypatch.setattr(core_client, "resolve_session_socket", lambda: tmp_path / "core.sock")
    monkeypatch.setattr(squad_module, "resolve_squad", lambda *a, **k: Resolved())
    monkeypatch.setattr(worker_dispatch, "resolve_core_executable", lambda kind: "/bin/bash")
    monkeypatch.setattr(skill_resources, "get_herdr_ask_script", lambda: script)
    monkeypatch.setattr(ergo_core.shutil, "which", lambda name: "/bin/hc")
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    squad_file = tmp_path / "squad.toml"
    squad_file.write_text("")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )
    report = json.loads(result.stdout) if result.exit_code == 0 else None
    return result, report


def _product_default_snapshot():
    from herdr_master.core.catalog import SCHEMA_VERSION, default_squad_data
    from herdr_master.pipeline.squad import resolve_frozen_squad

    data = default_squad_data()
    return resolve_frozen_squad({
        "schema_version": SCHEMA_VERSION,
        "mode": "herdr",
        "native_harness": None,
        "squad": {
            "scout": data["scout"],
            "architect": data["architect"],
            "reviewer": data["reviewer"],
            "worker_pool": data["worker_pool"],
        },
    }).to_dict()


def test_preflight_defers_product_default_flash_worker_without_guessing(monkeypatch, tmp_path):
    import re

    from herdr_master.pipeline.worker_dispatch import core_launch_fingerprint

    result, report = _invoke_preflight(monkeypatch, tmp_path, _product_default_snapshot())
    assert result.exit_code == 0, result.output
    flash = report["workers"]["worker-1"]
    pi = report["workers"]["worker-2"]
    assert flash["model"] == "gemini-3.8-flash"
    assert flash["effort"] is None
    assert flash["fingerprint"] is None
    assert flash["fingerprint_status"] == "deferred_until_task_effort"
    assert not re.fullmatch(r"[0-9a-f]{64}", str(flash["fingerprint"]))
    assert flash["model"] not in {
        "gemini-3.8-flash-low", "gemini-3.8-flash-medium", "gemini-3.8-flash-high",
    }
    expected = core_launch_fingerprint("pi", "xai/grok-4.7", None, "/bin/bash")
    assert pi == {
        "executable": "/bin/bash",
        "model": "xai/grok-4.7",
        "effort": None,
        "fingerprint": expected,
    }
    assert re.fullmatch(r"[0-9a-f]{64}", pi["fingerprint"])
    assert report["launch"]["scout"]["fingerprint"] == core_launch_fingerprint(
        "agy", "gemini-3.8-flash-medium", "medium", "/bin/bash"
    )


def test_preflight_still_fails_conflicting_or_unknown_worker_binding(monkeypatch, tmp_path):
    conflicting = _product_default_snapshot()
    conflicting["squad"]["worker_pool"] = [{
        "kind": "agy",
        "model": "gemini-3.8-flash-medium",
        "effort": "low",
        "enabled": True,
        "order": 0,
    }]
    result, _report = _invoke_preflight(monkeypatch, tmp_path, conflicting)
    assert result.exit_code != 0
    assert "conflicting effort" in result.output

    unknown = _product_default_snapshot()
    unknown["squad"]["worker_pool"] = [{
        "kind": "not-a-harness",
        "model": "missing",
        "effort": None,
        "enabled": True,
        "order": 0,
    }]
    result, _report = _invoke_preflight(monkeypatch, tmp_path, unknown)
    assert result.exit_code != 0
    assert "no Core Ergo descriptor" in result.output


def test_core_launch_fingerprint_still_refuses_null_flash_effort():
    import pytest

    from herdr_master.core.catalog import CatalogError
    from herdr_master.pipeline.worker_dispatch import core_launch_fingerprint

    with pytest.raises(CatalogError, match="Refusing to guess a variant"):
        core_launch_fingerprint("agy", "gemini-3.8-flash", None, "/bin/bash")


def test_init_persists_frozen_binding_and_refuses_non_git_worktree(monkeypatch, tmp_path):
    import json

    from herdr_master.cli import ergo_core
    from herdr_master.herdr import core_client
    from herdr_master.pipeline.core_run_state import CoreRunState

    report = {
        "status": "ok",
        "endpoint": {"socket_path": "/tmp/core.sock", "identity": "core", "generation": 1,
                     "version": "1", "methods": ["hello"]},
        "parent": {"address": "parent", "generation": "1"},
        "squad_snapshot": SQUAD,
    }

    async def preflight(project, squad):
        return report

    monkeypatch.setattr(ergo_core, "_preflight", preflight)
    monkeypatch.setattr(
        core_client, "pin_endpoint", lambda path: core_client.CoreEndpoint(path, 1, 2)
    )
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    run_dir = tmp_path / "run"
    worktree = tmp_path / "wt"
    worktree.mkdir()

    def no_git(*args, **kwargs):
        raise OSError("not a repository")

    monkeypatch.setattr(ergo_core.subprocess, "run", no_git)
    refused = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "init", "--run-dir", str(run_dir), "--worktree", str(worktree),
         "--squad", str(tmp_path / "squad.toml")],
    )
    assert refused.exit_code != 0
    assert not (run_dir / "core-run.json").exists()

    monkeypatch.setattr(
        ergo_core.subprocess, "run",
        lambda *a, **k: type("Done", (), {"stdout": "ergo/core-support\n"})(),
    )
    created = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "init", "--run-dir", str(run_dir), "--worktree", str(worktree),
         "--squad", str(tmp_path / "squad.toml")],
    )
    assert created.exit_code == 0, created.output
    receipt = json.loads(created.stdout)
    assert receipt["branch"] == "ergo/core-support"
    assert receipt["phases"] == ["scout", "architect", "reviewer"]
    stored = CoreRunState.load(run_dir, run_id=receipt["run_id"], parent="parent")
    assert stored.binding.squad == SQUAD
    assert stored.binding.worktree == str(worktree)


def test_spawn_requires_watcher_ready_and_phase_prerequisites(monkeypatch, tmp_path):
    from herdr_master.pipeline.core_run_state import CoreRunState

    state = _create_run(tmp_path)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    brief = tmp_path / "briefs" / "scout-1.md"
    brief.parent.mkdir(mode=0o700)
    brief.write_text("scout brief")

    blocked = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "spawn", "--run-dir", str(tmp_path), "--role", "scout",
         "--brief", str(brief), "--attempt", "1"],
    )
    assert blocked.exit_code != 0
    assert "watcher" in blocked.output.lower()
    assert state.attempts() == []

    monkeypatch.setattr(CoreRunState, "watcher_ready", lambda self: True)
    early = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "spawn", "--run-dir", str(tmp_path), "--role", "architect",
         "--brief", str(brief), "--attempt", "1"],
    )
    assert early.exit_code != 0
    assert "phase prerequisites" in early.output.lower()
    assert state.attempts() == []


def test_spawn_rejects_brief_outside_run_and_unknown_role(monkeypatch, tmp_path):
    _create_run(tmp_path)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    outside = tmp_path / "brief.md"
    outside.write_text("x")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "spawn", "--run-dir", str(tmp_path), "--role", "scout",
         "--brief", str(outside), "--attempt", "1"],
    )
    assert result.exit_code != 0
    bad_role = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "spawn", "--run-dir", str(tmp_path), "--role", "coder",
         "--brief", str(outside), "--attempt", "1"],
    )
    assert bad_role.exit_code != 0
    assert "role" in bad_role.output.lower()


def test_inspect_starts_one_display_only_terminal_with_fixed_argv(monkeypatch, tmp_path):
    import json

    from herdr_master.herdr import core_client

    _create_run(tmp_path)
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n")

    captured = {}
    conn = _Conn({
        "hello": HELLO,
        "terminal.get": _terminal("parent", 1, None),
        "terminal.run": lambda params: captured.setdefault(
            "params", params
        ) and None or _terminal("child", 2, "parent", state="live"),
    })

    async def open_endpoint(endpoint, *, timeout):
        return conn

    monkeypatch.setattr(core_client, "open_pinned_endpoint", open_endpoint)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")

    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "inspect", "--run-dir", str(tmp_path), "--type", "Plan",
         "--file", str(plan)],
    )

    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    params = captured["params"]
    assert params["argv"][1] == "--file" and params["argv"][2] == str(plan)
    assert "--answer" not in params["argv"]
    assert "--backend" in params["argv"] and "core" in params["argv"]
    assert params["parent"] == "parent"
    assert params["labels"]["herdr.task"] == receipt["request_id"]
    assert len([c for c in conn.calls if c[0] == "terminal.run"]) == 1


def test_inspect_rejects_paths_outside_the_run(monkeypatch, tmp_path):
    _create_run(tmp_path)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    outside = tmp_path.parent / "outside.md"
    outside.write_text("# x")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "inspect", "--run-dir", str(tmp_path), "--file", str(outside)],
    )
    assert result.exit_code != 0


def test_notify_rejects_a_terminal_that_does_not_own_the_attempt(monkeypatch, tmp_path):
    state = _create_run(tmp_path)
    state.reserve("scout", "scout", 1)
    monkeypatch.setenv("HC_TERMINAL_ID", "impostor")
    artifact = tmp_path / "report.md"
    artifact.write_text("# report")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "notify", "--run-dir", str(tmp_path), "--run-id", "a" * 32,
         "--parent", "parent", "--role", "scout", "--task", "scout", "--attempt", "1",
         "--artifact", str(artifact)],
    )
    assert result.exit_code != 0
    assert "owning attempt" in result.output.lower()


def _attempt_record(role, state, digest=None, address="child"):
    from herdr_master.pipeline.core_run_state import CoreAttempt

    return CoreAttempt(role, role, 1, "t" * 64, None, address, "2", state, digest)


def test_accept_report_accepts_owned_report_and_refuses_replay(monkeypatch, tmp_path):
    import json

    from herdr_master.pipeline.core_run_state import CoreRunState

    state = _create_run(tmp_path)
    state.reserve("scout", "scout", 1)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "scout-scout-1.md").write_text("# scout findings\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    monkeypatch.setattr(
        CoreRunState, "attempts", lambda self: [_attempt_record("scout", "prompt_accepted")]
    )

    first = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1"],
    )
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["verdict"] == "accepted"

    monkeypatch.setattr(
        CoreRunState,
        "attempts",
        lambda self: [_attempt_record("scout", "reported", "d" * 64)],
    )
    replay = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1"],
    )
    assert replay.exit_code != 0
    assert "already reported" in replay.output.lower()


def test_accept_report_requires_an_explicit_reviewer_verdict(monkeypatch, tmp_path):
    from herdr_master.pipeline.core_run_state import CoreRunState

    state = _create_run(tmp_path)
    state.reserve("reviewer", "reviewer", 1)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "reviewer-reviewer-1.md").write_text("looks fine to me\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    monkeypatch.setattr(
        CoreRunState, "attempts", lambda self: [_attempt_record("reviewer", "prompt_accepted")]
    )
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "reviewer",
         "--task", "reviewer", "--attempt", "1"],
    )
    assert result.exit_code != 0
    assert "APPROVED" in result.output


def test_verify_report_is_parent_only_and_reports_unavailable_or_mismatch(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    from herdr_master.cli import ergo_core
    from herdr_master.pipeline.core_run_state import CoreRunState

    class State:
        binding = SimpleNamespace(run_id="a" * 32, parent="parent")

        @staticmethod
        def verify_coordinator():
            if os.environ.get("HC_TERMINAL_ID") != "parent":
                raise ValueError("coordinator terminal does not match run binding")

    monkeypatch.setattr(CoreRunState, "load", lambda *a, **k: State())
    monkeypatch.setattr(ergo_core, "_adapter", lambda *a, **k: object())
    monkeypatch.setattr(ergo_core, "_rpc", lambda *a, **k: object())

    async def parent(*_args):
        return object()

    monkeypatch.setattr(ergo_core, "_parent", parent)
    monkeypatch.setattr(ergo_core, "_attempt", lambda *a: object())
    monkeypatch.setenv("HC_TERMINAL_ID", "worker")
    denied = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "verify-report", "--run-dir", str(tmp_path),
         "--run-id", "a" * 32, "--parent", "parent", "--role", "scout",
         "--task", "task", "--attempt", "1"],
    )
    assert denied.exit_code != 0
    assert "coordinator terminal" in denied.output.lower()

    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    async def unavailable(*_args, **_kwargs):
        return {"provenance": "unavailable", "reason": "terminal_read_unavailable"}, None

    monkeypatch.setattr(ergo_core, "_verify_report", unavailable)
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "verify-report", "--run-dir", str(tmp_path),
         "--run-id", "a" * 32, "--parent", "parent", "--role", "scout",
         "--task", "task", "--attempt", "1"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["provenance"] == "unavailable"

    async def mismatch(*_args, **_kwargs):
        return {"provenance": "mismatch", "reason": "owning_attempt_replaced"}, None

    monkeypatch.setattr(ergo_core, "_verify_report", mismatch)
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "verify-report", "--run-dir", str(tmp_path),
         "--run-id", "a" * 32, "--parent", "parent", "--role", "scout",
         "--task", "task", "--attempt", "1"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["provenance"] == "mismatch"


@pytest.mark.parametrize(
    ("scenario", "provenance", "reason"),
    [
        ("unreadable_artifact", "unavailable", "report_artifact_unreadable"),
        ("replaced_child", "mismatch", "owning_attempt_replaced"),
        ("transport_error", "unavailable", "terminal_read_unavailable"),
        ("legacy_row", "unavailable", "legacy_attempt"),
        ("ledger_digest", "mismatch", "report_digest_mismatch"),
        ("qualified_raw", "qualified", "pi-on-core-final-v1:exact_final_report"),
    ],
)
def test_verify_report_classifies_raw_transcript_and_ledger_artifact(
    monkeypatch, tmp_path, scenario, provenance, reason
):
    import hashlib
    import json
    from types import SimpleNamespace

    from herdr_master.cli import ergo_core
    from herdr_master.pipeline import final_report
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.ergo_core_transport import CoreTransportError

    run_id = "a" * 32
    nonce = "b" * 32
    artifact = b"verified report body\n"
    report_dir = tmp_path / "reports"
    report_dir.mkdir(mode=0o700)
    report_path = report_dir / "scout-task-1.md"
    if scenario != "unreadable_artifact":
        report_path.write_bytes(artifact)
        report_path.chmod(0o600)
    ledger_digest = hashlib.sha256(artifact).hexdigest()
    wire_digest = "f" * 64 if scenario == "ledger_digest" else ledger_digest
    line = final_report.build_final_report_line(
        run_id=run_id, role="scout", task_id="task", attempt=1,
        nonce=nonce, report_digest=wire_digest,
    )
    monkeypatch.setitem(
        final_report.QUALIFIED_TRANSPORTS, ("core-v", "pi", "pi-v"), final_report.PI_ON_CORE_ADAPTER
    )
    assert final_report.PI_ON_CORE_ADAPTER == "pi-on-core-final-v1"
    reset = "\x1b[0m\x1b]8;;\x07"
    bg, bg_end = "\x1b[48;5;24m", "\x1b[49m"
    zone_start, zone_end = "\x1b]133;A\x07", "\x1b]133;B\x07\x1b]133;C\x07"
    transcript = "".join(
        row + reset + "\r\n"
        for row in (
            zone_start + bg + " review " + bg_end,
            zone_end + bg + "   " + bg_end,
            zone_start + "Report follows.",
            zone_end + line,
        )
    )

    class Labels:
        def contains(self, expected):
            return all(self.values.get(key) == value for key, value in expected.items())

    state = SimpleNamespace(
        directory=tmp_path,
        binding=SimpleNamespace(
            run_id=run_id, parent="parent", parent_generation="1",
            squad={"squad": {"scout": {"kind": "pi", "harness_version": "pi-v"}}},
        ),
        verify_coordinator=lambda: None,
        labels=lambda _record: {"ergo.run": run_id, "ergo.role": "scout", "ergo.attempt": "1"},
    )
    record = SimpleNamespace(
        schema_version=0 if scenario == "legacy_row" else 1,
        correlation_nonce=nonce, role="scout", task_id="task", attempt=1,
        address="child", generation="2",
    )
    label_values = state.labels(record)
    child = SimpleNamespace(
        address="child", state="live",
        created_ms=3 if scenario == "replaced_child" else 2,
        parent="parent", labels=Labels(),
    )
    child.labels.values = label_values

    class Adapter:
        async def get_terminal(self, _rpc, _address):
            return child

        async def read_terminal(self, _rpc, _address, *, lines):
            assert lines == 2000
            if scenario == "transport_error":
                raise CoreTransportError("unavailable", "transcript read failed")
            # Production CoreErgoAdapter.read_terminal body: raw screen text only.
            return {"address": _address, "lines": 4, "truncated": False, "text": transcript}

    adapter = Adapter()
    rpc = SimpleNamespace(version="core-v", core_id="core-id", core_name="core")
    parent_identity = SimpleNamespace(address="parent", created_ms=1)

    async def parent(*_args):
        return parent_identity

    monkeypatch.setattr(CoreRunState, "load", lambda *_a, **_k: state)
    monkeypatch.setattr(ergo_core, "_adapter", lambda *_a, **_k: adapter)
    monkeypatch.setattr(ergo_core, "_rpc", lambda *_a, **_k: rpc)
    monkeypatch.setattr(ergo_core, "_parent", parent)
    monkeypatch.setattr(ergo_core, "_attempt", lambda *_a: record)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "verify-report", "--run-dir", str(tmp_path),
         "--run-id", run_id, "--parent", "parent", "--role", "scout",
         "--task", "task", "--attempt", "1"],
    )
    assert result.exit_code == 0, result.output
    public = json.loads(result.stdout)
    assert public["provenance"] == provenance
    if scenario == "unreadable_artifact":
        # Plan §2.3: the reason carries the unreadable-artifact token plus the
        # OSError detail (exact errno text varies by platform).
        assert public["reason"].startswith("report_artifact_unreadable")
    else:
        assert public["reason"] == reason
    if scenario == "ledger_digest":
        assert public["digest_match"] is False
        assert public["report_digest"] == ledger_digest
    if scenario == "qualified_raw":
        assert public["digest_match"] is True
        assert public["nonce_match"] is True


def test_v1_acknowledge_report_requires_exact_qualified_evidence_and_nonce(tmp_path):
    from herdr_master.pipeline.core_run_state import CoreRunState

    tmp_path.chmod(0o700)
    state = CoreRunState.create(tmp_path, _binding(tmp_path), lifecycle={"schema": 1})
    attempt = state.reserve("reviewer", "reviewer", 1)
    digest = "d" * 64
    evidence = {
        "provenance": "qualified",
        "nonce": attempt.correlation_nonce,
        "run_id": state.binding.run_id,
        "role": "reviewer",
        "task_id": "reviewer",
        "attempt": 1,
        "report_digest": digest,
        "core_identity": "core",
        "parent_address": "parent",
        "parent_generation": "1",
        "child_address": "child",
        "child_generation": "2",
    }
    for key, wrong in (("provenance", "unavailable"), ("nonce", "x" * 32),
                       ("run_id", "b" * 32), ("report_digest", "e" * 64),
                       ("child_generation", "")):
        invalid = {**evidence, key: wrong}
        with pytest.raises(ValueError, match="evidence"):
            state.acknowledge_report("reviewer", "reviewer", 1, digest,
                                     evidence=invalid, outcome="approved")
    with pytest.raises(ValueError, match="outcome"):
        state.acknowledge_report("reviewer", "reviewer", 1, digest, evidence=evidence)
    row = state.acknowledge_report(
        "reviewer", "reviewer", 1, digest, evidence=evidence, outcome="approved"
    )
    assert row["receipt"]["provenance"] == "qualified"
    assert row["receipt"]["nonce"] == attempt.correlation_nonce
    assert row["outcome"] == "approved"
    assert state.acknowledge_report(
        "reviewer", "reviewer", 1, digest, evidence=evidence, outcome="approved"
    )["receipt"] == row["receipt"]
    with pytest.raises(ValueError, match="digest conflict"):
        state.acknowledge_report(
            "reviewer", "reviewer", 1, "f" * 64, evidence=evidence, outcome="approved"
        )


def test_accept_report_v1_requires_verified_provenance_and_rejects_nonce_mismatch(monkeypatch, tmp_path):
    import hashlib
    import json

    from herdr_master.cli import ergo_core
    from herdr_master.pipeline.core_run_state import CoreRunState

    tmp_path.chmod(0o700)
    state = CoreRunState.create(tmp_path, _binding(tmp_path), lifecycle={"schema": 1})
    attempt = state.reserve("scout", "scout", 1)
    row = {
        "role": "scout", "task_id": "scout", "attempt": 1,
        "launch_token": attempt.launch_token, "correlation_nonce": attempt.correlation_nonce,
        "schema_version": 1, "address": "child", "generation": "2",
        "state": "prompt_accepted", "report_digest": None, "alert_status": None,
    }
    ledger_path = tmp_path / "core-run.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["attempts"] = [row]
    ledger_path.write_text(json.dumps(ledger) + "\n", encoding="utf-8")
    ledger_path.chmod(0o600)
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    report = reports / "scout-scout-1.md"
    report.write_text("# report\n", encoding="utf-8")
    report.chmod(0o600)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    monkeypatch.setattr(ergo_core, "_adapter", lambda *a, **k: object())
    monkeypatch.setattr(ergo_core, "_rpc", lambda *a, **k: object())

    async def parent(*_args):
        return object()

    monkeypatch.setattr(ergo_core, "_parent", parent)
    evidence = {
        "provenance": "qualified", "nonce": attempt.correlation_nonce,
        "run_id": state.binding.run_id, "role": "scout", "task_id": "scout",
        "attempt": 1, "report_digest": hashlib.sha256(report.read_bytes()).hexdigest(),
        "core_identity": "core", "parent_address": "parent", "parent_generation": "1",
        "child_address": "child", "child_generation": "2",
    }
    async def verify(*_args, **_kwargs):
        return {"provenance": "qualified", "reason": "exact_final_report"}, dict(evidence)

    monkeypatch.setattr(ergo_core, "_verify_report", verify)
    bad_nonce = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1", "--nonce", "f" * 32],
    )
    assert bad_nonce.exit_code != 0
    assert "nonce does not match" in bad_nonce.output.lower()
    assert state.attempts()[0].report_digest is None

    async def unavailable(*_args, **_kwargs):
        return {"provenance": "unavailable", "reason": "terminal_read_unavailable"}, None

    monkeypatch.setattr(ergo_core, "_verify_report", unavailable)
    refused = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1"],
    )
    assert refused.exit_code != 0
    assert "provenance is unavailable" in refused.output.lower()
    assert state.attempts()[0].report_digest is None

    monkeypatch.setattr(ergo_core, "_verify_report", verify)
    accepted = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1", "--nonce", attempt.correlation_nonce],
    )
    assert accepted.exit_code == 0, accepted.output
    assert state.attempts()[0].receipt["provenance"] == "qualified"
    replay = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "accept-report", "--run-dir", str(tmp_path), "--role", "scout",
         "--task", "scout", "--attempt", "1"],
    )
    assert replay.exit_code == 0, replay.output
    assert state.attempts()[0].report_digest == evidence["report_digest"]


def _stub_preflight_deps(monkeypatch, tmp_path):
    from herdr_master.cli import ergo_core
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client
    from herdr_master.pipeline import squad as squad_module
    from herdr_master.pipeline import worker_dispatch

    script = tmp_path / "herdr-ask.sh"
    script.write_text("#!/bin/sh\n")
    connected = []
    conn = _Conn({
        "hello": HELLO,
        "terminal.get": _terminal("t19q", 1, None),
    })

    async def connect(path, *, timeout):
        connected.append(Path(path))
        return conn

    class Resolved:
        def to_dict(self):
            return SQUAD

    monkeypatch.setattr(core_client, "open_pinned_core", connect)
    monkeypatch.setattr(squad_module, "resolve_squad", lambda *a, **k: Resolved())
    monkeypatch.setattr(worker_dispatch, "resolve_core_executable", lambda kind: "/bin/bash")
    monkeypatch.setattr(worker_dispatch, "core_launch_fingerprint", lambda *a: "f" * 64)
    monkeypatch.setattr(skill_resources, "get_herdr_ask_script", lambda: script)
    monkeypatch.setattr(ergo_core.shutil, "which", lambda name: "/bin/hc")
    monkeypatch.setenv("HC_TERMINAL_ID", "t19q")
    monkeypatch.delenv("HC_SESSION", raising=False)
    monkeypatch.delenv("HC_SOCKET", raising=False)
    monkeypatch.delenv("HC_TERMINAL_SOCKET", raising=False)
    squad_file = tmp_path / "squad.toml"
    squad_file.write_text("")
    return connected, squad_file


def test_preflight_uses_hc_terminal_socket_with_sibling_holder_and_matching_hc_socket(
    monkeypatch, tmp_path
):
    import json

    connected, squad_file = _stub_preflight_deps(monkeypatch, tmp_path)
    runtime_dir = tmp_path / "herdr-core"
    runtime_dir.mkdir()
    default_sock = runtime_dir / "default.sock"
    (runtime_dir / "default.holder.deadbeef.sock").write_text("")

    monkeypatch.setenv("HC_TERMINAL_SOCKET", str(default_sock))
    first = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["endpoint"]["socket_path"] == str(default_sock)

    monkeypatch.setenv("HC_SOCKET", str(default_sock))
    second = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["endpoint"]["socket_path"] == str(default_sock)
    assert connected == [default_sock, default_sock]


def test_preflight_explicit_socket_conflicts_and_missing_socket_fail_closed(
    monkeypatch, tmp_path
):
    import json

    connected, squad_file = _stub_preflight_deps(monkeypatch, tmp_path)
    default_sock = tmp_path / "default.sock"
    other_sock = tmp_path / "other.sock"

    # Missing socket: no --socket, no HC_TERMINAL_SOCKET, no HC_SESSION.
    missing = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )
    assert missing.exit_code != 0
    assert "explicit socket required" in missing.output

    # Explicit --socket succeeds even when HC_SOCKET is set to something else.
    monkeypatch.setenv("HC_SOCKET", str(other_sock))
    explicit = CliRunner().invoke(
        aihead_app,
        [
            "core", "ergo", "preflight",
            "--project", str(tmp_path),
            "--squad", str(squad_file),
            "--socket", str(default_sock),
        ],
    )
    assert explicit.exit_code == 0, explicit.output
    assert json.loads(explicit.stdout)["endpoint"]["socket_path"] == str(default_sock)
    assert connected == [default_sock]

    # Conflicting HC_TERMINAL_SOCKET vs HC_SOCKET fails closed.
    monkeypatch.setenv("HC_TERMINAL_SOCKET", str(default_sock))
    monkeypatch.setenv("HC_SOCKET", str(other_sock))
    conflict_env = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad_file)],
    )
    assert conflict_env.exit_code != 0
    assert "ambiguous endpoint" in conflict_env.output

    # Conflicting --socket vs HC_TERMINAL_SOCKET fails closed.
    monkeypatch.delenv("HC_SOCKET", raising=False)
    conflict_cli = CliRunner().invoke(
        aihead_app,
        [
            "core", "ergo", "preflight",
            "--project", str(tmp_path),
            "--squad", str(squad_file),
            "--socket", str(other_sock),
        ],
    )
    assert conflict_cli.exit_code != 0
    assert "conflicting socket" in conflict_cli.output

    # Explicit --socket matching HC_TERMINAL_SOCKET succeeds even if HC_SOCKET conflicts.
    monkeypatch.setenv("HC_SOCKET", str(other_sock))
    matching_cli = CliRunner().invoke(
        aihead_app,
        [
            "core", "ergo", "preflight",
            "--project", str(tmp_path),
            "--squad", str(squad_file),
            "--socket", str(default_sock),
        ],
    )
    assert matching_cli.exit_code == 0, matching_cli.output
    assert connected == [default_sock, default_sock]


def test_preflight_missing_socket_file_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("HC_TERMINAL_ID", "t19q")
    monkeypatch.setenv("HC_TERMINAL_SOCKET", str(tmp_path / "missing.sock"))
    squad = tmp_path / "squad.toml"
    squad.write_text("")
    result = CliRunner().invoke(
        aihead_app,
        ["core", "ergo", "preflight", "--project", str(tmp_path), "--squad", str(squad)],
    )
    assert result.exit_code != 0
    assert "socket path is missing" in result.output


def test_init_forwards_explicit_socket_to_preflight(monkeypatch, tmp_path):
    import json

    from herdr_master.cli import ergo_core
    from herdr_master.herdr import core_client

    seen = {}
    sock = tmp_path / "custom.sock"

    async def preflight(project, squad, *, socket_path=None):
        seen["socket_path"] = socket_path
        return {
            "status": "ok",
            "endpoint": {
                "socket_path": str(socket_path),
                "identity": "core",
                "generation": 1,
                "version": "1",
                "methods": ["hello"],
            },
            "parent": {"address": "parent", "generation": "1"},
            "squad_snapshot": SQUAD,
        }

    monkeypatch.setattr(ergo_core, "_preflight", preflight)
    monkeypatch.setattr(
        core_client, "pin_endpoint", lambda path: core_client.CoreEndpoint(path, 1, 2)
    )
    monkeypatch.setattr(
        ergo_core.subprocess,
        "run",
        lambda *a, **k: type("Done", (), {"stdout": "fix/socket\n"})(),
    )
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    run_dir = tmp_path / "run"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = CliRunner().invoke(
        aihead_app,
        [
            "core", "ergo", "init",
            "--run-dir", str(run_dir),
            "--worktree", str(worktree),
            "--squad", str(tmp_path / "squad.toml"),
            "--socket", str(sock),
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["socket_path"] == sock
    assert json.loads(result.stdout)["branch"] == "fix/socket"


def test_run_subcommands_verify_explicit_socket_against_pinned_binding(monkeypatch, tmp_path):
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.ergo_core_transport import (
        CoreErgoAdapter,
        CoreTerminalIdentity,
        CoreTerminalLabels,
    )

    state = _create_run(tmp_path)
    state.reserve("scout", "scout", 1)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )

    async def get_terminal(self, rpc, address):
        return parent

    async def list_terminals(self, rpc):
        return ()

    async def cleanup_owned(self, adapter, rpc):
        return []

    monkeypatch.setattr(CoreErgoAdapter, "get_terminal", get_terminal)
    monkeypatch.setattr(CoreErgoAdapter, "list_terminals", list_terminals)
    monkeypatch.setattr(CoreRunState, "cleanup_owned", cleanup_owned)

    # Matching --socket succeeds on status, reconcile, cleanup.
    for cmd in ("status", "reconcile", "cleanup"):
        ok = CliRunner().invoke(
            aihead_app,
            ["core", "ergo", cmd, "--run-dir", str(tmp_path), "--socket", "/tmp/core.sock"],
        )
        assert ok.exit_code == 0, f"{cmd}: {ok.output}"

    # Conflicting --socket fails closed on status, reconcile, spawn, and cleanup --cancel.
    for args in (
        ["status", "--run-dir", str(tmp_path), "--socket", "/tmp/wrong.sock"],
        ["reconcile", "--run-dir", str(tmp_path), "--socket", "/tmp/wrong.sock"],
        [
            "spawn", "--run-dir", str(tmp_path), "--role", "scout",
            "--brief", str(tmp_path / "briefs" / "scout.md"), "--attempt", "1",
            "--socket", "/tmp/wrong.sock",
        ],
        ["cleanup", "--run-dir", str(tmp_path), "--cancel", "--socket", "/tmp/wrong.sock"],
    ):
        bad = CliRunner().invoke(aihead_app, ["core", "ergo", *args])
        assert bad.exit_code != 0, f"{args}: expected failure"
        assert "conflicting socket" in bad.output

    # Conflicting cleanup --cancel must not mutate recorded attempt state.
    assert state.attempts()[0].state == "reserved"
