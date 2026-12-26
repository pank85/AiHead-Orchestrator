"""Essential tests for config inheritance, slug parsing, catalog, and available models."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from herdr_master.core.available_models import (
    AvailableModels,
    coder_model_ids,
    enabled_model_ids,
    filter_model_ids,
    materialize_coder_toggle,
    materialize_toggle,
)
from herdr_master.core.catalog import (
    CatalogError,
    InstallTarget,
    get_harness,
    normalize_role,
    resolve_install_target_path,
    validate_mode,
)
from herdr_master.core.config import (
    HerdrMasterConfig,
    load_effective_project_config,
    load_project_config,
    save_project_config,
)
from herdr_master.core.models import EffortLevel, HarnessKind
from herdr_master.core.slug import InvalidBindingSlugError, format_binding, parse_binding


@pytest.mark.parametrize(('value', 'expected'), [('" off "', False), ('"YES"', True), ('0', False), ('2', True)])
def test_use_merge_requests_config_round_trip(tmp_path, value, expected):
    assert HerdrMasterConfig().ai_head.use_merge_requests is True
    source = tmp_path / 'source.toml'
    source.write_text(f'[ai_head]\nuse_merge_requests = {value}\n', encoding='utf-8')
    config = load_project_config(source)
    assert config.ai_head.use_merge_requests is expected
    saved = tmp_path / 'saved.toml'
    save_project_config(config, saved)
    assert load_project_config(saved).ai_head.use_merge_requests is expected


def test_effective_config_inherits_home_values_without_masking_project_overrides(
    isolated_home: Path,
) -> None:
    """Omitted project keys inherit from home; explicit project values still win."""
    home_cfg = isolated_home / ".herdr-master.toml"
    home_cfg.write_text(
        """
[ai_head]
automode = true
use_merge_requests = false
routing_profile = "frugal"

[orchestration]
harness = "agy"
agy_mode = "swarm"
worker_mode = "fast"

