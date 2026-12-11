"""Proposal composition: defaults, deviations, workflow policy, and gating.

The proposal is advisory — these tests assert the payload contract in plan §6 and that
every gate it reports comes from ``validate_route`` / ``resolve_squad``, not new logic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from herdr_master.core.available_models import AvailableModels
from herdr_master.core.config import ErgoConfig, HerdrMasterConfig, save_project_config
from herdr_master.core.model_ratings import ModelRating
from herdr_master.core.models import Squad
from herdr_master.pipeline.proposal import ProposalRequest, build_proposal
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import RoutingPlan


@pytest.fixture(autouse=True)
def _no_host_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the upward config search away from the host's ~/.herdr-master.toml."""
    monkeypatch.chdir(tmp_path)


def _rating(worker_tier: int) -> ModelRating:
    return ModelRating(
        intelligence=90,
        coding=90,
        agentic=88,
        speed=75,
        cost_efficiency=75,
        context_handling=85,
        family="openai",
        worker_tier=worker_tier,
    )


def _ergo_plan(**overrides) -> RoutingPlan:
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
    return RoutingPlan(**plan)


def _project_config(project_dir: Path, **sections) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg = HerdrMasterConfig()
    if "roles" in sections:
        cfg.models.default_squad = sections["roles"]
    if "workers" in sections:
        cfg.models.worker_pool = sections["workers"]
    if "available" in sections:
        cfg.models.available = AvailableModels(**sections["available"])
    if "ratings" in sections:
        cfg.models.ratings = sections["ratings"]
    if "worker_mode" in sections:
        cfg.ergo = ErgoConfig(worker_mode=sections["worker_mode"])
    return save_project_config(cfg, project_dir / ".herdr-master.toml")


def _configured_host(project_dir: Path) -> Path:
    """A configured host: allowlist, ratings (so roles adapt dynamically), worker mode."""
    return _project_config(
        project_dir,
        available={
            "herdr": {
                "pi": ["xai/grok-4.7", "openai-codex/gpt-6.1-sol", "openai/gpt-6.1-nebula"],
                "agy": ["gemini-3.8-flash-medium"],
            }
        },
        ratings={
            "pi": {
                "openai-codex/gpt-6.1-sol": _rating(3),
                "xai/grok-4.7": _rating(2),
                "openai/gpt-6.1-nebula": _rating(3),
            },
            "agy": {"gemini-3.8-flash-medium": _rating(1)},
        },
        worker_mode="fast",
    )


def _fields(payload) -> dict:
    return {row["field"]: row for row in payload["deviations"]}


def test_proposal_for_ordinary_work_uses_defaults(isolated_home: Path) -> None:
    out = build_proposal(ProposalRequest(plan=_ergo_plan()))

    assert out["schema_version"] == 1
    assert out["workflow"] == "ergo"
    assert out["workflow_source"] == "product_default"
    assert out["mode"] == "herdr"
    assert out["native_harness"] is None
    assert [row["role"] for row in out["roles"]] == ["scout", "architect", "reviewer"]
    assert [row["source"] for row in out["roles"]] == ["product_default"] * 3
    assert out["workers"]["mode"] == "balanced"
    assert out["workers"]["source"] == "product_default"
    assert out["workers"]["shortlist"]
    assert out["deviations"] == []
    assert out["gating"] == {"valid": True, "errors": [], "advisories": []}


def test_deviation_requires_reason(isolated_home: Path) -> None:
    cfg = _project_config(
        isolated_home / "proj",
        roles={
            "scout": "pi:openai/gpt-6-luna:low",
            "architect": "pi:openai/gpt-6.1-terra:medium",
            "reviewer": "pi:openai/gpt-6.1-sol:medium",
        },
        workers={"worker-1": "pi:openai/gpt-6-luna:low"},
    )
    plan = RoutingPlan(
        workflow="orchestration",
        target_mode="native",
        target_harness="pi",
        scout="pi:openai/gpt-6-luna:low",
        architect="pi:openai/gpt-6.1-sol:medium",  # differs from the project pin
        reviewer="pi:openai/gpt-6.1-sol:medium",
    )

    bare = build_proposal(ProposalRequest(plan=plan), project_path=cfg)
    assert bare["gating"]["valid"] is False
    assert any(err.startswith("workflow:") for err in bare["gating"]["errors"])
    assert any(err.startswith("architect:") for err in bare["gating"]["errors"])

    supplied = {
        "workflow": "cohesive work inside one harness's own subagents",
        "architect": "cheaper claude build that still meets the Tier 2 floor",
    }
    out = build_proposal(ProposalRequest(plan=plan, reasons=supplied), project_path=cfg)
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    by_field = _fields(out)
    assert by_field["workflow"]["reason"] == supplied["workflow"]
    assert by_field["workflow"]["default"] == "ergo"
    assert by_field["architect"]["reason"] == supplied["architect"]
    assert by_field["architect"]["source"] == "override"
    assert by_field["architect"]["chosen"] == "pi:openai/gpt-6.1-sol:medium"
    # Roles the plan merely echoed stay attributed to the project layer, not the caller.
    assert by_field["scout"]["source"] == "project"
    assert by_field["scout"]["reason"]


