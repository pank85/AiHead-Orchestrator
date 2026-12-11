"""Regression tests for the one-screen setup TUI state machine."""

from __future__ import annotations

from pathlib import Path

from herdr_master.cli.setup_catalog import (
    ChoiceOption,
    ModelCatalog,
    discover_model_catalog,
    is_compatible_harness_model,
)
from herdr_master.cli.setup_tui import SetupTuiApp
from herdr_master.core.available_models import AvailableModels, CoderScopes
from herdr_master.core.catalog import HarnessKind
from herdr_master.core.config import (
    HarnessOrchestrationSettings,
    HerdrMasterConfig,
    save_project_config,
)


def _app(tmp_path: Path) -> SetupTuiApp:
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg = HerdrMasterConfig()
    # Declare the allowlist explicitly: when TMPDIR sits under $HOME, the ancestor
    # search would otherwise inherit the developer's ~/.herdr-master.toml.
    cfg.models.available = AvailableModels()
    save_project_config(cfg, cfg_path)
    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi")],
        native_harnesses=[ChoiceOption("pi", "pi")],
        herdr_models={
            "pi": [
                ChoiceOption("openai/gpt-6.1-sol", "openai/gpt-6.1-sol"),
                ChoiceOption("litellm/subq-savant-latest", "litellm/subq-savant-latest"),
            ]
        },
        native_models={"pi": [ChoiceOption("openai/gpt-6.1-sol", "openai/gpt-6.1-sol")]},
    )
    return SetupTuiApp(config_path=cfg_path, catalog=catalog)


def test_switching_available_scope_to_coders_renders(tmp_path: Path) -> None:
    """A harness without an explicit coder key must not crash the scope switch."""
    app = _app(tmp_path)

    app._apply_field_value("available.view.scope", "coders")

    assert app._section_rows("models")


def test_orchestration_section_exposes_only_the_harness_binding(tmp_path: Path) -> None:
    """Orchestration is configured by harness; models come from the harness profile."""
    app = _app(tmp_path)

    keys = [row.key for row in app._section_rows("orchestration")]

    assert "orch.harness" in keys
    assert not [k for k in keys if k.endswith(("_model", "_effort"))]
    assert [k for k in keys if k.startswith("orch.") and k.endswith("_info")]


def test_aihead_section_exposes_the_delegation_default(tmp_path: Path) -> None:
    """The simple-job delegation binding is editable from the AiHead section."""
    app = _app(tmp_path)

    keys = [row.key for row in app._section_rows("aihead")]
    assert {"delegation.kind", "delegation.model", "delegation.effort"} <= set(keys)

    app._apply_field_value("delegation.kind", "pi")
    app._apply_field_value("delegation.model", "litellm/subq-savant-latest")

    assert app.cfg.delegation.kind.value == "pi"
    assert app.cfg.delegation.model == "litellm/subq-savant-latest"


def test_coder_toggle_on_from_unset_key_enables_only_one_model(tmp_path: Path) -> None:
    """Toggling one model ON in coders scope when no coder key exists must not enable all models."""
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg = HerdrMasterConfig()
    # Explicit allowlist so a developer's ~/.herdr-master.toml is never inherited
    # when TMPDIR is under $HOME.
    cfg.models.available = AvailableModels()
    save_project_config(cfg, cfg_path)
    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi")],
        native_harnesses=[ChoiceOption("pi", "pi")],
        herdr_models={
            "pi": [
                ChoiceOption("litellm/coding-scout", "litellm/coding-scout"),
                ChoiceOption("litellm/coding-pro", "litellm/coding-pro"),
                ChoiceOption("xai/grok-4.7", "xai/grok-4.7"),
            ]
        },
        native_models={
            "pi": [
                ChoiceOption("litellm/coding-scout", "litellm/coding-scout"),
                ChoiceOption("litellm/coding-pro", "litellm/coding-pro"),
                ChoiceOption("xai/grok-4.7", "xai/grok-4.7"),
            ]
        },
    )
    app = SetupTuiApp(config_path=cfg_path, catalog=catalog)
    app._apply_field_value("available.view.scope", "coders")
    app._apply_field_value("available.view.mode", "native")
    app._apply_field_value("available.view.harness", "pi")
    rows = app._available_rows()
    assert all(
        r.current_value is False for r in rows if r.key.startswith("available.toggle.")
    )

    app._apply_field_value("available.toggle.1", True)
    assert app.cfg.models.available is not None
    assert app.cfg.models.available.coders is not None
    assert app.cfg.models.available.coders.native == {"pi": ["litellm/coding-pro"]}


