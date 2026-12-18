"""Advisory per-job proposal: workflow + role bindings + deviations, in one payload.

The proposal is *advisory*. It reports ``gating.valid`` / ``gating.errors`` but never
launches, mutates config, or writes a snapshot — the launchers stay the enforcers.
Every gate (allowlists, disabled harnesses, routability, Architect tiers, the frugal
floor) is delegated to :func:`validate_route` and :func:`resolve_squad`; nothing here
re-implements one.

The product-default workflow is ``ergo`` for every host and mode — there is no
per-host default, so any other workflow is a deviation that needs a reason, and a
native-target run that wants ``orchestration`` says so explicitly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import CatalogError, qualify_binding_slug
from herdr_master.core.model_ratings import (
    ModelRatingsMap,
    effective_worker_tier,
    lookup_rating,
)
from herdr_master.core.models import HarnessBinding, Squad
from herdr_master.core.run_config import load_active_run_config
from herdr_master.core.slug import InvalidBindingSlugError, parse_binding
from herdr_master.pipeline.squad import (
    ResolvedSquad,
    SquadValidationError,
    inherited_routing_profile,
    resolve_squad,
)
from herdr_master.pipeline.triage import RoutingPlan, validate_route

PROPOSAL_SCHEMA_VERSION = 1
PRODUCT_DEFAULT_WORKFLOW = "ergo"
PRODUCT_DEFAULT_WORKER_MODE = "balanced"
# Workflows whose roles are a real squad and are therefore re-gated by resolve_squad().
_PIPELINE_WORKFLOWS = frozenset({"ergo", "orchestration"})
# Workflows that dispatch workers, so worker_mode is a meaningful deviation.
_WORKER_WORKFLOWS = frozenset({"ergo", "orchestration", "direct"})
_PLAN_ROLES = ("scout", "architect", "reviewer")
_AUTO_REASONS = {
    "project": "configured in the project config",
    "run_snapshot": "pinned by the run snapshot",
}


class ProposalRequest(BaseModel):
    """One job's proposed routing plus the caller's reasons for every deviation."""

    model_config = ConfigDict(extra="allow")

    plan: RoutingPlan
    planning_only: bool = False
    trivial: bool = False
    reasons: Dict[str, str] = Field(default_factory=dict)


def build_proposal(
    request: ProposalRequest,
    *,
    project_path: Optional[Path] = None,
    run_squad_path: Optional[Path] = None,
    available: Optional[AvailableModels] = None,
    ratings: Optional[ModelRatingsMap] = None,
    agy_mode: str = "subagents",
    backend: str = "herdr",
    disabled_harnesses: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
    allowed_skills: Optional[Sequence[str] | set[str] | frozenset[str]] = None,
) -> Dict[str, Any]:
    """Compose the proposal payload for ``request``. Never raises for routing problems."""
    plan = request.plan
    errors: List[str] = []
    advisories: List[str] = []
    deviations: List[Dict[str, Any]] = []

    effective_allowed_skills = allowed_skills
    if effective_allowed_skills is None:
        active_run = load_active_run_config()
        if active_run is not None:
            effective_allowed_skills = active_run.skills

    # One effective mode for the route check, squad resolution and the reported mode, so
    # the proposal can never validate against one mode and resolve in another.
    mode = _effective_mode(plan, backend)
    mode_mismatch = plan.target_mode != mode
    if mode_mismatch:
        errors.append(
            f"target_mode: workflow '{plan.workflow}' on backend "
            f"'{backend.strip().lower()}' runs in mode '{mode}', but target_mode is "
            f"'{plan.target_mode}'; set target_mode='{mode}'."
        )

    # The inherited project/product profile is the ceiling. A generated
    # plan.worker_mode is a deviation, never an authority to raise it.
    inherited_profile = inherited_routing_profile(project_path, mode=mode)
    route = validate_route(
        plan,
        available=available,
        ratings=ratings,
        agy_mode=agy_mode,
        backend=backend,
        disabled_harnesses=disabled_harnesses,
        effective_profile=inherited_profile,
        allowed_skills=effective_allowed_skills,
    )
    errors.extend(route.errors)
    advisories.extend(route.advisories)

    # 3. Workflow policy: ergo is the product default; the other routes need a reason.
    if plan.workflow == "council" and not request.planning_only:
        errors.append(
            "planning_only: workflow 'council' is planning-only; pass planning_only=true "
            "(nothing is implemented on this route)."
        )
    if plan.workflow == "direct" and not request.trivial:
        errors.append(
            "trivial: workflow 'direct' is for trivial, no-design work; pass trivial=true "
            "or choose a pipeline workflow."
        )
    if plan.workflow != PRODUCT_DEFAULT_WORKFLOW:
        deviations.append(
            _deviation(
                "workflow",
                default=PRODUCT_DEFAULT_WORKFLOW,
                chosen=plan.workflow,
                source="override",
                reasons=request.reasons,
                errors=errors,
            )
        )

    if plan.workflow in _PIPELINE_WORKFLOWS:
        resolved = base = None
        # A plan naming another mode was already rejected: its bindings belong to that
        # mode, so resolving them here would report what would not run.
        if route.valid and not mode_mismatch:
            resolved, base = _resolve(
                plan,
                mode=mode,
                project_path=project_path,
                run_squad_path=run_squad_path,
                errors=errors,
            )
        if resolved is not None:
            advisories.extend(resolved.advisories)
            roles = _resolved_roles(resolved)
            workers = _resolved_workers(resolved)
            for role in _PLAN_ROLES:
                source = _source_label(resolved.sources, role)
                if source in ("project", "run_snapshot", "override"):
                    # The default is what would actually run without this layer: the base
                    # resolution for a caller override, the catalog row below it otherwise.
                    default = getattr(base.squad if source == "override" else Squad(), role)
                    deviations.append(
                        _deviation(
                            role,
                            default=default.to_slug(),
                            chosen=getattr(resolved.squad, role).to_slug(),
                            source=source,
                            reasons=request.reasons,
                            errors=errors,
                        )
                    )
            worker_source = _source_label(resolved.sources, "workers")
            if worker_source in ("project", "run_snapshot", "override"):
                deviations.append(
                    _deviation(
                        "workers",
                        default=_pool_slug(Squad().worker_pool),
                        chosen=_pool_slug(resolved.squad.worker_pool),
                        source=worker_source,
                        reasons=request.reasons,
                        errors=errors,
                    )
                )
            mode_key = resolved.mode
            native_harness = resolved.native_harness
        else:
            roles = _plan_roles(plan, mode)
            workers = _empty_workers(plan, inherited_profile)
            mode_key = mode
            native_harness = plan.target_harness if mode == "native" else None
    else:
        # council / direct / herdr-master are not squads: report the plan's own bindings.
        roles = _plan_roles(plan, mode)
        workers = _empty_workers(plan, inherited_profile)
        mode_key = mode
        native_harness = plan.target_harness if mode == "native" else None
        if plan.workflow == "direct":
            _check_direct_floor(
                plan, ratings, errors, mode=mode, effective_profile=inherited_profile
            )

    if plan.worker_mode != inherited_profile and plan.workflow in _WORKER_WORKFLOWS:
        deviations.append(
            _deviation(
                "worker_mode",
                default=inherited_profile,
                chosen=plan.worker_mode,
                source="override",
                reasons=request.reasons,
                errors=errors,
            )
        )

    return {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "workflow": plan.workflow,
        "workflow_source": (
            "product_default" if plan.workflow == PRODUCT_DEFAULT_WORKFLOW else "override"
        ),
        "mode": mode_key,
        "native_harness": native_harness,
        "roles": roles,
        "workers": workers,
        "deviations": deviations,
        "gating": {
            "valid": not errors,
            "errors": errors,
            "advisories": advisories,
        },
    }


def _effective_mode(plan: RoutingPlan, backend: str) -> str:
    """The single mode validation, resolution and reporting all use.

    Native ``orchestration`` runs inside one harness's own subagents whatever the active
    backend is; every other workflow runs on that backend (``core`` or ``herdr``).
    """
    if plan.workflow == "orchestration":
        return "native"
    return "core" if backend.strip().lower() == "core" else "herdr"


def _resolve(
    plan: RoutingPlan,
    *,
    mode: str,
    project_path: Optional[Path],
    run_squad_path: Optional[Path],
    errors: List[str],
) -> Tuple[Optional[ResolvedSquad], Optional[ResolvedSquad]]:
    """Resolve the plan's squad through the real resolver, or report why it cannot.

    Returns ``(final, base)``. The base resolution is the layer below the plan
    (project / run snapshot / product default, adapted to the rated set). A plan role
    binding becomes a resolver override only when it differs from **both** the base
    binding and the product-default catalog binding — echoing the defaults is the
    ordinary case, not a caller override. Deviations are read from the final
    resolution's ``sources``, never by diffing the two squads.
    """
    native_harness = plan.target_harness if mode == "native" else None
    try:
        base = resolve_squad(
            project_path,
            mode=mode,
            native_harness=native_harness,
            run_squad_path=run_squad_path,
        )
        overrides: Dict[str, str] = {}
        product_default = Squad()
        for role in _PLAN_ROLES:
            raw = getattr(plan, role)
            if not raw:
                continue  # validate_route already reported the missing role
            try:
                qualified = qualify_binding_slug(raw, mode=mode, native_harness=native_harness)
                planned = parse_binding(qualified, label=role)
            except (CatalogError, InvalidBindingSlugError):
                continue  # validate_route already reported the invalid binding
            if _same_binding(getattr(base.squad, role), planned):
                continue
            if _same_binding(getattr(product_default, role), planned):
                continue  # echoes the product default; the resolver's adaptation is not a deviation
            overrides[role] = planned.to_slug()
        # A generated worker_mode never becomes the resolver ceiling. The
        # deviation is reported by the caller against the inherited profile.
        if not overrides:
            return base, base
        final = resolve_squad(
            project_path,
            mode=mode,
            native_harness=native_harness,
            run_squad_path=run_squad_path,
            overrides=overrides or None,
            override_authority="stage2_output",
        )
        return final, base
    except (CatalogError, SquadValidationError) as err:
        errors.append(f"resolve_squad: {err}")
        return None, None


def _same_binding(base: HarnessBinding, planned: HarnessBinding) -> bool:
    """A plan that omits effort inherits the layer's effort instead of clearing it."""
    if (base.kind, base.model) != (planned.kind, planned.model):
        return False
    return planned.effort is None or planned.effort == base.effort


