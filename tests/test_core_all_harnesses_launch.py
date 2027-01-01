"""Hermetic tests for all-harness Core AiHead, delegation, workflow launchers, and CLI routes."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import HarnessKind, supported_harnesses
from herdr_master.core.config import HerdrMasterConfig, save_project_config
from herdr_master.herdr import core_aihead, core_client, core_delegation
from herdr_master.pipeline.ai_head import (
    build_ai_head_system_prompt,
    build_interactive_ai_head_prompt,
)
from herdr_master.pipeline.core_prompt import build_core_aihead_prompt

ALL_HARNESSES = [
    ("agy", "gemini-3.8-flash-medium", "medium", "argv_unconfirmed"),
    ("pi", "xai/grok-4.7", "high", "argv_unconfirmed"),
    ("claude", "claude-sonnet-4-6", "medium", "argv_unconfirmed"),
    ("opencode", "openai/gpt-5", "high", "argv_unconfirmed"),
    ("codex", "gpt-5", None, "argv_unconfirmed"),
    ("hermes", "openai/gpt-5", "medium", "query_file_unconfirmed"),
    ("kilo", "kilo-fast", "low", "argv_unconfirmed"),
]

BYPASS_FLAGS = {
    "--yolo",
    "--dangerously-skip-permissions",
    "--auto",
    "--print",
    "--oneshot",
}


def _install_fake_harness(bin_dir: Path, kind: str) -> Path:
    exe = bin_dir / kind
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _patch_which(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    def fake_which(name: str) -> str | None:
        candidate = bin_dir / name
        return str(candidate) if candidate.exists() else None

    monkeypatch.setattr(core_aihead, "which", fake_which)
    monkeypatch.setattr(core_delegation.shutil, "which", fake_which)


_ENROLLED_REFERENCE: dict[str, Any] = {
    "run_id": "a" * 64,
    "revision": 1,
    "contract_digest": "b" * 64,
    "frozen_content_digest": "c" * 64,
}


def _enroll_core_authority(
    monkeypatch: pytest.MonkeyPatch,
    *,
    workers: list[tuple[str, str, bool]],
    scout: tuple[str, str, str | None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an enrolled reference plus the authority-shaped comparison it queries.

    The reference is an identifier only. Patching the launcher query makes Core run
    its real enrolled-row authorization instead of a locally resolved squad.
    """
    comparison: dict[str, Any] = {
        "run_id": _ENROLLED_REFERENCE["run_id"],
        "revision": _ENROLLED_REFERENCE["revision"],
        "backend": "core",
        "worker_bindings": [
            {"kind": kind, "model": model, "enabled": enabled, "order": order}
            for order, (kind, model, enabled) in enumerate(workers)
        ],
        "role_bindings": [],
    }
    if scout is not None:
        kind, model, effort = scout
        comparison["role_bindings"] = [{"role": "scout", "kind": kind, "model": model}]
        comparison["effort_provenance"] = {"scout": {"effort": effort}}
    monkeypatch.setattr(
        "herdr_master.pipeline.launcher.query_enrolled_contract",
        lambda reference: {"comparison": comparison},
    )
    return dict(_ENROLLED_REFERENCE), comparison


@pytest.mark.parametrize("kind,model,effort,expected_status", ALL_HARNESSES)
def test_ensure_core_aihead_launches_all_8_harnesses_safely(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    model: str,
    effort: str | None,
    expected_status: str,
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = _install_fake_harness(bin_dir, kind)
    _patch_which(monkeypatch, bin_dir)
    qdir = tmp_path / "queries"

    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    async def fake_request(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        calls.append((method, dict(params or {})))
        return {"address": f"core:{kind}-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_list", fake_list)
    monkeypatch.setattr(core_client, "request", fake_request)

    result = asyncio.run(
        core_aihead.ensure_core_aihead(
            backend="core",
            cwd=project,
            kind=kind,
            model=model,
            effort=effort,
            dangerously_skip_permissions=True,  # Must still omit bypass flags!
            use_merge_requests=False,
            query_dir=qdir,
        )
    )

    assert result.created is True
    assert result.state == "live"
    assert result.prompt_status == expected_status
    assert len(calls) == 1
    method, params = calls[0]
    assert method == "terminal.run"
    argv = params["argv"]
    assert argv[0] == str(exe.resolve())
    assert not any(flag in BYPASS_FLAGS for flag in argv)
    assert params["labels"]["aihead.role"] == "head"
    assert params["no_parent"] is True

    if kind == "hermes":
        assert argv[1] == "chat"
        assert "--query-file" in argv
        qpath = Path(argv[argv.index("--query-file") + 1])
        assert qpath.exists()
        assert stat.S_IMODE(qdir.stat().st_mode) == 0o700
        assert stat.S_IMODE(qpath.stat().st_mode) == 0o600
        qtext = qpath.read_text(encoding="utf-8")
        assert "You are AiHead" in qtext
        assert "use_merge_requests = false" in qtext
        assert "## Hermes (`hermes`) Harness Notes" in qtext
    else:
        joined = "\n".join(argv)
        assert "use_merge_requests = false" in joined
        assert f"(`{kind}`) Harness Notes" in joined


def test_ensure_core_aihead_reuses_and_never_retries_ambiguous_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "claude")
    _patch_which(monkeypatch, bin_dir)

    spawn_attempts = 0

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    async def failing_request(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        nonlocal spawn_attempts
        spawn_attempts += 1
        raise core_client.CoreClientError("timeout waiting for response")

    monkeypatch.setattr(core_client, "terminal_list", fake_list)
    monkeypatch.setattr(core_client, "request", failing_request)

    with pytest.raises(core_aihead.CoreAiHeadError, match="inspect before retrying"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core", cwd=project, kind="claude", model="claude-sonnet-4-6"
            )
        )
    assert spawn_attempts == 1


def test_ensure_core_aihead_rejects_disabled_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.harnesses = {"claude": False}
    cfg_path = save_project_config(cfg, project / ".herdr-master.toml")

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    monkeypatch.setattr(core_client, "terminal_list", fake_list)

    with pytest.raises(core_aihead.CoreAiHeadError, match="disabled"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core",
                config_path=cfg_path,
                cwd=project,
                kind="claude",
                model="claude-sonnet-4-6",
            )
        )


