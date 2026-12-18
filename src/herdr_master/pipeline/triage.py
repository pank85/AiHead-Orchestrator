"""Two-stage smart triage & deterministic route validation for AiHead.

Stage 1 (Mini-Scout): Cheap, fast read-only subagent / headless runner surveys
the workspace and returns a structured :class:`TriageScoutReport`.
Stage 2 (Routing Decider): Strong read-only subagent / headless runner combines
the user request, scout report, rated available-model table, and routing profile
into a :class:`RoutingPlan`.
Gate (:func:`validate_route`): Deterministically verifies every chosen binding
against ``[models.available]``, ``core/catalog.py`` rules, and pipeline invariants
before AiHead dispatches anything.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from herdr_master.cli.setup_catalog import ModelCatalog, discover_model_catalog
from herdr_master.core.available_models import (
    AvailableModels,
    enabled_model_ids,
    resolve_effective_coder_scope,
    selected_base_allowlist,
)
from herdr_master.core.catalog import (
    CatalogError,
    ensure_herdr_routable,
    get_harness,
    native_binding_error,
    supported_harnesses,
)
from herdr_master.core.config import (
    AiHeadConfig,
    load_effective_models_state,
    load_effective_project_config,
    validate_routing_profile,
)
from herdr_master.core.model_ratings import (
    ModelRating,
    ModelRatingsMap,
    detect_model_family,
    effective_worker_tier,
    format_rated_models_table,
    lookup_rating,
)
from herdr_master.core.models import EffortLevel, HarnessBinding
from herdr_master.core.run_config import load_active_run_config
from herdr_master.core.selection_policy import (
    SelectionCandidate,
    binding_view,
    rank_candidates,
    resolve_effort,
)
from herdr_master.core.slug import InvalidBindingSlugError, parse_binding
from herdr_master.pipeline.ai_head import SUPPORTED_CLI_HARNESSES, build_headless_cli_argv
from herdr_master.pipeline.model_evaluator import _extract_text_from_cli_output

__all__ = [
    "NATIVE_TRIAGE_HARNESSES",
    "RouteValidationResult",
    "RoutingPlan",
    "TriageModelsSelection",
    "TriageRunResult",
    "TriageScoutReport",
    "build_mini_scout_prompt",
    "build_router_prompt",
    "parse_json_payload",
    "run_triage",
    "select_triage_models",
    "validate_route",
]

NATIVE_TRIAGE_HARNESSES = frozenset({"agy", "pi", "claude", "opencode"})
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class TriageScoutReport(BaseModel):
    """Structured read-only survey produced by Stage-1 cheap Mini-Scout."""

    model_config = ConfigDict(extra="allow")

    scope_size: Literal["atomic", "small", "medium", "large"] = "small"
    estimated_files: int = Field(default=1, ge=0)
    touched_areas: List[str] = Field(default_factory=list)
    requires_design: bool = False
    ambiguity: Literal["low", "medium", "high"] = "low"
    ambiguity_reasons: List[str] = Field(default_factory=list)
    multi_job_detected: bool = False
    distinct_jobs: List[str] = Field(default_factory=list)
    risk_flags: List[str] = Field(default_factory=list)
    test_framework: Optional[str] = None
    summary: str = ""


class RoutingPlan(BaseModel):
    """Structured workflow + role binding decision produced by Stage-2 Router."""

    model_config = ConfigDict(extra="allow")

    workflow: Literal["direct", "orchestration", "ergo", "council", "herdr-master"]
    confidence: Literal["high", "medium", "low"] = "medium"
    needs_user: bool = False
    question: Optional[str] = None
    rationale: str = ""
    target_mode: Literal["herdr", "native", "core"] = "herdr"
    target_harness: Optional[str] = None
    worker_mode: Literal["balanced", "quality", "fast", "frugal"] = "balanced"

    coordinator: Optional[str] = None
    scout: Optional[str] = None
    architect: Optional[str] = None
    reviewer: Optional[str] = None
    council_members: List[str] = Field(default_factory=list)
    direct_binding: Optional[str] = None
    direct_reviewer: Optional[str] = None
    sub_jobs: List[Dict[str, str]] = Field(default_factory=list)


class TriageModelsSelection(BaseModel):
    """Deterministic selection of Stage-1 Mini-Scout and Stage-2 Router models."""

    host_harness: str
    adapter: Literal["native_subagent", "headless_cli"]
    scout_binding: str
    scout_effort: Optional[str] = None
    router_binding: str
    router_effort: Optional[str] = None
    agy_mode: Optional[str] = None
    notes: List[str] = Field(default_factory=list)


class RouteValidationResult(BaseModel):
    """Deterministic validation result for a candidate :class:`RoutingPlan`."""

    valid: bool
    errors: List[str] = Field(default_factory=list)
    advisories: List[str] = Field(default_factory=list)
    normalized_plan: Optional[RoutingPlan] = None


class TriageRunResult(BaseModel):
    """Complete result of running :func:`run_triage` (headless CLI or orchestration)."""

    ok: bool
    triage_models: TriageModelsSelection
    scout_report: Optional[TriageScoutReport] = None
    routing_plan: Optional[RoutingPlan] = None
    validation: Optional[RouteValidationResult] = None
    retries_used: int = 0
    artifact_dir: Optional[str] = None
    error: Optional[str] = None


def _scout_score(rating: Optional[ModelRating], routing_profile: str) -> float:
    if rating is None:
        return 50.0
    if rating.intelligence < 45:
        return -100.0 + rating.intelligence
    if routing_profile == "frugal":
        return 0.35 * rating.speed + 0.55 * rating.cost_efficiency + 0.10 * rating.context_handling
    if routing_profile == "fast":
        return 0.60 * rating.speed + 0.30 * rating.cost_efficiency + 0.10 * rating.context_handling
    return 0.45 * rating.speed + 0.45 * rating.cost_efficiency + 0.10 * rating.context_handling


def _router_score(rating: Optional[ModelRating], routing_profile: str) -> float:
    if rating is None:
        return 50.0
    if routing_profile == "frugal":
        return (
            0.40 * rating.intelligence
            + 0.25 * rating.coding
            + 0.10 * rating.agentic
            + 0.25 * rating.cost_efficiency
        )
    if routing_profile == "fast":
        return (
            0.40 * rating.intelligence
            + 0.25 * rating.coding
            + 0.10 * rating.agentic
            + 0.25 * rating.speed
        )
    return 0.55 * rating.intelligence + 0.30 * rating.coding + 0.15 * rating.agentic


def _selection_row(
    kind: str,
    model: str,
    mode: str,
    ratings: Optional[ModelRatingsMap],
) -> SelectionCandidate:
    rating = lookup_rating(ratings, kind, model)
    return SelectionCandidate(
        kind=kind,
        model=model,
        mode="native" if mode == "native" else "herdr",
        rating=rating,
        tier=effective_worker_tier(rating) if rating is not None else None,
        family=rating.family if rating is not None else None,
        cost=-float(rating.cost_efficiency) if rating is not None else None,
        speed=rating.speed if rating is not None else None,
    )


def _ranked_stage(
    pairs: Sequence[Tuple[str, str]],
    *,
    profile: str,
    role: str,
    mode: str,
    ratings: Optional[ModelRatingsMap],
    read_only_scout: bool = False,
    routing_only: bool = False,
) -> Tuple[str, str, Optional[str]]:
    """Pick one legal stage model. No first-effort fallback and no silent rewrite."""
    pool = [_selection_row(kind, model, mode, ratings) for kind, model in pairs]
    ranked = rank_candidates(
        pool,
        profile=profile,
        role=role,
        read_only_scout=read_only_scout,
        routing_only=routing_only,
    )
    for assessment in ranked.selected:
        decision = assessment.effort
        if decision is None or not decision.legal:
            continue
        view = binding_view(decision)
        kind = get_harness(assessment.candidate.kind).kind
        return kind, assessment.candidate.model, view.get("applied_effort")
    rejected = []
    for assessment in ranked.rejected:
        decision = assessment.effort
        if decision is None:
            continue
        alternatives = ", ".join(decision.alternatives) or "none"
        rejected.append(
            f"{decision.kind}:{decision.model} ({decision.reason}; alternatives: {alternatives})"
        )
    detail = "; ".join(rejected) if rejected else "no eligible model"
    raise CatalogError(
        f"No launch-legal {role} model for triage profile '{profile}'. {detail}. Not rewritten."
    )


def _candidates_for_harness(
    harness: str,
    *,
    mode: str,
    available: Optional[AvailableModels],
    ratings: Optional[ModelRatingsMap],
    catalog: Optional[ModelCatalog],
) -> List[str]:
    allow = enabled_model_ids(available, mode, harness)
    if allow is None and mode == "native" and harness != "agy":
        allow = enabled_model_ids(available, "herdr", harness)
    if allow is not None:
        return list(allow)
    rated_ids = list((ratings or {}).get(harness, {}).keys())
    if rated_ids:
        if harness == "agy" and mode == "native":
            rated_ids = [m for m in rated_ids if m in ("flash_lite", "flash", "pro")]
        elif harness == "agy" and mode == "herdr":
            rated_ids = [m for m in rated_ids if m not in ("flash_lite", "flash", "pro")]
        if rated_ids:
            return rated_ids
    if catalog is not None:
        return [str(opt.value) for opt in catalog.models(harness, mode=mode)]
    return []


def select_triage_models(
    host_harness: str,
    *,
    available: Optional[AvailableModels] = None,
    ratings: Optional[ModelRatingsMap] = None,
    agy_mode: str = "subagents",
    routing_profile: str = "balanced",
    catalog: Optional[ModelCatalog] = None,
    disabled_harnesses: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
) -> TriageModelsSelection:
    """Deterministically pick Stage-1 Mini-Scout and Stage-2 Router models."""
    host = get_harness(host_harness).kind
    profile = validate_routing_profile(routing_profile)
    disabled_set = frozenset(str(h).strip().lower() for h in (disabled_harnesses or ()))
    notes: List[str] = []

    if host in NATIVE_TRIAGE_HARNESSES:
        if host in disabled_set:
            raise CatalogError(f"Host harness '{host}' is disabled for two-stage triage.")
        adapter: Literal["native_subagent", "headless_cli"] = "native_subagent"
        pool_mode = "herdr" if (host == "agy" and agy_mode == "swarm") else "native"
        models = _candidates_for_harness(
            host, mode=pool_mode, available=available, ratings=ratings, catalog=catalog
        )
        if not models:
            raise CatalogError(
                f"No available models found on host harness '{host}' (mode={pool_mode}) "
                "for two-stage triage. Enable at least one model in [models.available]."
            )
        pairs = [(host, mid) for mid in models]
        policy_mode = "native" if pool_mode == "native" else "herdr"
        scout_h, scout_mid, scout_eff = _ranked_stage(
            pairs,
            profile=profile,
            role="scout",
            mode=policy_mode,
            ratings=ratings,
            read_only_scout=True,
        )
        router_h, router_mid, router_eff = _ranked_stage(
            pairs,
            profile=profile,
            role="architect",
            mode=policy_mode,
            ratings=ratings,
            routing_only=True,
        )
        if len(models) == 1:
            notes.append(
                f"Single enabled model on {host}; reusing {scout_mid} "
                "within the profile ceiling. Same-model triage does not request high."
            )
        return TriageModelsSelection(
            host_harness=host,
            adapter=adapter,
            scout_binding=f"{scout_h}:{scout_mid}",
            scout_effort=scout_eff,
            router_binding=f"{router_h}:{router_mid}",
            router_effort=router_eff,
            agy_mode=agy_mode if host == "agy" else None,
            notes=notes,
        )

    # Non-native host harness (e.g. kilo, codex, hermes, gemini): headless CLI fallback
    adapter = "headless_cli"
    notes.append(
        f"Host harness '{host}' has no per-model native subagent tool; "
        "falling back to `aihead triage` headless CLI execution."
    )
    pool_pairs: List[Tuple[str, str]] = []
    for h_kind in ("agy", "pi", "claude", "opencode"):
        if h_kind in disabled_set:
            continue
        for mid in _candidates_for_harness(
            h_kind, mode="herdr", available=available, ratings=ratings, catalog=catalog
        ):
            try:
                ensure_herdr_routable(h_kind, mid, None, role="scout", require_effort=False)
            except CatalogError:
                continue
            pool_pairs.append((h_kind, mid))

    if not pool_pairs:
        raise CatalogError(
            f"Host harness '{host}' requires headless CLI triage fallback, "
            "but no models are available on supported headless harnesses "
            f"({', '.join(sorted(SUPPORTED_CLI_HARNESSES))})."
        )

    scout_h, scout_m, scout_eff = _ranked_stage(
        pool_pairs,
        profile=profile,
        role="scout",
        mode="herdr",
        ratings=ratings,
        read_only_scout=True,
    )
    router_h, router_m, router_eff = _ranked_stage(
        pool_pairs,
        profile=profile,
        role="architect",
        mode="herdr",
        ratings=ratings,
        routing_only=True,
    )
    return TriageModelsSelection(
        host_harness=host,
        adapter=adapter,
        scout_binding=f"{scout_h}:{scout_m}",
        scout_effort=scout_eff,
        router_binding=f"{router_h}:{router_m}",
        router_effort=router_eff,
        notes=notes,
    )


def _check_allowlist_and_route(
    raw_slug: str,
    *,
    role: str,
    mode: Literal["herdr", "native", "core"],
    target_harness: Optional[str],
    agy_mode: str,
    available: Optional[AvailableModels],
    errors: List[str],
    disabled_harnesses: frozenset[str] = frozenset(),
) -> Optional[HarnessBinding]:
    try:
        binding = parse_binding(raw_slug, label=role)
    except InvalidBindingSlugError as err:
        errors.append(f"{role}: invalid binding '{raw_slug}': {err}")
        return None

    kind = binding.kind.value
    model = binding.model
    effort = binding.effort.value if binding.effort else None

    if kind in disabled_harnesses:
        errors.append(
            f"{role}: harness '{kind}' is disabled in [models.harnesses] (`aihead --setup`)."
        )
        return None

    if mode == "native":
        if target_harness and kind != target_harness:
            errors.append(
                f"{role}: binding '{raw_slug}' uses harness '{kind}', "
                f"but orchestration requires single harness '{target_harness}'."
            )
            return None
        pool_mode = "herdr" if (kind == "agy" and agy_mode == "swarm") else "native"
        allow = enabled_model_ids(available, pool_mode, kind)
        if allow is None and pool_mode == "native" and kind != "agy":
            allow = enabled_model_ids(available, "herdr", kind)
        if allow is not None and model not in allow:
            errors.append(
                f"{role}: model '{model}' is not in [models.available.{pool_mode}.{kind}]."
            )
            return None
        if kind == "agy" and agy_mode == "swarm":
            try:
                ensure_herdr_routable(kind, model, effort, role=role, require_effort=False)
            except CatalogError as err:
                errors.append(f"{role}: {err}")
                return None
        else:
            prob = native_binding_error(
                kind, model, role=role, native_harness=target_harness or kind
            )
            if prob:
                errors.append(f"{role}: {prob}")
                return None
        return binding

    if mode == "core":
        try:
            spec = get_harness(kind)
        except CatalogError as err:
            errors.append(f"{role}: {err}")
            return None
        if not spec.supports_core or spec.core is None:
            errors.append(
                f"{role}: harness '{kind}' is not supported in Core mode "
                f"(supported: {', '.join(supported_harnesses(mode='core'))})."
            )
            return None
        if available is not None and available.core is not None:
            allow = enabled_model_ids(available, "core", kind)
            allow_scope = "core"
        else:
            allow = enabled_model_ids(available, "herdr", kind)
            allow_scope = "herdr"
        if allow is not None and model not in allow:
            errors.append(
                f"{role}: model '{model}' is not in [models.available.{allow_scope}.{kind}]."
            )
            return None
        try:
            ensure_herdr_routable(kind, model, effort, role=role, require_effort=False)
        except CatalogError as err:
            errors.append(f"{role}: {err}")
            return None
        return binding

    # Herdr mode
    allow = enabled_model_ids(available, "herdr", kind)
    if allow is not None and model not in allow:
        errors.append(f"{role}: model '{model}' is not in [models.available.herdr.{kind}].")
        return None
    try:
        ensure_herdr_routable(kind, model, effort, role=role, require_effort=False)
    except CatalogError as err:
        errors.append(f"{role}: {err}")
        return None
    return binding


def _plan_effort_rows(
    plan: RoutingPlan,
    route_mode: str,
) -> List[Tuple[str, Optional[str], str, str, bool]]:
    """(field, slug, policy role, policy mode, routing_only) for every workflow."""
    policy_mode = "herdr"
    rows: List[Tuple[str, Optional[str], str, str, bool]] = []
    if plan.workflow == "direct":
        rows.append(("direct_binding", plan.direct_binding, "direct", policy_mode, False))
        rows.append(("direct_reviewer", plan.direct_reviewer, "reviewer", policy_mode, False))
    elif plan.workflow == "orchestration":
        host = plan.target_harness
        for role in ("scout", "architect", "reviewer"):
            raw = getattr(plan, role)
            slug = raw
            if raw and host and ":" not in str(raw):
                slug = f"{host}:{raw}"
            rows.append((role, slug, role, "native", role == "architect"))
    elif plan.workflow == "ergo":
        for role in ("scout", "architect", "reviewer"):
            rows.append((role, getattr(plan, role), role, policy_mode, False))
        rows.append(("coordinator", plan.coordinator, "coordinator", policy_mode, False))
    elif plan.workflow == "council":
        rows.append(("coordinator", plan.coordinator, "coordinator", policy_mode, False))
        rows.append(("scout", plan.scout, "scout", policy_mode, False))
        for idx, slug in enumerate(plan.council_members):
            rows.append((f"council_member_{idx + 1}", slug, "council", policy_mode, False))
    elif plan.workflow == "herdr-master" and plan.coordinator:
        rows.append(("coordinator", plan.coordinator, "coordinator", policy_mode, False))
    if route_mode == "core" and plan.workflow != "orchestration":
        rows = [
            (field, raw, role, "herdr", routing_only) for field, raw, role, _, routing_only in rows
        ]
    return rows


def _enforce_plan_efforts(
    plan: RoutingPlan,
    *,
    route_mode: str,
    ratings: Optional[ModelRatingsMap],
    errors: List[str],
    profile: str,
) -> None:
    """Reject illegal Stage-2 efforts. Do not rewrite the plan or treat it as a pin.

    ``profile`` is the approved or inherited boundary. ``plan.worker_mode`` is not
    a ceiling and is not read here.
    """
    profile = validate_routing_profile(profile)
    for field, raw, role, policy_mode, routing_only in _plan_effort_rows(plan, route_mode):
        if not raw or any(str(err).startswith(f"{field}:") for err in errors):
            continue
        try:
            binding = parse_binding(str(raw), label=field)
        except InvalidBindingSlugError:
            continue
        stated = binding.effort.value if binding.effort else None
        decision = resolve_effort(
            binding.kind.value,
            binding.model,
            profile=profile,
            role=role,
            mode=policy_mode,
            rating=lookup_rating(ratings, binding.kind.value, binding.model),
            routing_only=routing_only,
            read_only_scout=False,
            pin_source="stage2_output",
            approved_effort=stated,
        )
        if decision.legal and decision.applied_effort and not stated:
            errors.append(
                f"{field}: effort for '{binding.to_slug(include_effort=False)}' was omitted, "
                "but certification requires an applied effort flag. Not rewritten."
            )
            continue
        if decision.legal:
            continue
        alternatives = ", ".join(decision.alternatives) or "none"
        errors.append(
            f"{field}: effort for '{binding.to_slug(include_effort=False)}' is not launch-legal "
            f"({decision.reason}). Alternatives: {alternatives}. Not rewritten."
        )


def _direct_scope_mode(plan: RoutingPlan, route_mode: str) -> str:
    """Use the selected backend, not an aggregate Herdr table, for a direct implementer."""
    target = str(getattr(plan, "target_mode", "") or "").strip().lower()
    if target == "native":
        return "native"
    if route_mode == "core" or target == "core":
        return "core"
    return "herdr"


def _enforce_direct_coder_scope(
    slug: str,
    *,
    plan: RoutingPlan,
    route_mode: str,
    available: Optional[AvailableModels],
    agy_mode: str,
    disabled_harnesses: frozenset[str],
    errors: List[str],
) -> None:
    """Reject an automatic direct implementer outside the effective coder scope."""
    if any(str(err).startswith("direct_binding:") for err in errors):
        return
    try:
        binding = parse_binding(str(slug), label="direct_binding")
    except InvalidBindingSlugError:
        return
    mode = _direct_scope_mode(plan, route_mode)
    native = plan.target_harness if mode == "native" else None
    scope = resolve_effective_coder_scope(
        available,
        mode=mode,
        harness=binding.kind.value,
        agy_mode=agy_mode,
        native_harness=native,
        disabled_harnesses=disabled_harnesses,
    )
    if scope.ids is not None and binding.model not in scope.ids:
        errors.append(
            "direct_binding: model is outside the effective coder scope. "
            "An empty coder scope rejects an automatic direct implementer. Not rewritten."
        )
    _base_mode, allow = selected_base_allowlist(
        available,
        mode=mode,
        harness=binding.kind.value,
        agy_mode=agy_mode,
        native_harness=native,
    )
    if allow is not None and binding.model not in allow:
        errors.append(
            f"direct_binding: model is not in the selected {_base_mode} base allowlist. "
            "Not rewritten."
        )


def _route_boundary_profile(
    plan: RoutingPlan,
    *,
    backend: str,
    project_path: Optional[Path],
    effective_profile: Optional[str],
) -> str:
    """Ceiling for a public route. A generated worker mode is not a ceiling."""
    if effective_profile:
        return validate_routing_profile(effective_profile)
    from herdr_master.pipeline.squad import inherited_routing_profile

    target = str(getattr(plan, "target_mode", "") or "").strip().lower()
    if plan.workflow == "orchestration" or target == "native":
        mode = "native"
    elif backend == "core" or target == "core":
        mode = "core"
    else:
        mode = "herdr"
    return inherited_routing_profile(project_path, mode=mode)


def validate_route(
    plan: RoutingPlan,
    *,
    available: Optional[AvailableModels] = None,
    ratings: Optional[ModelRatingsMap] = None,
    agy_mode: str = "subagents",
    backend: str = "herdr",
    disabled_harnesses: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
    effective_profile: Optional[str] = None,
    project_path: Optional[Path] = None,
    allowed_skills: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
) -> RouteValidationResult:
    """Deterministically validate a Stage-2 :class:`RoutingPlan` against all invariants.

    ``effective_profile`` is the approved or inherited routing profile. A generated
    ``plan.worker_mode`` never sets the effort ceiling. Omission resolves the
    inherited project or product profile for the selected workflow. It does not
    mean balanced, and it does not read the plan's proposed mode.
    """
    errors: List[str] = []
    advisories: List[str] = []
    backend_key = backend.strip().lower()
    route_mode: Literal["herdr", "core"] = "core" if backend_key == "core" else "herdr"
    disabled_set = frozenset(str(h).strip().lower() for h in (disabled_harnesses or ()))
    profile = _route_boundary_profile(
        plan,
        backend=backend_key,
        project_path=project_path,
        effective_profile=effective_profile,
    )

    if plan.needs_user:
        if not (plan.question and plan.question.strip()):
            errors.append("needs_user=true requires a non-empty clarifying question.")
        return RouteValidationResult(
            valid=not errors,
            errors=errors,
            advisories=advisories,
            normalized_plan=plan if not errors else None,
        )

    effective_allowed_skills = allowed_skills
    if effective_allowed_skills is None:
        active_run = load_active_run_config()
        if active_run is not None:
            effective_allowed_skills = active_run.skills
    if effective_allowed_skills is not None:
        allowed_set = frozenset(
            str(s).strip().lower() for s in effective_allowed_skills if str(s).strip()
        )
        if plan.workflow.strip().lower() not in allowed_set:
            allowed_label = ", ".join(sorted(allowed_set)) if allowed_set else "none"
            errors.append(
                f"workflow '{plan.workflow}' is not permitted by the active per-run skills "
                f"configuration (allowed: {allowed_label})."
            )

    arch_binding: Optional[HarnessBinding] = None
    rev_binding: Optional[HarnessBinding] = None

    if plan.workflow == "direct":
        if not plan.direct_binding:
            errors.append("Workflow 'direct' requires 'direct_binding'.")
        else:
            _check_allowlist_and_route(
                plan.direct_binding,
                role="direct_binding",
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )
            _enforce_direct_coder_scope(
                plan.direct_binding,
                plan=plan,
                route_mode=route_mode,
                available=available,
                agy_mode=agy_mode,
                disabled_harnesses=disabled_set,
                errors=errors,
            )
        if plan.direct_reviewer:
            _check_allowlist_and_route(
                plan.direct_reviewer,
                role="direct_reviewer",
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )

    elif plan.workflow == "orchestration":
        if not plan.target_harness:
            errors.append("Workflow 'orchestration' requires 'target_harness'.")
        else:
            try:
                spec = get_harness(plan.target_harness)
            except CatalogError as err:
                errors.append(str(err))
                spec = None
            if spec is not None and not spec.supports_native:
                errors.append(
                    f"Harness '{spec.kind}' does not support native /orchestration "
                    f"(supported: {', '.join(supported_harnesses(mode='native'))})."
                )
            elif spec is not None:
                for role_name in ("scout", "architect", "reviewer"):
                    raw_slug = getattr(plan, role_name)
                    if not raw_slug:
                        errors.append(f"Workflow 'orchestration' requires '{role_name}'.")
                        continue
                    # Auto-qualify unqualified native model IDs with target_harness
                    slug = raw_slug if ":" in raw_slug else f"{spec.kind}:{raw_slug}"
                    bound = _check_allowlist_and_route(
                        slug,
                        role=role_name,
                        mode="native",
                        target_harness=spec.kind,
                        agy_mode=agy_mode,
                        available=available,
                        errors=errors,
                        disabled_harnesses=disabled_set,
                    )
                    if role_name == "architect":
                        arch_binding = bound
                    elif role_name == "reviewer":
                        rev_binding = bound

    elif plan.workflow == "ergo":
        for role_name in ("scout", "architect", "reviewer"):
            raw_slug = getattr(plan, role_name)
            if not raw_slug:
                errors.append(f"Workflow 'ergo' requires '{role_name}'.")
                continue
            bound = _check_allowlist_and_route(
                raw_slug,
                role=role_name,
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )
            if role_name == "architect":
                arch_binding = bound
            elif role_name == "reviewer":
                rev_binding = bound
        if plan.coordinator:
            _check_allowlist_and_route(
                plan.coordinator,
                role="coordinator",
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )

    elif plan.workflow == "council":
        for role_name in ("coordinator", "scout"):
            raw_slug = getattr(plan, role_name)
            if not raw_slug:
                errors.append(f"Workflow 'council' requires '{role_name}'.")
                continue
            _check_allowlist_and_route(
                raw_slug,
                role=role_name,
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )
        if len(plan.council_members) < 2:
            errors.append("Workflow 'council' requires at least 2 council_members.")
        else:
            member_families: set[str] = set()
            for idx, m_slug in enumerate(plan.council_members):
                bound = _check_allowlist_and_route(
                    m_slug,
                    role=f"council_member_{idx + 1}",
                    mode=route_mode,
                    target_harness=None,
                    agy_mode=agy_mode,
                    available=available,
                    errors=errors,
                    disabled_harnesses=disabled_set,
                )
                if bound is not None:
                    member_families.add(detect_model_family(bound.kind.value, bound.model))
            if len(member_families) < 2:
                advisories.append(
                    "All selected council_members belong to the same model family; "
                    "prefer >=2 distinct families when available."
                )

    elif plan.workflow == "herdr-master":
        if plan.coordinator:
            _check_allowlist_and_route(
                plan.coordinator,
                role="coordinator",
                mode=route_mode,
                target_harness=None,
                agy_mode=agy_mode,
                available=available,
                errors=errors,
                disabled_harnesses=disabled_set,
            )

    # Hard rule: the Architect is never a Tier 1 (Cheap/Fast) model in any mode.
    if arch_binding is not None:
        arch_rating = lookup_rating(ratings, arch_binding.kind.value, arch_binding.model)
        if arch_rating is not None and effective_worker_tier(arch_rating) == 1:
            errors.append(
                f"architect: '{arch_binding.to_slug()}' is Tier 1 (Cheap/Fast); "
                "the Architect must be Tier 2 or Tier 3."
            )

    _enforce_plan_efforts(
        plan,
        route_mode=route_mode,
        ratings=ratings,
        errors=errors,
        profile=profile,
    )

    # Cross-family Architect vs Reviewer advisory
    if arch_binding is not None and rev_binding is not None:
        arch_fam = detect_model_family(arch_binding.kind.value, arch_binding.model)
        rev_fam = detect_model_family(rev_binding.kind.value, rev_binding.model)
        if arch_fam != "unknown" and arch_fam == rev_fam:
            advisories.append(
                f"Architect ({arch_binding.to_slug()}) and Reviewer ({rev_binding.to_slug()}) "
                f"share model family '{arch_fam}'. Consider cross-family review when available."
            )

    return RouteValidationResult(
        valid=not errors,
        errors=errors,
        advisories=advisories,
        normalized_plan=plan if not errors else None,
    )


def build_mini_scout_prompt(task: str, cwd: str) -> str:
    """Build the read-only Stage-1 Mini-Scout prompt."""
    return (
        "You are Stage-1 Mini-Scout for AiHead triage.\n"
        "STRICT RULE: Read-only inspection ONLY. Do NOT edit files, run builds, or commit.\n"
        f"Working Directory: {cwd}\n"
        f"User Request: {task.strip()}\n\n"
        "Quickly inspect git status, directory layout, affected files/modules, AGENTS.md/README, "
        "and test framework to assess scope, coupling, ambiguity, and whether multiple decoupled "
        "jobs are present.\n\n"
        "Respond ONLY with a single valid JSON object matching this schema:\n"
        "{\n"
        '  "scope_size": "atomic" | "small" | "medium" | "large",\n'
        '  "estimated_files": <int>,\n'
        '  "touched_areas": ["<path or module>", ...],\n'
        '  "requires_design": <bool>,\n'
        '  "ambiguity": "low" | "medium" | "high",\n'
        '  "ambiguity_reasons": ["<reason>", ...],\n'
        '  "multi_job_detected": <bool>,\n'
        '  "distinct_jobs": ["<job summary>", ...],\n'
        '  "risk_flags": ["<flag>", ...],\n'
        '  "test_framework": "<pytest|jest|cargo|go|null>",\n'
        '  "summary": "<concise 3-5 line factual survey>"\n'
        "}\n"
    )


def build_router_prompt(
    task: str,
    scout_report: TriageScoutReport,
    rated_models_table: str,
    *,
    routing_profile: str = "balanced",
    backend: str = "herdr",
    agy_mode: str = "subagents",
    previous_errors: Optional[Sequence[str]] = None,
    allowed_skills: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
) -> str:
    """Build the Stage-2 Strong Routing Decider prompt."""
    from herdr_master.pipeline.squad import format_mode_tier_guidance

    profile = validate_routing_profile(routing_profile)
    backend_key = backend.strip().lower()
    mode_guidance = format_mode_tier_guidance(profile)
    repair_block = ""
    if previous_errors:
        joined = "\n".join(f"- {err}" for err in previous_errors)
        repair_block = f"\nPREVIOUS ROUTE VALIDATION FAILED — FIX EVERY ERROR BELOW:\n{joined}\n"
    backend_constraints = (
        f"- backend: {backend} (Herdr Core: direct, orchestration [native-capable host only], "
        "ergo, council, and herdr-master are supported; use target_mode='core' for Core "
        "workflows and target_mode='native' for orchestration)\n"
        f"- Core-supported harnesses: {', '.join(supported_harnesses(mode='core'))}\n"
        if backend_key == "core"
        else f"- backend: {backend}\n"
    )
    allowed_list: Optional[List[str]] = None
    if allowed_skills is not None:
        allowed_list = [str(s).strip().lower() for s in allowed_skills if str(s).strip()]
    allowed_constraint = (
        f"- allowed_workflows (per-run): {', '.join(allowed_list)} "
        "(ONLY select a workflow from this list; do NOT select any other workflow)\n"
        if allowed_list is not None
        else ""
    )
    rubric_items = [
        (
            "direct",
            "- direct: atomic 1-2 file mechanical change, requires_design=false, ambiguity=low.",
        ),
        (
            "orchestration",
            "- orchestration: small/medium cohesive multi-file task where ONE native harness "
            "covers scout/architect/reviewer strongly.",
        ),
        (
            "ergo",
            "- ergo: medium/large feature, high risk, or cross-harness best-of-breed & "
            "cross-family Architect/Reviewer diversity beats a single harness.",
        ),
        (
            "council",
            "- council: ambiguity=high, major RFC/architecture trade-offs before coding "
            "(>=2 members from distinct model families).",
        ),
        (
            "herdr-master",
            "- herdr-master: multi_job_detected=true (multiple independent parallel workstreams).",
        ),
    ]
    if allowed_list is not None:
        allowed_set = set(allowed_list)
        rubric_items = [item for item in rubric_items if item[0] in allowed_set]
    rubric_block = "\n".join(line for _, line in rubric_items)
    workflow_schema = (
        " | ".join(f'"{wf}"' for wf in allowed_list)
        if allowed_list
        else '"direct" | "orchestration" | "ergo" | "council" | "herdr-master"'
    )

    return (
        "You are Stage-2 Routing Decider for AiHead.\n"
        "Select the optimal workflow, harnesses, models, and effort levels strictly from the "
        "RATED AVAILABLE MODELS list below. NEVER invent a model ID.\n"
        "Do NOT specify static worker lists for /ergo or /orchestration — the Architect picks "
        "per-task workers dynamically from Available models + ratings using `worker_mode`.\n\n"
        f"ACTIVE CONSTRAINTS:\n"
        f"{backend_constraints}"
        f"{allowed_constraint}"
        f"- routing_profile: {profile}\n"
        f"- orchestration agy_mode: {agy_mode}\n"
        f"- native-capable harnesses for /orchestration: "
        f"{', '.join(supported_harnesses(mode='native'))}\n\n"
        f"MODE & TIER BASELINE (AiHead makes the final decision per task; price/quota matters "
        f"even on subscription):\n{mode_guidance}\n\n"
        "WORKFLOW RUBRIC:\n"
        f"{rubric_block}\n\n"
        f"USER REQUEST:\n{task.strip()}\n\n"
        f"STAGE-1 MINI-SCOUT REPORT:\n{scout_report.model_dump_json(indent=2)}\n\n"
        f"RATED AVAILABLE MODELS:\n{rated_models_table}\n"
        f"{repair_block}\n"
        "Respond ONLY with a single valid JSON object matching this schema:\n"
        "{\n"
        f'  "workflow": {workflow_schema},\n'
        '  "confidence": "high" | "medium" | "low",\n'
        '  "needs_user": <bool>,\n'
        '  "question": "<string or null>",\n'
        '  "rationale": "<concise plain-language rationale>",\n'
        '  "target_mode": "herdr" | "native" | "core",\n'
        '  "target_harness": "<native harness for orchestration, else null>",\n'
        '  "worker_mode": "balanced" | "quality" | "fast" | "frugal",\n'
        '  "coordinator": "<harness:model[:effort] or null>",\n'
        '  "scout": "<harness:model[:effort] or null>",\n'
        '  "architect": "<harness:model[:effort] or null>",\n'
        '  "reviewer": "<harness:model[:effort] or null>",\n'
        '  "council_members": ["<harness:model[:effort]>", ...],\n'
        '  "direct_binding": "<harness:model[:effort] or null>",\n'
        '  "direct_reviewer": "<harness:model[:effort] or null>",\n'
        '  "sub_jobs": [{"name": "...", "workflow": "..."}]\n'
        "}\n"
    )


def parse_json_payload(raw_output: str) -> Dict[str, Any]:
    """Extract and parse a JSON object from raw LLM / headless CLI stdout."""
    unwrapped = _extract_text_from_cli_output(raw_output)
    if not unwrapped:
        raise ValueError("Empty response from triage runner.")
    candidates: List[str] = [unwrapped]
    for match in _JSON_FENCE_RE.finditer(unwrapped):
        candidates.append(match.group(1))
    first = unwrapped.find("{")
    last = unwrapped.rfind("}")
    if first != -1 and last > first:
        candidates.append(unwrapped[first : last + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise ValueError("Could not parse valid JSON object from triage runner output.")


def _default_headless_runner(
    binding_slug: str,
    effort: Optional[str],
    prompt: str,
    cwd: str,
    timeout: float = 90.0,
) -> str:
    binding = parse_binding(binding_slug)
    if effort and binding.effort is None:
        binding.effort = EffortLevel(effort)
    head_cfg = AiHeadConfig(binding=binding, dangerously_skip_permissions=True)
    cmd = build_headless_cli_argv(head_cfg, prompt=prompt)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"Triage runner ({binding.to_slug()}) failed: {err[:240]}")
    return proc.stdout or ""


def _rated_models_map(
    available: Optional[AvailableModels],
    ratings: Optional[ModelRatingsMap],
    catalog: ModelCatalog,
    *,
    backend: str = "herdr",
    disabled_harnesses: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
) -> Dict[str, List[str]]:
    models_by_harness: Dict[str, List[str]] = {}
    backend_key = backend.strip().lower()
    disabled_set = frozenset(str(h).strip().lower() for h in (disabled_harnesses or ()))
    modes: Tuple[str, ...] = ("core", "native") if backend_key == "core" else ("herdr", "native")
    for mode in modes:
        for harness in supported_harnesses(mode=mode):
            if harness in disabled_set:
                continue
            if mode == "core":
                if available is not None and available.core is not None:
                    allow = enabled_model_ids(available, "core", harness)
                else:
                    allow = enabled_model_ids(available, "herdr", harness)
                catalog_mode = "herdr"
            else:
                allow = enabled_model_ids(available, mode, harness)
                catalog_mode = mode
            ids = (
                list(allow)
                if allow is not None
                else (
                    list((ratings or {}).get(harness, {}).keys())
                    or [str(opt.value) for opt in catalog.models(harness, mode=catalog_mode)[:5]]
                )
            )
            bucket = models_by_harness.setdefault(harness, [])
            for mid in ids:
                if mid not in bucket:
                    bucket.append(mid)
    return {h: ids for h, ids in models_by_harness.items() if ids}


def run_triage(
    task: str,
    *,
    cwd: Optional[Path] = None,
    project_path: Optional[Path] = None,
    host_harness: Optional[str] = None,
    routing_profile: Optional[str] = None,
    backend: str = "herdr",
    dry_run: bool = False,
    runner_fn: Optional[Callable[[str, Optional[str], str, str], str]] = None,
) -> TriageRunResult:
    """Execute Stage-1 Mini-Scout -> Stage-2 Router -> Deterministic Validation Gate."""
    work_dir = Path(cwd or Path.cwd()).resolve()
    raw_cfg = (
        load_effective_project_config(project_path)
        if project_path is not None
        else load_effective_project_config(work_dir)
    )
    effective = load_effective_models_state(
        project_path or work_dir,
        project_cfg=raw_cfg,
        inherit_ancestors=True,
    )
    active_run = load_active_run_config()
    allowed_skills = active_run.skills if active_run is not None else None
    catalog = discover_model_catalog(raw_cfg, probe_live=False)

    active_host = host_harness or raw_cfg.ai_head.binding.kind.value
    active_profile = validate_routing_profile(routing_profile or raw_cfg.ai_head.routing_profile)
    agy_mode = raw_cfg.orchestration.agy_mode

    selection = select_triage_models(
        active_host,
        available=effective.available,
        ratings=effective.ratings,
        agy_mode=agy_mode,
        routing_profile=active_profile,
        catalog=catalog,
        disabled_harnesses=effective.disabled_harnesses,
    )

    # Headless execution always needs headless-capable bindings
    exec_selection = selection
    if selection.adapter == "native_subagent" and (
        parse_binding(selection.scout_binding).kind.value not in SUPPORTED_CLI_HARNESSES
        or parse_binding(selection.router_binding).kind.value not in SUPPORTED_CLI_HARNESSES
    ):
        exec_selection = select_triage_models(
            "kilo",
            available=effective.available,
            ratings=effective.ratings,
            agy_mode=agy_mode,
            routing_profile=active_profile,
            catalog=catalog,
            disabled_harnesses=effective.disabled_harnesses,
        )

    runner = runner_fn or _default_headless_runner

    # Stage 1: Cheap Mini-Scout
    scout_prompt = build_mini_scout_prompt(task, str(work_dir))
    try:
        raw_scout = runner(
            exec_selection.scout_binding,
            exec_selection.scout_effort,
            scout_prompt,
            str(work_dir),
        )
        scout_report = TriageScoutReport.model_validate(parse_json_payload(raw_scout))
    except Exception as err:
        return TriageRunResult(
            ok=False,
            triage_models=selection,
            error=f"Stage-1 Mini-Scout failed: {err}",
        )

    # Stage 2: Strong Routing Decider + Deterministic Validation Gate (max 1 bounded retry)
    models_map = _rated_models_map(
        effective.available,
        effective.ratings,
        catalog,
        backend=backend,
        disabled_harnesses=effective.disabled_harnesses,
    )
    rated_table = format_rated_models_table(models_map, effective.ratings)

    prev_errors: Optional[List[str]] = None
    retries_used = 0
    last_plan: Optional[RoutingPlan] = None
    last_validation: Optional[RouteValidationResult] = None

    for attempt in range(2):
        router_prompt = build_router_prompt(
            task,
            scout_report,
            rated_table,
            routing_profile=active_profile,
            backend=backend,
            agy_mode=agy_mode,
            previous_errors=prev_errors,
            allowed_skills=allowed_skills,
        )
        router_effort = exec_selection.router_effort
        try:
            raw_router = runner(
                exec_selection.router_binding,
                router_effort,
                router_prompt,
                str(work_dir),
            )
            last_plan = RoutingPlan.model_validate(parse_json_payload(raw_router))
        except Exception as err:
            if attempt == 0:
                prev_errors = [f"Malformed RoutingPlan JSON: {err}"]
                retries_used = 1
                continue
            return TriageRunResult(
                ok=False,
                triage_models=selection,
                scout_report=scout_report,
                retries_used=retries_used,
                error=f"Stage-2 Router failed after retry: {err}",
            )

        last_validation = validate_route(
            last_plan,
            available=effective.available,
            ratings=effective.ratings,
            agy_mode=agy_mode,
            backend=backend,
            disabled_harnesses=effective.disabled_harnesses,
            effective_profile=active_profile,
            allowed_skills=allowed_skills,
        )
        if last_validation.valid:
            break
        if attempt == 0:
            prev_errors = list(last_validation.errors)
            retries_used = 1
        else:
            break

    artifact_dir_str: Optional[str] = None
    if not dry_run:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        art_dir = work_dir / ".orchestration" / f"triage-{ts}"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "scout.json").write_text(
            scout_report.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        if last_plan is not None:
            (art_dir / "route.json").write_text(
                last_plan.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
        artifact_dir_str = str(art_dir)

    ok = bool(last_validation and last_validation.valid)
    return TriageRunResult(
        ok=ok,
        triage_models=selection,
        scout_report=scout_report,
        routing_plan=last_plan,
        validation=last_validation,
        retries_used=retries_used,
        artifact_dir=artifact_dir_str,
        error=(
            None
            if ok
            else "Route validation failed after retry: "
            + "; ".join(last_validation.errors if last_validation else ["unknown error"])
        ),
    )