def _resolved_roles(resolved: ResolvedSquad) -> List[Dict[str, Any]]:
    return [
        _role_row(role, getattr(resolved.squad, role), _source_label(resolved.sources, role))
        for role in _PLAN_ROLES
    ]


def _resolved_workers(resolved: ResolvedSquad) -> Dict[str, Any]:
    return {
        "mode": resolved.worker_mode,
        "source": _source_label(resolved.sources, "workers"),
        "allowed_coder_models": resolved.allowed_coder_models,
        "shortlist": [
            {
                "label": row["label"],
                "harness": row["binding"]["kind"],
                "model": row["binding"]["model"],
                "effort": row["binding"]["effort"],
                "enabled": row["enabled"],
            }
            for row in resolved.workers
        ],
    }


def _plan_roles(plan: RoutingPlan, mode: str) -> List[Dict[str, Any]]:
    """Roles straight from the plan (no squad resolution), all sourced ``override``."""
    names: List[Tuple[str, Optional[str]]] = []
    if plan.workflow == "council":
        names = [
            ("coordinator", plan.coordinator),
            ("scout", plan.scout),
            *((f"council_member_{idx + 1}", slug) for idx, slug in enumerate(plan.council_members)),
        ]
    elif plan.workflow == "direct":
        names = [
            ("direct_binding", plan.direct_binding),
            ("direct_reviewer", plan.direct_reviewer),
        ]
    elif plan.workflow == "herdr-master":
        names = [("coordinator", plan.coordinator)]
    else:  # unresolved pipeline (route invalid): show what the plan asked for
        names = [(role, getattr(plan, role)) for role in _PLAN_ROLES]

    native_harness = plan.target_harness if mode == "native" else None
    rows: List[Dict[str, Any]] = []
    for role, raw in names:
        if not raw:
            continue
        try:
            qualified = qualify_binding_slug(raw, mode=mode, native_harness=native_harness)
            binding = parse_binding(qualified, label=role)
        except (CatalogError, InvalidBindingSlugError):
            continue  # validate_route already reported the invalid binding
        rows.append(_role_row(role, binding, "override"))
    return rows