def test_council_is_planning_only(isolated_home: Path) -> None:
    plan = RoutingPlan(
        workflow="council",
        target_mode="herdr",
        coordinator="agy:gemini-4-neon-medium:medium",
        scout="pi:openai/gpt-6-luna:low",
        council_members=["pi:openai/gpt-6.1-sol:medium", "agy:gemini-4-neon-medium:medium"],
    )
    reasons = {"workflow": "only a plan is needed here"}

    not_planning = build_proposal(ProposalRequest(plan=plan, reasons=reasons))
    assert not_planning["gating"]["valid"] is False
    assert any(err.startswith("planning_only:") for err in not_planning["gating"]["errors"])

    out = build_proposal(ProposalRequest(plan=plan, planning_only=True, reasons=reasons))
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    assert out["workflow"] == "council"
    assert out["workflow_source"] == "override"
    assert [row["role"] for row in out["roles"]] == [
        "coordinator",
        "scout",
        "council_member_1",
        "council_member_2",
    ]
    assert all(row["source"] == "override" for row in out["roles"])
    assert not any(row["role"] in {"architect", "reviewer"} for row in out["roles"])
    assert out["workers"]["shortlist"] == []


def test_direct_route_for_trivial_work(isolated_home: Path) -> None:
    ratings = {
        "agy": {"gemini-4-neon-medium": _rating(2)},
        "pi": {"openai/gpt-6-luna": _rating(1)},
    }
    plan = RoutingPlan(
        workflow="direct", target_mode="herdr", direct_binding="agy:gemini-4-neon-medium:medium"
    )
    out = build_proposal(
        ProposalRequest(plan=plan, trivial=True, reasons={"workflow": "one mechanical file edit"}),
        ratings=ratings,
    )
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    assert [row["role"] for row in out["roles"]] == ["direct_binding"]
    assert out["workers"]["shortlist"] == []
    assert out["deviations"][0]["field"] == "workflow"

    not_trivial = build_proposal(
        ProposalRequest(plan=plan, reasons={"workflow": "one mechanical file edit"}),
        ratings=ratings,
    )
    assert not_trivial["gating"]["valid"] is False
    assert any(err.startswith("trivial:") for err in not_trivial["gating"]["errors"])

    # The no-Architect route still owes the frugal Tier 2 floor. The inherited
    # profile, not the generated plan.worker_mode, is the authority.
    frugal = _project_config(isolated_home / "frugal", worker_mode="frugal")
    weak = plan.model_copy(update={"direct_binding": "pi:openai/gpt-6-luna:medium"})
    floor = build_proposal(
        ProposalRequest(
            plan=weak,
            trivial=True,
            reasons={"workflow": "one mechanical file edit"},
        ),
        ratings=ratings,
        project_path=frugal,
    )
    assert floor["gating"]["valid"] is False
    assert any(
        err.startswith("direct_binding:") and "Tier 1" in err for err in floor["gating"]["errors"]
    )

    # A generated worker mode is still a reported deviation with its own reason.
    deviating = plan.model_copy(update={"worker_mode": "frugal"})
    dev = build_proposal(
        ProposalRequest(
            plan=deviating,
            trivial=True,
            reasons={"workflow": "one mechanical file edit", "worker_mode": "cheapest"},
        ),
        ratings=ratings,
    )
    assert _fields(dev)["worker_mode"]["reason"] == "cheapest"


