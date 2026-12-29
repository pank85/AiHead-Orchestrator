"""Hermetic unit tests for Core-aware triage, route validation, and squad resolution."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import CatalogError, get_harness, supported_harnesses
from herdr_master.core.config import ErgoConfig, HerdrMasterConfig, save_project_config
from herdr_master.core.model_ratings import ModelRating, effective_worker_tier
from herdr_master.core.models import EffortLevel, HarnessBinding, HarnessKind, Squad
from herdr_master.pipeline.squad import (
    build_dynamic_coder_pool,
    describe_agent,
    resolve_squad,
    select_dynamic_roles,
)
from herdr_master.pipeline.triage import (
    RoutingPlan,
    TriageScoutReport,
    _rated_models_map,
    build_router_prompt,
    validate_route,
)


def _rating(
    *,
    intelligence: int,
    coding: int,
    agentic: int,
    speed: int = 75,
    cost_efficiency: int = 75,
    context_handling: int = 80,
    family: str = "openai",
    worker_tier: int | None = None,
    worker_tier_override: bool = False,
    recommended_roles: list[str] | None = None,
) -> ModelRating:
    return ModelRating(
        intelligence=intelligence,
        coding=coding,
        agentic=agentic,
        speed=speed,
        cost_efficiency=cost_efficiency,
        context_handling=context_handling,
        family=family,
        worker_tier=worker_tier,
        worker_tier_override=worker_tier_override,
        recommended_roles=recommended_roles or [],
    )


def _default_sources() -> dict[str, str]:
    return {
        "scout": "product_default",
        "architect": "product_default",
        "reviewer": "product_default",
        "workers": "product_default",
    }


def _standard_available_and_ratings() -> tuple[AvailableModels, dict[str, dict[str, ModelRating]]]:
    available = AvailableModels(
        herdr={
            "pi": ["openai/gpt-6-luna", "openai/gpt-6.1-terra", "openai/gpt-6.1-sol"],
            "agy": ["gemini-4-hydrogen-low", "gemini-4-neon-medium", "claude-opus-5-5-high"],
            "claude": ["claude-sonnet-5-5"],
            "codex": ["gpt-6.1-codex"],
        },
        native={
            "agy": ["flash_lite", "flash", "pro"],
            "claude": ["claude-sonnet-5-5"],
        },
    )
    ratings = {
        "pi": {
            "openai/gpt-6-luna": _rating(
                intelligence=76, coding=78, agentic=75, speed=92, cost_efficiency=90,
                family="openai", worker_tier=1,
            ),
            "openai/gpt-6.1-terra": _rating(
                intelligence=86, coding=88, agentic=85, speed=78, cost_efficiency=82,
                family="openai", worker_tier=2,
            ),
            "openai/gpt-6.1-sol": _rating(
                intelligence=94, coding=95, agentic=93, speed=65, cost_efficiency=55,
                family="openai", worker_tier=3,
            ),
        },
        "agy": {
            "gemini-4-hydrogen-low": _rating(
                intelligence=75, coding=76, agentic=74, speed=94, cost_efficiency=92,
                family="google", worker_tier=1,
            ),
            "gemini-4-neon-medium": _rating(
                intelligence=88, coding=86, agentic=85, speed=80, cost_efficiency=84,
                family="google", worker_tier=2,
            ),
            "claude-opus-5-5-high": _rating(
                intelligence=94, coding=94, agentic=93, speed=62, cost_efficiency=54,
                family="anthropic", worker_tier=3,
            ),
            "flash_lite": _rating(
                intelligence=74, coding=75, agentic=72, speed=96, cost_efficiency=95,
                family="google", worker_tier=1,
            ),
            "flash": _rating(
                intelligence=82, coding=84, agentic=82, speed=88, cost_efficiency=86,
                family="google", worker_tier=2,
            ),
            "pro": _rating(
                intelligence=91, coding=90, agentic=89, speed=72, cost_efficiency=68,
                family="google", worker_tier=3,
            ),
        },
        "claude": {
            "claude-sonnet-5-5": _rating(
                intelligence=89, coding=90, agentic=88, speed=76, cost_efficiency=74,
                family="anthropic", worker_tier=2,
            ),
        },
        "codex": {
            "gpt-6.1-codex": _rating(
                intelligence=88, coding=90, agentic=86, speed=75, cost_efficiency=72,
                family="openai", worker_tier=2,
            ),
        },
    }
    return available, ratings


def test_routing_plan_accepts_core_target_mode() -> None:
    plan = RoutingPlan(
        workflow="ergo",
        target_mode="core",
        scout="agy:gemini-4-hydrogen-low",
        architect="pi:openai/gpt-6.1-sol",
        reviewer="agy:claude-opus-5-5-high",
    )
    assert plan.target_mode == "core"


def test_validate_route_core_allows_all_five_workflows() -> None:
    available, ratings = _standard_available_and_ratings()
    available.native["pi"] = ["openai/gpt-6-luna", "openai/gpt-6.1-terra"]

    direct_plan = RoutingPlan(
        workflow="direct",
        target_mode="core",
        direct_binding="pi:openai/gpt-6.1-terra:medium",
        direct_reviewer="pi:openai/gpt-6.1-sol:medium",
    )
    assert (
        validate_route(direct_plan, available=available, ratings=ratings, backend="core").valid
        is True
    )

    orch_plan = RoutingPlan(
        workflow="orchestration",
        target_mode="native",
        target_harness="pi",
        scout="pi:openai/gpt-6-luna:low",
        architect="pi:openai/gpt-6.1-terra:medium",
        reviewer="pi:openai/gpt-6.1-terra:medium",
    )
    assert (
        validate_route(orch_plan, available=available, ratings=ratings, backend="core").valid
        is True
    )

    ergo_plan = RoutingPlan(
        workflow="ergo",
        target_mode="core",
        coordinator="agy:gemini-4-hydrogen-low:low",
        scout="agy:gemini-4-hydrogen-low:low",
        architect="pi:openai/gpt-6.1-sol:medium",
        reviewer="agy:claude-opus-5-5-high:medium",
    )
    assert (
        validate_route(ergo_plan, available=available, ratings=ratings, backend="core").valid
        is True
    )

    council_plan = RoutingPlan(
        workflow="council",
        target_mode="core",
        coordinator="agy:gemini-4-neon-medium:medium",
        scout="pi:openai/gpt-6-luna:low",
        council_members=["pi:openai/gpt-6.1-sol:medium", "agy:gemini-4-neon-medium:medium"],
    )
    council_res = validate_route(council_plan, available=available, ratings=ratings, backend="core")
    assert council_res.valid is True
    assert not council_res.advisories

    # Strict effort certification: prompt-only, flagless, native agy, and omitted effort
    # fail closed.
    uncertified = [
        RoutingPlan(
            workflow="direct", target_mode="core", direct_binding="claude:claude-sonnet-5-5"
        ),
        RoutingPlan(
            workflow="direct", target_mode="core", direct_binding="codex:gpt-6.1-codex"
        ),
        RoutingPlan(
            workflow="direct", target_mode="core", direct_binding="pi:openai/gpt-6.1-terra"
        ),
        RoutingPlan(
            workflow="orchestration",
            target_mode="native",
            target_harness="agy",
            scout="flash_lite",
            architect="pro",
            reviewer="flash",
        ),
    ]
    for plan in uncertified:
        assert (
            validate_route(plan, available=available, ratings=ratings, backend="core").valid
            is False
        )


def test_validate_route_core_rejects_non_native_orchestration_disabled_tier1_and_non_core() -> None:
    available, ratings = _standard_available_and_ratings()

    # Non-native harness rejected for orchestration on Core
    bad_orch = RoutingPlan(
        workflow="orchestration",
        target_mode="native",
        target_harness="codex",
        scout="gpt-6.1-codex",
        architect="gpt-6.1-codex",
        reviewer="gpt-6.1-codex",
    )
    res_orch = validate_route(bad_orch, available=available, ratings=ratings, backend="core")
    assert res_orch.valid is False
    assert any("does not support native /orchestration" in err for err in res_orch.errors)

    # Disabled harness rejected on Core (both ergo and orchestration)
    ergo_plan = RoutingPlan(
        workflow="ergo",
        target_mode="core",
        scout="agy:gemini-4-hydrogen-low",
        architect="pi:openai/gpt-6.1-sol",
        reviewer="claude:claude-sonnet-5-5",
    )
    res_disabled = validate_route(
        ergo_plan, available=available, ratings=ratings, backend="core", disabled_harnesses={"pi"}
    )
    assert res_disabled.valid is False
    assert any("disabled" in err for err in res_disabled.errors)

    orch_plan = RoutingPlan(
        workflow="orchestration",
        target_mode="native",
        target_harness="agy",
        scout="flash_lite",
        architect="pro",
        reviewer="flash",
    )
    res_orch_disabled = validate_route(
        orch_plan, available=available, ratings=ratings, backend="core", disabled_harnesses={"agy"}
    )
    assert res_orch_disabled.valid is False
    assert any("disabled" in err for err in res_orch_disabled.errors)

    # Tier 1 Architect still rejected on Core
    tier1_arch = RoutingPlan(
        workflow="ergo",
        target_mode="core",
        scout="agy:gemini-4-hydrogen-low",
        architect="pi:openai/gpt-6-luna",
        reviewer="claude:claude-sonnet-5-5",
    )
    res_tier1 = validate_route(tier1_arch, available=available, ratings=ratings, backend="core")
    assert res_tier1.valid is False
    assert any("Architect must be Tier 2 or Tier 3" in err for err in res_tier1.errors)

    # Non-Core harness rejected when supports_core is False
    real_spec = get_harness("codex")
    fake_non_core = type(real_spec)(**{**real_spec.__dict__, "supports_core": False, "core": None})
    with patch("herdr_master.pipeline.triage.get_harness", return_value=fake_non_core):
        res_non_core = validate_route(
            RoutingPlan(workflow="direct", target_mode="core", direct_binding="codex:gpt-6.1-codex"),
            available=available,
            ratings=ratings,
            backend="core",
        )
    assert res_non_core.valid is False
    assert any("not supported in Core mode" in err for err in res_non_core.errors)


def test_validate_route_core_allowlist_precedence_preserves_explicit_empty() -> None:
    _, ratings = _standard_available_and_ratings()

    # Core allowlist takes precedence over herdr allowlist
    avail_core = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"]},
        core={"pi": ["openai/gpt-6.1-terra"]},
    )
    herdr_only_plan = RoutingPlan(
        workflow="direct",
        target_mode="core",
        direct_binding="pi:openai/gpt-6.1-sol:medium",
    )
    res_rejected = validate_route(herdr_only_plan, available=avail_core, ratings=ratings, backend="core")
    assert res_rejected.valid is False
    assert any("[models.available.core.pi]" in err for err in res_rejected.errors)

    core_allowed_plan = RoutingPlan(
        workflow="direct",
        target_mode="core",
        direct_binding="pi:openai/gpt-6.1-terra:medium",
    )
    assert validate_route(core_allowed_plan, available=avail_core, ratings=ratings, backend="core").valid is True

    # Explicit empty list in available.core must NOT fall back to available.herdr
    avail_empty_core = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"]},
        core={"pi": []},
    )
    res_empty = validate_route(herdr_only_plan, available=avail_empty_core, ratings=ratings, backend="core")
    assert res_empty.valid is False
    assert any("[models.available.core.pi]" in err for err in res_empty.errors)

    # When available.core is None, falls back to available.herdr
    avail_herdr_fallback = AvailableModels(herdr={"pi": ["openai/gpt-6.1-sol"]}, core=None)
    assert (
        validate_route(herdr_only_plan, available=avail_herdr_fallback, ratings=ratings, backend="core").valid
        is True
    )


def test_router_prompt_and_rated_models_map_are_core_aware() -> None:
    prompt = build_router_prompt(
        "Implement feature X",
        TriageScoutReport(summary="medium change"),
        "table",
        routing_profile="balanced",
        backend="core",
    )
    assert "do NOT choose ergo/council" not in prompt
    assert "Core-supported harnesses:" in prompt
    assert '"target_mode": "herdr" | "native" | "core"' in prompt
    for harness in supported_harnesses(mode="core"):
        assert harness in prompt

    class _StubCatalog:
        def models(self, harness: str, *, mode: str = "herdr"):
            return []

    avail_core = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"]},
        core={"pi": ["openai/gpt-6.1-terra"], "agy": []},
        native={"agy": []},
    )
    core_map = _rated_models_map(avail_core, {}, _StubCatalog(), backend="core")
    assert core_map["pi"] == ["openai/gpt-6.1-terra"]
    assert "agy" not in core_map

    avail_fallback = AvailableModels(herdr={"pi": ["openai/gpt-6.1-sol"]}, core=None)
    fallback_map = _rated_models_map(avail_fallback, {}, _StubCatalog(), backend="core")
    assert fallback_map["pi"] == ["openai/gpt-6.1-sol"]


def test_core_dynamic_coder_pool_precedence_and_filtering() -> None:
    _, ratings = _standard_available_and_ratings()

    # Core allowlist overrides herdr allowlist
    avail_core = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"]},
        core={"pi": ["openai/gpt-6.1-terra"], "agy": ["gemini-4-hydrogen-low"]},
    )
    pool, source, _ = build_dynamic_coder_pool(
        available=avail_core, ratings=ratings, mode="core", worker_mode="balanced"
    )
    assert source == "available_rated"
    assert {(b.kind.value, b.model) for b in pool} == {
        ("pi", "openai/gpt-6.1-terra"),
        ("agy", "gemini-4-hydrogen-low"),
    }

    # Explicit empty Core allowlist does NOT fall back to herdr or ratings
    avail_empty = AvailableModels(
        herdr={"pi": ["openai/gpt-6.1-sol"]},
        core={"pi": []},
    )
    empty_pool, _, _ = build_dynamic_coder_pool(
        available=avail_empty, ratings=ratings, mode="core", worker_mode="balanced"
    )
    assert empty_pool == []

    # When available.core is None, falls back to available.herdr
    avail_fallback = AvailableModels(herdr={"pi": ["openai/gpt-6.1-terra"]}, core=None)
    fb_pool, fb_source, _ = build_dynamic_coder_pool(
        available=avail_fallback, ratings=ratings, mode="core", worker_mode="balanced"
    )
    assert fb_source == "available_rated"
    assert [(b.kind.value, b.model) for b in fb_pool] == [("pi", "openai/gpt-6.1-terra")]

    # Disabled harnesses and non-Core harnesses are excluded
    filtered_pool, _, _ = build_dynamic_coder_pool(
        available=avail_core,
        ratings=ratings,
        mode="core",
        worker_mode="balanced",
        disabled_harnesses={"pi"},
    )
    assert all(b.kind.value != "pi" for b in filtered_pool)


def test_core_select_dynamic_roles_preserves_frugal_capability_gate() -> None:
    # 1. Weak Tier 2 models without registry Architect evidence MUST fail in Core frugal mode
    weak_avail = AvailableModels(core={"pi": ["openai/gpt-6-weak-a", "openai/gpt-6-weak-b"]})
    weak_ratings = {
        "pi": {
            "openai/gpt-6-weak-a": _rating(intelligence=84, coding=86, agentic=84, worker_tier=2),
            "openai/gpt-6-weak-b": _rating(intelligence=82, coding=83, agentic=82, worker_tier=2),
        }
    }
    with pytest.raises(CatalogError, match="registry Architect criterion"):
        select_dynamic_roles(
            Squad(),
            _default_sources(),
            available=weak_avail,
            ratings=weak_ratings,
            mode="core",
            worker_mode="frugal",
        )

    # 2. Tier 2 model with only catalog fixed-low effort MUST fail in Core frugal mode
    evidenced_avail = AvailableModels(core={"agy": ["gemini-3.8-flash-low"]})
    evidenced_ratings = {
        "agy": {
            "gemini-3.8-flash-low": _rating(
                intelligence=88, coding=88, agentic=86, family="google", worker_tier=2
            )
        }
    }
    with pytest.raises(CatalogError, match="[Aa]rchitect.*[Tt]ier 2"):
        select_dynamic_roles(
            Squad(),
            _default_sources(),
            available=evidenced_avail,
            ratings=evidenced_ratings,
            mode="core",
            worker_mode="frugal",
        )

    # 3. Evidenced Tier 2 model with non-low supported effort succeeds, preferring evidence over cost
    mixed_avail = AvailableModels(
        core={"pi": ["openai/gpt-6-plain", "openai/gpt-6-solid", "openai/gpt-6-value"]}
    )
    mixed_ratings = {
        "pi": {
            "openai/gpt-6-plain": _rating(
                intelligence=40, coding=40, agentic=40, cost_efficiency=100, worker_tier=2
            ),
            "openai/gpt-6-solid": _rating(
                intelligence=90, coding=90, agentic=90, cost_efficiency=50, worker_tier=2
            ),
            "openai/gpt-6-value": _rating(
                intelligence=86, coding=82, agentic=81, cost_efficiency=92, worker_tier=2
            ),
        }
    }
    squad = Squad()
    sources = _default_sources()
    select_dynamic_roles(
        squad,
        sources,
        available=mixed_avail,
        ratings=mixed_ratings,
        mode="core",
        worker_mode="frugal",
    )
    assert sources["architect"] == "dynamic"
    assert squad.architect.model == "openai/gpt-6-value"
    assert squad.architect.effort is not None and squad.architect.effort.value != "low"
    assert effective_worker_tier(mixed_ratings["pi"][squad.architect.model]) == 2


def test_resolve_core_frugal_preserves_explicit_tier_three_architect_pin(
    tmp_path: Path,
) -> None:
    project = tmp_path / "core-frugal"
    project.mkdir()
    cfg = HerdrMasterConfig()
    cfg.ergo = ErgoConfig(worker_mode="frugal")
    cfg.models.available = AvailableModels(
        core={"claude": ["claude-opus"], "pi": ["openai/gpt-6.1-terra"]}
    )
    cfg.models.ratings = {
        "claude": {
            "claude-opus": _rating(
                intelligence=96, coding=96, agentic=95, family="anthropic", worker_tier=3
            )
        },
        "pi": {
            "openai/gpt-6.1-terra": _rating(
                intelligence=88, coding=88, agentic=86, family="openai", worker_tier=2
            )
        },
    }
    cfg_path = save_project_config(cfg, project / ".herdr-master.toml")

    resolved = resolve_squad(
        cfg_path,
        mode="core",
        worker_mode="balanced",
        overrides={"architect": "claude:claude-opus:high"},
    )

    assert resolved.worker_mode == "balanced"
    assert resolved.sources["architect"] == "override"
    assert resolved.squad.architect.kind == HarnessKind.CLAUDE
    assert resolved.squad.architect.model == "claude-opus"
    assert resolved.squad.architect.effort == EffortLevel.HIGH

    # Without an explicit effort pin the prompt-only Claude model fails closed.
    with pytest.raises(CatalogError, match="claude-opus"):
        resolve_squad(
            cfg_path,
            mode="core",
            worker_mode="balanced",
            overrides={"architect": "claude:claude-opus"},
        )


def test_resolve_squad_core_pinned_pi_litellm_allowlist_keeps_ids_and_unverified(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "pi_litellm_core"
    project_dir.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        core={
            "pi": [
                "litellm/chatgpt-6-luna",
                "litellm/chatgpt-6.2-sol",
                "litellm/chatgpt-6.1-terra",
            ]
        }
    )
    cfg.models.ratings = {
        "pi": {
            "litellm/chatgpt-6-luna": _rating(
                intelligence=78, coding=79, agentic=76, speed=92, cost_efficiency=90, worker_tier=1
            ),
            "litellm/chatgpt-6.2-sol": _rating(
                intelligence=94, coding=95, agentic=93, speed=65, cost_efficiency=55, worker_tier=3
            ),
            "litellm/chatgpt-6.1-terra": _rating(
                intelligence=88, coding=89, agentic=86, speed=76, cost_efficiency=80, worker_tier=2
            ),
        }
    }
    cfg_path = save_project_config(cfg, project_dir / ".herdr-master.toml")

    resolved = resolve_squad(
        cfg_path,
        mode="core",
        worker_mode="balanced",
        overrides={
            "scout": "pi:litellm/chatgpt-6-luna:low",
            "architect": "pi:litellm/chatgpt-6.2-sol:medium",
            "reviewer": "pi:litellm/chatgpt-6.1-terra:medium",
        },
    )

    expected_models = {
        "scout": "litellm/chatgpt-6-luna",
        "architect": "litellm/chatgpt-6.2-sol",
        "reviewer": "litellm/chatgpt-6.1-terra",
    }
    for role, model in expected_models.items():
        assert resolved.sources[role] == "override"
        assert getattr(resolved.squad, role).kind == HarnessKind.PI
        assert getattr(resolved.squad, role).model == model
        assert resolved.roles[role]["model"] == model
        assert resolved.roles[role]["route_verified"] is False


def test_resolve_squad_core_validates_all_roles_and_describes_core_agents(
    isolated_home: Path,
) -> None:
    project_dir = isolated_home / "core_proj"
    project_dir.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        core={
            "pi": ["openai/gpt-6-luna", "openai/gpt-6.1-terra"],
            "claude": ["claude-sonnet-5-5"],
        }
    )
    cfg.models.ratings = {
        "pi": {
            "openai/gpt-6-luna": _rating(
                intelligence=78, coding=79, agentic=76, speed=92, cost_efficiency=90, worker_tier=1
            ),
            "openai/gpt-6.1-terra": _rating(
                intelligence=88, coding=88, agentic=86, speed=76, cost_efficiency=80, worker_tier=2
            ),
        },
        "claude": {
            "claude-sonnet-5-5": _rating(
                intelligence=88, coding=89, agentic=87, speed=75, cost_efficiency=75,
                family="anthropic", worker_tier=2,
            ),
        },
    }
    cfg_path = save_project_config(cfg, project_dir / ".herdr-master.toml")

    resolved = resolve_squad(cfg_path, mode="core", worker_mode="frugal")
    assert resolved.mode == "core"
    assert resolved.roles["architect"]["mode"] == "core"
    assert resolved.roles["architect"]["route_verified"] is False
    assert "prompt_delivery" in resolved.roles["architect"]
    assert "prompt_visibility" in resolved.roles["architect"]

    # Core describe_agent delegates to describe_core_agent (no permission-bypass flags)
    claude_desc = describe_agent(
        HarnessBinding(kind=HarnessKind.CLAUDE, model="claude-sonnet-5-5", effort=EffortLevel.HIGH),
        mode="core",
        role="reviewer",
    )
    assert claude_desc["mode"] == "core"
    assert claude_desc["prompt_delivery"] == "positional_sep"
    assert claude_desc["route_verified"] is False
    assert "--dangerously-skip-permissions" not in claude_desc["argv"]

    with pytest.raises(CatalogError, match="Core watcher descriptors are not supported"):
        describe_agent(
            HarnessBinding(kind=HarnessKind.PI, model="openai/gpt-6-luna"),
            mode="core",
            role="watcher",
        )

    # _finalize validates scout/architect/reviewer (not just worker_pool) with _ensure_core_kind
    with patch(
        "herdr_master.pipeline.squad.supported_harnesses",
        side_effect=lambda *, mode: ["pi"] if mode == "core" else supported_harnesses(mode=mode),
    ):
        with pytest.raises(CatalogError, match="not supported in Core mode"):
            resolve_squad(
                cfg_path,
                mode="core",
                overrides={
                    "scout": "pi:openai/gpt-6-luna:low",
                    "architect": "pi:openai/gpt-6.1-terra:medium",
                    "reviewer": "claude:claude-sonnet-5-5:high",
                    "workers": "pi:openai/gpt-6-luna",
                },
            )
