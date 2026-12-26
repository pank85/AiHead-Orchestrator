from __future__ import annotations

from pathlib import Path

import pytest

from herdr_master.core.skill_resources import (
    SkillResourceError,
    load_core_backend_overlay,
    load_ergo_core_overlay,
    load_skill_body,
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
