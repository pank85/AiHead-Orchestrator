"""Unit tests for per-run HERDR_AIHEAD_RUN_CONFIG enforcement.

Covers triage, squad, proposal, and CLI catalog commands.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import pytest
from typer.testing import CliRunner

from herdr_master.cli.catalog import catalog_app
from herdr_master.cli.setup_catalog import discover_model_catalog
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import CatalogError
from herdr_master.core.config import HerdrMasterConfig, save_project_config
from herdr_master.core.model_ratings import ModelRating
from herdr_master.core.models import Squad
from herdr_master.core.run_config import RUN_CONFIG_ENV
from herdr_master.pipeline.proposal import ProposalRequest, build_proposal
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import (
    RoutingPlan,
    TriageScoutReport,
    _rated_models_map,
    build_router_prompt,
    run_triage,
    select_triage_models,
    validate_route,
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolate_cwd_and_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ancestor config discovery isolated from host ~/.herdr-master.toml."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(RUN_CONFIG_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


def _rating(worker_tier: int = 2, family: str = "openai") -> ModelRating:
    return ModelRating(
        intelligence=90,
        coding=90,
        agentic=88,
        speed=80,
        cost_efficiency=80,
        context_handling=85,
        family=family,
        worker_tier=worker_tier,
    )


def _ergo_plan(**overrides) -> RoutingPlan:
    squad = Squad()
    data = {
        "workflow": "ergo",
        "confidence": "high",
        "rationale": "Standard multi-file feature.",
        "target_mode": "herdr",
        "worker_mode": "balanced",
        "scout": squad.scout.to_slug(),
        "architect": squad.architect.to_slug(),
        "reviewer": squad.reviewer.to_slug(),
    }
    data.update(overrides)
    return RoutingPlan.model_validate(data)


def test_select_triage_models_respects_disabled_harnesses_native_and_headless() -> None:
    catalog = discover_model_catalog(HerdrMasterConfig(), probe_live=False)

    with pytest.raises(CatalogError, match="disabled"):
        select_triage_models(
            "claude",
            catalog=catalog,
            disabled_harnesses={"claude"},
        )

    # Headless fallback ("kilo") with agy, claude, opencode disabled must pick pi
    ratings = {"pi": {"openai-codex/gpt-6.1-sol": _rating(2, "openai")}}
    sel = select_triage_models(
        "kilo",
        ratings=ratings,
        catalog=catalog,
        disabled_harnesses={"agy", "claude", "opencode"},
    )
    assert sel.adapter == "headless_cli"
    assert sel.scout_binding.startswith("pi:")
    assert sel.router_binding.startswith("pi:")

    # Disabling all headless fallback harnesses raises CatalogError
    with pytest.raises(CatalogError, match="headless"):
        select_triage_models(
            "kilo",
            catalog=catalog,
            disabled_harnesses={"agy", "pi", "claude", "opencode"},
        )


def test_rated_models_map_excludes_disabled_harnesses() -> None:
    catalog = discover_model_catalog(HerdrMasterConfig(), probe_live=False)
    models_map = _rated_models_map(
        available=None,
        ratings=None,
        catalog=catalog,
        backend="herdr",
        disabled_harnesses={"claude", "agy"},
    )
    assert "claude" not in models_map
    assert "agy" not in models_map
    assert "opencode" in models_map


def test_build_router_prompt_restricts_allowed_skills() -> None:
    prompt = build_router_prompt(
        "Fix typo in README",
        TriageScoutReport(),
        "opencode/gpt-5",
        allowed_skills=["direct", "ergo"],
    )
    assert "allowed_workflows (per-run): direct, ergo" in prompt
    assert '"workflow": "direct" | "ergo"' in prompt
    assert "- direct:" in prompt
    assert "- ergo:" in prompt
    assert "- council:" not in prompt
    assert "- orchestration:" not in prompt


def test_validate_route_enforces_allowed_skills_and_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _ergo_plan()
    rejected = validate_route(plan, allowed_skills=["direct", "council"])
    assert not rejected.valid
    assert any("ergo" in err and "allowed: council, direct" in err for err in rejected.errors)

    accepted = validate_route(plan, allowed_skills=["ergo", "direct"])
    assert accepted.valid

    # needs_user clarifying question is still valid even if workflow isn't in allowed_skills
    clarify = RoutingPlan(
        workflow="ergo",
        needs_user=True,
        question="Which database engine?",
        rationale="Ambiguous.",
    )
    assert validate_route(clarify, allowed_skills=["direct"]).valid

    # Falls back to HERDR_AIHEAD_RUN_CONFIG when allowed_skills is None
    monkeypatch.setenv(RUN_CONFIG_ENV, json.dumps({"skills": ["direct"]}))
    env_rejected = validate_route(plan)
    assert not env_rejected.valid
    assert any("not permitted by the active per-run skills" in err for err in env_rejected.errors)


def test_run_triage_enforces_per_run_skills_harnesses_and_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = HerdrMasterConfig()
    cfg.ai_head.binding = Squad().architect
    cfg.models.ratings = {
        "pi": {"openai/gpt-6.1-sol": _rating(2, "openai")},
    }
    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(cfg, cfg_path)

    run_cfg = {
        "skills": ["direct"],
        "harnesses": {"claude": False, "opencode": False},
        "models": {"pi": ["openai/gpt-6.1-sol"]},
    }
    monkeypatch.setenv(RUN_CONFIG_ENV, json.dumps(run_cfg))

    seen_prompts: list[str] = []
    call_count = 0

    def fake_runner(binding: str, effort: Optional[str], prompt: str, cwd: str) -> str:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return TriageScoutReport(summary="Simple single-file fix").model_dump_json()
        seen_prompts.append(prompt)
        if call_count == 2:
            # First Stage-2 attempt picks disallowed workflow 'ergo'
            return _ergo_plan().model_dump_json()
        # Retry switches to allowed 'direct' on allowed pi model
        return RoutingPlan(
            workflow="direct",
            confidence="high",
            rationale="Allowed direct route.",
            target_mode="herdr",
            worker_mode="balanced",
            direct_binding="pi:openai/gpt-6.1-sol:medium",
        ).model_dump_json()

    result = run_triage(
        "Fix a typo",
        cwd=tmp_path,
        project_path=cfg_path,
        host_harness="pi",
        dry_run=True,
        runner_fn=fake_runner,
    )
    assert result.ok is True
    assert result.retries_used == 1
    assert result.routing_plan is not None
    assert result.routing_plan.workflow == "direct"
    assert len(seen_prompts) == 2
    assert "allowed_workflows (per-run): direct" in seen_prompts[0]
    assert "claude:" not in seen_prompts[0]
    assert "opencode:" not in seen_prompts[0]
    assert "not permitted by the active per-run skills" in seen_prompts[1]


def test_resolve_squad_applies_run_config_without_project_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure no .herdr-master.toml exists anywhere in tmp_path
    assert not (tmp_path / ".herdr-master.toml").exists()

    monkeypatch.setenv(
        RUN_CONFIG_ENV,
        json.dumps(
            {
                "harnesses": {"claude": False, "pi": False},
                "models": {"opencode": ["openai/gpt-5.4"]},
            }
        ),
    )
    resolved = resolve_squad(None, mode="herdr")
    # With claude and pi disabled and opencode restricted to openai/gpt-5.4,
    # dynamic roles & coder pool must not use claude or pi.
    assert resolved.squad.scout.kind.value != "claude"
    assert resolved.squad.architect.kind.value != "claude"
    assert resolved.squad.reviewer.kind.value != "claude"
    for worker in resolved.squad.worker_pool:
        assert worker.kind.value not in {"claude", "pi"}


def test_build_proposal_enforces_allowed_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    req = ProposalRequest(plan=_ergo_plan())
    res = build_proposal(req, allowed_skills=["direct"])
    assert res["gating"]["valid"] is False
    assert any("ergo" in err for err in res["gating"]["errors"])

    monkeypatch.setenv(RUN_CONFIG_ENV, json.dumps({"skills": ["council"]}))
    env_res = build_proposal(req)
    assert env_res["gating"]["valid"] is False
    assert any("ergo" in err for err in env_res["gating"]["errors"])

    ok_res = build_proposal(req, allowed_skills=["ergo", "direct"])
    assert ok_res["gating"]["valid"] is True


def test_cli_catalog_commands_enforce_per_run_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"], "claude": ["claude-sonnet-4-6"]}
    )
    cfg.models.ratings = {
        "pi": {"openai/gpt-6.1-sol": _rating(2, "openai")},
        "claude": {"claude-sonnet-4-6": _rating(2, "anthropic")},
    }
    cfg_path = tmp_path / ".herdr-master.toml"
    save_project_config(cfg, cfg_path)
    before_bytes = cfg_path.read_bytes()

    run_cfg = {
        "skills": ["direct"],
        "harnesses": {"claude": False},
        "models": {"pi": ["openai/gpt-6.1-sol"]},
    }
    monkeypatch.setenv(RUN_CONFIG_ENV, json.dumps(run_cfg))

    # 1. `available` without --project still reflects active run config
    avail_no_proj = runner.invoke(catalog_app, ["available", "--json"])
    assert avail_no_proj.exit_code == 0, avail_no_proj.output
    avail_data = json.loads(avail_no_proj.output)
    assert "claude" in avail_data["disabled_harnesses"]
    assert "claude" not in avail_data["modes"]["herdr"]
    assert avail_data["modes"]["herdr"]["pi"]["enabled"] == ["openai/gpt-6.1-sol"]

    # 2. `triage-models` respects disabled harnesses
    triage_res = runner.invoke(
        catalog_app,
        ["triage-models", "--harness", "claude", "--project", str(cfg_path), "--json"],
    )
    assert triage_res.exit_code != 0

    triage_ok = runner.invoke(
        catalog_app,
        ["triage-models", "--harness", "pi", "--project", str(cfg_path), "--json"],
    )
    assert triage_ok.exit_code == 0, triage_ok.output
    triage_data = json.loads(triage_ok.output)
    assert triage_data["scout_binding"] == "pi:openai/gpt-6.1-sol"

    # 3. `validate-route` rejects disallowed workflow and allows permitted workflow
    ergo_json = _ergo_plan().model_dump_json()
    val_bad = runner.invoke(
        catalog_app,
        ["validate-route", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=ergo_json,
    )
    assert val_bad.exit_code == 1
    assert json.loads(val_bad.output)["valid"] is False

    direct_json = RoutingPlan(
        workflow="direct",
        confidence="high",
        rationale="Trivial edit.",
        target_mode="core",
        worker_mode="balanced",
        direct_binding="pi:openai/gpt-6.1-sol:medium",
    ).model_dump_json()
    val_ok = runner.invoke(
        catalog_app,
        ["validate-route", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=direct_json,
    )
    assert val_ok.exit_code == 0, val_ok.output
    assert json.loads(val_ok.output)["valid"] is True

    # 4. `proposal` rejects disallowed workflow and accepts permitted workflow
    prop_bad = runner.invoke(
        catalog_app,
        ["proposal", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=ergo_json,
    )
    assert prop_bad.exit_code == 1
    assert json.loads(prop_bad.stdout)["gating"]["valid"] is False

    prop_req_ok = json.dumps(
        {
            "plan": json.loads(direct_json),
            "trivial": True,
            "reasons": {"workflow": "One-line typo fix"},
        }
    )
    prop_ok = runner.invoke(
        catalog_app,
        ["proposal", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=prop_req_ok,
    )
    assert prop_ok.exit_code == 0, prop_ok.output
    assert json.loads(prop_ok.output)["gating"]["valid"] is True

    # .herdr-master.toml was never mutated by any read/validate/proposal command
    assert cfg_path.read_bytes() == before_bytes

    # 5. `rate` uses apply_run_config=False (succeeds for disabled harness, persists only rating)
    rate_res = runner.invoke(
        catalog_app,
        [
            "rate",
            "--binding",
            "claude:claude-sonnet-4-6",
            "--intelligence",
            "92",
            "--project",
            str(cfg_path),
            "--json",
        ],
    )
    assert rate_res.exit_code == 0, rate_res.output
    rate_data = json.loads(rate_res.output)
    assert rate_data["rating"]["intelligence"] == 92
    saved_text = cfg_path.read_text("utf-8")
    assert "HERDR_AIHEAD_RUN_CONFIG" not in saved_text
    assert "skills" not in saved_text
