from __future__ import annotations

from pathlib import Path

from herdr_master.core import skill_resources

ROOT = Path(__file__).resolve().parents[1]
OVERLAY_SOURCE = ROOT / "skills" / "ergo" / "backends" / "core.md"


def test_core_overlay_loads_from_source_checkout() -> None:
    expected = OVERLAY_SOURCE.read_text(encoding="utf-8")
    assert skill_resources.load_ergo_core_overlay() == expected


def test_core_overlay_loads_from_installed_package(monkeypatch, tmp_path: Path) -> None:
    package_root = tmp_path / "herdr_master"
    overlay = package_root / "_skills" / "ergo" / "backends" / "core.md"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("installed Core overlay\n", encoding="utf-8")
    monkeypatch.setattr(skill_resources, "package_root", lambda: package_root)
    monkeypatch.setattr(skill_resources, "_source_checkout_skills", lambda: None)

    assert skill_resources.load_ergo_core_overlay() == "installed Core overlay\n"


def test_herdr_ask_script_resolves_from_source_checkout() -> None:
    expected = ROOT / "scripts" / "herdr-ask.sh"
    assert skill_resources.get_herdr_ask_script() == expected.resolve()


def test_herdr_ask_script_resolves_from_installed_package(monkeypatch, tmp_path: Path) -> None:
    package_root = tmp_path / "herdr_master"
    script = package_root / "_scripts" / "herdr-ask.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\\n", encoding="utf-8")
    monkeypatch.setattr(skill_resources, "package_root", lambda: package_root)

    assert skill_resources.get_herdr_ask_script() == script.resolve()


def test_wheel_includes_core_overlay_and_herdr_ask_script() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        '"skills/ergo/backends/core.md" = '
        '"herdr_master/_skills/ergo/backends/core.md"'
    ) in pyproject
    assert (
        '"scripts/herdr-ask.sh" = "herdr_master/_scripts/herdr-ask.sh"'
    ) in pyproject
    assert OVERLAY_SOURCE.is_file()
    assert (ROOT / "scripts" / "herdr-ask.sh").is_file()