def test_ensure_core_aihead_enforces_core_model_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Finding 5: the head resolves its model against the Core allowlist before spawning."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "claude")
    _patch_which(monkeypatch, bin_dir)

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    spawned: list[dict[str, Any]] = []

    async def fake_request(
        method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        spawned.append(dict(params or {}))
        return {"address": "core:head-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_list", fake_list)
    monkeypatch.setattr(core_client, "request", fake_request)

    allowed_cfg = HerdrMasterConfig()
    allowed_cfg.models.available = AvailableModels(core={"claude": ["claude-sonnet-4-6"]})
    allowed_path = save_project_config(allowed_cfg, project / "allowed.toml")

    result = asyncio.run(
        core_aihead.ensure_core_aihead(
            backend="core",
            config_path=allowed_path,
            cwd=project,
            kind="claude",
            model="claude-sonnet-4-6",
        )
    )
    assert result.created is True
    assert len(spawned) == 1

    with pytest.raises(core_aihead.CoreAiHeadError, match="allowlist"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core",
                config_path=allowed_path,
                cwd=project,
                kind="claude",
                model="claude-opus-9",
            )
        )

    # An explicit empty allowlist is deny-all, not "unset".
    deny_cfg = HerdrMasterConfig()
    deny_cfg.models.available = AvailableModels(core={"claude": []})
    deny_path = save_project_config(deny_cfg, project / "deny.toml")
    with pytest.raises(core_aihead.CoreAiHeadError, match="allowlist"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core",
                config_path=deny_path,
                cwd=project,
                kind="claude",
                model="claude-sonnet-4-6",
            )
        )
    assert len(spawned) == 1


def test_ensure_core_aihead_checks_allowlist_against_effective_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A base-slug allowlist entry must not authorize the effort variant it resolves to."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "agy")
    _patch_which(monkeypatch, bin_dir)

    async def fake_list(*, timeout: float = 5.0, executable: str = "hc") -> dict[str, Any]:
        return {"terminals": []}

    spawned: list[dict[str, Any]] = []

    async def fake_request(
        method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        spawned.append(dict(params or {}))
        return {"address": "core:head-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_list", fake_list)
    monkeypatch.setattr(core_client, "request", fake_request)

    def launch(config_path: Path) -> None:
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core",
                config_path=config_path,
                cwd=project,
                kind="agy",
                model="gemini-3.8-flash",
                effort="medium",
            )
        )

    base_cfg = HerdrMasterConfig()
    base_cfg.models.available = AvailableModels(core={"agy": ["gemini-3.8-flash"]})
    base_path = save_project_config(base_cfg, project / "base.toml")
    with pytest.raises(core_aihead.CoreAiHeadError, match="allowlist"):
        launch(base_path)
    assert spawned == []

    exact_cfg = HerdrMasterConfig()
    exact_cfg.models.available = AvailableModels(core={"agy": ["gemini-3.8-flash-medium"]})
    exact_path = save_project_config(exact_cfg, project / "exact.toml")
    launch(exact_path)
    assert len(spawned) == 1
    argv = spawned[0]["argv"]
    assert argv[argv.index("--model") + 1] == "gemini-3.8-flash-medium"

    # An explicit empty allowlist is still deny-all.
    deny_cfg = HerdrMasterConfig()
    deny_cfg.models.available = AvailableModels(core={"agy": []})
    deny_path = save_project_config(deny_cfg, project / "deny.toml")
    with pytest.raises(core_aihead.CoreAiHeadError, match="allowlist"):
        launch(deny_path)
    assert len(spawned) == 1

    # No allowlist configured: unchanged behaviour.
    unset_path = save_project_config(HerdrMasterConfig(), project / "unset.toml")
    launch(unset_path)
    assert len(spawned) == 2