def test_override_is_gated(isolated_home: Path) -> None:
    available = AvailableModels(
        herdr={
            "pi": ["xai/grok-4.7", "openai-codex/gpt-6.1-sol"],
            "agy": ["gemini-3.8-flash-medium"],
        }
    )
    plan = _ergo_plan(architect="agy:gemini-4-neon-medium")
    out = build_proposal(
        ProposalRequest(plan=plan, reasons={"architect": "cheaper architect"}),
        available=available,
    )
    assert out["gating"]["valid"] is False
    assert any(
        err.startswith("architect:") and "not in [models.available.herdr.agy]" in err
        for err in out["gating"]["errors"]
    )

    # A configured worker pool is never replaced by the derived one.
    cfg = _project_config(isolated_home / "proj", workers={"pinned-worker": "pi:xai/grok-4.7"})
    pinned = build_proposal(ProposalRequest(plan=_ergo_plan()), project_path=cfg)
    assert pinned["gating"]["valid"] is True, pinned["gating"]["errors"]
    assert pinned["workers"]["source"] == "project"
    assert [row["model"] for row in pinned["workers"]["shortlist"]] == ["xai/grok-4.7"]
    assert _fields(pinned)["workers"]["source"] == "project"


def test_project_pin_is_reported_not_replaced(isolated_home: Path) -> None:
    cfg = _project_config(
        isolated_home / "proj", roles={"architect": "agy:gemini-4-neon-medium:medium"}
    )
    # The plan echoes the pin, so nothing here is a caller override.
    plan = _ergo_plan(architect="agy:gemini-4-neon-medium:medium")
    out = build_proposal(ProposalRequest(plan=plan), project_path=cfg)

    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    architect = next(row for row in out["roles"] if row["role"] == "architect")
    assert architect["source"] == "project"
    assert architect["harness"] == "agy"
    assert architect["model"] == "gemini-4-neon-medium"

    deviated = _fields(out)["architect"]
    assert deviated["source"] == "project"
    assert deviated["reason"]  # auto-explained, no caller input required
    assert deviated["default"] == Squad().architect.to_slug()
    assert deviated["chosen"] != deviated["default"]


def test_configured_host_reports_ordinary_work_as_defaults(isolated_home: Path) -> None:
    """A plan echoing the host's resolved defaults is not a caller override."""
    cfg = _configured_host(isolated_home / "proj")
    base = resolve_squad(cfg, mode="herdr")
    assert base.squad.architect.model != Squad().architect.model  # dynamic adaptation ran

    plan = _ergo_plan(
        worker_mode="fast",
        scout=base.squad.scout.to_slug(),
        architect=base.squad.architect.to_slug(),
        reviewer=base.squad.reviewer.to_slug(),
    )
    out = build_proposal(ProposalRequest(plan=plan), project_path=cfg)

    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    assert out["gating"]["errors"] == []
    assert [row["source"] for row in out["roles"]] == ["product_default"] * 3
    assert out["deviations"] == []
    assert out["workers"]["mode"] == "fast"
    assert _fields(out) == {}

    # Echoing the raw product defaults is not silently adapted: the fast ceiling rejects it.
    raw = build_proposal(ProposalRequest(plan=_ergo_plan(worker_mode="fast")), project_path=cfg)
    assert raw["gating"]["valid"] is False
    assert any(err.startswith(("scout:", "reviewer:")) for err in raw["gating"]["errors"])


def test_override_default_is_the_base_resolution(isolated_home: Path) -> None:
    """A real deviation reports the binding that would actually run as its default."""
    cfg = _configured_host(isolated_home / "proj")
    base = resolve_squad(cfg, mode="herdr")
    chosen = "pi:openai/gpt-6.1-nebula:medium"
    assert chosen != base.squad.architect.to_slug()
    echo = dict(
        worker_mode="fast",
        scout=base.squad.scout.to_slug(),
        architect=chosen,
        reviewer=base.squad.reviewer.to_slug(),
    )

    bare = build_proposal(ProposalRequest(plan=_ergo_plan(**echo)), project_path=cfg)
    assert bare["gating"]["valid"] is False
    assert any(err.startswith("architect:") for err in bare["gating"]["errors"])

    out = build_proposal(
        ProposalRequest(plan=_ergo_plan(**echo), reasons={"architect": "deep plan"}),
        project_path=cfg,
    )
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    row = _fields(out)["architect"]
    assert row["source"] == "override"
    assert row["default"] == base.squad.architect.to_slug()
    assert row["chosen"] == chosen

    # A reason never unlocks an effort above the inherited ceiling.
    above = f"pi:{base.squad.architect.model}:max"
    over = build_proposal(
        ProposalRequest(
            plan=_ergo_plan(**{**echo, "architect": above}),
            reasons={"architect": "deep plan"},
        ),
        project_path=cfg,
    )
    assert over["gating"]["valid"] is False
    assert any(err.startswith("architect:") for err in over["gating"]["errors"])


