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

    master_overlay = load_core_backend_overlay("herdr-master")
    assert "HC_TERMINAL_ID" in master_overlay
    assert "hc send" in master_overlay
    assert "hc kill" in master_overlay

    orch_overlay = load_core_backend_overlay("orchestration")
    assert "supports_native=True" in orch_overlay
    assert "hc send" in orch_overlay


def test_load_core_backend_overlay_rejects_unknown_skill() -> None:
    with pytest.raises(SkillResourceError):
        load_core_backend_overlay("nonexistent-skill")


def test_non_overlapping_skills_preserve_legacy_and_core_boundaries() -> None:
    ergo = load_skill_body("ergo")
    assert "backends/core.md" in ergo
    assert "Default Mode (Herdr Cross-Harness)" in ergo

    council = load_skill_body("council")
    assert "backends/core.md" in council
    assert "STOP and report that Council is not yet supported" not in council
    assert "legacy Herdr TUI Council workflow" in council

    master = load_skill_body("herdr-master")
    assert "backends/core.md" in master
    assert "Herdr-Master workflows are not yet Core-compatible" not in master
    assert "legacy Herdr TUI workflow" in master
    # No orphan fragment from the Core-boundary rewrite.
    assert "legacy Herdr workspaces. The legacy workflow below remains available" not in master

    orch = load_skill_body("orchestration")
    assert "Core boundary:" in orch
    assert "HC_TERMINAL_ID" in orch
    assert "hc send" in orch


def test_pyproject_wheel_force_include_has_core_overlays() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for skill in ("ergo", "council", "herdr-master", "orchestration"):
        rel = f'"skills/{skill}/backends/core.md" = "herdr_master/_skills/{skill}/backends/core.md"'
        assert rel in pyproject
