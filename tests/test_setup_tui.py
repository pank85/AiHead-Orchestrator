"""Regression tests for the one-screen setup TUI state machine."""

from __future__ import annotations

from pathlib import Path

from herdr_master.cli.setup_catalog import ChoiceOption, ModelCatalog
from herdr_master.cli.setup_tui import SetupTuiApp
from herdr_master.core.config import HerdrMasterConfig, save_project_config


def _app(tmp_path: Path) -> SetupTuiApp:
    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(HerdrMasterConfig(), cfg_path)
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