def test_plan_worker_mode_resolves_under_that_mode(isolated_home: Path) -> None:
    """A plan-supplied worker mode is applied to resolution, not silently dropped."""
    cfg = _configured_host(isolated_home / "proj")
    base = resolve_squad(cfg, mode="herdr")
    plan = _ergo_plan(
        worker_mode="quality",
        scout=base.squad.scout.to_slug(),
        architect=base.squad.architect.to_slug(),
        reviewer=base.squad.reviewer.to_slug(),
    )

    bare = build_proposal(ProposalRequest(plan=plan), project_path=cfg)
    # A generated worker mode is a deviation, never a ceiling escalation.
    assert bare["workers"]["mode"] == "fast"
    assert bare["gating"]["valid"] is False
    assert any(err.startswith("worker_mode:") for err in bare["gating"]["errors"])
    assert _fields(bare)["worker_mode"]["default"] == "fast"
    assert _fields(bare)["worker_mode"]["chosen"] == "quality"

    out = build_proposal(
        ProposalRequest(plan=plan, reasons={"worker_mode": "hard change, best coders"}),
        project_path=cfg,
    )
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    assert out["workers"]["mode"] == "fast"
    assert out["workers"]["source"] == "product_default"


def test_orchestration_requires_native_target_mode(isolated_home: Path) -> None:
    """orchestration validates native, so it must not resolve a herdr squad."""
    plan = _ergo_plan(
        workflow="orchestration",
        target_harness="claude",
        architect="claude-opus-4-6",
    )
    out = build_proposal(
        ProposalRequest(plan=plan, reasons={"workflow": "native orchestration run"})
    )
    assert out["gating"]["valid"] is False
    assert any(
        err.startswith("target_mode:") and "native" in err for err in out["gating"]["errors"]
    )
    assert not any(row["source"] == "product_default" for row in out["roles"])


def test_disabled_harness_blocks_a_non_squad_workflow(isolated_home: Path) -> None:
    """council/direct/herdr-master resolve no squad, so the disabled flag must reach them."""
    plan = RoutingPlan(
        workflow="council",
        target_mode="herdr",
        coordinator="agy:gemini-4-neon-medium:medium",
        scout="pi:openai/gpt-6-luna:low",
        council_members=["pi:openai/gpt-6.1-sol:medium", "agy:gemini-4-neon-medium:medium"],
    )
    request = ProposalRequest(
        plan=plan, planning_only=True, reasons={"workflow": "only a plan is needed"}
    )
    assert build_proposal(request)["gating"]["valid"] is True

    blocked = build_proposal(request, disabled_harnesses={"pi"})
    assert blocked["gating"]["valid"] is False
    assert any("disabled" in err and "pi" in err for err in blocked["gating"]["errors"])


def test_target_mode_must_match_the_backend(isolated_home: Path) -> None:
    """Validation and resolution must not run in different modes."""
    # A herdr plan on the core backend would validate core but resolve a herdr squad.
    core_backend = build_proposal(ProposalRequest(plan=_ergo_plan()), backend="core")
    assert core_backend["gating"]["valid"] is False
    assert any(
        err.startswith("target_mode:") and "core" in err
        for err in core_backend["gating"]["errors"]
    )
    assert core_backend["mode"] == "core"  # the mode validation actually used
    assert all(row["source"] == "override" for row in core_backend["roles"])

    # The reverse: a core plan on the herdr backend.
    core_plan = _ergo_plan(target_mode="core")
    herdr_backend = build_proposal(ProposalRequest(plan=core_plan))
    assert herdr_backend["gating"]["valid"] is False
    assert any(
        err.startswith("target_mode:") and "herdr" in err
        for err in herdr_backend["gating"]["errors"]
    )
    assert herdr_backend["mode"] == "herdr"


def test_direct_route_reports_the_gated_reviewer(isolated_home: Path) -> None:
    ratings = {"agy": {"gemini-4-neon-medium": _rating(2)}}
    plan = RoutingPlan(
        workflow="direct",
        target_mode="herdr",
        direct_binding="agy:gemini-4-neon-medium:medium",
        direct_reviewer="agy:gemini-4-neon-medium:medium",
    )
    out = build_proposal(
        ProposalRequest(plan=plan, trivial=True, reasons={"workflow": "one mechanical edit"}),
        ratings=ratings,
    )
    assert out["gating"]["valid"] is True, out["gating"]["errors"]
    assert [row["role"] for row in out["roles"]] == ["direct_binding", "direct_reviewer"]
