"""Tests for Task 1: AiHeadRunConfig schema, env propagation, prompt, and Core enforcement."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import HarnessKind
from herdr_master.core.config import (
    HerdrMasterConfig,
    load_effective_models_state,
    save_project_config,
)
from herdr_master.core.run_config import (
    RUN_CONFIG_ENV,
    RUN_CONFIG_WORKFLOW_SKILLS,
    AiHeadRunConfig,
    apply_run_config_to_models_state,
    load_active_run_config,
    parse_run_config,
)
from herdr_master.herdr import core_aihead, core_client, core_delegation
from herdr_master.pipeline.core_prompt import build_core_aihead_prompt


def _install_fake_harness(bin_dir: Path, name: str) -> Path:
    exe = bin_dir / name
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_run_config_schema_normalization_and_helpers() -> None:
    cfg = AiHeadRunConfig(
        skills=[" Ergo ", "COUNCIL", "ergo"],
        harnesses={" PI ": True, "Codex": False},
        models={"Claude": [" claude-sonnet-4-6 ", "claude-sonnet-4-6"], "pi": []},
    )
    assert cfg.skills == ["ergo", "council"]
    assert cfg.harnesses == {"pi": True, "codex": False}
    assert cfg.models == {"claude": ["claude-sonnet-4-6"], "pi": []}
    assert not cfg.is_empty()
    assert cfg.allows_skill("ERGO")
    assert cfg.allows_skill("council")
    assert not cfg.allows_skill("direct")
    assert cfg.disabled_harnesses_set({"gemini": False, "codex": True}) == frozenset(
        {"gemini", "codex"}
    )

    encoded = cfg.to_env_json()
    round_trip = parse_run_config(encoded)
    assert round_trip == cfg


def test_run_config_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        AiHeadRunConfig(extra_field=True)  # type: ignore[call-arg]

    with pytest.raises(ValueError):
        AiHeadRunConfig(skills=[])

    with pytest.raises(ValueError):
        AiHeadRunConfig(skills=["unknown-skill"])

    with pytest.raises(ValueError):
        AiHeadRunConfig(harnesses={"pi": 1})  # type: ignore[dict-item]

    with pytest.raises(ValueError):
        AiHeadRunConfig(harnesses={"unknown": True})

    # All 8 catalog harnesses disabled must be rejected.
    all_disabled = {kind.value: False for kind in HarnessKind}
    with pytest.raises(ValueError, match="disable every"):
        AiHeadRunConfig(harnesses=all_disabled)

    with pytest.raises(ValueError):
        AiHeadRunConfig(models={"pi": [""]})

    with pytest.raises(ValueError):
        AiHeadRunConfig(models={"unknown": ["m1"]})

    with pytest.raises(ValueError):
        parse_run_config("{not-json")

    with pytest.raises(ValueError):
        parse_run_config("[1, 2, 3]")

    with pytest.raises(ValueError):
        parse_run_config(123)


def test_parse_and_load_active_run_config() -> None:
    assert parse_run_config(None) is None
    assert parse_run_config("") is None
    assert parse_run_config({}) is None
    assert parse_run_config(AiHeadRunConfig()) is None

    cfg = AiHeadRunConfig(skills=list(RUN_CONFIG_WORKFLOW_SKILLS[:2]))
    env = {RUN_CONFIG_ENV: cfg.to_env_json()}
    assert load_active_run_config(env) == cfg
    assert load_active_run_config({}) is None


def test_apply_run_config_to_models_state_and_load_effective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.harnesses = {"pi": True, "codex": True}
    cfg.models.available = AvailableModels(
        herdr={"pi": ["pi-a", "pi-b"], "codex": ["codex-a"]},
    )
    cfg_path = save_project_config(cfg, proj / ".herdr-master.toml")
    original_toml = cfg_path.read_text(encoding="utf-8")

    run_cfg = AiHeadRunConfig(
        harnesses={"codex": False},
        models={"pi": ["pi-b"], "claude": []},
    )
    monkeypatch.setenv(RUN_CONFIG_ENV, run_cfg.to_env_json())

    state_without = load_effective_models_state(proj, apply_run_config=False)
    assert state_without.disabled_harnesses == frozenset()
    assert state_without.available is not None
    assert state_without.available.herdr == {"pi": ["pi-a", "pi-b"], "codex": ["codex-a"]}

    state_with = load_effective_models_state(proj, apply_run_config=True)
    assert state_with.disabled_harnesses == frozenset({"codex"})
    assert state_with.available is not None
    assert state_with.available.core == {
        "pi": ["pi-b"],
        "codex": ["codex-a"],
        "claude": [],
    }

    # Verify direct helper also leaves original state untouched.
    direct = apply_run_config_to_models_state(state_without, run_cfg)
    assert direct == state_with
    assert cfg_path.read_text(encoding="utf-8") == original_toml


@pytest.mark.asyncio
async def test_core_client_terminal_run_passes_env(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    async def fake_request(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        captured.append({"method": method, "params": params})
        return {"address": "term-1", "state": "live"}

    monkeypatch.setattr(core_client, "request", fake_request)

    await core_client.terminal_run(["echo", "hi"], cwd="/tmp", env={"FOO": "bar"})
    assert captured[-1]["params"]["env"] == {"FOO": "bar"}

    await core_client.terminal_run(["echo", "hi"], cwd="/tmp")
    assert "env" not in captured[-1]["params"]


@pytest.mark.asyncio
async def test_ensure_core_aihead_enforces_and_propagates_run_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude_exe = _install_fake_harness(bin_dir, "claude")

    spawned: list[dict[str, Any]] = []

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    async def fake_request(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        spawned.append(dict(params or {}))
        return {"address": "aihead-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_list", fake_list)
    monkeypatch.setattr(core_client, "request", fake_request)

    run_cfg = AiHeadRunConfig(
        skills=["ergo", "direct"],
        harnesses={"codex": False},
        models={"claude": ["claude-sonnet-4-6"]},
    )

    result = await core_aihead.ensure_core_aihead(
        backend="core",
        cwd=project,
        kind="claude",
        model="claude-sonnet-4-6",
        harness_executable=str(claude_exe),
        run_config=run_cfg,
    )
    assert result.created is True
    assert result.address == "aihead-1"
    assert spawned[0]["env"] == {RUN_CONFIG_ENV: run_cfg.to_env_json()}
    argv_joined = " ".join(spawned[0]["argv"])
    assert "PER-RUN SCOPE CONSTRAINTS:" in argv_joined
    assert "ergo, direct" in argv_joined
    assert "codex" in argv_joined

    # Disallowed model in run_config fails closed.
    with pytest.raises(core_aihead.CoreAiHeadError, match="not permitted"):
        await core_aihead.ensure_core_aihead(
            backend="core",
            cwd=project,
            kind="claude",
            model="claude-opus-4-6",
            harness_executable=str(claude_exe),
            run_config=run_cfg,
        )

    # Disabled harness in run_config fails closed.
    with pytest.raises(core_aihead.CoreAiHeadError, match="disabled"):
        await core_aihead.ensure_core_aihead(
            backend="core",
            cwd=project,
            kind="codex",
            model="gpt-5.4",
            harness_executable=str(claude_exe),
            run_config=run_cfg,
        )


@pytest.mark.asyncio
async def test_ensure_core_aihead_refuses_reuse_with_run_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hashlib import sha256

    project = tmp_path / "proj"
    project.mkdir()
    digest = sha256(str(project.resolve()).encode("utf-8")).hexdigest()

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {
            "terminals": [
                {
                    "address": "aihead-live",
                    "state": "live",
                    "name": f"aihead-{digest[:24]}",
                    "labels": {"aihead.role": "head", "aihead.project": digest},
                }
            ]
        }

    monkeypatch.setattr(core_client, "terminal_list", fake_list)

    # Reuse without run_config succeeds.
    res = await core_aihead.ensure_core_aihead(backend="core", cwd=project)
    assert res.created is False
    assert res.address == "aihead-live"

    # Reuse with non-empty run_config fails closed.
    with pytest.raises(core_aihead.CoreAiHeadError, match="already running"):
        await core_aihead.ensure_core_aihead(
            backend="core",
            cwd=project,
            run_config={"skills": ["ergo"]},
        )


@pytest.mark.asyncio
async def test_core_delegation_enforces_and_propagates_run_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pi_exe = _install_fake_harness(bin_dir, "pi")

    spawned: list[dict[str, Any]] = []

    async def fake_terminal_run(
        argv: list[str],
        *,
        cwd: str | None = None,
        name: str | None = None,
        labels: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        parent: str | None = None,
        no_parent: bool = False,
        wait: bool = False,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        spawned.append({"argv": argv, "env": env, "labels": labels})
        return {"address": "child-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_terminal_run)

    run_cfg = AiHeadRunConfig(
        skills=["ergo"],
        harnesses={"codex": False},
        models={"pi": ["openai/gpt-5.4"]},
    )
    monkeypatch.setenv(RUN_CONFIG_ENV, run_cfg.to_env_json())
    monkeypatch.setenv("HC_TERMINAL_ID", "head-1")

    # delegate_core_task propagates env and enforces harnesses/models.
    res = await core_delegation.delegate_core_task(
        "inspect repo",
        cwd=project,
        harness="pi",
        model="openai/gpt-5.4",
        harness_executable=str(pi_exe),
    )
    assert res.address == "child-1"
    assert spawned[-1]["env"] == {RUN_CONFIG_ENV: run_cfg.to_env_json()}

    with pytest.raises(core_delegation.CoreDelegationError, match="disabled"):
        await core_delegation.delegate_core_task(
            "inspect repo",
            cwd=project,
            harness="codex",
            model="gpt-5.4",
            harness_executable=str(pi_exe),
        )

    with pytest.raises(core_delegation.CoreDelegationError, match="not permitted by allowlist"):
        await core_delegation.delegate_core_task(
            "inspect repo",
            cwd=project,
            harness="pi",
            model="openai/other-model",
            harness_executable=str(pi_exe),
        )

    # launch_core_workflow enforces skills, harnesses, models, and propagates env.
    wf = await core_delegation.launch_core_workflow(
        "ergo",
        "implement feature",
        cwd=project,
        harness="pi",
        model="openai/gpt-5.4",
        harness_executable=str(pi_exe),
    )
    assert wf.address == "child-1"
    assert spawned[-1]["env"] == {RUN_CONFIG_ENV: run_cfg.to_env_json()}

    with pytest.raises(core_delegation.CoreDelegationError, match="disabled by active run"):
        await core_delegation.launch_core_workflow(
            "council",
            "debate feature",
            cwd=project,
            harness="pi",
            model="openai/gpt-5.4",
            harness_executable=str(pi_exe),
        )


def test_build_core_aihead_prompt_includes_or_omits_run_scope() -> None:
    plain = build_core_aihead_prompt(origin_cwd="/tmp/repo")
    assert "PER-RUN SCOPE CONSTRAINTS:" not in plain

    scoped = build_core_aihead_prompt(
        origin_cwd="/tmp/repo",
        run_config=AiHeadRunConfig(skills=["ergo", "council"], models={"pi": []}),
        disabled_harnesses=["codex"],
    )
    assert "PER-RUN SCOPE CONSTRAINTS:" in scoped
    assert "Allowed workflow skills for this run: ergo, council." in scoped
    assert "Disabled harnesses for this run: codex." in scoped
    assert RUN_CONFIG_ENV in scoped
