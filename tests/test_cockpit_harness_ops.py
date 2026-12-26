"""Unit tests for strict allowlisted host harness install/update operations."""

from __future__ import annotations

import asyncio
import subprocess
from typing import Any

import pytest

from herdr_master.cockpit.core_bridge import CockpitError
from herdr_master.cockpit.harness_ops import (
    HOST_PATH_PREFIX,
    WINDOWS_PATH_PREFIX,
    HarnessJobManager,
    list_harness_recipes,
    normalize_os_family,
    resolve_harness_command,
    sanitize_version_line,
)
from herdr_master.core.catalog import HarnessKind


class FakeHarnessBridge:
    """In-memory CoreBridge fake for deterministic job lifecycle testing."""

    def __init__(self) -> None:
        self.next_id = 1
        self.terminals: dict[str, dict[str, Any]] = {}
        self.logs: dict[str, str] = {}
        self.run_calls: list[dict[str, Any]] = []
        self.kill_calls: list[str] = []
        self.fail_next_run = False

    async def run_terminal(
        self, *, argv=None, no_parent=False, keep=False, labels=None, on=None, **_kwargs
    ):
        call: dict[str, Any] = {
            "argv": argv,
            "no_parent": no_parent,
            "keep": keep,
            "labels": dict(labels or {}),
        }
        if on is not None:
            call["on"] = on
        self.run_calls.append(call)
        if self.fail_next_run:
            self.fail_next_run = False
            raise CockpitError("spawn failed", status_code=502, code="core_rpc_error")
        addr = f"t{self.next_id}"
        self.next_id += 1
        self.terminals[addr] = {"address": addr, "state": "live", "exit_code": None}
        self.logs[addr] = f"running {' '.join(argv or [])}\n"
        return {"address": addr}

    async def get_terminal(self, address: str) -> dict[str, Any]:
        term = self.terminals.get(address)
        if term is None:
            raise CockpitError("unknown terminal", status_code=404, code="core_rpc_error")
        return {"terminal": dict(term)}

    async def read_terminal(self, address: str, *, lines: int = 120) -> dict[str, Any]:
        return {"text": self.logs.get(address, ""), "lines": lines}

    async def kill_terminal(self, address: str) -> dict[str, Any]:
        self.kill_calls.append(address)
        if address in self.terminals:
            self.terminals[address]["state"] = "finished"
            self.terminals[address]["exit_code"] = -9
        return {"killed": address}

    def finish(self, address: str, exit_code: int = 0, output: str | None = None) -> None:
        if output is not None:
            self.logs[address] = output
        self.terminals[address]["state"] = "finished"
        self.terminals[address]["exit_code"] = exit_code