def test_foreign_harness_models_excluded_from_pi_catalog_and_coder_view(tmp_path: Path) -> None:
    """Stale agy models in orchestration or saved_coder must not leak into pi."""
    assert not is_compatible_harness_model("pi", "gemini-4-hydrogen-low", mode="native")
    assert not is_compatible_harness_model("pi", "flash_lite", mode="native")
    assert is_compatible_harness_model("pi", "litellm/coding-pro", mode="native")
    assert not is_compatible_harness_model("agy", "litellm/coding-pro", mode="herdr")
    assert not is_compatible_harness_model("claude", "openai/gpt-6.1-sol", mode="herdr")

    cfg = HerdrMasterConfig()
    cfg.orchestration.harness = HarnessKind.PI
    cfg.orchestration.scout_model = "gemini-4-hydrogen-low"
    cfg.orchestration.architect_model = "gemini-4-neon-high"
    cfg.orchestration.reviewer_model = "gemini-4-neon-medium"
    cfg.orchestration.harnesses["pi"] = HarnessOrchestrationSettings(
        scout_model="litellm/coding-scout",
        architect_model="litellm/coding-architect",
        reviewer_model="litellm/coding-reviewer",
    )
    cfg.models.available = AvailableModels(
        coders=CoderScopes(
            native={"pi": ["litellm/coding-pro", "gemini-4-hydrogen-low", "gemini-4-neon-high"]}
        )
    )
    cat = discover_model_catalog(cfg, probe_live=False)
    pi_native = [opt.value for opt in cat.models("pi", mode="native")]
    assert "litellm/coding-scout" in pi_native
    assert "gemini-4-hydrogen-low" not in pi_native
    assert "gemini-4-neon-high" not in pi_native

    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(cfg, cfg_path)
    app = SetupTuiApp(config_path=cfg_path, catalog=cat, cfg=cfg)
    app._apply_field_value("available.view.scope", "coders")
    app._apply_field_value("available.view.mode", "native")
    app._apply_field_value("available.view.harness", "pi")
    labels = [r.label for r in app._available_rows() if r.key.startswith("available.toggle.")]
    assert "litellm/coding-pro" in labels
    assert "gemini-4-hydrogen-low" not in labels
    assert "gemini-4-neon-high" not in labels


def test_native_and_ergo_pickers_inherit_herdr_and_ancestor_allowlists(
    tmp_path: Path, isolated_home: Path
) -> None:
    """Non-agy native mode falls back to herdr allowlist and inherits ancestor config."""
    home_cfg_path = isolated_home / ".herdr-master.toml"
    home_cfg = HerdrMasterConfig()
    home_cfg.models.available = AvailableModels(
        herdr={
            "pi": ["openai/gpt-6.1-terra", "litellm/hermes-flash"],
            "claude": ["sonnet", "opus"],
        }
    )
    save_project_config(home_cfg, home_cfg_path)

    proj_dir = isolated_home / "repo"
    proj_dir.mkdir()
    proj_cfg_path = proj_dir / ".herdr-master.toml"
    save_project_config(HerdrMasterConfig(), proj_cfg_path)

    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi"), ChoiceOption("claude", "claude")],
        native_harnesses=[
            ChoiceOption("pi", "pi"),
            ChoiceOption("claude", "claude"),
            ChoiceOption("agy", "agy"),
        ],
        herdr_models={
            "pi": [ChoiceOption("xai/grok-4.7", "xai/grok-4.7")],
            "claude": [
                ChoiceOption("sonnet", "sonnet"),
                ChoiceOption("opus", "opus"),
                ChoiceOption("haiku", "haiku"),
            ],
        },
        native_models={
            "pi": [ChoiceOption("xai/grok-4.7", "xai/grok-4.7")],
            "claude": [
                ChoiceOption("sonnet", "sonnet"),
                ChoiceOption("opus", "opus"),
                ChoiceOption("haiku", "haiku"),
            ],
            "agy": [
                ChoiceOption("flash_lite", "flash_lite"),
                ChoiceOption("flash", "flash"),
                ChoiceOption("pro", "pro"),
            ],
        },
    )
    app = SetupTuiApp(config_path=proj_cfg_path, catalog=catalog)

    # Ergo (herdr) inherits ~/.herdr-master.toml allowlist and preserves models absent from catalog
    herdr_opts, hint = app._filtered_model_options("pi", mode="herdr")
    herdr_vals = [o.value for o in herdr_opts if o.value != "__custom__"]
    assert herdr_vals == ["openai/gpt-6.1-terra", "litellm/hermes-flash"]
    assert hint == ""

    # Orchestration (native) falls back to herdr allowlist for pi and claude, not agy
    pi_native_opts, _ = app._filtered_model_options("pi", mode="native")
    assert [o.value for o in pi_native_opts if o.value != "__custom__"] == [
        "openai/gpt-6.1-terra",
        "litellm/hermes-flash",
    ]
    claude_native_opts, _ = app._filtered_model_options("claude", mode="native")
    assert [o.value for o in claude_native_opts if o.value != "__custom__"] == ["sonnet", "opus"]
    agy_native_opts, _ = app._filtered_model_options("agy", mode="native")
    assert [o.value for o in agy_native_opts if o.value != "__custom__"] == [
        "flash_lite",
        "flash",
        "pro",
    ]

    # Toggling one model in roles->native seeds from inherited herdr allowlist, not all models
    app._apply_field_value("available.view.scope", "roles")
    app._apply_field_value("available.view.mode", "native")
    app._apply_field_value("available.view.harness", "pi")
    rows = app._available_rows()
    toggles = {r.label: r.current_value for r in rows if r.key.startswith("available.toggle.")}
    assert toggles == {
        "xai/grok-4.7": False,
        "openai/gpt-6.1-terra": True,
        "litellm/hermes-flash": True,
    }
    app._apply_field_value("available.toggle.0", True)
    assert app.cfg.models.available is not None
    assert app.cfg.models.available.native == {
        "pi": ["openai/gpt-6.1-terra", "litellm/hermes-flash", "xai/grok-4.7"]
    }
    # Inherited herdr allowlist for sibling harnesses is preserved on localization
    assert app.cfg.models.available.herdr == {
        "pi": ["openai/gpt-6.1-terra", "litellm/hermes-flash"],
        "claude": ["sonnet", "opus"],
    }