[ergo]
worker_mode = "quality"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    project_dir = isolated_home / "repo"
    project_dir.mkdir()
    project_cfg = project_dir / ".herdr-master.toml"
    project_cfg.write_text(
        """
[ai_head]
routing_profile = "quality"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    raw = load_project_config(project_cfg)
    assert raw.ai_head.routing_profile == "quality"
    assert raw.ai_head.automode is False  # raw loader does not inherit

    effective = load_effective_project_config(project_cfg)
    assert effective.ai_head.automode is True
    assert effective.ai_head.use_merge_requests is False
    assert effective.ai_head.routing_profile == "quality"
    assert effective.orchestration.agy_mode == "swarm"
    assert effective.orchestration.worker_mode == "fast"
    assert effective.ergo is not None
    assert effective.ergo.worker_mode == "quality"


def test_config_roundtrip_save_and_load(tmp_path: Path) -> None:
    cfg = HerdrMasterConfig()
    cfg.ai_head.automode = True
    cfg.ai_head.routing_profile = "fast"
    cfg.orchestration.agy_mode = "swarm"

    target = tmp_path / ".herdr-master.toml"
    save_project_config(cfg, target)
    loaded = load_project_config(target)

    assert loaded.ai_head.automode is True
    assert loaded.ai_head.routing_profile == "fast"
    assert loaded.orchestration.agy_mode == "swarm"


@pytest.mark.parametrize(
    ("raw", "expected_kind", "expected_model", "expected_effort"),
    [
        ("pi:openai/gpt-6.1-sol:high", HarnessKind.PI, "openai/gpt-6.1-sol", EffortLevel.HIGH),
        ("agy:gemini-4-neon-medium", HarnessKind.AGY, "gemini-4-neon-medium", None),
        ("claude:sonnet:low", HarnessKind.CLAUDE, "sonnet", EffortLevel.LOW),
        ("kilo:kilo/kilo-auto/free", HarnessKind.KILO, "kilo/kilo-auto/free", None),
    ],
)
def test_binding_slug_parse_and_format(
    raw: str,
    expected_kind: HarnessKind,
    expected_model: str,
    expected_effort: EffortLevel | None,
) -> None:
    binding = parse_binding(raw)
    assert binding.kind == expected_kind
    assert binding.model == expected_model
    assert binding.effort == expected_effort
    assert format_binding(binding) == raw


@pytest.mark.parametrize("bad", ["", "noslash", "unknown:model", "pi:", ":model"])
def test_invalid_binding_slug_rejected(bad: str) -> None:
    with pytest.raises(InvalidBindingSlugError):
        parse_binding(bad)


def test_catalog_harnesses_modes_and_roles() -> None:
    for kind in ("agy", "pi", "claude", "opencode", "hermes", "codex", "kilo"):
        spec = get_harness(kind)
        assert spec.kind == kind

    assert validate_mode("herdr") == "herdr"
    assert validate_mode("native") == "native"
    assert normalize_role("coder") == "coder"

    with pytest.raises(CatalogError):
        get_harness("nonexistent-harness")
    with pytest.raises(CatalogError):
        validate_mode("invalid-mode")


def test_install_target_cross_os_path_resolution() -> None:
    claude_target = get_harness("claude").install_targets[0]
    assert (
        resolve_install_target_path(
            claude_target, home="/home/alice", skill="aihead", target_os="linux"
        )
        == "/home/alice/.claude/commands/aihead.md"
    )
    assert (
        resolve_install_target_path(
            claude_target, home="C:\\Users\\alice", skill="aihead", target_os="windows"
        )
        == "C:\\Users\\alice\\.claude\\commands\\aihead.md"
    )
    custom = InstallTarget(
        harness="custom",
        kind="skill",
        path_template="{home}/.config/custom/skills/{skill}/SKILL.md",
        windows_path_template="{home}\\AppData\\Roaming\\custom\\skills\\{skill}\\SKILL.md",
        description="Custom",
    )
    assert (
        custom.resolve_path(home="C:\\Users\\alice", skill="ergo", target_os="windows")
        == "C:\\Users\\alice\\AppData\\Roaming\\custom\\skills\\ergo\\SKILL.md"
    )
    assert (
        custom.resolve_path(home="/Users/alice", skill="ergo", target_os="darwin")
        == "/Users/alice/.config/custom/skills/ergo/SKILL.md"
    )


def test_available_models_filtering_and_toggle() -> None:
    discovered = ["m1", "m2", "m3"]
    avail = AvailableModels(herdr={"pi": ["m1", "m3"]})

    assert enabled_model_ids(avail, "herdr", "pi") == ["m1", "m3"]
    assert filter_model_ids(avail, "herdr", "pi", discovered) == ["m1", "m3"]
    assert filter_model_ids(avail, "herdr", "pi", discovered, current="m2") == ["m1", "m3", "m2"]

    toggled_off = materialize_toggle(avail, "herdr", "pi", "m1", False, discovered)
    assert enabled_model_ids(toggled_off, "herdr", "pi") == ["m3"]

    toggled_on = materialize_toggle(toggled_off, "herdr", "pi", "m2", True, discovered)
    assert enabled_model_ids(toggled_on, "herdr", "pi") == ["m3", "m2"]

    coder_on = materialize_coder_toggle(avail, "native", "pi", "m2", True, discovered)
    assert coder_model_ids(coder_on, "native", "pi") == ["m2"]
    assert enabled_model_ids(coder_on, "herdr", "pi") == ["m1", "m3"]

    coder_off = materialize_coder_toggle(avail, "native", "pi", "m2", False, discovered)
    assert coder_model_ids(coder_off, "native", "pi") == ["m1", "m3"]


def test_native_pi_accepts_litellm_custom_model() -> None:
    """A LiteLLM route is a pi provider choice, not a hard refusal."""
    from herdr_master.core.catalog import describe_native_agent

    plan = describe_native_agent("pi", "litellm/subq-savant-latest", None, "scout", "pi")

    assert plan["kwargs"]["model"].startswith("litellm/subq-savant-latest")


def test_delegation_binding_defaults_and_roundtrip(
    tmp_path: Path, isolated_home: Path
) -> None:
    """[delegation] defaults to pi and survives a config round-trip."""
    cfg = HerdrMasterConfig()
    assert cfg.delegation.kind == HarnessKind.PI
    assert cfg.delegation.model == ""

    cfg.delegation.model = "litellm/subq-savant-latest"
    path = tmp_path / ".herdr-master.toml"
    save_project_config(cfg, path)

    assert load_project_config(path).delegation.model == "litellm/subq-savant-latest"


def test_save_project_config_ebusy_falls_back_in_place_and_truncates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EBUSY on os.replace falls back to locked in-place write preserving inode and truncating."""
    target = tmp_path / ".herdr-master.toml"

    initial_cfg = HerdrMasterConfig()
    initial_cfg.ai_head.automode = False
    initial_cfg.projects.default_folder = "/very/long/initial/path/" + ("x" * 200)
    save_project_config(initial_cfg, target)

    original_stat = target.stat()
    original_inode = original_stat.st_ino
    original_size = original_stat.st_size

    def _raise_ebusy(src: object, dst: object) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", _raise_ebusy)

    updated_cfg = HerdrMasterConfig()
    updated_cfg.ai_head.automode = True
    updated_cfg.ai_head.routing_profile = "fast"

    saved_path = save_project_config(updated_cfg, target)

    assert saved_path == target
    new_stat = target.stat()
    assert new_stat.st_ino == original_inode
    assert new_stat.st_size < original_size

    raw_text = target.read_text(encoding="utf-8")
    assert "xxxx" not in raw_text

    loaded = load_project_config(target)
    assert loaded.ai_head.automode is True
    assert loaded.ai_head.routing_profile == "fast"
    assert loaded.projects.default_folder is None
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.parametrize("err_no", [errno.EACCES, errno.EIO])
def test_save_project_config_non_ebusy_oserror_propagates_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_no: int
) -> None:
    """Non-EBUSY OSError from os.replace is re-raised and leaves no temporary file."""
    target = tmp_path / ".herdr-master.toml"
    original_text = "[ai_head]\nautomode = false\n"
    target.write_text(original_text, encoding="utf-8")

    def _raise_oserror(src: object, dst: object) -> None:
        raise OSError(err_no, os.strerror(err_no))

    monkeypatch.setattr(os, "replace", _raise_oserror)

    cfg = HerdrMasterConfig()
    cfg.ai_head.automode = True

    with pytest.raises(OSError) as exc_info:
        save_project_config(cfg, target)

    assert exc_info.value.errno == err_no
    assert target.read_text(encoding="utf-8") == original_text
    assert list(tmp_path.glob(".*.tmp")) == []


def test_save_project_config_ebusy_does_not_overwrite_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EBUSY on a symlink target re-raises instead of overwriting the symlink target in place."""
    real_file = tmp_path / "real-config.toml"
    original_text = "[ai_head]\nautomode = false\n"
    real_file.write_text(original_text, encoding="utf-8")

    link_path = tmp_path / ".herdr-master.toml"
    link_path.symlink_to(real_file)

    def _raise_ebusy(src: object, dst: object) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", _raise_ebusy)

    cfg = HerdrMasterConfig()
    cfg.ai_head.automode = True

    with pytest.raises(OSError) as exc_info:
        save_project_config(cfg, link_path)

    assert exc_info.value.errno == errno.EBUSY
    assert link_path.is_symlink()
    assert real_file.read_text(encoding="utf-8") == original_text
    assert list(tmp_path.glob(".*.tmp")) == []