@pytest.mark.parametrize("kind,model,effort,_status", ALL_HARNESSES)
def test_delegate_core_task_supports_all_8_harnesses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    model: str,
    effort: str | None,
    _status: str,
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = _install_fake_harness(bin_dir, kind)
    _patch_which(monkeypatch, bin_dir)
    qdir = tmp_path / "queries"
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    captured: list[dict[str, Any]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        captured.append({"argv": argv, **kwargs})
        return {"address": f"core:worker-{kind}", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    res = asyncio.run(
        core_delegation.delegate_core_task(
            "Implement safety checks",
            cwd=project,
            harness=kind,
            model=model,
            effort=effort,
            query_dir=qdir,
        )
    )
    assert res.address == f"core:worker-{kind}"
    assert res.state == "live"
    assert len(captured) == 1
    call = captured[0]
    argv = call["argv"]
    assert argv[0] == str(exe.resolve())
    assert not any(flag in BYPASS_FLAGS for flag in argv)
    assert call["parent"] == "core:parent-1"
    assert call["no_parent"] is False
    assert call["labels"] == {
        "aihead.role": "worker",
        "aihead.parent": "core:parent-1",
        "aihead.harness": kind,
    }
    if kind == "hermes":
        qpath = Path(argv[argv.index("--query-file") + 1])
        assert stat.S_IMODE(qpath.stat().st_mode) == 0o600
        assert "hc send core:parent-1" in qpath.read_text(encoding="utf-8")
    else:
        assert any("hc send core:parent-1" in item for item in argv)


def test_delegate_core_task_requested_model_must_come_from_a_squad_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Finding 3: an allowlisted model still needs an enabled squad binding to launch."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "pi")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-pi", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    cfg_path = project / "binding.toml"
    cfg_path.write_text(
        '[models.available.core]\npi = ["m1", "m2"]\n\n'
        '[models.worker_pool.a]\nbinding = "pi:m1"\nenabled = true\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(monkeypatch, workers=[("pi", "m1", True)])
    with pytest.raises(core_delegation.CoreDelegationError, match="enrolled binding"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                model="m2",
                config_path=cfg_path,
                frozen_run=frozen_run,
            )
        )
    assert spawned == []

    asyncio.run(
        core_delegation.delegate_core_task(
            "Task",
            cwd=project,
            harness="pi",
            model="m1",
            config_path=cfg_path,
            frozen_run=frozen_run,
        )
    )
    assert len(spawned) == 1
    assert spawned[0][spawned[0].index("--model") + 1] == "m1"

    # frozen_run=None: the agent-writable worker pool is never consulted, so the
    # allowlist alone governs the explicit model (frozen-only Core semantics).
    asyncio.run(
        core_delegation.delegate_core_task(
            "Task", cwd=project, harness="pi", model="m2", config_path=cfg_path
        )
    )
    assert len(spawned) == 2
    assert spawned[1][spawned[1].index("--model") + 1] == "m2"


def test_delegate_core_task_explicit_disable_beats_family_authorization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An enabled sibling of the same family must not authorize an explicitly disabled model."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "agy")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-agy", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    # The agy Flash base binding authorizes its effort variants, so the enabled
    # ``gemini-3.8-flash`` binding would otherwise cover the disabled variant.
    cfg_path = project / "family.toml"
    cfg_path.write_text(
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash"\nenabled = true\n\n'
        '[models.worker_pool.b]\nbinding = "agy:gemini-3.8-flash-medium"\nenabled = false\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(
        monkeypatch,
        workers=[
            ("agy", "gemini-3.8-flash", True),
            ("agy", "gemini-3.8-flash-medium", False),
        ],
    )
    # A directly requested disabled variant misses the enabled enrolled set at the
    # exact-match gate; the enabled sibling never authorizes it.
    with pytest.raises(core_delegation.CoreDelegationError, match="enrolled binding"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="agy",
                model="gemini-3.8-flash-medium",
                config_path=cfg_path,
                frozen_run=frozen_run,
            )
        )
    assert spawned == []


def test_delegate_core_task_authorizes_the_effective_effort_variant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Requesting the Flash base with an effort must not authorize a disabled variant."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "agy")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-agy", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    disabled_cfg = project / "effective-disabled.toml"
    disabled_cfg.write_text(
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash"\nenabled = true\n\n'
        '[models.worker_pool.b]\nbinding = "agy:gemini-3.8-flash-medium"\nenabled = false\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(
        monkeypatch,
        workers=[
            ("agy", "gemini-3.8-flash", True),
            ("agy", "gemini-3.8-flash-medium", False),
        ],
    )
    with pytest.raises(core_delegation.CoreDelegationError, match="disabled"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="agy",
                model="gemini-3.8-flash",
                effort="medium",
                config_path=disabled_cfg,
                frozen_run=frozen_run,
            )
        )
    assert spawned == []

    enabled_cfg = project / "effective-enabled.toml"
    enabled_cfg.write_text(
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash"\nenabled = true\n\n'
        '[models.worker_pool.b]\nbinding = "agy:gemini-3.8-flash-medium"\nenabled = true\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(
        monkeypatch,
        workers=[
            ("agy", "gemini-3.8-flash", True),
            ("agy", "gemini-3.8-flash-medium", True),
        ],
    )
    asyncio.run(
        core_delegation.delegate_core_task(
            "Task",
            cwd=project,
            harness="agy",
            model="gemini-3.8-flash-medium",
            effort="medium",
            config_path=enabled_cfg,
            frozen_run=frozen_run,
        )
    )
    assert len(spawned) == 1
    assert spawned[0][spawned[0].index("--model") + 1] == "gemini-3.8-flash-medium"