def test_host_path_initializes_nvm_default(tmp_path):
    nvm_dir = tmp_path / ".nvm"
    node_bin = nvm_dir / "versions" / "node" / "v24.22.2" / "bin"
    node_bin.mkdir(parents=True)
    codex = node_bin / "codex"
    codex.write_text('#!/bin/sh\necho "codex-cli 0.180.0"\n')
    codex.chmod(0o755)
    (nvm_dir / "nvm.sh").write_text(
        'nvm() {\n'
        '  [ "$*" = "use --silent default" ] || return 1\n'
        '  export PATH="$NVM_DIR/versions/node/v24.22.2/bin:$PATH"\n'
        '}\n'
    )
    result = subprocess.run(
        ["sh", "-c", f"{HOST_PATH_PREFIX}; command -v codex; codex --version"],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == [str(codex), "codex-cli 0.180.0"]


def test_allowlist_covers_all_catalog_harnesses_and_rejects_invalid_inputs():
    recipes = list_harness_recipes()
    assert [r.kind for r in recipes] == [kind.value for kind in HarnessKind]

    # agy install is manual-only (501), update is allowlisted
    with pytest.raises(CockpitError) as err:
        resolve_harness_command("agy", "install")
    assert err.value.status_code == 501
    assert err.value.code == "manual_only"

    recipe, argv, display, prereqs = resolve_harness_command("agy", "update")
    assert recipe.kind == "agy"
    assert argv[:2] == ("sh", "-lc")
    assert HOST_PATH_PREFIX in argv[2]
    assert display == "agy update"
    assert prereqs == ()

    # All other 7 harnesses allow both install and update
    for kind in ("pi", "claude", "opencode", "codex", "gemini", "hermes", "kilo"):
        for action in ("install", "update"):
            r, cmd_argv, cmd_display, _ = resolve_harness_command(kind, action)
            assert r.kind == kind
            assert cmd_argv[:2] == ("sh", "-lc")
            assert HOST_PATH_PREFIX in cmd_argv[2]
            assert cmd_display in cmd_argv[2]

    # Reject unknown harnesses / shell injection attempts
    for bad in ("", "unknown", "claude; rm -rf /", "CLAUDE", "../pi"):
        with pytest.raises(CockpitError) as exc:
            resolve_harness_command(bad, "install")
        assert exc.value.status_code == 400
        assert exc.value.code == "unknown_harness"

    # Reject unsupported actions
    for bad_action in ("", "uninstall", "exec", "shell"):
        with pytest.raises(CockpitError) as exc:
            resolve_harness_command("claude", bad_action)
        assert exc.value.status_code == 400
        assert exc.value.code == "invalid_action"


def test_sanitize_version_line_strips_ansi_and_truncates():
    raw = "\x1b[32mclaude\x1b[0m 2.1.348\r\x07"
    assert sanitize_version_line(raw) == "claude 2.1.348"
    long_line = "v" * 200
    cleaned = sanitize_version_line(long_line)
    assert len(cleaned) == 160
    assert cleaned.endswith("...")


async def test_job_manager_lifecycle_success_failure_and_completion_callback():
    bridge = FakeHarnessBridge()
    completed: list[str] = []
    mgr = HarnessJobManager(
        bridge=bridge,
        on_complete=lambda job: completed.append(f"{job.harness}:{job.status}"),
        timeout_seconds=10.0,
        poll_interval=0.01,
    )
    try:
        started = await mgr.start_operation("claude", "install")
        assert started["status"] == "running"
        assert started["harness"] == "claude"
        assert started["action"] == "install"
        addr = started["terminal_address"]
        assert bridge.run_calls[0]["no_parent"] is True
        assert bridge.run_calls[0]["keep"] is True
        assert bridge.run_calls[0]["labels"]["aihead.role"] == "harness-ops"
        assert bridge.run_calls[0]["labels"]["aihead.harness"] == "claude"
        assert bridge.run_calls[0]["labels"]["aihead.harness_op"] == "install"

        bridge.finish(addr, exit_code=0, output="Installed claude successfully\n")
        await asyncio.sleep(0.05)

        final = await mgr.get_job(started["job_id"])
        assert final["status"] == "succeeded"
        assert final["exit_code"] == 0
        assert "Installed claude successfully" in final["log_tail"]
        assert completed == ["claude:succeeded"]

        # Subsequent failed job on the same harness works now that lock is released
        failed_start = await mgr.start_operation("claude", "update")
        bridge.finish(failed_start["terminal_address"], exit_code=2, output="network error\n")
        await asyncio.sleep(0.05)
        failed = await mgr.get_job(failed_start["job_id"])
        assert failed["status"] == "failed"
        assert failed["exit_code"] == 2
        assert "status 2" in (failed["error"] or "")
        assert completed == ["claude:succeeded", "claude:failed"]
    finally:
        await mgr.aclose()


async def test_job_manager_concurrency_locks_prerequisites_and_spawn_rollback():
    bridge = FakeHarnessBridge()
    mgr = HarnessJobManager(bridge=bridge, max_concurrent=2, poll_interval=0.02)
    try:
        # Missing prerequisite check
        with pytest.raises(CockpitError) as prereq_err:
            await mgr.start_operation("codex", "install", host_tools={"npm": False, "curl": True})
        assert prereq_err.value.status_code == 400
        assert prereq_err.value.code == "missing_prerequisite"

        # Spawn failure must release lock so retry succeeds
        bridge.fail_next_run = True
        with pytest.raises(CockpitError):
            await mgr.start_operation("codex", "install")

        j1 = await mgr.start_operation("codex", "install")
        # Per-harness lock -> 409
        with pytest.raises(CockpitError) as dup_err:
            await mgr.start_operation("codex", "update")
        assert dup_err.value.status_code == 409
        assert dup_err.value.code == "harness_op_in_progress"

        # Second distinct harness allowed up to max_concurrent=2
        j2 = await mgr.start_operation("gemini", "install")
        # Third concurrent harness hits global cap -> 409
        with pytest.raises(CockpitError) as cap_err:
            await mgr.start_operation("kilo", "install")
        assert cap_err.value.status_code == 409
        assert cap_err.value.code == "too_many_harness_ops"

        # Clean up running jobs
        await mgr.cancel_job(j1["job_id"])
        await mgr.cancel_job(j2["job_id"])
    finally:
        await mgr.aclose()


async def test_job_manager_cancel_and_timeout():
    bridge = FakeHarnessBridge()
    completed: list[tuple[str, str]] = []
    mgr = HarnessJobManager(
        bridge=bridge,
        on_complete=lambda job: completed.append((job.job_id, job.status)),
        timeout_seconds=1.0,
        poll_interval=0.01,
    )
    try:
        # Cancel active job
        job = await mgr.start_operation("opencode", "update")
        cancelled = await mgr.cancel_job(job["job_id"])
        assert cancelled["status"] == "cancelled"
        assert job["terminal_address"] in bridge.kill_calls
        # on_complete invoked exactly once
        assert completed == [(job["job_id"], "cancelled")]

        # Unknown job returns 404
        with pytest.raises(CockpitError) as missing:
            await mgr.get_job("does-not-exist")
        assert missing.value.status_code == 404
    finally:
        await mgr.aclose()

    # Timeout kills terminal and marks timed_out
    timeout_completed: list[str] = []
    timeout_mgr = HarnessJobManager(
        bridge=bridge,
        on_complete=lambda j: timeout_completed.append(j.status),
        timeout_seconds=1.0,
        poll_interval=0.01,
    )
    timeout_mgr.timeout_seconds = 0.05  # Fast deterministic timeout for test
    try:
        slow = await timeout_mgr.start_operation("hermes", "update")
        await asyncio.sleep(0.12)
        result = await timeout_mgr.get_job(slow["job_id"])
        assert result["status"] == "timed_out"
        assert slow["terminal_address"] in bridge.kill_calls
        assert timeout_completed == ["timed_out"]
    finally:
        await timeout_mgr.aclose()


async def test_job_manager_finished_without_exit_code_marks_failed():
    bridge = FakeHarnessBridge()
    completed: list[tuple[str, str]] = []
    mgr = HarnessJobManager(
        bridge=bridge,
        on_complete=lambda job: completed.append((job.harness, job.status)),
        timeout_seconds=10.0,
        poll_interval=0.01,
    )
    try:
        started = await mgr.start_operation("claude", "update")
        addr = started["terminal_address"]
        # Simulate terminal finishing via signal / unknown status without an exit code
        bridge.terminals[addr]["state"] = "finished"
        bridge.terminals[addr]["exit_code"] = None
        await asyncio.sleep(0.05)

        done = await mgr.get_job(started["job_id"])
        assert done["status"] == "failed"
        assert done["exit_code"] is None
        assert "without an exit code" in (done["error"] or "")
        assert completed == [("claude", "failed")]
    finally:
        await mgr.aclose()


async def test_job_manager_aclose_kills_running_terminals_best_effort():
    bridge = FakeHarnessBridge()
    mgr = HarnessJobManager(bridge=bridge, max_concurrent=3, poll_interval=0.02)

    # First job finishes normally; aclose must not kill it.
    done_job = await mgr.start_operation("opencode", "update")
    bridge.finish(done_job["terminal_address"], exit_code=0)
    await asyncio.sleep(0.05)

    # Two running jobs remain active at shutdown.
    j1 = await mgr.start_operation("codex", "install")
    j2 = await mgr.start_operation("gemini", "install")

    original_kill = bridge.kill_terminal

    async def flaky_kill(address: str):
        bridge.kill_calls.append(address)
        if address == j1["terminal_address"]:
            raise CockpitError("transient kill error", status_code=503)
        bridge.terminals[address]["state"] = "finished"
        bridge.terminals[address]["exit_code"] = -9
        return {"killed": address}

    bridge.kill_terminal = flaky_kill  # type: ignore[method-assign]
    try:
        await mgr.aclose()
    finally:
        bridge.kill_terminal = original_kill  # type: ignore[method-assign]

    assert done_job["terminal_address"] not in bridge.kill_calls
    assert j1["terminal_address"] in bridge.kill_calls
    assert j2["terminal_address"] in bridge.kill_calls
    assert (await mgr.get_job(j1["job_id"], refresh_log=False))["status"] == "cancelled"
    assert (await mgr.get_job(j2["job_id"], refresh_log=False))["status"] == "cancelled"


def test_windows_harness_recipes_and_os_family_normalization():
    assert normalize_os_family(None) == "unix"
    assert normalize_os_family("linux") == "unix"
    assert normalize_os_family("darwin") == "unix"
    assert normalize_os_family("windows") == "windows"
    assert normalize_os_family("win32") == "windows"
    with pytest.raises(CockpitError) as bad_os:
        normalize_os_family("plan9")
    assert bad_os.value.status_code == 400
    assert bad_os.value.code == "invalid_os"

    win_recipes = list_harness_recipes(os_family="windows")
    assert [r.kind for r in win_recipes] == [kind.value for kind in HarnessKind]

    # Claude uses PowerShell native installer + PATH refresh
    r, argv, display, prereqs = resolve_harness_command("claude", "install", os_family="windows")
    assert r.kind == "claude"
    assert argv[:5] == ("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command")
    assert WINDOWS_PATH_PREFIX in argv[5]
    assert "irm https://claude.ai/install.ps1 | iex" in argv[5]
    assert display == "irm https://claude.ai/install.ps1 | iex"
    assert prereqs == ()

    # npm-managed tools on Windows
    for kind in ("pi", "codex", "gemini", "kilo", "opencode"):
        _, install_argv, install_disp, install_prereqs = resolve_harness_command(
            kind, "install", os_family="windows"
        )
        assert install_argv[0] == "powershell.exe"
        assert WINDOWS_PATH_PREFIX in install_argv[5]
        assert "npm install -g " in install_disp
        assert install_prereqs == ("npm",)

    # agy is manual-only install, automated update
    with pytest.raises(CockpitError) as agy_err:
        resolve_harness_command("agy", "install", os_family="windows")
    assert agy_err.value.code == "manual_only"
    _, agy_upd, agy_disp, _ = resolve_harness_command("agy", "update", os_family="windows")
    assert agy_upd[0] == "powershell.exe" and agy_disp == "agy update"

    # hermes is manual-only on Windows (WSL2 note)
    hermes_recipe = next(r for r in win_recipes if r.kind == "hermes")
    assert "WSL2" in hermes_recipe.notes
    for action in ("install", "update"):
        with pytest.raises(CockpitError) as hermes_err:
            resolve_harness_command("hermes", action, os_family="windows")
        assert hermes_err.value.status_code == 501
        assert hermes_err.value.code == "manual_only"


async def test_job_manager_forwards_on_machine_and_windows_recipe():
    bridge = FakeHarnessBridge()
    mgr = HarnessJobManager(bridge=bridge, max_concurrent=2, poll_interval=0.01)
    try:
        j_win = await mgr.start_operation("claude", "install", os_family="windows", on="winbox")
        assert j_win["machine"] == "winbox"
        assert bridge.run_calls[0]["on"] == "winbox"
        assert bridge.run_calls[0]["keep"] is True
        assert bridge.run_calls[0]["no_parent"] is True
        assert bridge.run_calls[0]["argv"][0] == "powershell.exe"
        assert "irm https://claude.ai/install.ps1 | iex" in bridge.run_calls[0]["argv"][-1]

        # Same harness on a different machine is allowed concurrently
        j_unix = await mgr.start_operation("claude", "install", os_family="unix", on="linuxbox")
        assert j_unix["machine"] == "linuxbox"
        assert bridge.run_calls[1]["on"] == "linuxbox"
        assert bridge.run_calls[1]["argv"][:2] == ["sh", "-lc"]

        # Same harness on the same machine is still locked -> 409
        with pytest.raises(CockpitError) as dup:
            await mgr.start_operation("claude", "update", os_family="windows", on="winbox")
        assert dup.value.status_code == 409
    finally:
        await mgr.aclose()
