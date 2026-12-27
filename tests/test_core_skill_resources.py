from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from herdr_master.core.skill_resources import (
    SkillResourceError,
    get_harness_overlay,
    load_core_backend_overlay,
    load_ergo_core_overlay,
    load_skill_body,
    render_skill_for_harness,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_load_core_backend_overlay_for_workflow_skills() -> None:
    ergo_overlay = load_core_backend_overlay("ergo")
    assert ergo_overlay == load_ergo_core_overlay()
    assert "all 8 catalog harnesses" in ergo_overlay
    assert "route_verified" in ergo_overlay
    assert "aihead core ergo preflight" in ergo_overlay

    council_overlay = load_core_backend_overlay("council")
    assert "aihead council-state" in council_overlay
    assert "hc send" in council_overlay
    assert "hc kill" in council_overlay

    orch_overlay = load_core_backend_overlay("orchestration")
    assert "supports_native=True" in orch_overlay
    assert "hc send" in orch_overlay


def test_load_core_backend_overlay_rejects_unknown_skill() -> None:
    with pytest.raises(SkillResourceError):
        load_core_backend_overlay("nonexistent-skill")


def test_non_overlapping_skills_describe_core_only_boundaries() -> None:
    ergo = load_skill_body("ergo")
    assert "backends/core.md" in ergo
    assert "Default Mode (Herdr Core Cross-Harness)" in ergo

    council = load_skill_body("council")
    assert "backends/core.md" in council
    assert "STOP and report that Council is not yet supported" not in council
    assert "Core-only runtime" in council

    orch = load_skill_body("orchestration")
    assert "Core boundary" in orch
    assert "HC_TERMINAL_ID" in orch
    assert "hc send" in orch


def test_pyproject_wheel_force_include_has_core_overlays() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for skill in ("ergo", "council", "orchestration"):
        rel = f'"skills/{skill}/backends/core.md" = "herdr_master/_skills/{skill}/backends/core.md"'
        assert rel in pyproject


def test_expertcreator_skill_bundled_and_cockpit_expert_hooks_present() -> None:
    from herdr_master.core.catalog import CANONICAL_SKILLS

    assert "expertcreator" in CANONICAL_SKILLS
    body = load_skill_body("expertcreator")
    assert "aihead cockpit expert-post" in body
    assert "aihead cockpit expert-list --json" in body
    assert "--instructions-file" in body

    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        '"skills/expertcreator/SKILL.md" = "herdr_master/_skills/expertcreator/SKILL.md"'
        in pyproject
    )
    spec_text = (REPO_ROOT / "desktop" / "sidecar" / "aihead-cockpit.spec").read_text(
        encoding="utf-8"
    )
    assert (
        '("skills/expertcreator/SKILL.md", "herdr_master/_skills/expertcreator")'
        in spec_text
    )

    for skill in ("aihead", "ergo", "orchestration", "council"):
        skill_text = load_skill_body(skill)
        assert "aihead cockpit expert-list --json" in skill_text
        assert "aihead cockpit expert-show" in skill_text


def test_expertcreator_skill_install_and_remove(isolated_home: Path) -> None:
    from typer.testing import CliRunner

    from herdr_master.cli.main import aihead_app

    runner = CliRunner()
    res_install = runner.invoke(aihead_app, ["skills", "install", "--harness", "agy", "--force"])
    assert res_install.exit_code == 0, res_install.output

    installed = (
        isolated_home / ".gemini" / "antigravity-cli" / "skills" / "expertcreator" / "SKILL.md"
    )
    assert installed.exists()

    res_remove = runner.invoke(aihead_app, ["skills", "remove"])
    assert res_remove.exit_code == 0, res_remove.output
    assert not installed.exists()


_AIHEAD_HARNESS_HEADINGS = {
    "agy": "## Antigravity (`agy`) Harness Notes",
    "pi": "## Pi (`pi`) Harness Notes",
    "claude": "## Claude Code (`claude`) Harness Notes",
    "opencode": "## OpenCode (`opencode`) Harness Notes",
    "codex": "## Codex (`codex`) Harness Notes",
    "gemini": "## Gemini (`gemini`) Harness Notes",
    "hermes": "## Hermes (`hermes`) Harness Notes",
    "kilo": "## Kilo (`kilo`) Harness Notes",
}


def test_aihead_harness_overlays_render_and_are_bundled() -> None:
    base_raw = (REPO_ROOT / "skills" / "aihead" / "SKILL.md").read_text(encoding="utf-8")
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    spec_text = (REPO_ROOT / "desktop" / "sidecar" / "aihead-cockpit.spec").read_text(
        encoding="utf-8"
    )

    for harness, heading in _AIHEAD_HARNESS_HEADINGS.items():
        overlay_path = get_harness_overlay("aihead", harness)
        assert overlay_path is not None and overlay_path.is_file(), harness
        overlay_text = overlay_path.read_text(encoding="utf-8")
        assert not overlay_text.startswith("---"), f"{harness} overlay must not have frontmatter"
        assert overlay_text.startswith(heading), harness

        rendered = render_skill_for_harness("aihead", harness)
        assert rendered.startswith(base_raw.rstrip())
        assert rendered.endswith(overlay_text.strip() + "\n")

        rel = f"skills/aihead/harnesses/{harness}.md"
        assert f'"{rel}" = "herdr_master/_skills/aihead/harnesses/{harness}.md"' in pyproject
        assert f'("{rel}", "herdr_master/_skills/aihead/harnesses")' in spec_text

    assert get_harness_overlay("aihead", "no-such-harness") is None
    assert render_skill_for_harness("aihead", "no-such-harness") == base_raw


def test_pi_aihead_overlay_requires_delegation_and_cli_policy_honesty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_spawn(*args: object, **kwargs: object) -> None:
        raise AssertionError("static skill overlay rendering must not spawn a process")

    monkeypatch.setattr(subprocess, "Popen", fail_spawn)
    monkeypatch.setattr(os, "system", fail_spawn)

    overlay_path = get_harness_overlay("aihead", "pi")
    assert overlay_path is not None and overlay_path.is_file()
    overlay_text = overlay_path.read_text(encoding="utf-8")
    rendered = render_skill_for_harness("aihead", "pi")

    distinctive_overlay_phrases = (
        "When Pi is acting as AiHead",
        "always delegate task execution to subagents/background agents",
        "never implement task work directly in the main session",
        "same-session subagents may only evaluate which skill to use",
        "native subagents execute only inside a separately delegated workflow",
        "preserve Core direct-parent reporting, safety invariants, and approval gates",
        "native subagents do not bypass existing Core delegation rules",
        "For LiteLLM proxy aliases on Pi Core/CLI",
        "`certifies_bound` denotes the chosen Pi CLI `--thinking` routing policy only, NOT proof of proxy-side effort behavior",
        "proxy-side effort behavior is NOT verified",
        "`route_verified` remains `false`",
        "`proxy_behavior_verified` remains `false`",
    )
    for phrase in distinctive_overlay_phrases:
        assert phrase in overlay_text, phrase
        assert phrase in rendered, phrase
    assert overlay_text.strip() in rendered
