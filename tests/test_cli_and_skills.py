"""Essential tests for CLI entrypoints, catalog rate CLI, and per-harness skill composition."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.config import HerdrMasterConfig, load_project_config, save_project_config
from herdr_master.core.model_ratings import ModelRating
from herdr_master.core.models import Squad
from herdr_master.core.skill_resources import load_skill_body, render_skill_for_harness


@pytest.mark.parametrize("flag,expected", [("--merge-requests", True), ("--no-merge-requests", False)])
@pytest.mark.parametrize("route", ["head", "legacy", "core"])
def test_cli_forwards_merge_request_override(monkeypatch, flag, expected, route):
    from herdr_master.cli import main
    from herdr_master.herdr import core_aihead

    launch = AsyncMock(return_value={})
    ensure = AsyncMock(return_value=SimpleNamespace(state="live", created=True, address="core:head"))
    monkeypatch.setattr(main, "launch_ai_head", launch)
    monkeypatch.setattr(core_aihead, "ensure_core_aihead", ensure)
    monkeypatch.setattr(main, "HerdrClient", lambda **kwargs: object())
    monkeypatch.setattr(main, "resolve_launch_context", lambda _: SimpleNamespace(
        session_name="test", socket_path="/tmp/test.sock", is_inside_herdr=True,
    ))
    monkeypatch.setattr(main, "_probe_selected_session", AsyncMock(return_value=(True, "workspace")))
    if route == "head":
        args = ["--backend", "legacy", "head", flag]
    else:
        args = ["--backend", route, "--no-attach", flag]
    result = CliRunner().invoke(aihead_app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    target = ensure if route == "core" else launch
    assert target.await_args.kwargs["use_merge_requests"] is expected


def test_cli_help_and_core_backend_guard(monkeypatch) -> None:
    runner = CliRunner()
    for args in (
        ["--help"],
        ["catalog", "--help"],
        ["worker", "--help"],
        ["skills", "--help"],
    ):
        res = runner.invoke(aihead_app, args)
        assert res.exit_code == 0, f"{args} failed: {res.output}"

    # Inside a Core terminal, implicit legacy launch must fail closed
    monkeypatch.setenv("HC_TERMINAL_SOCKET", "/tmp/core-test.sock")
    res = runner.invoke(aihead_app, ["--no-attach"])
    assert res.exit_code != 0
    assert "backend core" in res.output.lower()


def test_catalog_rate_worker_tier_cli_and_mutual_exclusion(isolated_home: Path) -> None:
    runner = CliRunner()
    project_dir = isolated_home / "proj"
    project_dir.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(herdr={"pi": ["openai/gpt-6.1-sol"]})
    cfg.models.ratings = {
        "pi": {
            "openai/gpt-6.1-sol": ModelRating(
                intelligence=93,
                coding=94,
                agentic=92,
                speed=70,
                cost_efficiency=65,
                context_handling=95,
                family="openai",
            )
        }
    }
    cfg_path = save_project_config(cfg, project_dir / ".herdr-master.toml")

    # Lock worker tier without locking scores
    r_lock = runner.invoke(
        aihead_app,
        [
            "catalog",
            "rate",
            "--project",
            str(cfg_path),
            "--binding",
            "pi:openai/gpt-6.1-sol",
            "--worker-tier",
            "2",
        ],
    )
    assert r_lock.exit_code == 0, r_lock.output
    reloaded = load_project_config(cfg_path)
    rating = reloaded.models.ratings["pi"]["openai/gpt-6.1-sol"]
    assert rating.worker_tier == 2
    assert rating.worker_tier_override is True
    assert rating.manual_override is False

    # Combining set + clear must fail
    r_conflict = runner.invoke(
        aihead_app,
        [
            "catalog",
            "rate",
            "--project",
            str(cfg_path),
            "--binding",
            "pi:openai/gpt-6.1-sol",
            "--worker-tier",
            "1",
            "--clear-worker-tier-override",
        ],
    )
    assert r_conflict.exit_code != 0

    # Clear worker tier override recomputes tier locally
    r_clear = runner.invoke(
        aihead_app,
        [
            "catalog",
            "rate",
            "--project",
            str(cfg_path),
            "--binding",
            "pi:openai/gpt-6.1-sol",
            "--clear-worker-tier-override",
        ],
    )
    assert r_clear.exit_code == 0, r_clear.output
    cleared = load_project_config(cfg_path).models.ratings["pi"]["openai/gpt-6.1-sol"]
    assert cleared.worker_tier == 3
    assert cleared.worker_tier_override is False

    # Available JSON reports ratings cleanly
    r_avail = runner.invoke(
        aihead_app,
        ["catalog", "available", "--project", str(cfg_path), "--json"],
    )
    assert r_avail.exit_code == 0, r_avail.output
    payload = json.loads(r_avail.output)
    assert payload["unrated_models"] == {}


def test_skill_composition_and_install_remove_in_isolated_home(isolated_home: Path) -> None:
    base = load_skill_body("orchestration")
    composed_agy = render_skill_for_harness("orchestration", "agy")
    assert len(composed_agy) > len(base)
    assert "swarm" in composed_agy.lower()

    runner = CliRunner()
    r_install = runner.invoke(aihead_app, ["skills", "install", "--harness", "agy", "--force"])
    assert r_install.exit_code == 0, r_install.output

    installed = (
        isolated_home / ".gemini" / "antigravity-cli" / "skills" / "orchestration" / "SKILL.md"
    )
    assert installed.exists()

    r_remove = runner.invoke(aihead_app, ["skills", "remove"])
    assert r_remove.exit_code == 0, r_remove.output
    assert not installed.exists()


def test_setup_tui_worker_tier_picker_and_save_stays_open(isolated_home: Path) -> None:
    from herdr_master.cli.setup_catalog import ChoiceOption, ModelCatalog
    from herdr_master.cli.setup_tui import SetupTuiApp

    cfg_path = isolated_home / ".herdr-master.toml"
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(herdr={"pi": ["openai/gpt-6.1-sol"]})
    save_project_config(cfg, cfg_path)

    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi")],
        native_harnesses=[],
        herdr_models={"pi": [ChoiceOption("openai/gpt-6.1-sol", "openai/gpt-6.1-sol")]},
        native_models={},
    )
    app = SetupTuiApp(config_path=cfg_path, catalog=catalog)
    app.handle_key("6")
    assert app.current_section == "models"
    app.focus_pane = "options"
    rows = app._current_rows()
    model_idx = next(i for i, r in enumerate(rows) if r.key == "available.toggle.0")
    app.field_cursors["models"] = model_idx

    # Open tier picker with 't', pick Tier 3 (Frontier), confirm with Enter
    app.handle_key("t")
    assert app.picker is not None
    assert [opt.value for opt in app.picker.options] == [1, 2, 3, "auto"]
    app.handle_key("DOWN")
    app.handle_key("DOWN")
    app.handle_key("ENTER")
    assert app.picker is None
    assert app.dirty is True

    # Save with 's' must persist and NOT close
    app.handle_key("s")
    assert app.done is False
    assert app.saved is True
    assert app.dirty is False

    reloaded = load_project_config(cfg_path)
    saved_rating = reloaded.models.ratings["pi"]["openai/gpt-6.1-sol"]
    assert saved_rating.worker_tier == 3
    assert saved_rating.worker_tier_override is True

    # Only 'q' closes, preserving saved=True
    app.handle_key("q")
    assert app.done is True
    assert app.saved is True


def test_setup_tui_harnesses_tab_and_agy_grouped_models(isolated_home: Path) -> None:
    from herdr_master.cli.setup_catalog import ChoiceOption, ModelCatalog
    from herdr_master.cli.setup_tui import SetupTuiApp

    cfg_path = isolated_home / ".herdr-master.toml"
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        herdr={
            "agy": [
                "gemini-4-neon-low",
                "gemini-4-neon-medium",
                "gemini-4-neon-high",
                "claude-opus-5-5-high",
            ]
        }
    )
    save_project_config(cfg, cfg_path)

    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("agy", "agy")],
        native_harnesses=[],
        herdr_models={
            "agy": [
                ChoiceOption("gemini-4-neon-low", "gemini-4-neon-low"),
                ChoiceOption("gemini-4-neon-medium", "gemini-4-neon-medium"),
                ChoiceOption("gemini-4-neon-high", "gemini-4-neon-high"),
                ChoiceOption("claude-opus-5-5-high", "claude-opus-5-5-high"),
            ]
        },
        native_models={},
    )
    app = SetupTuiApp(config_path=cfg_path, catalog=catalog)

    # Header shows resolved path (~/.herdr-master.toml), not bare filename
    rendered = app.render(width=100, height=30)
    assert "~/.herdr-master.toml" in rendered

    # [6] Available groups agy effort variants into base models
    app.handle_key("6")
    model_rows = [r for r in app._current_rows() if r.key.startswith("available.toggle.")]
    assert [r.label for r in model_rows] == ["gemini-4-neon", "claude-opus-5-5"]
    assert "T2 Everyday" in model_rows[0].badge
    assert "T3 Frontier" in model_rows[1].badge

    # Toggling base model off removes all its effort variants
    neon_idx = next(
        i for i, r in enumerate(app._current_rows()) if r.key == "available.toggle.0"
    )
    app.field_cursors["models"] = neon_idx
    app.handle_key("SPACE")
    assert app.cfg.models.available is not None
    assert app.cfg.models.available.herdr["agy"] == ["claude-opus-5-5-high"]

    # [7] Harnesses shows installed/not installed and toggles harness on/off
    app.handle_key("7")
    assert app.current_section == "harnesses"
    h_rows = app._current_rows()
    assert len(h_rows) >= 7
    assert all(r.badge in ("[installed]", "[not installed]") for r in h_rows)
    first_harness = h_rows[0].key.split(".", 1)[1]
    app.handle_key("SPACE")
    assert app.cfg.models.harnesses[first_harness] is False

    app.handle_key("s")
    reloaded = load_project_config(cfg_path)
    assert reloaded.models.harnesses[first_harness] is False


def test_setup_tui_refreshes_pi_once_without_changing_allowlist(isolated_home: Path) -> None:
    from herdr_master.cli.setup_catalog import ChoiceOption, ModelCatalog
    from herdr_master.cli.setup_tui import SetupTuiApp

    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi")], native_harnesses=[],
        herdr_models={"pi": [ChoiceOption("old", "old")]}, native_models={},
    )
    from herdr_master.core.catalog import HarnessKind
    from herdr_master.core.models import HarnessBinding

    cfg_path = isolated_home / ".herdr-master.toml"
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(herdr={"pi": ["saved-model"]})
    cfg.ai_head.binding = HarnessBinding(kind=HarnessKind.PI, model="saved-model")
    save_project_config(cfg, cfg_path)
    calls = []

    def discover(kind: str):
        calls.append(kind)
        return [ChoiceOption("new-model", "new-model")]

    app = SetupTuiApp(
        config_path=cfg_path, catalog=catalog, cfg=cfg, discover_harness_fn=discover
    )
    assert calls == ["pi"]
    assert app.cfg.ai_head.binding.model == "saved-model"
    assert app.dirty is False
    assert app.cfg.models.available.herdr["pi"] == ["saved-model"]
    assert {str(option.value) for option in app.catalog.models("pi", mode="herdr")} == {
        "old", "new-model"
    }
    app._ensure_harness_discovered("pi")
    assert calls == ["pi"]
    SetupTuiApp(catalog=catalog, cfg=cfg, discover_harness_fn=discover)
    assert calls == ["pi", "pi"]
    assert cfg.models.available.herdr["pi"] == ["saved-model"]
    app.handle_key("s")
    reloaded = load_project_config(cfg_path)
    assert reloaded.ai_head.binding.model == "saved-model"
    assert reloaded.models.available.herdr["pi"] == ["saved-model"]


def test_setup_tui_pi_discovery_is_best_effort_and_injected_catalog_can_skip_probe() -> None:
    from herdr_master.cli.setup_catalog import ChoiceOption, ModelCatalog
    from herdr_master.cli.setup_tui import SetupTuiApp

    catalog = ModelCatalog(
        herdr_harnesses=[ChoiceOption("pi", "pi")], native_harnesses=[],
        herdr_models={"pi": [ChoiceOption("existing", "existing")]}, native_models={},
    )
    calls = []
    app = SetupTuiApp(catalog=catalog, discover_harness_fn=lambda kind: calls.append(kind) or [])
    assert calls == ["pi"]
    assert [str(option.value) for option in app.catalog.models("pi", mode="herdr")] == ["existing"]

    empty_cfg = HerdrMasterConfig()
    empty_cfg.models.available = AvailableModels(herdr={"pi": []})
    empty_app = SetupTuiApp(
        catalog=catalog,
        cfg=empty_cfg,
        discover_harness_fn=lambda _kind: [ChoiceOption("fresh", "fresh")],
    )
    assert empty_app.cfg.models.available.herdr["pi"] == []
    assert {str(option.value) for option in empty_app.catalog.models("pi", mode="herdr")} == {
        "existing", "fresh"
    }

    no_probe = SetupTuiApp(catalog=catalog)
    assert no_probe._lazy_discovery_enabled is False

    def fail(_kind: str):
        raise FileNotFoundError("pi unavailable")

    # A failed optional probe must not prevent setup startup.
    SetupTuiApp(catalog=catalog, discover_harness_fn=fail)


def _default_plan(**overrides) -> dict:
    """An ergo plan that echoes the product defaults, like an ordinary job would."""
    squad = Squad()
    plan = {
        "workflow": "ergo",
        "target_mode": "herdr",
        "scout": squad.scout.to_slug(),
        "architect": squad.architect.to_slug(),
        "reviewer": squad.reviewer.to_slug(),
    }
    plan.update(overrides)
    return plan


def _proposal_doc(**overrides) -> dict:
    doc = {"plan": _default_plan()}
    doc.update(overrides)
    return doc


def _invoke_proposal(document: dict, *extra: str):
    return CliRunner().invoke(
        aihead_app,
        ["catalog", "proposal", "--from-json", "-", "--json", *extra],
        input=json.dumps(document),
    )


def test_catalog_proposal_cli_payload_and_exit_codes(
    isolated_home: Path, tmp_path: Path, monkeypatch
) -> None:
    # Discovery walks up from cwd: keep it out of the host repo's ~/.herdr-master.toml.
    monkeypatch.chdir(tmp_path)
    # Ordinary work: defaults are pre-selected and the payload carries the contract keys.
    res = _invoke_proposal(_proposal_doc())
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["workflow"] == "ergo"
    assert payload["workflow_source"] == "product_default"
    assert {role["source"] for role in payload["roles"]} == {"product_default"}
    assert payload["workers"]["mode"] == "balanced"
    assert payload["deviations"] == []
    assert payload["gating"]["valid"] is True

    # An override without a reason is invalid: exit 1 and the error names the field.
    doc = _proposal_doc()
    doc["plan"]["architect"] = "pi:openai/gpt-6.1-terra:medium"
    res = _invoke_proposal(doc)
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["gating"]["valid"] is False
    assert any("architect" in err for err in payload["gating"]["errors"])
    assert "architect" in res.stderr

    # The same override with a reason is accepted and reported.
    doc["reasons"] = {"architect": "cheap well-scoped refactor, Tier 2 meets the floor"}
    res = _invoke_proposal(doc)
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["gating"]["valid"] is True
    arch = next(dev for dev in payload["deviations"] if dev["field"] == "architect")
    assert arch["reason"] == "cheap well-scoped refactor, Tier 2 meets the floor"

    # A reason never unlocks an effort above the balanced ceiling.
    doc["plan"]["architect"] = "pi:openai/gpt-6.1-sol:max"
    res = _invoke_proposal(doc)
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["gating"]["valid"] is False
    assert any("architect" in err for err in payload["gating"]["errors"])

    # Human-readable mode summarizes without JSON.
    res = CliRunner().invoke(
        aihead_app,
        ["catalog", "proposal", "--from-json", "-"],
        input=json.dumps(_proposal_doc()),
    )
    assert res.exit_code == 0, res.output
    assert "workflow=ergo" in res.stdout
    assert "status=valid" in res.stdout


def test_catalog_proposal_accepts_a_bare_routing_plan(
    isolated_home: Path, tmp_path: Path, monkeypatch
) -> None:
    # Discovery walks up from cwd: keep it out of the host repo's ~/.herdr-master.toml.
    monkeypatch.chdir(tmp_path)
    res = _invoke_proposal(_default_plan())
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["workflow"] == "ergo"


def test_catalog_proposal_human_output_escapes_control_characters(
    isolated_home: Path, tmp_path: Path, monkeypatch
) -> None:
    """Untrusted plan values must not reach the terminal as raw control bytes."""
    monkeypatch.chdir(tmp_path)
    doc = {
        "plan": {
            "workflow": "direct",
            "target_mode": "herdr",
            "direct_binding": "agy:gemini-4-neon-medium\x1b[31mred",
        },
        "trivial": True,
        "reasons": {"workflow": "one mechanical edit\x07\x1b]0;pwned\x07"},
    }

    human = CliRunner().invoke(
        aihead_app, ["catalog", "proposal", "--from-json", "-"], input=json.dumps(doc)
    )
    assert "\x1b" not in human.stdout
    assert "\x07" not in human.output
    assert "\\x1b" in human.stdout  # the visible escaped form is still shown
    assert "\\x07" in human.stdout

    machine = _invoke_proposal(doc)
    payload = json.loads(machine.stdout)
    workflow = next(dev for dev in payload["deviations"] if dev["field"] == "workflow")
    assert workflow["reason"] == "one mechanical edit\x07\x1b]0;pwned\x07"
    # The model id is either reported or rejected, and JSON keeps its real bytes.
    seen = [row["model"] for row in payload["roles"]] + payload["gating"]["errors"]
    assert any("\x1b[31mred" in str(value) for value in seen)


def test_aihead_skill_text_names_the_proposal_protocol() -> None:
    text = load_skill_body("aihead")
    assert "aihead catalog proposal" in text
    assert "proposal → (accept / change) → run" in text
    # Trivial work has a single-agent route that skips the workflow skills.
    assert "single-agent route" in text
    assert "no skill" in text


def test_aihead_and_herdr_master_restrict_user_tabs_to_questions_plans_and_summaries() -> None:
    from herdr_master.pipeline.ai_head import build_interactive_ai_head_prompt

    aihead_skill = load_skill_body("aihead")
    master_skill = load_skill_body("herdr-master")
    interactive_prompt = build_interactive_ai_head_prompt()

    for doc in (aihead_skill, master_skill, interactive_prompt):
        assert "Q: <short>" in doc
        assert "Plan: <short>" in doc
        assert "Update: <short>" in doc
        assert "intermediate progress" in doc.lower()
        assert "coders" in doc.lower()
        assert "Plan/Update/Info" not in doc
        assert "Plan:/Update:/Info:" not in doc
        assert "Info: <short>" not in doc
        assert "essential-info" not in doc


@pytest.mark.parametrize("entrypoint", ["app", "aihead_app"])
def test_persona_registration_and_configuration(monkeypatch, tmp_path, entrypoint):
    from herdr_master.cli import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    root = getattr(main, entrypoint)
    assert runner.invoke(root, ["persona", "--help"]).exit_code == 0
    result = runner.invoke(root, ["persona", "config", "human-architect", "--mode", "oneshot", "--model-source", "explicit", "--harness", "pi", "--model", "provider/model", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["launch_spec"]["mode"] == "oneshot"
    result = runner.invoke(root, ["persona", "config", "human-architect", "--mode", "subagent", "--model-source", "inherit", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["launch_spec"]["model"] is None


@pytest.mark.parametrize("status,child,code", [("completed", 0, 0), ("failed", 7, 7), ("failed", -9, 137), ("timeout", None, 124), ("unavailable", None, 127)])
def test_persona_run_exit_and_streams(monkeypatch, tmp_path, status, child, code):
    from herdr_master.cli import persona
    from herdr_master.core.models import PersonaLaunchSpec

    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="provider/model")
    monkeypatch.setattr(persona, "get_persona_launch", lambda _: {"launch_spec": spec, "launch_error": None})
    runner_mock = AsyncMock(return_value={"status": status, "exit_code": child, "stdout": "out", "stderr": "err"})
    monkeypatch.setattr(persona, "run_persona_oneshot", runner_mock)
    runner = CliRunner()
    args = ["persona", "run", "human-architect", "--task", "review", "--cwd", str(tmp_path)]
    result = runner.invoke(aihead_app, args)
    assert result.exit_code == code, result.output
    assert result.stdout == "out"
    assert result.stderr == "err"
    result = runner.invoke(aihead_app, args + ["--json"])
    assert result.exit_code == code
    assert json.loads(result.stdout)["status"] == status
    assert result.stderr == ""


def test_persona_native_descriptor_only(monkeypatch, tmp_path):
    from herdr_master.cli import persona

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(persona, "resolve_persona_launch", lambda *a, **k: {"kind": "pi"})
    run = AsyncMock()
    monkeypatch.setattr(persona, "run_persona_oneshot", run)
    args = ["persona", "run", "human-architect", "--task", "check", "--prepare-native", "--parent-harness", "pi", "--parent-model", "provider/model", "--json"]
    result = CliRunner().invoke(aihead_app, args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "native_required"
    assert payload["descriptor"] == {"kind": "pi"}
    assert "check" in payload["task"]
    run.assert_not_awaited()


@pytest.mark.parametrize("skill", ["aihead", "ergo", "herdr-master"])
def test_persona_route_in_composed_skills(skill):
    text = render_skill_for_harness(skill, "pi")
    assert "aihead persona config human-architect --json" in text
    assert "aihead persona run human-architect" in text
    assert "--prepare-native" in text


def test_persona_config_validates_explicit_saves_against_project_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.chdir(project)
    runner = CliRunner()
    launch_file = tmp_path / ".herdr-master" / "persona" / "human-architect.launch.json"

    # Unsupported oneshot route rejected with exit 2 and nothing persisted
    res = runner.invoke(
        aihead_app,
        [
            "persona", "config", "human-architect",
            "--mode", "oneshot", "--model-source", "explicit",
            "--harness", "gemini", "--model", "gemini-2.5-pro", "--json",
        ],
    )
    assert res.exit_code == 2
    assert json.loads(res.stdout)["code"] == "persona_route_unavailable"
    assert not launch_file.exists()

    # Policy-blocked harness rejected with exit 2 and nothing persisted
    cfg = HerdrMasterConfig()
    cfg.models.harnesses["pi"] = False
    save_project_config(cfg, project / ".herdr-master.toml")
    res = runner.invoke(
        aihead_app,
        [
            "persona", "config", "human-architect",
            "--mode", "oneshot", "--model-source", "explicit",
            "--harness", "pi", "--model", "provider/model", "--json",
        ],
    )
    assert res.exit_code == 2
    assert "disabled" in json.loads(res.stdout)["error"].lower()
    assert not launch_file.exists()

    # Explicit subagent save validates native adapter rules
    cfg = HerdrMasterConfig()
    save_project_config(cfg, project / ".herdr-master.toml")
    res = runner.invoke(
        aihead_app,
        [
            "persona", "config", "human-architect",
            "--mode", "subagent", "--model-source", "explicit",
            "--harness", "gemini", "--model", "m", "--json",
        ],
    )
    assert res.exit_code == 2
    assert "native reviewer adapter" in json.loads(res.stdout)["error"].lower()
    res = runner.invoke(
        aihead_app,
        [
            "persona", "config", "human-architect",
            "--mode", "subagent", "--model-source", "explicit",
            "--harness", "agy", "--model", "gemini-3.8-flash-medium", "--json",
        ],
    )
    assert res.exit_code == 2
    assert not launch_file.exists()
    res = runner.invoke(
        aihead_app,
        [
            "persona", "config", "human-architect",
            "--mode", "subagent", "--model-source", "explicit",
            "--harness", "pi", "--model", "provider/model", "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["launch_spec"]["model"] == "provider/model"


def test_persona_run_task_file_reads_at_most_65537_bytes(monkeypatch, tmp_path):
    from herdr_master.cli import persona
    from herdr_master.core.persona import PersonaLaunchError

    monkeypatch.setenv("HOME", str(tmp_path))
    oversized = tmp_path / "big.txt"
    oversized.write_bytes(b"a" * 70000)
    runner = CliRunner()
    res = runner.invoke(
        aihead_app,
        ["persona", "run", "human-architect", "--task-file", str(oversized), "--cwd", str(tmp_path), "--json"],
    )
    assert res.exit_code == 2
    assert "64 KiB" in json.loads(res.stdout)["error"]

    read_sizes: list[int | None] = []

    class _BoundedBuffer:
        def read(self, n: int = -1) -> bytes:
            read_sizes.append(n)
            return b"b" * (n if n >= 0 else 70000)

    class _FakeStdin:
        buffer = _BoundedBuffer()

    monkeypatch.setattr(persona.sys, "stdin", _FakeStdin())
    with pytest.raises(PersonaLaunchError, match="64 KiB"):
        persona._read_task_file("-")
    assert read_sizes == [65537]

    res = runner.invoke(
        aihead_app,
        ["persona", "run", "human-architect", "--task-file", "-", "--cwd", str(tmp_path), "--json"],
        input=b"b" * 70000,
    )
    assert res.exit_code == 2
    assert "64 KiB" in json.loads(res.stdout)["error"]


def test_persona_native_reuses_shared_composer(monkeypatch, tmp_path):
    from herdr_master.cli import persona

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(persona, "resolve_persona_launch", lambda *a, **k: {"kind": "pi"})
    monkeypatch.setattr(persona, "compose_persona_request", lambda pid, task: f"SHARED:{pid}:{task}")
    args = [
        "persona", "run", "human-architect", "--task", "check",
        "--prepare-native", "--parent-harness", "pi", "--parent-model", "provider/model", "--json",
    ]
    res = CliRunner().invoke(aihead_app, args)
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["task"] == "SHARED:human-architect:check"