def _empty_workers(plan: RoutingPlan, effective_profile: str) -> Dict[str, Any]:
    del plan
    return {
        "mode": effective_profile,
        "source": "product_default",
        "allowed_coder_models": "",
        "shortlist": [],
    }


def _check_direct_floor(
    plan: RoutingPlan,
    ratings: Optional[ModelRatingsMap],
    errors: List[str],
    *,
    mode: str,
    effective_profile: str,
) -> None:
    """The no-Architect route still owes the approved frugal/quality Tier 2 floor."""
    if effective_profile not in ("frugal", "quality") or not plan.direct_binding:
        return
    try:
        qualified = qualify_binding_slug(
            plan.direct_binding,
            mode=mode,
            native_harness=plan.target_harness if mode == "native" else None,
        )
        binding = parse_binding(qualified, label="direct_binding")
    except (CatalogError, InvalidBindingSlugError):
        return  # validate_route already reported the invalid binding
    rating = lookup_rating(ratings, binding.kind.value, binding.model)
    if rating is None:
        errors.append(
            f"direct_binding: '{binding.to_slug()}' has no rating; worker_mode "
            f"'{effective_profile}' requires a rated Tier 2+ binding."
        )
    elif effective_worker_tier(rating) < 2:
        errors.append(
            f"direct_binding: '{binding.to_slug()}' is Tier 1 (Cheap/Fast); worker_mode "
            f"'{effective_profile}' requires Tier 2 or Tier 3."
        )


