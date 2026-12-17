"""Tests for config tilde preservation, local launcher tilde expansion, and Core verify_cwd."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from herdr_master.core.config import (
    AiHeadConfig,
    HerdrMasterConfig,
    load_project_config,
    save_project_config,
)
from herdr_master.herdr import core_aihead, core_client
from herdr_master.herdr.core_aihead import CoreAiHeadError, ensure_core_aihead
from herdr_master.herdr.core_delegation import CoreDelegationError, launch_core_workflow
from herdr_master.pipeline import launcher


def test_aihead_config_cwd_preserves_tilde_under_docker_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", "/data/home")

    direct = AiHeadConfig(cwd="  ~/repos/app  ")
    assert direct.cwd == "~/repos/app"

    blank = AiHeadConfig(cwd="   ")
    assert blank.cwd is None

    aliased = AiHeadConfig.model_validate({"folder": " ~/repos/aliased "})
    assert aliased.cwd == "~/repos/aliased"

    cfg_path = tmp_path / ".herdr-master.toml"
    cfg = HerdrMasterConfig.model_validate({"ai_head": {"cwd": "  ~/repos/saved  "}})
    assert cfg.ai_head.cwd == "~/repos/saved"

    save_project_config(cfg, cfg_path)
    reloaded = load_project_config(cfg_path)
    assert reloaded.ai_head.cwd == "~/repos/saved"
    assert "/data/home" not in reloaded.ai_head.cwd


@pytest.mark.asyncio
async def test_launch_ai_head_expands_tilde_for_local_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    target_dir = fake_home / "repos" / "demo"
    target_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(
        HerdrMasterConfig.model_validate({"ai_head": {"cwd": "~/repos/demo"}}),
        cfg_path,
    )

    monkeypatch.setattr(
        launcher,
        "_host_launch",
        lambda *_a, **_kw: {"kind": "codex", "argv": ["codex"], "prompt_prefix": ""},
    )
    monkeypatch.setattr(
        launcher,
        "resolve_coordinator_binding",
        lambda *_a, **_kw: (SimpleNamespace(value="codex"), "gpt-5.4", None),
    )
    monkeypatch.setattr(
        launcher,
        "resolve_launch_context",
        lambda _session=None: SimpleNamespace(
            is_inside_herdr=False,
            pane_id=None,
            tab_id=None,
            socket_path="/tmp/fake.sock",
            session="default",
        ),
    )
    monkeypatch.setattr(
        launcher,
        "classify_launch_caller",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(
        launcher,
        "_allocate_launch_target",
        AsyncMock(
            return_value=SimpleNamespace(
                session_name="default",
                socket_path=Path("/tmp/fake.sock"),
                workspace_id="ws-1",
                tab_id="tab-1",
                pane_id="pane-1",
                child_watch_run_dir=None,
            )
        ),
    )
    monkeypatch.setattr(
        launcher,
        "build_interactive_ai_head_prompt",
        lambda **_kw: "bootstrap",
    )

    spawned: dict[str, object] = {}

    async def fake_start_and_prompt(allocated, *, cwd, **kwargs):
        spawned["cwd"] = cwd
        spawned["pane_id"] = allocated.pane_id

    monkeypatch.setattr(launcher, "_start_and_prompt", fake_start_and_prompt)

    result = await launcher.launch_ai_head(
        config_path=cfg_path,
        client=SimpleNamespace(),
        split=False,
        focus=False,
    )

    assert spawned["cwd"] == str(target_dir.resolve())
    assert result["origin_cwd"] == str(target_dir.resolve())
    assert result["pane_id"] == "pane-1"


@pytest.mark.asyncio
async def test_ensure_core_aihead_verify_cwd_false_allows_host_only_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_only_path = "/Users/alice/projects/host-only-repo"
    assert not Path(host_only_path).exists()

    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(
        HerdrMasterConfig.model_validate({"ai_head": {"cwd": "~/projects/host-only-repo"}}),
        cfg_path,
    )

    captured: dict[str, object] = {}

    async def fake_terminal_list(**_kw):
        return {"terminals": []}

    async def fake_request(method, params, **_kw):
        captured["method"] = method
        captured["params"] = params
        return {"address": "term-head-1", "state": "live"}

    monkeypatch.setattr(core_aihead.core_client, "terminal_list", fake_terminal_list)
    monkeypatch.setattr(core_aihead.core_client, "request", fake_request)

    result = await ensure_core_aihead(
        backend="core",
        config_path=cfg_path,
        cwd=host_only_path,
        kind="codex",
        model="gpt-5.4",
        harness_executable="/usr/local/bin/codex",
        verify_cwd=False,
    )

    assert result.address == "term-head-1"
    assert result.created is True
    assert captured["method"] == "terminal.run"
    assert captured["params"]["cwd"] == host_only_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_cwd",
    [
        None,
        "",
        "   ",
        "relative/path",
        "~/projects/repo",
        "/Users/alice/../etc",
        "/Users/alice/bad\x00path",
    ],
)
async def test_ensure_core_aihead_verify_cwd_false_rejects_invalid_paths(
    bad_cwd: str | None,
) -> None:
    with pytest.raises(CoreAiHeadError):
        await ensure_core_aihead(
            backend="core",
            cwd=bad_cwd,
            kind="codex",
            model="gpt-5.4",
            harness_executable="/usr/local/bin/codex",
            verify_cwd=False,
        )


@pytest.mark.asyncio
async def test_ensure_core_aihead_verify_cwd_true_still_rejects_missing_dir(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(CoreAiHeadError, match="project directory does not exist"):
        await ensure_core_aihead(
            backend="core",
            cwd=missing,
            kind="codex",
            model="gpt-5.4",
            harness_executable="/usr/local/bin/codex",
        )


@pytest.mark.asyncio
async def test_launch_core_workflow_verify_cwd_false_allows_host_only_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_only_path = "/Users/alice/projects/host-only-workflow"
    assert not Path(host_only_path).exists()

    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(HerdrMasterConfig(), cfg_path)

    captured: dict[str, object] = {}

    async def fake_terminal_run(argv, *, cwd, **kwargs):
        captured["argv"] = argv
        captured["cwd"] = cwd
        captured["kwargs"] = kwargs
        return {"address": "term-wf-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_terminal_run)

    result = await launch_core_workflow(
        "ergo",
        "Implement feature X",
        cwd=host_only_path,
        config_path=cfg_path,
        harness="codex",
        model="gpt-5.4",
        allow_standalone=True,
        harness_executable="/usr/local/bin/codex",
        verify_cwd=False,
    )

    assert result.address == "term-wf-1"
    assert captured["cwd"] == host_only_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_cwd",
    [
        "",
        "   ",
        "relative/path",
        "~/projects/repo",
        "/Users/alice/../etc",
        "/Users/alice/bad\x00path",
    ],
)
async def test_launch_core_workflow_verify_cwd_false_rejects_invalid_paths(
    bad_cwd: str,
) -> None:
    with pytest.raises(CoreDelegationError):
        await launch_core_workflow(
            "ergo",
            "Implement feature X",
            cwd=bad_cwd,
            harness="codex",
            model="gpt-5.4",
            allow_standalone=True,
            harness_executable="/usr/local/bin/codex",
            verify_cwd=False,
        )


@pytest.mark.asyncio
async def test_launch_core_workflow_verify_cwd_true_still_rejects_missing_dir(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(CoreDelegationError, match="project directory does not exist"):
        await launch_core_workflow(
            "ergo",
            "Implement feature X",
            cwd=missing,
            harness="codex",
            model="gpt-5.4",
            allow_standalone=True,
            harness_executable="/usr/local/bin/codex",
        )
