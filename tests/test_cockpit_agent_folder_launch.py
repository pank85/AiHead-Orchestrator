"""Tests for Docker/native folder resolution and launch paths in Cockpit."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from herdr_master.cockpit.core_bridge import CockpitError, CoreBridge
from herdr_master.cockpit.services import CockpitServices
from herdr_master.core.catalog import HarnessKind


def _exec_records(*records: str, **overrides) -> dict:
    output = b"".join(record.encode("utf-8") + b"\0" for record in records)
    return {
        "code": 0,
        "stdout": base64.b64encode(output).decode(),
        "stderr": "",
        "timed_out": False,
        "truncated": False,
        **overrides,
    }


def _exec_text(text: str, **overrides) -> dict:
    return {
        "code": 0,
        "stdout": base64.b64encode(text.encode("utf-8")).decode(),
        "stderr": "",
        "timed_out": False,
        "truncated": False,
        **overrides,
    }


def _patch_dockerenv(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    orig_is_file = Path.is_file

    def fake_is_file(self: Path) -> bool:
        if str(self) == "/.dockerenv":
            return present
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file)


@pytest.mark.asyncio
async def test_run_terminal_omits_blank_cwd_and_rejects_invalid_cwd():
    bridge = CoreBridge.__new__(CoreBridge)
    rpc = AsyncMock(return_value={"address": "t1"})
    bridge._rpc = rpc

    await bridge.run_terminal(argv=[], cwd="   ")
    _, params = rpc.await_args.args
    assert "cwd" not in params

    with pytest.raises(CockpitError) as exc_type:
        await bridge.run_terminal(argv=[], cwd=123)
    assert exc_type.value.status_code == 400
    assert exc_type.value.code == "bad_request"

    with pytest.raises(CockpitError) as exc_nul:
        await bridge.run_terminal(argv=[], cwd="/tmp/\0bad")
    assert exc_nul.value.status_code == 400
    assert exc_nul.value.code == "bad_request"


@pytest.mark.asyncio
async def test_run_terminal_docker_expands_tilde_via_host_home_and_caches(monkeypatch):
    _patch_dockerenv(monkeypatch, True)
    monkeypatch.setenv("HOME", "/data/home")

    bridge = CoreBridge.__new__(CoreBridge)
    bridge._rpc = AsyncMock(return_value={"address": "t1"})
    bridge.exec_probe = AsyncMock(return_value={"exit_code": 0, "text": "/home/operator\n"})

    await bridge.run_terminal(argv=["pi"], cwd=" ~/work/app ")
    assert bridge._rpc.await_args.args[1]["cwd"] == "/home/operator/work/app"
    bridge.exec_probe.assert_awaited_once_with(
        ["sh", "-c", 'printf "%s\\n" "$HOME"'], timeout=5.0
    )

    await bridge.run_terminal(argv=["pi"], cwd="~")
    assert bridge._rpc.await_args.args[1]["cwd"] == "/home/operator"
    assert bridge.exec_probe.await_count == 1

    await bridge.run_terminal(argv=["pi"], cwd="/host/abs/project")
    assert bridge._rpc.await_args.args[1]["cwd"] == "/host/abs/project"


@pytest.mark.asyncio
async def test_run_terminal_native_expands_tilde_locally(monkeypatch, tmp_path):
    _patch_dockerenv(monkeypatch, False)
    fake_home = tmp_path / "localhome"
    monkeypatch.setenv("HOME", str(fake_home))

    bridge = CoreBridge.__new__(CoreBridge)
    bridge._rpc = AsyncMock(return_value={"address": "t1"})

    await bridge.run_terminal(argv=["pi"], cwd="~/proj")
    assert bridge._rpc.await_args.args[1]["cwd"] == str(fake_home / "proj")


@pytest.mark.asyncio
async def test_docker_ensure_aihead_and_launch_workflow_host_paths(monkeypatch):
    @dataclass
    class Result:
        address: str = "t1"
        state: str = "started"

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    monkeypatch.setenv("HOME", "/data/home")
    cfg = SimpleNamespace(
        ai_head=SimpleNamespace(binding=SimpleNamespace(kind=HarnessKind.PI)),
        projects=SimpleNamespace(default_folder=None),
    )
    monkeypatch.setattr("herdr_master.cockpit.services.load_project_config", lambda _: cfg)
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )

    machine_exec = AsyncMock(
        side_effect=[
            _exec_text("", code=1),
            _exec_text("Linux x86_64\n/home/operator\n"),
            _exec_records("/host/repo"),
            _exec_records("/home/operator/projects/app"),
        ]
    )

    head = AsyncMock(return_value=Result())
    workflow = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", head)
    monkeypatch.setattr("herdr_master.cockpit.services.launch_core_workflow", workflow)

    bridge = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=machine_exec,
        label_terminal=AsyncMock(),
    )
    service = CockpitServices(project_root=Path("/data/home"), bridge=bridge)
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/host/bin/pi")
    )

    await service.ensure_aihead(cwd="/host/repo")
    assert head.await_args.kwargs["cwd"] == Path("/host/repo")
    assert head.await_args.kwargs["verify_cwd"] is False
    assert head.await_args.kwargs["config_path"] == service.config_path

    await service.launch_workflow(skill="ergo", intent="build", cwd="~/projects/app")
    assert workflow.await_args.kwargs["cwd"] == Path("/home/operator/projects/app")
    assert workflow.await_args.kwargs["verify_cwd"] is False


@pytest.mark.asyncio
async def test_docker_omitted_cwd_fallback_order_avoids_data_home(monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)

    # 1. Valid default_folder on host wins.
    cfg_default = SimpleNamespace(projects=SimpleNamespace(default_folder="~/work"))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg_default
    )
    bridge1 = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=AsyncMock(
            side_effect=[
                _exec_text("", code=1),
                _exec_text("Linux x86_64\n/home/operator\n"),
                _exec_records("/home/operator/work"),
            ]
        ),
    )
    service = CockpitServices(project_root=Path("/data/home"), bridge=bridge1)
    assert await service._resolve_launch_cwd(None) == Path("/home/operator/work")

    # 2. Missing default_folder + /data/home project_root skips /data/home -> host $HOME.
    cfg_missing = SimpleNamespace(projects=SimpleNamespace(default_folder="/missing/default"))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg_missing
    )
    bridge2 = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=AsyncMock(
            side_effect=[
                _exec_text("", code=1),
                _exec_text("Linux x86_64\n/home/operator\n"),
                _exec_records("MISSING"),
            ]
        ),
    )
    service2 = CockpitServices(project_root=Path("/data/home"), bridge=bridge2)
    assert await service2._resolve_launch_cwd("   ") == Path("/home/operator")

    # 3. project_root outside _CONTAINER_BROWSE_TREES and valid on host is used.
    cfg_none = SimpleNamespace(projects=SimpleNamespace(default_folder=None))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg_none
    )
    bridge3 = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=AsyncMock(
            side_effect=[
                _exec_text("", code=1),
                _exec_text("Linux x86_64\n/home/operator\n"),
                _exec_records("/host/mounted/proj"),
            ]
        ),
    )
    service_host_root = CockpitServices(project_root=Path("/host/mounted/proj"), bridge=bridge3)
    # Note: __init__ calls resolve() on project_root, so override for container simulation.
    service_host_root.project_root = Path("/host/mounted/proj")
    assert await service_host_root._resolve_launch_cwd(None) == Path("/host/mounted/proj")


@pytest.mark.asyncio
async def test_docker_missing_folder_400_and_unavailable_hc_503(monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    machine_exec = AsyncMock(
        side_effect=[
            _exec_text("", code=1),
            _exec_text("Linux x86_64\n/home/operator\n"),
            _exec_records("MISSING"),
            CockpitError("core offline", status_code=503, code="core_unavailable"),
        ]
    )
    bridge = SimpleNamespace(socket_path=Path("/core.sock"), machine_exec=machine_exec)
    service = CockpitServices(project_root=Path("/data/home"), bridge=bridge)

    for bad in ("relative/path", "/host/\0bad"):
        with pytest.raises(CockpitError) as exc_bad:
            await service._resolve_launch_cwd(bad)
        assert exc_bad.value.status_code == 400
        assert exc_bad.value.code == "bad_request"

    with pytest.raises(CockpitError) as exc_missing:
        await service._resolve_launch_cwd("/host/missing")
    assert exc_missing.value.status_code == 400
    assert exc_missing.value.code == "bad_request"
    assert "Working directory does not exist" in str(exc_missing.value)

    with pytest.raises(CockpitError) as exc_unavail:
        await service._resolve_launch_cwd("/host/repo")
    assert exc_unavail.value.status_code == 503
    assert exc_unavail.value.code == "core_unavailable"


@pytest.mark.asyncio
async def test_docker_launch_workflow_resolves_default_harness_from_config(monkeypatch):
    @dataclass
    class Result:
        address: str = "t2"
        state: str = "started"

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    cfg = SimpleNamespace(
        ai_head=SimpleNamespace(binding=SimpleNamespace(kind=HarnessKind.CODEX)),
        projects=SimpleNamespace(default_folder=None),
    )
    monkeypatch.setattr("herdr_master.cockpit.services.load_project_config", lambda _: cfg)
    workflow = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.launch_core_workflow", workflow)

    bridge = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=AsyncMock(
            side_effect=[
                _exec_text("", code=1),
                _exec_text("Linux x86_64\n/home/operator\n"),
                _exec_records("/host/repo"),
                _exec_records("/host/repo"),
            ]
        ),
        label_terminal=AsyncMock(),
    )
    service = CockpitServices(project_root=Path("/data/home"), bridge=bridge)
    resolver = AsyncMock(return_value="/host/bin/codex")
    monkeypatch.setattr(service, "_resolve_host_harness_executable", resolver)

    await service.launch_workflow(skill="ergo", intent="ship", cwd="/host/repo")
    resolver.assert_awaited_once_with("codex")
    assert workflow.await_args.kwargs["harness_executable"] == "/host/bin/codex"

    resolver.reset_mock()
    await service.launch_workflow(skill="orchestration", intent="ship", cwd="/host/repo")
    resolver.assert_awaited_once_with(None)


@pytest.mark.asyncio
async def test_docker_launch_worker_uses_host_resolved_cwd(monkeypatch):
    @dataclass
    class Result:
        address: str = "t3"
        state: str = "started"

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    cfg = SimpleNamespace(projects=SimpleNamespace(default_folder=None))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    delegate = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.delegate_core_task", delegate)

    bridge = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=AsyncMock(return_value=_exec_text("Linux x86_64\n/home/operator\n")),
    )
    service = CockpitServices(project_root=Path("/data/home"), bridge=bridge)
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/host/bin/pi")
    )

    await service.launch_worker(objective="audit", parent="t1")
    assert delegate.await_args.kwargs["cwd"] == Path("/home/operator")


@pytest.mark.asyncio
async def test_launch_agent_strips_blank_cwd_to_none(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config",
        lambda _: SimpleNamespace(ai_head=SimpleNamespace(binding=SimpleNamespace(kind="pi"))),
    )
    bridge = SimpleNamespace(run_terminal=AsyncMock(return_value={"address": "t1"}))
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/usr/bin/pi")
    )

    await service.launch_agent(cwd="   ", harness="pi")
    assert bridge.run_terminal.await_args.kwargs["cwd"] is None

    await service.launch_agent(cwd="  ~/repo  ", harness="pi")
    assert bridge.run_terminal.await_args.kwargs["cwd"] == "~/repo"


@pytest.mark.asyncio
async def test_native_local_config_discovery_when_default_config_missing(tmp_path, monkeypatch):
    @dataclass
    class Result:
        address: str = "t4"
        state: str = "started"

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    root = tmp_path / "root"
    root.mkdir()
    other = tmp_path / "other"
    sub = other / "pkg"
    sub.mkdir(parents=True)
    discovered_cfg = other / ".herdr-master.toml"
    discovered_cfg.write_text('[ai_head]\nbinding = "codex:gpt-5.4"\n', encoding="utf-8")

    head = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", head)

    bridge = SimpleNamespace(label_terminal=AsyncMock())
    service = CockpitServices(project_root=root, bridge=bridge)
    resolver = AsyncMock(return_value="/usr/bin/codex")
    monkeypatch.setattr(service, "_resolve_host_harness_executable", resolver)

    await service.ensure_aihead(cwd=str(sub))
    assert head.await_args.kwargs["config_path"] == discovered_cfg.resolve()
    assert head.await_args.kwargs["cwd"] == sub.resolve()
    assert head.await_args.kwargs["verify_cwd"] is True
    resolver.assert_awaited_once_with("codex")

    explicit_cfg = tmp_path / "explicit.toml"
    explicit_cfg.write_text('[ai_head]\nbinding = "pi:default"\n', encoding="utf-8")
    explicit_service = CockpitServices(project_root=root, bridge=bridge, config_path=explicit_cfg)
    monkeypatch.setattr(explicit_service, "_resolve_host_harness_executable", resolver)
    await explicit_service.ensure_aihead(cwd=str(sub))
    assert head.await_args.kwargs["config_path"] == explicit_cfg.resolve()