def test_delegate_core_task_implicit_binding_effort_cannot_reach_a_disabled_variant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Implicit selection of a base binding never reaches its explicitly disabled variants.

    Squad normalization strips worker effort, so the implicit launch identity equals the
    binding model today. This pins the fail-closed property for the guard either way: a
    base binding with disabled variants must reject, never silently launch a variant.
    """
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "agy")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-agy", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    cfg_path = project / "implicit.toml"
    cfg_path.write_text(
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash:medium"\nenabled = true\n\n'
        '[models.worker_pool.b]\nbinding = "agy:gemini-3.8-flash-medium"\nenabled = false\n',
        encoding="utf-8",
    )
    with pytest.raises(core_delegation.CoreDelegationError):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task", cwd=project, harness="agy", config_path=cfg_path
            )
        )
    assert spawned == []


def test_delegate_core_task_flash_family_alias_is_agy_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A non-agy binding sharing the Flash slug must not authorize agy effort variants."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "pi")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-pi", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    cfg_path = project / "non-agy-family.toml"
    cfg_path.write_text(
        '[models.worker_pool.a]\nbinding = "pi:gemini-3.8-flash"\nenabled = true\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(
        monkeypatch, workers=[("pi", "gemini-3.8-flash", True)]
    )
    # Only agy expands the Flash base into effort variants; the pi binding must not
    # authorize the variant identity even though it shares the Flash slug.
    with pytest.raises(core_delegation.CoreDelegationError, match="enrolled binding"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                model="gemini-3.8-flash-medium",
                config_path=cfg_path,
                frozen_run=frozen_run,
            )
        )
    assert spawned == []


def test_delegate_core_task_allowlist_precedence_and_disabled_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "claude")
    _install_fake_harness(bin_dir, "pi")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    # Explicit empty core allowlist blocks claude even when herdr allowlist allows it.
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        core={"claude": []},
        herdr={"claude": ["claude-sonnet-4-6"]},
    )
    cfg_path = save_project_config(cfg, project / ".herdr-master.toml")

    with pytest.raises(core_delegation.CoreDelegationError, match="not permitted"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="claude",
                model="claude-sonnet-4-6",
                config_path=cfg_path,
            )
        )

    # Disabled harness fails closed.
    cfg2 = HerdrMasterConfig()
    cfg2.models.harnesses = {"pi": False}
    cfg2_path = save_project_config(cfg2, project / "disabled.toml")
    with pytest.raises(core_delegation.CoreDelegationError, match="disabled"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                config_path=cfg2_path,
            )
        )


def test_delegate_core_task_fails_closed_on_unpermitted_or_disabled_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review F1: squad bindings exist for the harness but none is enabled+permitted."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "pi")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:worker-pi", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    # (a) the allowlisted model is disabled and no enabled permitted worker matches.
    disabled_cfg = project / "disabled-binding.toml"
    disabled_cfg.write_text(
        '[models.available.core]\npi = ["m1"]\n\n'
        '[models.worker_pool.a]\nbinding = "pi:m1"\nenabled = false\n\n'
        '[models.worker_pool.b]\nbinding = "pi:m2"\nenabled = true\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(
        monkeypatch, workers=[("pi", "m1", False), ("pi", "m2", True)]
    )
    with pytest.raises(
        core_delegation.CoreDelegationError, match="No explicit model or enrolled pi worker binding"
    ):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                config_path=disabled_cfg,
                frozen_run=frozen_run,
            )
        )
    # Naming the disabled model does not invent an enabled binding for it.
    with pytest.raises(core_delegation.CoreDelegationError, match="enrolled binding"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                model="m1",
                config_path=disabled_cfg,
                frozen_run=frozen_run,
            )
        )

    # (b) an enabled worker exists but the allowlist names a different model.
    mismatch_cfg = project / "mismatch.toml"
    mismatch_cfg.write_text(
        '[models.available.core]\npi = ["m1"]\n\n'
        '[models.worker_pool.a]\nbinding = "pi:m2"\nenabled = true\n',
        encoding="utf-8",
    )
    frozen_run, _ = _enroll_core_authority(monkeypatch, workers=[("pi", "m2", True)])
    with pytest.raises(
        core_delegation.CoreDelegationError, match="No explicit model or enrolled pi worker binding"
    ):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                config_path=mismatch_cfg,
                frozen_run=frozen_run,
            )
        )
    with pytest.raises(core_delegation.CoreDelegationError, match="enrolled binding"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task",
                cwd=project,
                harness="pi",
                model="m1",
                config_path=mismatch_cfg,
                frozen_run=frozen_run,
            )
        )

    assert spawned == []

    # frozen_run=None: Core never invents a model from the allowlist when no
    # enrolled binding exists, even if the project squad binds another harness.
    no_binding_cfg = project / "no-binding.toml"
    no_binding_cfg.write_text(
        '[models.available.core]\npi = ["m9"]\n\n'
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash"\n',
        encoding="utf-8",
    )
    with pytest.raises(
        core_delegation.CoreDelegationError, match="No explicit model or enrolled pi worker binding"
    ):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task", cwd=project, harness="pi", config_path=no_binding_cfg
            )
        )
    assert spawned == []


def test_delegate_and_send_never_retry_ambiguous_outcomes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "pi")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:parent-1")

    run_calls = 0

    async def ambiguous_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        nonlocal run_calls
        run_calls += 1
        return {"address": "core:child-1", "state": "live", "reason": "spawn_pending"}

    monkeypatch.setattr(core_client, "terminal_run", ambiguous_run)
    with pytest.raises(core_delegation.CoreDelegationError, match="pending"):
        asyncio.run(
            core_delegation.delegate_core_task(
                "Task", cwd=project, harness="pi", model="openai/gpt-6-luna"
            )
        )
    assert run_calls == 1

    send_calls = 0

    async def ambiguous_send(target: str, text: str, **kwargs: Any) -> Any:
        nonlocal send_calls
        send_calls += 1
        raise core_client.CoreClientError("ambiguous send timeout")

    monkeypatch.setattr(core_client, "terminal_send", ambiguous_send)
    with pytest.raises(core_delegation.CoreDelegationError, match="inspect before retrying"):
        asyncio.run(core_delegation.send_core_child("core:child-1", "hello"))
    assert send_calls == 1


def test_launch_core_workflow_authorizes_the_effective_effort_variant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The workflow launch uses the same effective-model discipline as worker delegation."""
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_harness(bin_dir, "agy")
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:head-1")

    spawned: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        spawned.append(argv)
        return {"address": "core:ergo-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    def launch(config_path: Path, frozen_run: dict[str, Any]) -> None:
        asyncio.run(
            core_delegation.launch_core_workflow(
                "ergo",
                "Build feature X",
                cwd=project,
                config_path=config_path,
                harness="agy",
                model="gemini-3.8-flash",
                effort="high",
                frozen_run=frozen_run,
            )
        )

    frozen_run, comparison = _enroll_core_authority(
        monkeypatch,
        workers=[("agy", "gemini-3.8-flash", True)],
        scout=("agy", "gemini-3.8-flash", "high"),
    )

    # A base-slug allowlist entry does not authorize the variant that effort selects.
    base_cfg = project / "base-allow.toml"
    base_cfg.write_text(
        '[models.available.core]\nagy = ["gemini-3.8-flash"]\n', encoding="utf-8"
    )
    with pytest.raises(core_delegation.CoreDelegationError, match="not permitted"):
        launch(base_cfg, frozen_run)
    assert spawned == []

    # The exact effective slug in the allowlist does authorize the launch.
    exact_cfg = project / "exact-allow.toml"
    exact_cfg.write_text(
        '[models.available.core]\nagy = ["gemini-3.8-flash-high"]\n', encoding="utf-8"
    )
    launch(exact_cfg, frozen_run)
    assert len(spawned) == 1
    assert spawned[0][spawned[0].index("--model") + 1] == "gemini-3.8-flash-high"

    # A variant the enrolled comparison explicitly disables is never launched.
    comparison["worker_bindings"].append(
        {"kind": "agy", "model": "gemini-3.8-flash-high", "enabled": False, "order": 1}
    )
    disabled_cfg = project / "squad-disabled.toml"
    disabled_cfg.write_text(
        '[models.worker_pool.a]\nbinding = "agy:gemini-3.8-flash"\nenabled = true\n\n'
        '[models.worker_pool.b]\nbinding = "agy:gemini-3.8-flash-high"\nenabled = false\n',
        encoding="utf-8",
    )
    with pytest.raises(core_delegation.CoreDelegationError, match="disabled"):
        launch(disabled_cfg, frozen_run)
    assert len(spawned) == 1


@pytest.mark.parametrize("skill", ["ergo", "council", "orchestration"])
def test_launch_core_workflow_all_skills_and_native_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skill: str
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for kind in supported_harnesses(mode="core"):
        _install_fake_harness(bin_dir, kind)
    _patch_which(monkeypatch, bin_dir)
    monkeypatch.setenv("HC_TERMINAL_ID", "core:head-1")

    captured: list[dict[str, Any]] = []

    async def fake_run(argv: list[str], **kwargs: Any) -> dict[str, Any]:
        captured.append({"argv": argv, **kwargs})
        return {"address": f"core:{skill}-1", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_run)

    res = asyncio.run(
        core_delegation.launch_core_workflow(
            skill,
            "Build feature X",
            cwd=project,
            harness="claude",
            model="claude-sonnet-4-6",
        )
    )
    assert res.address == f"core:{skill}-1"
    assert len(captured) == 1
    call = captured[0]
    assert call["parent"] == "core:head-1"
    assert call["labels"]["aihead.role"] == "coordinator"
    assert call["labels"]["aihead.workflow"] == skill
    assert "aihead.project" in call["labels"]
    assert not any(flag in BYPASS_FLAGS for flag in call["argv"])


@pytest.mark.parametrize("non_native_kind,model", [
    ("codex", "gpt-5"),
    ("hermes", "openai/gpt-5"),
    ("kilo", "kilo-fast"),
])
def test_launch_core_workflow_orchestration_fails_closed_for_non_native_harnesses(
    tmp_path: Path, non_native_kind: str, model: str
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    with pytest.raises(core_delegation.CoreDelegationError, match="native-subagent-capable"):
        asyncio.run(
            core_delegation.launch_core_workflow(
                "orchestration",
                "Run native pipeline",
                cwd=project,
                harness=non_native_kind,
                model=model,
                allow_standalone=True,
            )
        )


@pytest.mark.parametrize("builder", [
    build_ai_head_system_prompt, build_interactive_ai_head_prompt, build_core_aihead_prompt,
])
def test_aihead_prompt_resolves_merge_request_policy(builder):
    saved = HerdrMasterConfig(ai_head={"use_merge_requests": False}).ai_head
    assert "use_merge_requests = true" in builder()
    assert "never merge it yourself" in builder()
    for prompt in (builder(saved), builder(use_merge_requests=False)):
        assert "use_merge_requests = false" in prompt
        assert "may land the reviewed commit directly when authorized" in prompt
        assert "never merge it yourself" not in prompt
    assert "use_merge_requests = true" in builder(saved, use_merge_requests=True)


def test_build_core_aihead_prompt_documents_workflows_and_safety() -> None:
    prompt = build_core_aihead_prompt(origin_cwd="/tmp/repo")
    for required in (
        "aihead core capabilities",
        "aihead core work",
        "aihead core ergo",
        "aihead council-state",
        "/orchestration",
        "route_verified",
        "query-file",
        "inspect",
        "own",
        "hc kill <child-address>",
        "never pass literal '$HC_TERMINAL_ID'",
        "--harness <harness> --model <model>",
        "never bare `hc run --bg",
    ):
        assert required.lower() in prompt.lower()


def test_build_core_aihead_prompt_injects_harness_overlay_and_handles_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from herdr_master.pipeline import core_prompt

    plain = build_core_aihead_prompt(origin_cwd="/tmp/repo")
    assert "Harness Notes" not in plain

    pi_prompt = build_core_aihead_prompt(origin_cwd="/tmp/repo", harness="pi")
    assert "## Pi (`pi`) Harness Notes" in pi_prompt
    assert "never block on `hc wait`" in pi_prompt.lower()
    assert "hc kill <child-address>" in pi_prompt
    assert "`scout`" in pi_prompt

    for kind, *_ in ALL_HARNESSES:
        with_overlay = build_core_aihead_prompt(origin_cwd="/tmp/repo", harness=kind)
        assert f"(`{kind}`) Harness Notes" in with_overlay

    # Unknown or traversal harness names gracefully omit the overlay.
    for missing in ("nonexistent-harness", "../escape", ""):
        omitted = build_core_aihead_prompt(origin_cwd="/tmp/repo", harness=missing)
        assert "Harness Notes" not in omitted

    # A harness whose overlay file is absent also gracefully omits the overlay.
    monkeypatch.setattr(core_prompt, "get_harness_overlay", lambda _skill, _h: None)
    no_overlay = build_core_aihead_prompt(origin_cwd="/tmp/repo", harness="pi")
    assert "Harness Notes" not in no_overlay


def test_build_core_aihead_prompt_documents_cockpit_inbox_and_plans() -> None:
    prompt = build_core_aihead_prompt(origin_cwd="/tmp/repo")
    for required in (
        "COCKPIT INBOX & PLANS:",
        "aihead cockpit inbox-post",
        "--terminal $HC_TERMINAL_ID",
        "--kind question|blocker|update",
        "--title",
        "-o",
        "--recommended",
        "--body",
        "aihead cockpit plan-post",
        "--plan",
        "brief summary",
    ):
        assert required in prompt


def test_build_core_aihead_prompt_includes_mcp_pointer_and_no_local_skills_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from herdr_master.pipeline import core_prompt

    # Even with no local harness overlay present, the prompt must remain self-contained.
    monkeypatch.setattr(core_prompt, "get_harness_overlay", lambda _skill, _h: None)
    prompt = build_core_aihead_prompt(origin_cwd="/tmp/repo", harness="pi")
    for required in (
        "COCKPIT MCP & NO-LOCAL-SKILLS FALLBACK:",
        "NO local skills are installed",
        "aihead-cockpit",
        "skills_list()",
        "skills_read(name)",
        'skills_read("aihead")',
        "experts_list(q?, tag?)",
        "experts_get(name)",
        "inbox_post",
        "plan_post",
        "tasks_list",
        "Compact inline fallback",
        "aihead core work",
        "aihead cockpit expert-list --json",
        "aihead cockpit expert-show <id> --json",
        "GET $AIHEAD_COCKPIT_URL/api/tasks",
    ):
        assert required in prompt


def test_aihead_prompts_delegate_every_task_including_read_only_work() -> None:
    prompts = {
        "core": build_core_aihead_prompt(origin_cwd="/tmp/repo"),
        "system": build_ai_head_system_prompt(),
        "interactive": build_interactive_ai_head_prompt(origin_cwd="/tmp/repo"),
    }
    for name, prompt in prompts.items():
        lowered = prompt.lower()
        assert "delegate every user task" in lowered, name
        assert "read-only" in lowered, name


def test_cli_core_capabilities_and_workflow_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = CliRunner()

    cap_json = runner.invoke(aihead_app, ["core", "capabilities", "--json"])
    assert cap_json.exit_code == 0, cap_json.output
    data = json.loads(cap_json.stdout)
    assert data["supported_harnesses"] == [k.value for k in HarnessKind]
    assert data["all_routes_verified"] is False

    cap_text = runner.invoke(aihead_app, ["core", "capabilities"])
    assert cap_text.exit_code == 0, cap_text.output
    assert "hermes" in cap_text.stdout

    # Fail-closed Core routes for setup, menu, tui, workspace
    for args in (
        ["--backend", "core", "--setup"],
        ["--backend", "core", "--menu"],
        ["--backend", "core", "setup"],
        ["--backend", "core", "tui"],
        ["--backend", "core", "workspace"],
    ):
        res = runner.invoke(aihead_app, args)
        assert res.exit_code != 0, f"Expected failure for {args}, got: {res.output}"

    # Mock launch_core_workflow for CLI dispatch tests
    dispatched: list[tuple[str, str, str | None]] = []

    async def fake_launch_workflow(
        skill: str, intent: str, *, harness: str | None = None, **kwargs: Any
    ) -> core_delegation.CoreDelegationResult:
        dispatched.append((skill, intent, harness))
        return core_delegation.CoreDelegationResult(address=f"core:{skill}-99", state="live")

    monkeypatch.setattr(core_delegation, "launch_core_workflow", fake_launch_workflow)

    for args, expected_skill in (
        (
            ["--backend", "core", "--ergo", "Ship API", "--no-attach", "--cwd", str(tmp_path)],
            "ergo",
        ),
        (
            ["--backend", "core", "--council", "Design DB", "--no-attach", "--cwd", str(tmp_path)],
            "council",
        ),
        (
            [
                "--backend", "core", "--orchestration", "Refactor auth",
                "--no-attach", "--cwd", str(tmp_path),
            ],
            "orchestration",
        ),
        (
            [
                "--backend", "core", "ergo", "Ship API",
                "--coordinator", "pi:openai/gpt-6-luna", "--no-attach",
            ],
            "ergo",
        ),
        (["--backend", "core", "council", "Design DB", "--no-attach"], "council"),
        (
            [
                "--backend", "core", "orchestration", "Refactor auth",
                "--harness", "pi", "--model", "openai/gpt-6-luna", "--no-attach",
            ],
            "orchestration",
        ),
    ):
        res = runner.invoke(aihead_app, args)
        assert res.exit_code == 0, f"{args} failed: {res.output}"
        assert f"Started Core {expected_skill} terminal: core:{expected_skill}-99" in res.stdout

    # Core ergo and orchestration never resolve a squad for the caller.
    for args, message in (
        (
            ["--backend", "core", "ergo", "Ship API", "--no-attach"],
            "Core ergo does not resolve a squad",
        ),
        (
            ["--backend", "core", "orchestration", "Refactor auth", "--no-attach"],
            "Core orchestration does not resolve a squad",
        ),
    ):
        res = runner.invoke(aihead_app, args)
        assert res.exit_code == 1, f"{args} should fail closed: {res.output}"
        assert message in res.output

    assert [item[0] for item in dispatched] == [
        "ergo",
        "council",
        "orchestration",
        "ergo",
        "council",
        "orchestration",
    ]


def test_cli_core_rejects_overrides_it_cannot_honor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review F4: Core workflow branches must abort instead of discarding overrides."""
    runner = CliRunner()
    launched: list[tuple[str, dict[str, Any]]] = []

    async def fake_launch_workflow(
        skill: str, intent: str, *, harness: str | None = None, **kwargs: Any
    ) -> core_delegation.CoreDelegationResult:
        launched.append((skill, {"harness": harness, **kwargs}))
        return core_delegation.CoreDelegationResult(address=f"core:{skill}-99", state="live")

    monkeypatch.setattr(core_delegation, "launch_core_workflow", fake_launch_workflow)

    for args in (
        ["orchestration", "Refactor", "--workers", "agy:x"],
        ["orchestration", "Refactor", "--coder", "agy:x"],
        ["council", "Design DB", "--roster", "member-1,member-2"],
        ["council", "Design DB", "--label", "custom"],
    ):
        res = runner.invoke(aihead_app, ["--backend", "core", *args, "--no-attach"])
        assert res.exit_code != 0, f"{args} should abort: {res.output}"
        assert "does not accept squad overrides" in res.output or "does not support" in res.output

    assert launched == []

    # Core ergo rejects every squad override instead of silently discarding it.
    for args in (
        ["ergo", "Ship API", "--models", "architect:claude:opus"],
        ["ergo", "Ship API", "--architect", "claude:opus"],
        ["ergo", "Ship API", "--scout", "agy:x"],
        ["ergo", "Ship API", "--architect", "claude:opus", "--worker-mode", "balanced"],
    ):
        res = runner.invoke(aihead_app, ["--backend", "core", *args, "--no-attach"])
        assert res.exit_code != 0, f"{args} should abort: {res.output}"
        assert "Core ergo does not accept squad overrides" in res.output

    assert launched == []

    # Root-level launch options are separate; the coordinator selector is accepted here.
    res = runner.invoke(
        aihead_app,
        [
            "--backend", "core", "ergo", "Ship API",
            "--coordinator", "agy:gemini-3.8-flash-medium:high", "--no-attach",
        ],
    )
    assert res.exit_code == 0, res.output
    assert launched[-1][0] == "ergo"
    assert launched[-1][1]["harness"] == "agy"
    assert launched[-1][1]["model"] == "gemini-3.8-flash-medium"
    assert launched[-1][1]["effort"] == "high"
    assert "overrides" not in launched[-1][1]
    assert "worker_mode" not in launched[-1][1]


def test_cli_core_backend_inherited_by_triage_and_validate_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review F5: a group-level --backend core must reach subcommand routing."""
    from types import SimpleNamespace

    from herdr_master.cli import catalog as catalog_cli
    from herdr_master.core.config import HerdrMasterConfig
    from herdr_master.pipeline import triage as triage_mod

    runner = CliRunner()
    seen: dict[str, Any] = {}

    def fake_run_triage(task: str, **kwargs: Any) -> Any:
        seen["triage_backend"] = kwargs.get("backend")
        return SimpleNamespace(ok=True, routing_plan=None, error=None)

    monkeypatch.setattr(triage_mod, "run_triage", fake_run_triage)

    res = runner.invoke(aihead_app, ["--backend", "core", "triage", "--task", "route me"])
    assert res.exit_code == 0, res.output
    assert seen["triage_backend"] == "core"

    res = runner.invoke(aihead_app, ["triage", "--task", "route me"])
    assert res.exit_code == 0, res.output
    assert seen["triage_backend"] == "core"

    res = runner.invoke(
        aihead_app, ["--backend", "core", "triage", "--backend", "herdr", "--task", "x"]
    )
    assert res.exit_code == 0, res.output
    assert seen["triage_backend"] == "herdr"

    def fake_validate_route(plan: Any, **kwargs: Any) -> Any:
        seen["validate_backend"] = kwargs.get("backend")
        return SimpleNamespace(valid=True, model_dump=lambda: {}, errors=[], advisories=[])

    monkeypatch.setattr(catalog_cli, "validate_route", fake_validate_route)
    monkeypatch.setattr(catalog_cli, "find_project_config_path", lambda *a, **k: None)
    monkeypatch.setattr(
        catalog_cli, "load_effective_project_config", lambda *a, **k: HerdrMasterConfig()
    )
    monkeypatch.setattr(
        catalog_cli,
        "load_effective_models_state",
        lambda *a, **k: SimpleNamespace(available=None, ratings={}, disabled_harnesses=None),
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text('{"workflow": "ergo"}\n', encoding="utf-8")

    res = runner.invoke(
        aihead_app,
        ["--backend", "core", "catalog", "validate-route", "--from-json", str(plan_file)],
    )
    assert res.exit_code == 0, res.output
    assert seen["validate_backend"] == "core"

    res = runner.invoke(
        aihead_app, ["catalog", "validate-route", "--from-json", str(plan_file)]
    )
    assert res.exit_code == 0, res.output
    assert seen["validate_backend"] == "core"


def test_core_support_claims_stay_simulated() -> None:
    """Review F3: docs must not claim live Core verification for unstarted harnesses."""
    repo_root = Path(__file__).resolve().parents[1]
    core_docs = (repo_root / "docs/harnesses-and-core.md").read_text(encoding="utf-8")
    for kind, *_ in ALL_HARNESSES:
        prefix = f"| `{kind}` |"
        row = next((line for line in core_docs.splitlines() if line.startswith(prefix)), "")
        assert row, f"Missing Core verification matrix row for {kind}"
        simulated, live = row.strip("|").rsplit("|", 2)[-2:]
        assert "`FakeCore` + fake exe" in simulated, kind
        assert "Pending (`route_verified=false`)" in live, kind

    todo = (repo_root / "todos/herdr-core-all-harnesses.md").read_text(encoding="utf-8")
    extended = next(line for line in todo.splitlines() if "Extend AiHead, Ergo, Council" in line)
    assert "simulated" in extended


def test_cli_core_work_accepts_non_pi_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = CliRunner()
    captured: dict[str, Any] = {}

    async def fake_delegate(objective: str, **kwargs: Any) -> core_delegation.CoreDelegationResult:
        captured["objective"] = objective
        captured.update(kwargs)
        return core_delegation.CoreDelegationResult(address="core:claude-1", state="live")

    monkeypatch.setattr(core_delegation, "delegate_core_task", fake_delegate)

    res = runner.invoke(
        aihead_app,
        [
            "core",
            "work",
            "Write unit tests",
            "--cwd",
            str(tmp_path),
            "--harness",
            "claude",
            "--model",
            "claude-sonnet-4-6",
            "--parent",
            "core:head-1",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["address"] == "core:claude-1"
    assert captured["harness"] == "claude"
    assert captured["model"] == "claude-sonnet-4-6"