def _role_row(role: str, binding: HarnessBinding, source: str) -> Dict[str, Any]:
    return {
        "role": role,
        "harness": binding.kind.value,
        "model": binding.model,
        "effort": binding.effort.value if binding.effort else None,
        "source": source,
    }


def _source_label(sources: Dict[str, str], key: str) -> str:
    # The resolver's "dynamic" is its own adaptation of the product default to the rated
    # set; the §6 vocabulary has no such layer, and it is not a deviation from defaults.
    source = sources.get(key, "product_default")
    return "product_default" if source == "dynamic" else source


def _pool_slug(pool: List[HarnessBinding]) -> str:
    return ", ".join(worker.to_slug() for worker in pool)


def _deviation(
    field: str,
    *,
    default: str,
    chosen: str,
    source: str,
    reasons: Dict[str, str],
    errors: List[str],
) -> Dict[str, Any]:
    """One deviation row. ``override`` deviants must carry a caller-supplied reason."""
    reason = (reasons.get(field) or "").strip()
    if not reason:
        reason = _AUTO_REASONS.get(source, "")
        if not reason:
            errors.append(
                f"{field}: '{chosen}' differs from the default '{default}' (source "
                f"'{source}'); a reason is required (reasons['{field}'])."
            )
    return {
        "field": field,
        "default": default,
        "chosen": chosen,
        "source": source,
        "reason": reason,
    }


__all__ = [
    "PROPOSAL_SCHEMA_VERSION",
    "PRODUCT_DEFAULT_WORKFLOW",
    "ProposalRequest",
    "build_proposal",
]
