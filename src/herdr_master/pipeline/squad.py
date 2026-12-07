"""Squad configuration lifecycle, validation, serialization, and prompt formatting."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import tomli_w

from herdr_master.core.available_models import (
    AvailableModels,
    enabled_model_ids,
    resolve_effective_coder_scope,
)
from herdr_master.core.catalog import (
    SCHEMA_VERSION,
    CatalogError,
    HarnessKind,
    LaunchMode,
    describe_core_agent,
    describe_herdr_agent,
    describe_native_agent,
    ensure_herdr_routable,
    get_harness,
    native_binding_error,
    qualify_binding_slug,
    split_worker_bindings,
    supported_harnesses,
    validate_mode,
    worker_capability,
    worker_route_note,
)
from herdr_master.core.config import (
    configured_pin_inputs,
    find_project_config_path,
    load_effective_models_state,
    load_effective_project_config,
    load_project_config,
    project_model_overrides,
    resolve_effective_worker_mode,
    save_project_config,
    squad_to_project_config,
    validate_routing_profile,
)
from herdr_master.core.model_ratings import (
    ModelRating,
    ModelRatingsMap,
    derive_recommended_roles,
    detect_model_family,
    effective_worker_tier,
    format_context_window,
    lookup_rating,
)
from herdr_master.core.models import EffortLevel, HarnessBinding, Squad
from herdr_master.core.selection_policy import (
    SelectionCandidate,
    binding_view,
    is_trusted_pin_source,
    rank_candidates,
    resolve_boundary_profile,
    resolve_effort,
    role_guidance,
)
from herdr_master.core.slug import InvalidBindingSlugError, parse_binding, parse_slug_components

_ROLE_KEYS = ("scout", "architect", "reviewer")
_SOURCE_KEYS = ("scout", "architect", "reviewer", "workers")
WORKER_TIER_LABELS: Dict[int, str] = {
    1: "fast/cheap",
    2: "decent/all-around",
    3: "frontier/clever",
}
MODE_TIER_PREFERENCE: Dict[str, Tuple[int, ...]] = {
    "balanced": (2, 1, 3),
    "frugal": (1, 2),
    "quality": (3, 2, 1),
    "fast": (1, 2, 3),
}
_TIER_BUCKET_LABELS = {1: "fast", 2: "all-rounder", 3: "frontier"}
MODE_WORKER_TIER_QUOTAS = {
    "frugal": {1: 2, 2: 1, 3: 0},
    "balanced": {1: 1, 2: 1, 3: 1},
    "quality": {1: 1, 2: 1, 3: 1},
    "fast": {1: 1, 2: 1, 3: 1},
}
_UNRATED_FALLBACK_CAP = 3
MODE_ROLE_TIER_GUIDANCE: Dict[str, Dict[str, Tuple[int, ...]]] = {
    "balanced": {"scout": (1,), "architect": (3, 2), "reviewer": (2,), "worker": (2, 1)},
    "frugal": {"scout": (1,), "architect": (2,), "reviewer": (1, 2), "worker": (1, 2)},
    "quality": {"scout": (2,), "architect": (3,), "reviewer": (3,), "worker": (3, 2)},
    "fast": {"scout": (1,), "architect": (2, 3), "reviewer": (2, 1), "worker": (1, 2)},
}
_FRUGAL_ARCHITECT_EFFORT_ERROR = (
    "Frugal Architect requires a rated, available Tier 2 model with non-low supported "
    "effort (or fixed effort); add an eligible model to [models.available] or choose "
    "another worker_mode."
)
_FRUGAL_ARCHITECT_EVIDENCE_ERROR = (
    "Frugal Architect: no eligible Tier 2 candidate meets the registry Architect criterion "
    "(intelligence >= 85 and coding >= 80). Add a suitable rated Tier 2 model to "
    "[models.available], or pin an explicit architect that is adequate for this task."
)
_EFFORT_ORDER = ("low", "medium", "high", "max")
MODE_ROLE_EFFORT: Dict[str, Dict[str, str]] = {
    "balanced": {"scout": "medium", "architect": "max", "reviewer": "high"},
    "quality": {"scout": "high", "architect": "max", "reviewer": "max"},
    "frugal": {"scout": "low", "architect": "medium", "reviewer": "medium"},
    "fast": {"scout": "low", "architect": "medium", "reviewer": "low"},
}
_COMPACT_ROLES = {
    "scout": "scout",
    "architect": "architect",
    "reviewer": "reviewer",
    "workers": "workers",
    "worker": "workers",
    "coder": "workers",
    "coders": "workers",
}


class SquadValidationError(ValueError):
    """Raised when squad configuration violates invariants."""


def validate_squad(squad: Squad) -> List[str]:
    """Validate squad configuration and return a list of error messages.

    Checks:
    - An intentional empty shortlist is valid. A non-empty pool still needs one enabled worker.
    - No duplicate (kind, model, effort) entries in the worker pool.
    - Scout, Architect, and Reviewer are valid bindings.
    """
    errors: List[str] = []

    if squad.worker_pool and not any(worker.enabled for worker in squad.worker_pool):
        errors.append(
            "Worker pool cannot be all disabled: at least one enabled worker model is required."
        )

    for role_name, binding in (
        ("scout", squad.scout),
        ("architect", squad.architect),
        ("reviewer", squad.reviewer),
    ):
        if not binding.kind or not binding.model:
            errors.append(f"{role_name.capitalize()} binding is incomplete.")

    seen_bindings = set()
    for idx, worker in enumerate(squad.worker_pool):
        key = (worker.kind, worker.model, worker.effort)
        if key in seen_bindings:
            errors.append(f"Duplicate worker model binding at row {idx + 1}: '{worker.to_slug()}'")
        seen_bindings.add(key)

    return errors


_WORKER_MODE_GUIDANCE: Dict[str, str] = {
    "balanced": (
        "pick best value within the target tier (balance capability against cost_efficiency — "
        "price/quota matters even on subscription); scout T1 cheapest, reviewer T2 best-value "
        "cross-family, architect mid/value T3 (or T2 if simple), workers best value per task"
    ),
    "quality": (
        "pick highest capability within the target tier (intelligence/coding/agentic with higher "
        "effort); scout T2 best, architect top T3, reviewer top T3 cross-family, workers best "
        "in their required tier"
    ),
    "fast": ("pick fastest within T1/T2 (highest speed with adequate coding skill and low effort)"),
    "frugal": (
        "select sufficiently capable models for the task first, then minimize cost "
        "within Tier 1 or Tier 2; Tier 3 is excluded. Architect is crucial: use Tier 2 "
        "and appropriate non-low supported effort for the task; price/quota matters "
        "even on subscription"
    ),
}


def _architect_evidence(rating: ModelRating) -> bool:
    """Return whether the registry's own role derivation marks ``rating`` as Architect-capable.

    Derived from current ratings rather than stored ``recommended_roles``, which may be stale.
    This is a role-suitability proxy, not proof of adequacy for a specific task.
    """
    return "architect" in derive_recommended_roles(rating)


def _coder_evidence_rank(rating: Optional[ModelRating], worker_mode: str) -> int:
    """Frugal ranks explicit stored ``coder`` recommendations ahead of unknowns within a tier.

    Empty ``recommended_roles`` means unknown, not inadequate, so unknowns keep rank 1 and
    stay eligible. Coder evidence is never derived here: ``derive_recommended_roles`` has a
    fallback that labels a weak model ``coder`` when no role criterion is met.
    """
    if worker_mode != "frugal" or rating is None:
        return 0
    return 0 if "coder" in rating.recommended_roles else 1


def worker_mode_rank_score(rating: Optional[ModelRating], worker_mode: str = "balanced") -> float:
    """Compute an intra-tier sorting score for a candidate model under ``worker_mode``.

    ``cost_efficiency`` always weighs in ``frugal`` and ``balanced`` even on
    ``subscription`` because expensive models consume subscription limits faster.
    """
    if rating is None:
        return -1.0
    mode = validate_routing_profile(worker_mode)
    billing_bonus = (
        3.0
        if rating.billing_tier == "free"
        else (1.5 if rating.billing_tier == "subscription" else 0.0)
    )
    if mode == "quality":
        return (
            0.42 * rating.coding
            + 0.36 * rating.intelligence
            + 0.20 * rating.agentic
            + 0.02 * rating.cost_efficiency
        )
    if mode == "fast":
        return 0.50 * rating.speed + 0.30 * rating.coding + 0.20 * rating.cost_efficiency
    if mode == "frugal":
        return (
            0.65 * rating.cost_efficiency
            + 0.15 * rating.speed
            + 0.15 * rating.coding
            + 0.05 * rating.agentic
            + billing_bonus
        )
    # balanced: best value within tier (capability balanced with cost/quota efficiency)
    return (
        0.30 * rating.coding
        + 0.25 * rating.intelligence
        + 0.15 * rating.agentic
        + 0.20 * rating.cost_efficiency
        + 0.10 * rating.speed
        + (billing_bonus * 0.5)
    )


def tier_preference_rank(tier: int, worker_mode: str = "balanced") -> int:
    """Return the preference index for a worker tier; unknown tiers sort last."""
    mode = validate_routing_profile(worker_mode)
    try:
        return MODE_TIER_PREFERENCE[mode].index(tier)
    except ValueError:
        return 3


def worker_tier_allowed(tier: int, *, very_hard: bool, worker_mode: str = "balanced") -> bool:
    """Return whether a rated tier is eligible for the task and selected mode."""
    if type(very_hard) is not bool:
        raise ValueError("very_hard must be a boolean from the difficulty classifier")
    mode = validate_routing_profile(worker_mode)
    if tier not in (1, 2, 3):
        return False
    if tier == 3 and mode == "frugal":
        return False
    return tier != 3 or very_hard or mode == "quality"


def preferred_coder_pool(
    pool: List[HarnessBinding],
    ratings: Optional[ModelRatingsMap],
    *,
    very_hard: bool,
    worker_mode: str = "balanced",
) -> List[HarnessBinding]:
    """Filter enabled rated bindings by tier policy and order by mode preference."""
    mode = validate_routing_profile(worker_mode)
    ranked = []
    for index, binding in enumerate(pool):
        if not binding.enabled:
            continue
        rating = lookup_rating(ratings, binding.kind, binding.model)
        if rating is None:
            continue
        tier = effective_worker_tier(rating)
        if not worker_tier_allowed(tier, very_hard=very_hard, worker_mode=mode):
            continue
        ranked.append(
            (
                tier_preference_rank(tier, mode),
                _coder_evidence_rank(rating, mode),
                -worker_mode_rank_score(rating, mode),
                index,
                binding,
            )
        )
    ranked.sort(key=lambda item: item[:4])
    return [item[4] for item in ranked]


def format_mode_tier_guidance(worker_mode: str = "balanced") -> str:
    """Format tier definitions and nonbinding role preferences for a mode."""
    mode = validate_routing_profile(worker_mode)
    role_guidance = MODE_ROLE_TIER_GUIDANCE[mode]
    lines = [
        "WORKER TIERS:",
        *(f"{tier}={label}" for tier, label in WORKER_TIER_LABELS.items()),
        f"MODE PREFERENCE ({mode}): "
        + " > ".join(str(tier) for tier in MODE_TIER_PREFERENCE[mode]),
        "ROLE TIER GUIDANCE:",
    ]
    lines.extend(
        f"{role}: {', '.join(str(tier) for tier in tiers)}" for role, tiers in role_guidance.items()
    )
    lines.append(f"INTRA-TIER PICK ({mode}): {_WORKER_MODE_GUIDANCE[mode]}")
    lines.append("These are baseline guidelines; AiHead / Architect make the final call per task.")
    return "\n".join(lines)


def eligible_coder_pool(
    pool: List[HarnessBinding],
    ratings: Optional[ModelRatingsMap],
    *,
    very_hard: bool,
    worker_mode: str = "balanced",
) -> List[HarnessBinding]:
    """Filter a resolved pool per task; unknown and disabled routes never qualify."""
    if type(very_hard) is not bool:
        raise ValueError("very_hard must be a boolean from the difficulty classifier")
    ranked = []
    for index, binding in enumerate(pool):
        if not binding.enabled:
            continue
        rating = lookup_rating(ratings, binding.kind, binding.model)
        if rating is None:
            continue
        tier = effective_worker_tier(rating)
        if not worker_tier_allowed(tier, very_hard=very_hard, worker_mode=worker_mode):
            continue
        ranked.append(
            (
                tier,
                _coder_evidence_rank(rating, worker_mode),
                -worker_mode_rank_score(rating, worker_mode),
                index,
                binding,
            )
        )
    ranked.sort(key=lambda item: item[:4])
    return [item[4] for item in ranked]


def build_dynamic_coder_pool(
    *,
    available: Optional[AvailableModels],
    ratings: Optional[ModelRatingsMap],
    mode: LaunchMode = "herdr",
    native_harness: Optional[str] = None,
    agy_mode: str = "subagents",
    worker_mode: str = "balanced",
    disabled_harnesses: Optional[List[str] | set[str] | frozenset[str]] = None,
    coder_scope: Optional[Sequence[str]] = None,
) -> tuple[List[HarnessBinding], str, List[str]]:
    """Derive the Architect's coder pool from the shared selection policy.

    ``coder_scope is None`` inherits ordinary automatic eligibility. ``()`` is an
    intentional empty shortlist. An empty result is empty: callers must not retain
    the product worker pool.
    """
    mode_key = validate_mode(mode)
    disabled_set = {str(h).strip().lower() for h in (disabled_harnesses or ())}
    advisories: List[str] = []
    pairs: List[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add_candidate(kind_str: str, model_id: str) -> None:
        if kind_str.strip().lower() in disabled_set:
            return
        key = (kind_str, model_id)
        if key in seen:
            return
        # Validate routability silently so incompatible entries never break resolution
        try:
            if mode_key == "native":
                host = native_harness or kind_str
                if host == "agy" and agy_mode == "swarm":
                    ensure_herdr_routable(
                        kind_str, model_id, None, role="worker", require_effort=False
                    )
                else:
                    if native_binding_error(kind_str, model_id, role="coder", native_harness=host):
                        return
            else:
                if mode_key == "core" and kind_str not in supported_harnesses(mode="core"):
                    return
                ensure_herdr_routable(kind_str, model_id, None, role="worker", require_effort=False)
        except CatalogError:
            return
        seen.add(key)
        pairs.append(key)

    source_tag = "available_rated"

    if mode_key == "native":
        if not native_harness:
            return [], "product_default", advisories
        host = get_harness(native_harness).kind
        pool_mode = "herdr" if (host == "agy" and agy_mode == "swarm") else "native"
        allow = enabled_model_ids(available, pool_mode, host)
        if allow is None and pool_mode == "native" and host != "agy":
            allow = enabled_model_ids(available, "herdr", host)
        if allow is not None:
            for mid in allow:
                add_candidate(host, mid)
        else:
            source_tag = "rated_fallback"
            for mid in (ratings or {}).get(host, {}):
                add_candidate(host, mid)
            if pairs:
                advisories.append(
                    f"No [models.available] allowlist configured for {host}; "
                    "using rated models. Configure Available models in `aihead --setup`."
                )
    elif mode_key == "core":
        core_map = (
            available.core
            if (available is not None and available.core is not None)
            else (available.herdr if available is not None else None)
        )
        if core_map:
            core_supported = set(supported_harnesses(mode="core"))
            ordered_harnesses = [
                k.value for k in HarnessKind if k.value in core_map and k.value in core_supported
            ]
            ordered_harnesses.extend(
                k for k in core_map if k not in ordered_harnesses and k in core_supported
            )
            for h_kind in ordered_harnesses:
                for mid in core_map.get(h_kind, ()):
                    add_candidate(h_kind, mid)
        else:
            source_tag = "rated_fallback"
            if ratings:
                for h_kind in supported_harnesses(mode="core"):
                    for mid in ratings.get(h_kind, {}):
                        add_candidate(h_kind, mid)
                if pairs:
                    advisories.append(
                        "No [models.available] allowlist configured; using rated models. "
                        "Configure Available models in `aihead --setup`."
                    )
    else:
        if available is not None and available.herdr:
            ordered_harnesses = [k.value for k in HarnessKind if k.value in available.herdr]
            ordered_harnesses.extend(k for k in available.herdr if k not in ordered_harnesses)
            for h_kind in ordered_harnesses:
                for mid in available.herdr.get(h_kind, ()):
                    add_candidate(h_kind, mid)
        else:
            source_tag = "rated_fallback"
            if ratings:
                for h_kind in supported_harnesses(mode="herdr"):
                    for mid in ratings.get(h_kind, {}):
                        add_candidate(h_kind, mid)
                if pairs:
                    advisories.append(
                        "No [models.available] allowlist configured; using rated models. "
                        "Configure Available models in `aihead --setup`."
                    )

    if coder_scope is not None:
        allowed_ids = set(coder_scope)
        pairs = [pair for pair in pairs if pair[1] in allowed_ids]
        if not coder_scope:
            advisories.append(
                "Coder scope is intentionally empty; the automatic worker shortlist is empty."
            )
            return [], "coder_scope_empty", advisories

    if not pairs:
        return [], source_tag, advisories

    worker_mode = validate_routing_profile(worker_mode)
    policy_rows: List[SelectionCandidate] = []
    has_rated_candidate = False
    for h_kind, mid in pairs:
        rating = lookup_rating(ratings, h_kind, mid)
        if rating is not None:
            has_rated_candidate = True
        policy_rows.append(_selection_candidate(h_kind, mid, mode_key, rating))
    ranked = rank_candidates(
        policy_rows,
        profile=worker_mode,
        role="coder",
        coder_scopes=(coder_scope,),
    )
    selected_rows = list(ranked.selected[:3])
    if not selected_rows and worker_mode == "frugal" and has_rated_candidate:
        source_tag = "frugal_excluded"
        advisories.append(
            "Frugal mode excludes Tier 3 models; no eligible Tier 1 or Tier 2 coder "
            "models were rated."
        )
    pool: List[HarnessBinding] = []
    for order_idx, assessment in enumerate(selected_rows):
        candidate = assessment.candidate
        rating = candidate.rating
        label = (
            f"{_TIER_BUCKET_LABELS[effective_worker_tier(rating)]}-worker-{order_idx + 1}"
            if rating is not None
            else f"unrated-worker-{order_idx + 1}"
        )
        pool.append(
            HarnessBinding(
                kind=HarnessKind(get_harness(candidate.kind).kind),
                model=candidate.model,
                effort=None,
                label=label,
                enabled=True,
                order=order_idx,
            )
        )
    return pool, source_tag, advisories


def format_allowed_coder_models(
    squad: Squad,
    *,
    mode: LaunchMode = "herdr",
    native_harness: Optional[str] = None,
    ratings: Optional[ModelRatingsMap] = None,
    worker_mode: str = "balanced",
) -> str:
    """Format the ordered worker pool block to paste into the Architect prompt.

    Workers do not have a hardcoded thinking effort; the Architect dynamically
    decides reasoning effort per task. Constraint lines name the supported routes.
    """
    eff_mode = validate_routing_profile(worker_mode)
    guidance = _WORKER_MODE_GUIDANCE[eff_mode]
    lines: List[str] = [
        f"WORKER SELECTION MODE: {eff_mode} ({guidance})",
        "ALLOWED CODER MODELS: (assign each task in plan.md one worker model from this list, "
        "and select reasoning effort from that model's effort line):",
        "WORKER EFFORT: effort is for execution, not redesign. The plan already fixes goal, "
        "files, interfaces, and verification.",
        "- low: mechanical — one file, known pattern, small change, obvious verification.",
        "- Raise only to apply an existing pattern without blind copy, hold an invariant "
        "across points, diagnose a failed test, or handle concurrency, data loss, or an "
        "ambiguous contract.",
        f"- Mode caps, it does not lock a level ({eff_mode}): fast stays low; frugal is not "
        "automatically low; balanced rises only for a hard task; quality prefers higher "
        "effort within the model's supported levels.",
        "- An effort outside that model's effort line is invalid.",
    ]
    ordered = sorted(enumerate(squad.worker_pool), key=lambda pair: (pair[1].order, pair[0]))
    for _, worker in ordered:
        if not worker.enabled:
            continue
        slug = worker.to_slug(include_effort=False)
        rating = lookup_rating(ratings, worker.kind.value, worker.model)
        if rating is not None:
            ctx = format_context_window(rating.context_window)
            eff = (
                f"choose {'|'.join(rating.supported_efforts)}"
                if rating.supported_efforts
                else "fixed/none"
            )
            roles = ",".join(rating.recommended_roles) if rating.recommended_roles else "-"
            tier = effective_worker_tier(rating)
            tier_source = (
                "manual"
                if rating.worker_tier_override
                else "derived"
                if rating.worker_tier is None
                else "auto"
            )
            lines.append(
                f"- {slug} | fam={rating.family} | "
                f"I:{rating.intelligence} C:{rating.coding} A:{rating.agentic} "
                f"S:{rating.speed} $:{rating.cost_efficiency} Ctx:{ctx} | "
                f"billing_tier={rating.billing_tier} | "
                f"worker_tier={tier} ({tier_source}) | effort: {eff} | roles={roles}"
            )
        else:
            hint = f" ({worker.label})" if worker.label else ""
            desc = f" — {worker.description}" if worker.description else ""
            lines.append(f"- {slug}{hint}{desc}")
        note = worker_route_note(
            worker.kind.value,
            worker.model,
            mode=mode,
            native_harness=native_harness,
        )
        if note:
            lines.append(f"  {note}")
    return "\n".join(lines)


def _selection_candidate(
    kind: str,
    model: str,
    mode: str,
    rating: Optional[ModelRating],
) -> SelectionCandidate:
    """Exact requested id. A missing rating stays unknown, not a low tier."""
    tier = effective_worker_tier(rating) if rating is not None else None
    return SelectionCandidate(
        kind=kind,
        model=model,
        mode=mode,
        rating=rating,
        tier=tier,
        family=rating.family if rating is not None else None,
        speed=rating.speed if rating is not None else None,
    )


def _policy_error(role: str, decision: Any) -> str:
    alternatives = ", ".join(decision.alternatives) or "none"
    return (
        f"{role}: '{decision.kind}:{decision.model}' is not launch-legal "
        f"({decision.reason}). Alternatives: {alternatives}. Not rewritten."
    )


def _apply_decision_effort(binding: HarnessBinding, decision: Any) -> None:
    """Apply certified effort only. Never substitute emitted_model for the slug."""
    view = binding_view(decision)
    applied = view.get("applied_effort")
    binding.effort = EffortLevel(applied) if applied else None


def canonical_model_pins(raw: Any) -> Dict[str, str]:
    """Model-list pin labels, unchanged. A stored label is not authority by itself."""
    return _canonical_pin_map(raw, nested="model")


_BOUNDARY_TOKEN = object()


@dataclass(frozen=True)
class EffortPinRecord:
    """Exact operator effort plus the boundary that supplied it."""

    source: str
    effort: str

    def to_dict(self) -> Dict[str, str]:
        return {"source": self.source, "effort": self.effort}


@dataclass(frozen=True)
class WorkerFixedRecord:
    """Per-worker fixed-variant evidence, separate from Architect task effort."""

    source: str
    kind: str
    model: str
    encoded_fixed: bool
    explicit_effort: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "kind": self.kind,
            "model": self.model,
            "encoded_fixed": self.encoded_fixed,
            "explicit_effort": self.explicit_effort,
        }


class OperatorBoundary:
    """Pin evidence established by reading operator or config input.

    A serialized claim cannot construct this object. Approval of a digest does
    not turn a generated label into a CLI or project pin.
    """

    def __init__(
        self,
        *,
        model_pins: Mapping[str, str],
        effort_records: Mapping[str, EffortPinRecord],
        worker_fixed: Sequence[WorkerFixedRecord],
        mode: str,
        profile: str,
        _token: object,
    ) -> None:
        if _token is not _BOUNDARY_TOKEN:
            raise CatalogError(
                "Operator pin evidence must be established at a trusted input boundary. "
                "Serialized claims are not authority."
            )
        self.model_pins = dict(model_pins)
        self.effort_records = dict(effort_records)
        self.worker_fixed = list(worker_fixed)
        self.mode = mode
        self.profile = profile
        self.origin = "operator_boundary"


def effort_pin_records(raw: Any) -> Dict[str, EffortPinRecord]:
    """Typed effort pins. A bare source string is not an effort pin."""
    if not isinstance(raw, Mapping):
        return {}
    records: Dict[str, EffortPinRecord] = {}
    for key, value in raw.items():
        if key not in _SOURCE_KEYS:
            continue
        record = _effort_record(value)
        if record is not None:
            records[str(key)] = record
    return records


def _effort_record(value: Any) -> Optional[EffortPinRecord]:
    if isinstance(value, EffortPinRecord):
        if is_trusted_pin_source(value.source) and value.effort:
            return value
        return None
    if isinstance(value, Mapping):
        source = value.get("source")
        effort = value.get("effort")
        if is_trusted_pin_source(str(source) if source else None) and effort:
            return EffortPinRecord(str(source), str(effort))
    return None


def canonical_effort_pins(raw: Any) -> Dict[str, str]:
    """Source labels derived from typed records. A bare string is not an effort pin."""
    return {role: record.source for role, record in effort_pin_records(raw).items()}


def establish_operator_boundary(
    *,
    model_pins: Optional[Mapping[str, str]],
    effort_records: Any,
    worker_fixed: Sequence[WorkerFixedRecord],
    mode: str,
    profile: str,
) -> OperatorBoundary:
    """Only constructor for pin exceptions. Call it where CLI or config was read."""
    return OperatorBoundary(
        model_pins=canonical_model_pins(model_pins),
        effort_records=effort_pin_records(effort_records),
        worker_fixed=[
            row
            for row in worker_fixed
            if isinstance(row, WorkerFixedRecord) and is_trusted_pin_source(row.source)
        ],
        mode=mode,
        profile=profile,
        _token=_BOUNDARY_TOKEN,
    )


def operator_boundary_digest(boundary: OperatorBoundary) -> str:
    """Digest of live boundary evidence. A matching JSON claim is not the object."""
    boundary = consume_operator_boundary(boundary)
    payload = {
        "mode": boundary.mode,
        "profile": boundary.profile,
        "model_pins": boundary.model_pins,
        "effort_records": {
            key: boundary.effort_records[key].to_dict() for key in sorted(boundary.effort_records)
        },
        "worker_fixed": [row.to_dict() for row in boundary.worker_fixed],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def consume_operator_boundary(
    boundary: OperatorBoundary,
    *,
    expected_digest: Optional[str] = None,
) -> OperatorBoundary:
    """Accept only a live boundary object. Serialized claims are not authority."""
    if not isinstance(boundary, OperatorBoundary) or boundary.origin != "operator_boundary":
        raise CatalogError(
            "Pin exceptions require an operator boundary established at input. "
            "Serialized claims are not authority."
        )
    if expected_digest is not None and operator_boundary_digest(boundary) != expected_digest:
        raise CatalogError(
            "Operator boundary digest does not match the approved binding. Not re-picked."
        )
    return boundary


def assignment_pin_evidence(
    boundary: OperatorBoundary,
    *,
    kind: str,
    model: str,
) -> Dict[str, Any]:
    """Worker-list pin evidence for Herdr, Core, and native. Same object, no mode escape."""
    live = consume_operator_boundary(boundary)
    match = next(
        (row for row in live.worker_fixed if row.kind == kind and row.model == model),
        None,
    )
    list_pin = live.model_pins.get("workers")
    explicit = match.explicit_effort if match else None
    encoded = bool(match and match.encoded_fixed)
    return {
        "mode": live.mode,
        "worker_list_pin": list_pin,
        "encoded_fixed": encoded,
        "explicit_effort": explicit,
        "effort_source": match.source if match and (encoded or explicit) else None,
        "preserves_above_cap": encoded or explicit is not None,
    }


def serialized_boundary_claims(content: Mapping[str, Any]) -> Dict[str, Any]:
    """Diagnostic claims from frozen content. Never pin authority."""
    return {
        "pin_authority": "operator_boundary_only",
        "pin_provenance": dict(content.get("pin_provenance") or {}),
        "effort_pins": dict(content.get("effort_pins") or {}),
        "worker_fixed_claims": list(content.get("worker_fixed_claims") or []),
    }


def frozen_assignment_contract(content: Mapping[str, Any]) -> Dict[str, Any]:
    """Approved pool for Herdr, Core, and native. Pin labels in the content are not exemptions."""
    if not isinstance(content, Mapping) or content.get("frozen_schema") != FROZEN_REPLAY_SCHEMA:
        raise CatalogError("Frozen assignment requires canonical frozen content. Not re-picked.")
    mode = str(content.get("mode") or "")
    if mode not in {"herdr", "core", "native"}:
        raise CatalogError("Frozen assignment mode is missing. Not re-picked.")
    squad = content.get("squad") if isinstance(content.get("squad"), Mapping) else {}
    pool = squad.get("worker_pool") if isinstance(squad, Mapping) else None
    if not isinstance(pool, list):
        raise CatalogError("Frozen assignment pool is missing. Not re-picked.")
    return {
        "mode": mode,
        "native_harness": content.get("native_harness"),
        "worker_mode": content.get("worker_mode"),
        "worker_pool": list(pool),
        "pin_authority": "operator_boundary_only",
    }


def canonical_provenance_payload(
    model_pins: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Object both handoff and resume must hash. Do not rewrite the label."""
    pins = canonical_model_pins(model_pins)
    pin = pins.get("workers")
    return {"pin_source": pin, "workers_pinned": pin is not None}


def _canonical_pin_map(raw: Any, *, nested: str) -> Dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    pins: Dict[str, str] = {}
    for key, value in raw.items():
        if key not in _SOURCE_KEYS:
            continue
        label = _pin_label(value, nested=nested)
        if is_trusted_pin_source(label):
            pins[str(key)] = str(label)
    return pins


def _pin_label(value: Any, *, nested: str) -> Optional[str]:
    if isinstance(value, str):
        return value if nested == "model" else None
    if isinstance(value, Mapping):
        raw = value.get(nested) or value.get("source")
        return str(raw) if raw else None
    return None


def _note_effort_pin(
    pins: Dict[str, Any],
    key: str,
    slug: str,
    source: str,
) -> None:
    """Record source and exact effort. A source label alone is not an effort pin."""
    if not is_trusted_pin_source(source):
        return
    try:
        parsed = parse_binding(str(slug), label=key)
    except InvalidBindingSlugError:
        return
    if parsed.effort is not None:
        pins[key] = EffortPinRecord(source, parsed.effort.value)


def _trusted_snapshot_pins(raw: Any) -> Dict[str, str]:
    """Model-list labels only. Do not remap them to authorized_run."""
    return canonical_model_pins(raw)


def _native_pin_slug(host: str, model: str, effort: Optional[str]) -> str:
    qualified = qualify_binding_slug(str(model), mode="native", native_harness=host)
    if not effort:
        return qualified
    parsed = parse_binding(qualified, label="pin")
    if parsed.effort is not None:
        return qualified
    return f"{qualified}:{effort}"


def _binding_record(binding: HarnessBinding) -> Dict[str, Any]:
    return {
        "kind": binding.kind.value,
        "model": binding.model,
        "effort": binding.effort.value if binding.effort else None,
        "label": binding.label,
        "description": binding.description,
        "enabled": binding.enabled,
        "order": binding.order,
    }


class ResolvedSquad:
    """A resolved squad plus provenance and derived launch metadata."""

    def __init__(
        self,
        squad: Squad,
        sources: Mapping[str, str],
        allowed_coder_models: str,
        *,
        mode: str,
        native_harness: Optional[str],
        advisories: List[str],
        roles: Dict[str, Any],
        workers: List[Dict[str, Any]],
        worker_mode: str = "balanced",
        pin_provenance: Optional[Mapping[str, str]] = None,
        effort_pins: Optional[Mapping[str, str]] = None,
        policy: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.squad = squad
        self.sources = dict(sources)
        self.allowed_coder_models = allowed_coder_models
        self.mode = mode
        self.native_harness = native_harness
        self.advisories = list(advisories)
        self.roles = roles
        self.workers = workers
        self.worker_mode = worker_mode
        self.pin_provenance = canonical_model_pins(pin_provenance)
        self.effort_pin_records = effort_pin_records(effort_pins)
        self.effort_pins = {role: record.source for role, record in self.effort_pin_records.items()}
        self.policy = dict(policy or {})
        self.operator_boundary: Optional[OperatorBoundary] = None
        self.worker_fixed: List[WorkerFixedRecord] = []
        self.frozen_eligibility: Optional[Dict[str, Any]] = None
        self.authority_evidence: Optional[VerifiedAuthorityEvidence] = None

    def to_dict(self) -> Dict[str, Any]:
        squad = self.squad
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": self.mode,
            "native_harness": self.native_harness,
            "worker_mode": self.worker_mode,
            "sources": dict(self.sources),
            "advisories": list(self.advisories),
            "squad": {
                "scout": _binding_record(squad.scout),
                "architect": _binding_record(squad.architect),
                "reviewer": _binding_record(squad.reviewer),
                "worker_pool": [_binding_record(worker) for worker in squad.worker_pool],
            },
            "roles": self.roles,
            "workers": self.workers,
            "allowed_coder_models": self.allowed_coder_models,
            "pin_provenance": dict(self.pin_provenance),
            "effort_pins": dict(self.effort_pins),
            "provenance_payload": canonical_provenance_payload(self.pin_provenance),
            "policy": dict(self.policy),
        }


def _clean_flag(name: str, value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = value.strip()
    if not text:
        raise CatalogError(f"--{name} is empty.")
    return text


def _parse_compact_models(models: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    tokens = models.split()
    if not tokens:
        raise CatalogError("--models is empty. Expected role:binding entries separated by spaces.")
    for token in tokens:
        if ":" not in token:
            raise CatalogError(
                f"Malformed --models entry '{token}'. Expected role:binding "
                "(for example scout:agy:gemini-3.8-flash-medium:medium). "
                "Worker bindings are comma-separated without spaces."
            )
        role_raw, rest = token.split(":", 1)
        role_key = role_raw.strip().lower()
        if role_key not in _COMPACT_ROLES:
            raise CatalogError(
                f"Unknown role '{role_raw}'. Expected scout, architect, reviewer, or workers "
                "(aliases: coder, coders). Role entries are whitespace-separated; "
                "worker bindings must be comma-separated without spaces."
            )
        role = _COMPACT_ROLES[role_key]
        if not rest.strip():
            raise CatalogError(f"Role '{role}' has an empty binding in --models.")
        if role in parsed:
            raise CatalogError(f"Duplicate role '{role}' in --models.")
        parsed[role] = rest.strip()
    return parsed


def parse_squad_overrides(
    models: Optional[str] = None,
    *,
    scout: Optional[str] = None,
    architect: Optional[str] = None,
    workers: Optional[str] = None,
    reviewer: Optional[str] = None,
) -> Dict[str, str]:
    """Parse compact ``--models`` and individual role flags. Flags win on conflict."""
    parsed: Dict[str, str] = {}
    if models is not None:
        parsed.update(_parse_compact_models(models))
    flags = {
        "scout": _clean_flag("scout", scout),
        "architect": _clean_flag("architect", architect),
        "reviewer": _clean_flag("reviewer", reviewer),
        "workers": _clean_flag("workers", workers),
    }
    for key, value in flags.items():
        if value is not None:
            parsed[key] = value
    return parsed


def _apply_role_slug(
    squad: Squad,
    sources: Dict[str, str],
    role: str,
    raw: str,
    source: str,
    *,
    mode: str,
    native_harness: Optional[str],
) -> None:
    qualified = qualify_binding_slug(raw, mode=mode, native_harness=native_harness)
    try:
        binding = parse_binding(qualified, label=role)
    except InvalidBindingSlugError as err:
        raise CatalogError(f"Invalid {role} binding '{raw}': {err}") from err
    setattr(squad, role, binding)
    sources[role] = source


def _worker_fixed_records(
    pool: Sequence[HarnessBinding],
    source: str,
    mode: str,
) -> List[WorkerFixedRecord]:
    """Capture fixed-variant evidence before task effort is stripped from the pool."""
    if not is_trusted_pin_source(source):
        return []
    rows: List[WorkerFixedRecord] = []
    for binding in pool:
        encoded = binding.effort is None and _recognized_encoded_model(
            binding.kind.value, binding.model, mode
        )
        rows.append(
            WorkerFixedRecord(
                source=source,
                kind=binding.kind.value,
                model=binding.model,
                encoded_fixed=encoded,
                explicit_effort=binding.effort.value if binding.effort else None,
            )
        )
    return rows


def _apply_worker_bindings(
    squad: Squad,
    sources: Dict[str, str],
    pool: List[HarnessBinding],
    source: str,
    *,
    worker_fixed: Optional[List[WorkerFixedRecord]] = None,
    pin_source: Optional[str] = None,
    mode: str = "herdr",
) -> None:
    if worker_fixed is not None and pin_source:
        worker_fixed.extend(_worker_fixed_records(pool, pin_source, mode))
    cleaned: List[HarnessBinding] = []
    for worker in pool:
        cleaned.append(worker.model_copy(update={"effort": None}))
    squad.worker_pool = cleaned
    sources["workers"] = source


def _workers_from_override(
    raw: str,
    *,
    mode: str,
    native_harness: Optional[str],
) -> List[HarnessBinding]:
    pool: List[HarnessBinding] = []
    for idx, part in enumerate(split_worker_bindings(raw)):
        qualified = qualify_binding_slug(part, mode=mode, native_harness=native_harness)
        try:
            binding = parse_binding(qualified, label=f"worker-{idx + 1}", order=idx)
        except InvalidBindingSlugError as err:
            raise CatalogError(f"Invalid worker binding '{part}': {err}") from err
        pool.append(binding)
    return pool


def _project_layer(project_path: Optional[Path]) -> Dict[str, Any]:
    if project_path is None:
        found = find_project_config_path()
        if found is None:
            return {"roles": {}, "worker_pool": None}
        return project_model_overrides(load_project_config(found))
    path = Path(project_path)
    if path.is_dir():
        candidate = path / ".herdr-master.toml"
        if not candidate.is_file():
            return {"roles": {}, "worker_pool": None}
        return project_model_overrides(load_project_config(candidate))
    if not path.is_file():
        raise FileNotFoundError(f"Project configuration file not found: {path}")
    return project_model_overrides(load_project_config(path))


def _missing_enabled(row: Any) -> bool:
    return not isinstance(row, dict) or "enabled" not in row


def _pool_from_raw(raw_pool: Any, *, require_enabled: bool = False) -> List[HarnessBinding]:
    pool: List[HarnessBinding] = []
    if isinstance(raw_pool, list):
        rows = list(enumerate(raw_pool))
    elif isinstance(raw_pool, dict):
        rows = list(enumerate(raw_pool.items()))
    else:
        raise CatalogError("worker_pool must be a list or table.")
    for idx, row in rows:
        if isinstance(raw_pool, dict):
            label, row = row
        else:
            label = None
        if require_enabled and _missing_enabled(row):
            raise CatalogError("Frozen worker is missing enabled state. Not re-picked.")
        if isinstance(row, dict):
            binding_str = row.get("binding") or row.get("slug") or ""
            binding = HarnessBinding.from_slug(
                str(binding_str),
                label=row.get("label") or label,
                description=row.get("description"),
                enabled=bool(row.get("enabled", True)),
                order=int(row.get("order", idx)),
            )
        elif isinstance(row, str):
            binding = HarnessBinding.from_slug(row, label=label, order=idx)
        else:
            continue
        pool.append(binding)
    return pool


def _run_layer(path: Path, *, trusted: bool = False) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Squad configuration file not found: {path}")
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    raw_roles = data.get("roles") or {}
    roles: Dict[str, str] = {}
    if isinstance(raw_roles, dict):
        for key in _ROLE_KEYS:
            if key in raw_roles and raw_roles[key]:
                roles[key] = str(raw_roles[key])
    workers = (
        _pool_from_raw(data["worker_pool"], require_enabled=trusted)
        if "worker_pool" in data
        else None
    )
    resolution = data.get("resolution") if isinstance(data.get("resolution"), dict) else {}
    policy = _policy_from_resolution(resolution)
    return {
        "roles": roles,
        "worker_pool": workers,
        "model_pins": canonical_model_pins(resolution.get("pin_provenance")),
        "effort_pins": canonical_effort_pins(
            resolution.get("effort_pins") or policy.get("effort_pins")
        ),
        "resolution": resolution,
        "policy": policy,
        "resolution_complete": _resolution_complete(resolution, policy),
    }


def _policy_from_resolution(resolution: Mapping[str, Any]) -> Dict[str, Any]:
    raw = resolution.get("policy_json")
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _resolution_complete(resolution: Mapping[str, Any], policy: Mapping[str, Any]) -> bool:
    efforts = policy.get("efforts") if isinstance(policy, Mapping) else None
    return bool(
        resolution.get("mode")
        and resolution.get("worker_mode")
        and isinstance(efforts, Mapping)
        and all(role in efforts for role in _ROLE_KEYS)
    )


def _family_advisory(squad: Squad) -> List[str]:
    if not squad.has_reviewer_model_family_conflict():
        return []
    return [
        "Advisory: Reviewer model family "
        f"'{squad.reviewer_model_family()}' matches Architect family "
        f"'{squad.architect_model_family()}'. Prefer a different reviewer family. "
        "This does not block resolution."
    ]


def _ensure_core_kind(kind: str) -> None:
    allowed = supported_harnesses(mode="core")
    if kind not in allowed:
        raise CatalogError(
            f"Harness '{kind}' is not supported in Core mode. Supported: {', '.join(allowed)}."
        )


def _recognized_encoded_model(kind: str, model: str, mode: str) -> bool:
    """True only for a catalog-recognized encoded/fixed id, not a configurable model."""
    probe = resolve_effort(
        kind,
        model,
        profile="balanced",
        role="coder",
        mode="native" if mode == "native" else "herdr",
        pin_source=None,
        encoded_pin=False,
    )
    return probe.classification == "encoded_fixed" and probe.certifies_bound


def _certify_role_effort(
    binding: HarnessBinding,
    role: str,
    *,
    profile: str,
    mode: str,
    ratings: Optional[ModelRatingsMap],
    pin_source: Optional[str],
    effort_pin: Optional[str],
    effort_constraint: Optional[str],
    frozen: bool,
    complexity: str,
) -> Dict[str, Any]:
    """Certify one role. A model-list pin is not an effort pin.

    ``encoded_pin`` is set only for a trusted operator pin of a catalog-recognized
    fixed variant. An effort-only pin supplies ``effort_constraint`` and does not
    authorize a generated claim.
    """
    rating = lookup_rating(ratings, binding.kind.value, binding.model)
    effort_trusted = is_trusted_pin_source(effort_pin)
    stated = binding.effort.value if binding.effort else None
    if effort_trusted and effort_constraint:
        stated = effort_constraint
    model_trusted = is_trusted_pin_source(pin_source)
    policy_mode = "native" if mode == "native" else "herdr"
    common = dict(
        profile=profile,
        role=role,
        mode=policy_mode,
        rating=rating,
        complexity=complexity,
        read_only_scout=False,
    )
    encoded = (
        model_trusted
        and not effort_trusted
        and binding.effort is None
        and not effort_constraint
        and _recognized_encoded_model(binding.kind.value, binding.model, mode)
    )
    if effort_trusted and stated:
        decision = resolve_effort(
            binding.kind.value,
            binding.model,
            pin_source=effort_pin,
            pinned_effort=stated,
            encoded_pin=False,
            **common,
        )
    elif encoded:
        decision = resolve_effort(
            binding.kind.value,
            binding.model,
            pin_source=pin_source,
            pinned_effort=None,
            encoded_pin=True,
            **common,
        )
    elif frozen and stated:
        decision = resolve_effort(
            binding.kind.value,
            binding.model,
            approved_effort=stated,
            pin_source=None,
            **common,
        )
    elif frozen:
        decision = resolve_effort(binding.kind.value, binding.model, **common)
        if not decision.legal or decision.applied_effort:
            alternatives = ", ".join(decision.alternatives) or "none"
            raise CatalogError(
                f"{role}: frozen snapshot omitted effort and cannot be silently re-picked "
                f"({decision.reason}). Alternatives: {alternatives}. Regenerate or reapprove."
            )
        return decision.to_dict()
    elif stated:
        decision = resolve_effort(
            binding.kind.value,
            binding.model,
            approved_effort=stated,
            pin_source="stage2_output",
            **common,
        )
    else:
        decision = resolve_effort(binding.kind.value, binding.model, **common)
    if not decision.legal:
        raise CatalogError(_policy_error(role, decision))
    _apply_decision_effort(binding, decision)
    return decision.to_dict()


def _consume_frozen_effort(
    policy: Optional[Mapping[str, Any]],
    role: str,
    binding: HarnessBinding,
) -> Dict[str, Any]:
    """Use saved effort evidence. Do not recompute it from live ratings."""
    efforts = policy.get("efforts") if isinstance(policy, Mapping) else None
    evidence = efforts.get(role) if isinstance(efforts, Mapping) else None
    if not isinstance(evidence, dict):
        raise CatalogError(
            f"{role}: frozen policy has no effort evidence. "
            "Refusing to recompute from live ratings."
        )
    if evidence.get("model") != binding.model or evidence.get("kind") != binding.kind.value:
        raise CatalogError(
            f"{role}: frozen evidence does not match the snapshot binding. Not re-picked."
        )
    if not evidence.get("legal"):
        raise CatalogError(f"{role}: frozen evidence is not launch-legal. Not re-picked.")
    applied = evidence.get("applied_effort")
    binding.effort = EffortLevel(applied) if applied else None
    return dict(evidence)


def _frozen_agy_mode(snapshot: Mapping[str, Any], host: Optional[str]) -> str:
    """Return the approved agy mode. A missing mode is not a live-config fill."""
    resolution = snapshot.get("resolution")
    policy = snapshot.get("policy")
    raw = ""
    if isinstance(policy, Mapping) and policy.get("agy_mode"):
        raw = str(policy.get("agy_mode"))
    elif isinstance(resolution, Mapping) and resolution.get("agy_mode"):
        raw = str(resolution.get("agy_mode"))
    if host == "agy" and raw not in {"subagents", "swarm"}:
        raise CatalogError("Frozen snapshot is missing the approved agy mode. Not re-picked.")
    return raw or "subagents"


def _require_trusted_resolution(
    snapshot: Mapping[str, Any],
    mode_key: str,
    host: Optional[str],
    worker_mode: Optional[str],
) -> Tuple[str, str]:
    """Reject a public or incomplete snapshot when the caller claims it is approved."""
    if not snapshot.get("resolution_complete"):
        raise CatalogError(
            "Frozen snapshot is missing approved resolution. "
            "Refusing to accept file labels as authority."
        )
    resolution = snapshot.get("resolution")
    if not isinstance(resolution, Mapping):
        raise CatalogError(
            "Frozen snapshot is missing approved resolution. "
            "Refusing to accept file labels as authority."
        )
    frozen_mode = validate_mode(str(resolution.get("mode") or ""))
    if frozen_mode != mode_key:
        raise CatalogError("Frozen snapshot mode does not match the requested mode. Not re-picked.")
    frozen_host = str(resolution.get("native_harness") or "")
    if frozen_host != (host or ""):
        raise CatalogError(
            "Frozen snapshot native host does not match the requested host. Not re-picked."
        )
    frozen_profile = validate_routing_profile(str(resolution.get("worker_mode") or ""))
    if worker_mode is not None and validate_routing_profile(worker_mode) != frozen_profile:
        raise CatalogError(
            "Explicit worker_mode does not match the frozen snapshot. Not re-picked."
        )
    missing = [role for role in _ROLE_KEYS if role not in snapshot.get("roles", {})]
    if missing or snapshot.get("worker_pool") is None:
        raise CatalogError("Frozen snapshot is missing approved bindings. Not re-picked.")
    return frozen_profile, _frozen_agy_mode(snapshot, host)


def _finalize(
    squad: Squad,
    sources: Dict[str, str],
    mode: str,
    native_harness: Optional[str],
    *,
    ratings: Optional[ModelRatingsMap] = None,
    worker_mode: str = "balanced",
    extra_advisories: Optional[List[str]] = None,
    pin_provenance: Optional[Mapping[str, str]] = None,
    effort_pins: Optional[Mapping[str, str]] = None,
    complexity: str = "ordinary",
    implementation: bool = False,
    coder_scope_empty: bool = False,
    blocks_implementation: bool = False,
    frozen_policy: Optional[Mapping[str, Any]] = None,
    trusted_frozen: bool = False,
    effort_constraints: Optional[Mapping[str, str]] = None,
    agy_mode: str = "subagents",
) -> ResolvedSquad:
    profile = validate_routing_profile(worker_mode)
    trusted_pins = canonical_model_pins(pin_provenance)
    trusted_records = effort_pin_records(effort_pins)
    effort_evidence: Dict[str, Any] = {}
    for role in _ROLE_KEYS:
        binding = getattr(squad, role)
        if trusted_frozen:
            effort_evidence[role] = _consume_frozen_effort(frozen_policy, role, binding)
            continue
        frozen = sources.get(role) in {"run_snapshot", "frozen_input"}
        effort_evidence[role] = _certify_role_effort(
            binding,
            role,
            profile=profile,
            mode=mode,
            ratings=ratings,
            pin_source=trusted_pins.get(role),
            effort_pin=trusted_records[role].source if role in trusted_records else None,
            effort_constraint=trusted_records[role].effort if role in trusted_records else None,
            frozen=frozen,
            complexity=complexity,
        )
    pool_empty = not any(worker.enabled for worker in squad.worker_pool)
    if trusted_frozen:
        if implementation and pool_empty and "workers" not in trusted_pins:
            raise CatalogError(
                "Frozen shortlist is empty and no explicitly pinned worker is present. "
                "Not re-picked."
            )
    elif implementation and blocks_implementation and "workers" not in trusted_pins:
        raise CatalogError(
            "Coder scope blocks implementation and no explicitly pinned eligible worker "
            "is present. Refusing to fall back to the product pool."
        )
    elif implementation and coder_scope_empty and "workers" not in trusted_pins and pool_empty:
        raise CatalogError(
            "Coder scope is empty and no explicitly pinned worker is present. "
            "Refusing to invent a product-default coder."
        )
    errors = validate_squad(squad)
    if errors:
        raise SquadValidationError(" ".join(errors))
    mode_key = validate_mode(mode)
    host = get_harness(native_harness).kind if native_harness else None
    if mode_key == "native":
        if host is None:
            raise CatalogError(
                "Native mode requires an explicit native host (--harness). "
                "There is no native default squad."
            )
        spec = get_harness(host)
        if not spec.supports_native:
            raise CatalogError(
                f"Harness '{spec.kind}' has no native adapter, install destination, "
                "or default model. Pass --herdr and an explicit --model. "
                "Refusing to fall back to another harness."
            )
        problems: List[str] = []
        for role in _ROLE_KEYS:
            binding = getattr(squad, role)
            problem = native_binding_error(
                binding.kind.value,
                binding.model,
                role=role,
                native_harness=host,
            )
            if problem:
                problems.append(problem)
        for worker in squad.worker_pool:
            label = worker.label or "worker"
            problem = native_binding_error(
                worker.kind.value,
                worker.model,
                role=label,
                native_harness=host,
            )
            if problem:
                problems.append(problem)
        if problems:
            raise CatalogError(
                f"Native host '{host}' cannot run the resolved squad: "
                + "; ".join(problems)
                + ". Override the incompatible entries or choose --herdr. "
                "There is no native default squad, and product bindings are not rewritten."
            )
    else:
        host = None
        for role in _ROLE_KEYS:
            binding = getattr(squad, role)
            if mode_key == "core":
                _ensure_core_kind(binding.kind.value)
            ensure_herdr_routable(
                binding.kind.value,
                binding.model,
                binding.effort.value if binding.effort else None,
                role=role,
                require_effort=True,
            )
        for worker in squad.worker_pool:
            if mode_key == "core":
                _ensure_core_kind(worker.kind.value)
            if not worker.enabled:
                continue
            ensure_herdr_routable(
                worker.kind.value,
                worker.model,
                None,
                role=worker.label or "worker",
                require_effort=False,
            )
    role_descriptors = {
        role: describe_agent(
            getattr(squad, role),
            mode=mode_key,
            role=role,
            native_harness=host,
        )
        for role in _ROLE_KEYS
    }
    worker_rows: List[Dict[str, Any]] = []
    for worker in sorted(squad.worker_pool, key=lambda item: item.order):
        capability = worker_capability(
            worker.kind.value,
            worker.model,
            mode=mode_key,
            native_harness=host,
        )
        worker_rows.append(
            {
                "label": worker.label,
                "description": worker.description,
                "enabled": worker.enabled,
                "order": worker.order,
                "binding": _binding_record(worker),
                **capability,
            }
        )
    return ResolvedSquad(
        squad,
        sources,
        format_allowed_coder_models(
            squad,
            mode=mode_key,
            native_harness=host,
            ratings=ratings,
            worker_mode=worker_mode,
        ),
        mode=mode_key,
        native_harness=host,
        advisories=[*_family_advisory(squad), *(extra_advisories or [])],
        roles=role_descriptors,
        workers=worker_rows,
        worker_mode=profile,
        pin_provenance=trusted_pins,
        effort_pins=trusted_records,
        policy={
            "policy_schema": 1,
            "profile": profile,
            "effort_pins": {role: record.to_dict() for role, record in trusted_records.items()},
            "boundary": resolve_boundary_profile(
                boundary="workflow",
                routing_profile=profile,
                explicit_worker_mode=profile,
                approved_profile=profile,
            ).to_dict(),
            "complexity": complexity,
            "implementation": implementation,
            "coder_scope_empty": coder_scope_empty,
            "blocks_implementation": blocks_implementation,
            "guidance": {
                role: role_guidance(profile, role, complexity=complexity).to_dict()
                for role in _ROLE_KEYS
            },
            "efforts": effort_evidence,
            "agy_mode": agy_mode,
            "effort_constraints": {
                role: str(value)
                for role, value in (effort_constraints or {}).items()
                if role in trusted_records
            },
            "pool": [
                {
                    "kind": worker.kind.value,
                    "model": worker.model,
                    "enabled": worker.enabled,
                    "order": worker.order,
                }
                for worker in squad.worker_pool
            ],
            "workers": {
                "source": sources.get("workers", "product_default"),
                "pinned": "workers" in trusted_pins,
                "count": len(squad.worker_pool),
                "empty": not any(worker.enabled for worker in squad.worker_pool),
                "enabled": [worker.enabled for worker in squad.worker_pool],
            },
        },
    )


def select_dynamic_roles(
    squad: Squad,
    sources: Dict[str, str],
    *,
    available: Optional[AvailableModels],
    ratings: Optional[ModelRatingsMap],
    mode: LaunchMode,
    worker_mode: str,
    native_harness: Optional[str] = None,
    agy_mode: str = "subagents",
    disabled_harnesses: Optional[List[str] | set[str] | frozenset[str]] = None,
    effort_constraints: Optional[Mapping[str, str]] = None,
) -> None:
    """Adapt only product-default roles to the current run's rated model set."""
    mode_key = validate_mode(mode)
    profile = validate_routing_profile(worker_mode)
    host = get_harness(native_harness).kind if native_harness else None
    disabled = {str(item).lower() for item in (disabled_harnesses or ())}
    if mode_key == "native" and host is None:
        return
    pairs: List[tuple[str, str]] = []
    unrestricted = False
    if mode_key == "native":
        pool_mode = "herdr" if host == "agy" and agy_mode == "swarm" else "native"
        allowed = enabled_model_ids(available, pool_mode, host)
        if allowed is None and pool_mode == "native" and host != "agy":
            allowed = enabled_model_ids(available, "herdr", host)
        unrestricted = allowed is None
        pairs = [(host, mid) for mid in (allowed or ())]
    elif mode_key == "core":
        core_map = (
            available.core
            if (available is not None and available.core is not None)
            else (available.herdr if available is not None else None)
        )
        if core_map is None:
            unrestricted = True
        else:
            core_supported = set(supported_harnesses(mode="core"))
            pairs = [
                (kind, mid)
                for kind, models in core_map.items()
                if kind in core_supported
                for mid in models
            ]
    elif available is None or available.herdr is None:
        unrestricted = True
    else:
        pairs = [(kind, mid) for kind, models in available.herdr.items() for mid in models]
    if unrestricted:
        # Rated fallback: no [models.available] allowlist, so adapt to already-rated models.
        kinds = [host] if mode_key == "native" else supported_harnesses(mode=mode_key)
        pairs = [(kind, mid) for kind in kinds for mid in (ratings or {}).get(kind, {})]

    candidates: List[tuple[int, str, str, ModelRating]] = []
    core_allowed = set(supported_harnesses(mode="core")) if mode_key == "core" else None
    for kind, model in pairs:
        if kind in disabled:
            continue
        if core_allowed is not None and kind not in core_allowed:
            continue
        rating = lookup_rating(ratings, kind, model)
        if rating is None:
            continue
        try:
            if mode_key == "native":
                if native_binding_error(kind, model, role="coder", native_harness=host):
                    continue
            else:
                ensure_herdr_routable(kind, model, None, role="worker", require_effort=False)
        except CatalogError:
            continue
        candidates.append((len(candidates), kind, model, rating))

    # Frugal ranking applies only to automatic candidates. An explicit legal
    # Tier 3 role pin is retained; catalog, effort, and launch checks still run.
    used: set[tuple[str, str]] = {
        (getattr(squad, role).kind.value, getattr(squad, role).model)
        for role in _ROLE_KEYS
        if sources.get(role) != "product_default"
    }

    policy_mode = "native" if mode_key == "native" else "herdr"

    def _ranked_slug(assessment: Any, role: str) -> Optional[str]:
        decision = assessment.effort
        if decision is None or not decision.legal:
            return None
        kind = get_harness(assessment.candidate.kind).kind
        model = assessment.candidate.model
        effort = binding_view(decision).get("applied_effort")
        slug = f"{kind}:{model}" + (f":{effort}" if effort else "")
        try:
            if mode_key == "native":
                if native_binding_error(kind, model, role=role, native_harness=host):
                    return None
            else:
                ensure_herdr_routable(
                    kind,
                    model,
                    effort,
                    role=role,
                    require_effort=bool(effort),
                )
            parsed_kind, parsed_model, parsed_effort = parse_slug_components(slug)
            parsed = parsed_effort.value if parsed_effort else None
            if parsed_kind.value != kind or parsed_model != model or parsed != effort:
                return None
        except (CatalogError, InvalidBindingSlugError):
            return None
        return slug

    for role in ("architect", "reviewer", "scout"):
        if sources.get(role) != "product_default":
            continue
        avoid = None
        if role == "reviewer":
            avoid = detect_model_family(squad.architect.kind.value, squad.architect.model)
        pool = [
            _selection_candidate(kind, model, policy_mode, rating)
            for _, kind, model, rating in candidates
            if (kind, model) not in used
        ]
        ranked = rank_candidates(
            pool,
            profile=profile,
            role=role,
            avoid_family=avoid,
            effort_pin=(effort_constraints or {}).get(role),
        )
        chosen = None
        for assessment in ranked.selected:
            slug = _ranked_slug(assessment, role)
            if slug is None:
                continue
            _apply_role_slug(
                squad, sources, role, slug, "dynamic", mode=mode_key, native_harness=host
            )
            chosen = (get_harness(assessment.candidate.kind).kind, assessment.candidate.model)
            break
        if chosen is not None:
            used.add(chosen)
            continue
        if profile != "frugal":
            continue
        if role == "architect":
            if not any(_architect_evidence(item[3]) for item in candidates):
                raise CatalogError(_FRUGAL_ARCHITECT_EVIDENCE_ERROR)
            raise CatalogError(_FRUGAL_ARCHITECT_EFFORT_ERROR)
        binding = getattr(squad, role)
        rating = lookup_rating(ratings, binding.kind.value, binding.model)
        if rating is not None and effective_worker_tier(rating) == 3:
            raise CatalogError(
                f"Frugal mode excludes Tier 3 models, but {role} only had the Tier 3 "
                f"product default '{binding.to_slug(include_effort=False)}'. "
                f"Add a rated {'Tier 2' if role == 'architect' else 'Tier 1 or Tier 2'} "
                "model to [models.available] or choose another worker_mode."
            )


def _pin_worker_pool(models: Sequence[str], host: str) -> List[HarnessBinding]:
    """Native worker-list pin. Model ids stay exact; effort is not invented."""
    pool: List[HarnessBinding] = []
    for idx, model in enumerate(models):
        text = str(model).strip()
        if not text:
            continue
        slug = _native_pin_slug(host, text, None)
        binding = parse_binding(slug, label=f"worker-{idx + 1}")
        binding.order = idx
        pool.append(binding)
    return pool


def _apply_effort_only_pin(
    sources: Mapping[str, str],
    effort_pins: Dict[str, Any],
    effort_constraints: Dict[str, str],
    role: str,
    row: Any,
    source: str,
) -> None:
    """A configured effort without a model constrains selection. It is not a model pin."""
    if sources.get(role) not in {"product_default", "project"}:
        return
    if not isinstance(row, Mapping) or row.get("source") == "absent":
        return
    if row.get("model") or not row.get("effort"):
        return
    if not is_trusted_pin_source(source):
        return
    effort = str(row.get("effort"))
    effort_pins[role] = EffortPinRecord(source, effort)
    effort_constraints[role] = effort


def _apply_native_config_pins(
    squad: Squad,
    sources: Dict[str, str],
    pin_provenance: Dict[str, str],
    effort_pins: Dict[str, Any],
    effort_constraints: Dict[str, str],
    config: Any,
    *,
    mode: str,
    host: str,
    worker_fixed: Optional[List[WorkerFixedRecord]] = None,
) -> None:
    """Native only. Per-harness pins beat project-global pins, never a run or CLI pin."""
    if mode != "native":
        return
    pins = configured_pin_inputs(config, host)
    raw_global = pins.get("project_global")
    raw_harness = pins.get("project_harness")
    global_layer = raw_global if isinstance(raw_global, Mapping) else {}
    harness_layer = raw_harness if isinstance(raw_harness, Mapping) else None
    for role in _ROLE_KEYS:
        if sources.get(role) == "product_default":
            row = global_layer.get(role) if isinstance(global_layer, Mapping) else None
            if isinstance(row, Mapping) and row.get("model") and row.get("source") != "absent":
                _apply_role_slug(
                    squad,
                    sources,
                    role,
                    _native_pin_slug(host, str(row["model"]), row.get("effort")),
                    "project",
                    mode=mode,
                    native_harness=host,
                )
                pin_provenance[role] = "project_global"
                if row.get("effort"):
                    effort_pins[role] = EffortPinRecord("project_global", str(row.get("effort")))
            else:
                _apply_effort_only_pin(
                    sources, effort_pins, effort_constraints, role, row, "project_global"
                )
        if harness_layer and sources.get(role) in {"product_default", "project"}:
            row = harness_layer.get(role)
            if isinstance(row, Mapping) and row.get("model") and row.get("source") != "absent":
                _apply_role_slug(
                    squad,
                    sources,
                    role,
                    _native_pin_slug(host, str(row["model"]), row.get("effort")),
                    "project",
                    mode=mode,
                    native_harness=host,
                )
                pin_provenance[role] = "project_harness"
                effort_constraints.pop(role, None)
                if row.get("effort"):
                    effort_pins[role] = EffortPinRecord("project_harness", str(row.get("effort")))
                else:
                    effort_pins.pop(role, None)
            else:
                _apply_effort_only_pin(
                    sources, effort_pins, effort_constraints, role, row, "project_harness"
                )
    if harness_layer and sources.get("workers") in {"product_default", "project"}:
        coder = harness_layer.get("coder")
        models = coder.get("models") if isinstance(coder, Mapping) else None
        if coder and coder.get("source") != "absent" and models:
            _apply_worker_bindings(
                squad,
                sources,
                _pin_worker_pool(models, host),
                "project",
                worker_fixed=worker_fixed,
                pin_source="project_harness",
                mode=mode,
            )
            pin_provenance["workers"] = "project_harness"
    elif sources.get("workers") == "product_default":
        coder = global_layer.get("coder") if isinstance(global_layer, Mapping) else None
        models = coder.get("models") if isinstance(coder, Mapping) else None
        if coder and coder.get("source") != "absent" and models:
            _apply_worker_bindings(
                squad,
                sources,
                _pin_worker_pool(models, host),
                "project",
                worker_fixed=worker_fixed,
                pin_source="project_global",
                mode=mode,
            )
            pin_provenance["workers"] = "project_global"


def resolve_squad(
    project_path: Optional[Path] = None,
    *,
    mode: LaunchMode = "herdr",
    native_harness: Optional[str] = None,
    run_squad_path: Optional[Path] = None,
    overrides: Optional[Mapping[str, str]] = None,
    worker_mode: Optional[str] = None,
    inherit_ancestors: Optional[bool] = None,
    override_authority: str = "cli",
    implementation: bool = False,
    complexity: str = "ordinary",
    trusted_snapshot: bool = False,
) -> ResolvedSquad:
    """Resolve a squad. Explicit overrides beat the run snapshot, project file, then catalog.

    ``override_authority="cli"`` is the only trusted override pin. Proposal and
    Stage-2 callers must pass ``stage2_output`` so plan bindings are not pins.
    ``implementation`` defaults false; dispatch must pass true on coder assignment.
    ``trusted_snapshot`` is true only after the caller verified an approved artifact.
    A public file's pin labels are not authority.
    """
    mode_key = validate_mode(mode)
    if mode_key == "herdr" and native_harness:
        raise CatalogError(
            "--harness is only used in --native mode. Herdr mode selects the harness per binding."
        )
    if mode_key == "native" and not native_harness:
        raise CatalogError(
            "Native mode requires an explicit native host (--harness). "
            "There is no native default squad."
        )
    host = get_harness(native_harness).kind if native_harness else None
    squad = Squad()
    sources = {key: "product_default" for key in _SOURCE_KEYS}
    pin_provenance: Dict[str, str] = {}
    effort_pins: Dict[str, str] = {}
    effort_constraints: Dict[str, str] = {}
    project = _project_layer(project_path)
    for role, slug in project["roles"].items():
        _apply_role_slug(squad, sources, role, slug, "project", mode=mode_key, native_harness=host)
        pin_provenance[role] = "project_global"
        _note_effort_pin(effort_pins, role, slug, "project_global")

    # Resolve effective worker_mode and dynamic rated coder pool from [models.available] + ratings.
    # Explicit TOML file paths stay hermetic unless inherit_ancestors=True is requested;
    # directory / workspace lookups automatically inherit ancestor ~/.herdr-master.toml.
    should_inherit = (
        inherit_ancestors
        if inherit_ancestors is not None
        else (project_path is None or Path(project_path).is_dir())
    )
    effective_config_path = project_path
    if effective_config_path is None:
        effective_config_path = find_project_config_path()
    raw_project_cfg = (
        load_effective_project_config(effective_config_path)
        if effective_config_path is not None
        and Path(effective_config_path).exists()
        and should_inherit
        else load_project_config(effective_config_path)
        if effective_config_path is not None and Path(effective_config_path).exists()
        else None
    )
    effective_models = (
        load_effective_models_state(
            effective_config_path,
            project_cfg=raw_project_cfg,
            inherit_ancestors=should_inherit,
        )
        if effective_config_path is not None
        else None
    )
    section_wmode: Optional[str] = None
    ai_head_prof: Optional[str] = None
    agy_mode = "subagents"
    if raw_project_cfg is not None:
        ai_head_prof = raw_project_cfg.ai_head.routing_profile
        agy_mode = raw_project_cfg.orchestration.agy_mode
        if mode_key == "native":
            section_wmode = raw_project_cfg.orchestration.worker_mode
        elif raw_project_cfg.ergo is not None:
            section_wmode = raw_project_cfg.ergo.worker_mode

    resolved_worker_mode = resolve_effective_worker_mode(
        worker_mode,
        section_mode=section_wmode,
        ai_head_profile=ai_head_prof,
    )
    effective_ratings = effective_models.ratings if effective_models is not None else None
    extra_advisories: List[str] = []
    worker_fixed: List[WorkerFixedRecord] = []

    if project["worker_pool"] is not None:
        _apply_worker_bindings(
            squad,
            sources,
            project["worker_pool"],
            "project",
            worker_fixed=worker_fixed,
            pin_source="project_global",
            mode=mode_key,
        )
        pin_provenance["workers"] = "project_global"
    if raw_project_cfg is not None and host is not None:
        _apply_native_config_pins(
            squad,
            sources,
            pin_provenance,
            effort_pins,
            effort_constraints,
            raw_project_cfg,
            mode=mode_key,
            host=host,
            worker_fixed=worker_fixed,
        )

    frozen_policy: Optional[Mapping[str, Any]] = None
    if run_squad_path is not None:
        snapshot = _run_layer(Path(run_squad_path), trusted=trusted_snapshot)
        if trusted_snapshot:
            resolved_worker_mode, agy_mode = _require_trusted_resolution(
                snapshot, mode_key, host, worker_mode
            )
            frozen_policy = snapshot.get("policy")
            effort_constraints.clear()
        for role, slug in snapshot["roles"].items():
            _apply_role_slug(
                squad,
                sources,
                role,
                slug,
                "run_snapshot",
                mode=mode_key,
                native_harness=host,
            )
            pin_provenance.pop(role, None)
            effort_pins.pop(role, None)
        if snapshot["worker_pool"] is not None:
            _apply_worker_bindings(squad, sources, snapshot["worker_pool"], "run_snapshot")
            pin_provenance.pop("workers", None)
            effort_pins.pop("workers", None)
        if trusted_snapshot:
            # File labels are claims. They do not re-enter the operator boundary.
            pin_provenance.clear()
            effort_pins.clear()
            effort_constraints.clear()
    elif trusted_snapshot:
        raise CatalogError(
            "Trusted frozen resolution requires run_squad_path. "
            "Refusing to accept an unverifiable context."
        )
    override_is_pin = override_authority == "cli"
    if overrides:
        for role in _ROLE_KEYS:
            if overrides.get(role):
                _apply_role_slug(
                    squad,
                    sources,
                    role,
                    overrides[role],
                    "override",
                    mode=mode_key,
                    native_harness=host,
                )
                pin_provenance.pop(role, None)
                effort_pins.pop(role, None)
                if override_is_pin:
                    pin_provenance[role] = "cli"
                    _note_effort_pin(effort_pins, role, overrides[role], "cli")
        if overrides.get("workers"):
            _apply_worker_bindings(
                squad,
                sources,
                _workers_from_override(overrides["workers"], mode=mode_key, native_harness=host),
                "override",
                worker_fixed=worker_fixed,
                pin_source="cli" if override_is_pin else None,
                mode=mode_key,
            )
            pin_provenance.pop("workers", None)
            if override_is_pin:
                pin_provenance["workers"] = "cli"
    # Only derive the rated pool when no layer above supplied workers, so --workers and
    # --run-squad never fail (e.g. frugal exclusion) and are never overridden.
    available_state = effective_models.available if effective_models is not None else None
    disabled_state = effective_models.disabled_harnesses if effective_models is not None else None
    coder_scope = resolve_effective_coder_scope(
        available_state,
        mode=mode_key,
        native_harness=host,
        agy_mode=agy_mode,
        disabled_harnesses=disabled_state,
    )
    extra_advisories.extend(list(coder_scope.advisories))
    recompute = effective_models is not None and not trusted_snapshot
    if recompute and sources["workers"] == "product_default":
        dyn_pool, dyn_source, dyn_advisories = build_dynamic_coder_pool(
            available=effective_models.available,
            ratings=effective_ratings,
            mode=mode_key,
            native_harness=host,
            agy_mode=agy_mode,
            worker_mode=resolved_worker_mode,
            disabled_harnesses=effective_models.disabled_harnesses,
            coder_scope=coder_scope.ids,
        )
        extra_advisories.extend(dyn_advisories)
        if dyn_source == "frugal_excluded":
            extra_advisories.append(
                "Frugal mode has no automatic Tier 1 or Tier 2 coder. Shortlist is empty."
            )
            if implementation and "workers" not in pin_provenance:
                raise CatalogError(
                    "Frugal mode excludes Tier 3 models and no Tier 1 or Tier 2 coder model is "
                    "rated. Add an eligible model to [models.available] or choose another "
                    "worker_mode; the product default pool is not used in frugal mode."
                )
            _apply_worker_bindings(squad, sources, [], "dynamic")
        elif dyn_source != "product_default":
            # Empty is intentional. Do not keep the product worker pool.
            _apply_worker_bindings(squad, sources, dyn_pool, "dynamic")
    if recompute:
        select_dynamic_roles(
            squad,
            sources,
            available=effective_models.available,
            ratings=effective_ratings,
            mode=mode_key,
            worker_mode=resolved_worker_mode,
            native_harness=host,
            agy_mode=agy_mode,
            disabled_harnesses=effective_models.disabled_harnesses,
            effort_constraints=effort_constraints,
        )
    resolved = _finalize(
        squad,
        sources,
        mode_key,
        host,
        ratings=effective_ratings,
        worker_mode=resolved_worker_mode,
        extra_advisories=extra_advisories,
        pin_provenance=pin_provenance,
        effort_pins=effort_pins,
        complexity=complexity,
        implementation=implementation,
        coder_scope_empty=coder_scope.ids == (),
        blocks_implementation=bool(coder_scope.blocks_implementation),
        frozen_policy=frozen_policy,
        trusted_frozen=trusted_snapshot,
        effort_constraints=effort_constraints,
        agy_mode=agy_mode,
    )
    if not trusted_snapshot:
        resolved.frozen_eligibility = capture_frozen_eligibility(
            available_state,
            effective_ratings,
            effective_models.harnesses if effective_models is not None else {},
            mode=mode_key,
            native_harness=host,
            agy_mode=agy_mode,
            profile=resolved_worker_mode,
        )
        resolved.worker_fixed = list(worker_fixed)
        resolved.operator_boundary = establish_operator_boundary(
            model_pins=pin_provenance,
            effort_records=effort_pins,
            worker_fixed=worker_fixed,
            mode=resolved.mode,
            profile=resolved.worker_mode,
        )
    return resolved


def _binding_from_document(
    record: Any,
    *,
    role: str,
    allow_effort: bool,
    require_enabled: bool = False,
) -> HarnessBinding:
    if not isinstance(record, Mapping):
        raise CatalogError(f"{role} must be an object with kind and model.")
    if require_enabled and "enabled" not in record:
        raise CatalogError(f"{role} is missing enabled state. Not re-picked.")
    if "kind" not in record or "model" not in record:
        raise CatalogError(f"{role} requires kind and model. Refusing to invent them.")
    if not allow_effort and record.get("effort"):
        raise CatalogError(
            f"{role} must not set effort; the Architect chooses worker effort per task."
        )
    model = str(record["model"]).strip()
    if not model:
        raise CatalogError(f"{role} requires a model. Refusing to invent one.")
    from herdr_master.core.catalog import normalize_effort
    from herdr_master.core.models import EffortLevel, HarnessKind

    kind = HarnessKind(get_harness(str(record["kind"])).kind)
    effort = None
    if allow_effort and record.get("effort"):
        effort = EffortLevel(normalize_effort(str(record["effort"])))
    label = record.get("label") or role
    return HarnessBinding(
        kind=kind,
        model=model,
        effort=effort,
        label=str(label),
        description=record.get("description"),
        enabled=bool(record.get("enabled", True)),
        order=int(record.get("order", 0)),
    )


def resolve_frozen_squad(
    document: Mapping[str, Any],
    *,
    trusted: bool = False,
) -> ResolvedSquad:
    """Validate a complete snapshot document without merging project or product defaults.

    ``trusted`` is caller authority after an approved artifact is verified.
    A public ``trusted_context`` field is never authority.
    """
    if not isinstance(document, Mapping):
        raise CatalogError("Snapshot document must be a JSON object.")
    if "schema_version" not in document:
        raise CatalogError("Snapshot document requires schema_version.")
    if document["schema_version"] != SCHEMA_VERSION:
        raise CatalogError(
            f"Unsupported schema_version {document['schema_version']!r}. Expected {SCHEMA_VERSION}."
        )
    if "mode" not in document:
        raise CatalogError("Snapshot document requires mode.")
    if "native_harness" not in document:
        raise CatalogError("Snapshot document requires native_harness (use null for Herdr mode).")
    squad_doc = document.get("squad")
    if not isinstance(squad_doc, Mapping):
        raise CatalogError("Snapshot document requires a complete squad object.")
    for key in ("scout", "architect", "reviewer", "worker_pool"):
        if key not in squad_doc:
            raise CatalogError(
                f"Frozen squad is missing '{key}'. Refusing to inherit product defaults."
            )
    if not isinstance(squad_doc["worker_pool"], list):
        raise CatalogError(
            "Frozen worker_pool must be a list. Refusing to inherit product workers."
        )
    mode_key = validate_mode(str(document["mode"]))
    native = document["native_harness"]
    if native is not None and not isinstance(native, str):
        raise CatalogError("native_harness must be a string or null.")
    if native == "":
        native = None
    if mode_key == "herdr" and native:
        raise CatalogError(
            "Herdr mode snapshot must set native_harness to null. "
            "A native host is only valid when mode is native."
        )
    if mode_key == "native" and not native:
        raise CatalogError("Native mode snapshot requires native_harness.")
    squad = Squad(
        scout=_binding_from_document(
            squad_doc["scout"], role="scout", allow_effort=True, require_enabled=trusted
        ),
        architect=_binding_from_document(
            squad_doc["architect"],
            role="architect",
            allow_effort=True,
            require_enabled=trusted,
        ),
        reviewer=_binding_from_document(
            squad_doc["reviewer"],
            role="reviewer",
            allow_effort=True,
            require_enabled=trusted,
        ),
        worker_pool=[
            _binding_from_document(
                row,
                role=f"worker-{idx + 1}",
                allow_effort=False,
                require_enabled=trusted,
            )
            for idx, row in enumerate(squad_doc["worker_pool"])
        ],
    )
    sources = {key: "frozen_input" for key in _SOURCE_KEYS}
    policy = document.get("policy") if isinstance(document.get("policy"), Mapping) else {}
    agy_mode = str(document.get("agy_mode") or policy.get("agy_mode") or "")
    if trusted and not _resolution_complete(
        {
            "mode": document.get("mode"),
            "worker_mode": document.get("worker_mode"),
        },
        policy,
    ):
        raise CatalogError(
            "Frozen document is missing approved policy. "
            "Refusing to accept file labels as authority."
        )
    if trusted and native == "agy" and agy_mode not in {"subagents", "swarm"}:
        raise CatalogError("Frozen document is missing the approved agy mode. Not re-picked.")
    return _finalize(
        squad,
        sources,
        mode_key,
        native,
        worker_mode=str(document.get("worker_mode") or "balanced"),
        pin_provenance={},
        effort_pins={},
        complexity=str(document.get("complexity") or policy.get("complexity") or "ordinary"),
        implementation=bool(document.get("implementation") or policy.get("implementation")),
        frozen_policy=policy if trusted else None,
        trusted_frozen=trusted,
        agy_mode=agy_mode or "subagents",
    )


FROZEN_REPLAY_SCHEMA = 1
FROZEN_ELIGIBILITY_SCHEMA = 1


def capture_frozen_eligibility(
    available: Optional[AvailableModels],
    ratings: Optional[ModelRatingsMap],
    harnesses: Mapping[str, bool],
    *,
    mode: str,
    native_harness: Optional[str],
    agy_mode: str,
    profile: str,
) -> Dict[str, Any]:
    """Capture the same effective inputs used by selection, not the selected pool."""
    return {
        "schema": FROZEN_ELIGIBILITY_SCHEMA,
        "mode": mode,
        "native_harness": native_harness,
        "agy_mode": agy_mode,
        "profile": profile,
        "available": available.model_dump(mode="json") if available is not None else None,
        "ratings": (
            {
                kind: {model: rating.model_dump(mode="json") for model, rating in rows.items()}
                for kind, rows in ratings.items()
            }
            if ratings is not None
            else None
        ),
        "harnesses": dict(harnesses),
    }


def validate_frozen_eligibility(
    eligibility: Mapping[str, Any],
    *,
    mode: str,
    native_harness: Optional[str],
    agy_mode: str,
    profile: str,
) -> None:
    """Validate complete versioned inputs and exact resolution context; never approve them."""
    from herdr_master.core.model_ratings import validate_ratings_map

    keys = {
        "schema",
        "mode",
        "native_harness",
        "agy_mode",
        "profile",
        "available",
        "ratings",
        "harnesses",
    }
    if not isinstance(eligibility, Mapping) or set(eligibility) != keys:
        raise CatalogError("Frozen eligibility is missing or has unknown fields. Not re-picked.")
    if type(eligibility["schema"]) is not int or eligibility["schema"] != FROZEN_ELIGIBILITY_SCHEMA:
        raise CatalogError("Unsupported frozen eligibility schema. Not re-picked.")
    if mode not in {"herdr", "core", "native"} or (mode == "native") != bool(native_harness):
        raise CatalogError("Invalid frozen eligibility mode or host. Not re-picked.")
    if agy_mode not in {"subagents", "swarm"} or not profile:
        raise CatalogError("Invalid frozen eligibility context. Not re-picked.")
    if any(
        eligibility[key] != value
        for key, value in (
            ("mode", mode),
            ("native_harness", native_harness),
            ("agy_mode", agy_mode),
            ("profile", profile),
        )
    ):
        raise CatalogError("Frozen eligibility context mismatch. Not re-picked.")
    harnesses = eligibility["harnesses"]
    if not isinstance(harnesses, dict) or any(
        not isinstance(key, str) or type(value) is not bool for key, value in harnesses.items()
    ):
        raise CatalogError("Frozen harness flags must be booleans. Not re-picked.")
    try:
        if validate_routing_profile(profile) != profile:
            raise ValueError("Profile is not canonical")
        available = eligibility["available"]
        if available is not None:
            if not isinstance(available, dict):
                raise ValueError("Available models must be an object or null")
            parsed = AvailableModels.model_validate(available).model_dump(mode="json")
            if parsed != available:
                raise ValueError("Available models are not canonical")
        ratings = eligibility["ratings"]
        parsed_ratings = validate_ratings_map(ratings)
        if parsed_ratings is not None:
            normalized = {
                kind: {model: rating.model_dump(mode="json") for model, rating in rows.items()}
                for kind, rows in parsed_ratings.items()
            }
            if normalized != ratings:
                raise ValueError("Ratings are not canonical")
        canonical_contract_json(eligibility)
    except (ValueError, TypeError) as exc:
        raise CatalogError(f"Invalid frozen eligibility: {exc}. Not re-picked.") from exc


def validated_frozen_eligibility(content: Mapping[str, Any]) -> Dict[str, Any]:
    """Check embedded context and digest; callers still must verify authority and approval."""
    if not isinstance(content, Mapping) or not isinstance(content.get("eligibility"), dict):
        raise CatalogError("Frozen eligibility is missing. Not re-picked.")
    eligibility = content["eligibility"]
    validate_frozen_eligibility(
        eligibility,
        mode=content.get("mode"),
        native_harness=content.get("native_harness"),
        agy_mode=content.get("agy_mode"),
        profile=content.get("worker_mode"),
    )
    if content.get("eligibility_digest") != canonical_contract_digest(eligibility):
        raise CatalogError("Frozen eligibility digest mismatch. Not re-picked.")
    return json.loads(canonical_contract_json(eligibility))


def canonical_frozen_content(resolved: ResolvedSquad, *, agy_mode: str) -> Dict[str, Any]:
    """The only object D/E may bind into an approval digest.

    Includes enabled state, policy evidence, separate model and effort
    provenance, and the actual agy mode. A file path, pin label, or digest of
    this object is not pin authority. Replay through
    ``consume_frozen_with_verified_authority`` after an authority lookup.
    """

    policy = dict(resolved.policy)
    policy["agy_mode"] = agy_mode
    eligibility = resolved.frozen_eligibility
    if eligibility is None:
        raise CatalogError("Original frozen eligibility is missing. Not re-picked.")
    validate_frozen_eligibility(
        eligibility,
        mode=resolved.mode,
        native_harness=resolved.native_harness,
        agy_mode=agy_mode,
        profile=resolved.worker_mode,
    )
    return {
        "frozen_schema": FROZEN_REPLAY_SCHEMA,
        "eligibility": json.loads(canonical_contract_json(eligibility)),
        "eligibility_digest": canonical_contract_digest(eligibility),
        "schema_version": SCHEMA_VERSION,
        "mode": resolved.mode,
        "native_harness": resolved.native_harness,
        "worker_mode": resolved.worker_mode,
        "agy_mode": agy_mode,
        "complexity": policy.get("complexity", "ordinary"),
        "implementation": bool(policy.get("implementation")),
        "pin_provenance": dict(resolved.pin_provenance),
        "effort_pins": {
            role: record.to_dict() for role, record in resolved.effort_pin_records.items()
        },
        "worker_fixed_claims": [row.to_dict() for row in resolved.worker_fixed],
        "pin_authority": "operator_boundary_only",
        "operator_boundary_digest": (
            operator_boundary_digest(resolved.operator_boundary)
            if resolved.operator_boundary is not None
            else None
        ),
        "policy": policy,
        "squad": {
            "scout": _binding_record(resolved.squad.scout),
            "architect": _binding_record(resolved.squad.architect),
            "reviewer": _binding_record(resolved.squad.reviewer),
            "worker_pool": [_binding_record(worker) for worker in resolved.squad.worker_pool],
        },
    }


def replay_trusted_frozen(content: Mapping[str, Any]) -> ResolvedSquad:
    """Consume only canonical frozen content after the caller verified approval.

    Does not read a public trust flag. Incomplete content is rejected.
    Connecting launcher and worker_dispatch is D/E. Public ``--run-squad``
    stays untrusted and must not call this.
    """
    if not isinstance(content, Mapping) or content.get("frozen_schema") != FROZEN_REPLAY_SCHEMA:
        raise CatalogError("Trusted replay requires canonical frozen content. Not re-picked.")
    if "agy_mode" not in content:
        raise CatalogError("Trusted replay is missing the frozen agy mode. Not re-picked.")
    squad_doc = content.get("squad")
    pool = squad_doc.get("worker_pool") if isinstance(squad_doc, Mapping) else None
    if not isinstance(pool, list) or any(
        not isinstance(row, Mapping) or "enabled" not in row for row in pool
    ):
        raise CatalogError("Trusted replay is missing worker enabled state. Not re-picked.")
    eligibility = validated_frozen_eligibility(content)
    resolved = resolve_frozen_squad(content, trusted=True)
    resolved.frozen_eligibility = eligibility
    return resolved


AUTHORITY_EVIDENCE_SCHEMA = 1
_AUTHORITY_TOKEN = object()
_AUTHORITY_BACKENDS = frozenset({"herdr", "core", "native"})
_AUTHORITY_EFFORTS = frozenset(level.value for level in EffortLevel)
_ROLE_BINDING_KEYS = ("scout", "architect", "reviewer")


def canonical_contract_json(value: Any) -> str:
    """Single comparison serialization for G, D, and E.

    Sorted keys, no whitespace, UTF-8. A digest of this text is not a pin and
    not a bearer receipt.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_contract_digest(value: Any) -> str:
    """SHA-256 of :func:`canonical_contract_json`. Matching it grants nothing."""
    return hashlib.sha256(canonical_contract_json(value).encode("utf-8")).hexdigest()


def frozen_content_serialization_contract() -> Dict[str, Any]:
    """Exact names G, D, and E import. This map is not an enrollment."""
    return {
        "frozen_schema": FROZEN_REPLAY_SCHEMA,
        "authority_schema": AUTHORITY_EVIDENCE_SCHEMA,
        "eligibility_schema": FROZEN_ELIGIBILITY_SCHEMA,
        "eligibility_validator": "herdr_master.pipeline.squad.validated_frozen_eligibility",
        "eligibility_digest_field": "eligibility_digest",
        "canonical_json": {
            "sort_keys": True,
            "separators": [",", ":"],
            "ensure_ascii": False,
            "allow_nan": False,
            "encoding": "utf-8",
            "digest": "sha256",
        },
        "frozen_content": "herdr_master.pipeline.squad.canonical_frozen_content",
        "comparison_payload": ("herdr_master.pipeline.squad.authority_comparison_payload"),
        "establish": ("herdr_master.pipeline.squad.establish_verified_authority_evidence"),
        "consume_evidence": ("herdr_master.pipeline.squad.consume_verified_authority_evidence"),
        "consume_frozen": ("herdr_master.pipeline.squad.consume_frozen_with_verified_authority"),
        "assignment_evidence": ("herdr_master.pipeline.squad.authority_assignment_evidence"),
        "role_effort": "herdr_master.pipeline.squad.authority_role_effort",
        "serialized_constructor": None,
        "digest_is_pin_authority": False,
        "claims_are_pin_authority": False,
        "list_pin_affects_effort": False,
    }


@dataclass(frozen=True)
class VerifiedAuthorityEvidence:
    """Pin and frozen evidence returned by an authority ledger lookup.

    Only :func:`establish_verified_authority_evidence` can construct this.
    JSON, a frozen file, and a matching digest cannot.
    """

    run_id: str
    repository: str
    worktree: str
    backend: str
    host: str
    agy_mode: str
    profile: str
    role_bindings: Tuple[Tuple[str, str, str], ...]
    worker_bindings: Tuple[Tuple[str, str, bool, int], ...]
    pool_enabled: Tuple[bool, ...]
    frozen_content_digest: str
    model_pins: Tuple[Tuple[str, str], ...]
    effort_records: Tuple[Tuple[str, str, str], ...]
    fixed_variants: Tuple[WorkerFixedRecord, ...]
    origin: str = "authority_lookup"
    _token: object = None

    def __post_init__(self) -> None:
        if self._token is not _AUTHORITY_TOKEN or self.origin != "authority_lookup":
            raise CatalogError(
                "Verified authority evidence must come from an authority lookup. "
                "A serialized claim or matching digest is not pin authority."
            )

    def model_pin_map(self) -> Dict[str, str]:
        return dict(self.model_pins)

    def effort_record_map(self) -> Dict[str, EffortPinRecord]:
        return {
            role: EffortPinRecord(source, effort) for role, source, effort in self.effort_records
        }


def _require_token(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() for ch in value):
        raise CatalogError(
            f"Authority {label} must be a non-empty token without whitespace. "
            "A serialized label is not a lookup."
        )
    return value


def _require_binding(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise CatalogError(
            f"Authority {label} must be a non-empty binding. Not re-picked from live config."
        )
    return value


def _require_digest(value: Any) -> str:
    hex_ok = isinstance(value, str) and len(value) == 64
    hex_ok = hex_ok and all(ch in "0123456789abcdef" for ch in value)
    if not hex_ok:
        raise CatalogError(
            "Authority frozen_content_digest must be a lowercase SHA-256 hex digest. "
            "A matching digest is not pin authority."
        )
    return value


def _authority_roles(raw: Mapping[str, Mapping[str, str]]) -> Tuple[Tuple[str, str, str], ...]:
    if not isinstance(raw, Mapping) or set(raw) != set(_ROLE_BINDING_KEYS):
        raise CatalogError(
            "Authority role bindings must be exactly scout, architect, and reviewer. Not re-picked."
        )
    rows: List[Tuple[str, str, str]] = []
    for role in _ROLE_BINDING_KEYS:
        row = raw[role]
        if not isinstance(row, Mapping):
            raise CatalogError(f"Authority {role} binding must be an object. Not re-picked.")
        kind = str(row.get("kind") or "").strip()
        model = str(row.get("model") or "").strip()
        if not kind or not model:
            raise CatalogError(f"Authority {role} binding requires kind and model. Not re-picked.")
        rows.append((role, kind, model))
    return tuple(rows)


def _authority_workers(
    raw: Sequence[Mapping[str, Any]],
    pool_enabled: Sequence[bool],
) -> Tuple[Tuple[Tuple[str, str, bool, int], ...], Tuple[bool, ...]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise CatalogError("Authority worker bindings must be a list. Not re-picked.")
    if not isinstance(pool_enabled, Sequence) or isinstance(pool_enabled, (str, bytes)):
        raise CatalogError("Authority pool_enabled must be a list of booleans. Not re-picked.")
    if len(raw) != len(pool_enabled):
        raise CatalogError("Authority pool_enabled does not match worker bindings. Not re-picked.")
    rows: List[Tuple[str, str, bool, int]] = []
    flags: List[bool] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, Mapping):
            raise CatalogError("Authority worker binding must be an object. Not re-picked.")
        kind = str(row.get("kind") or "").strip()
        model = str(row.get("model") or "").strip()
        if not kind or not model or not isinstance(pool_enabled[idx], bool):
            raise CatalogError(
                "Authority worker binding requires kind, model, and a boolean enabled flag. "
                "Not re-picked."
            )
        if "enabled" in row and bool(row.get("enabled")) is not pool_enabled[idx]:
            raise CatalogError(
                "Authority worker enabled flag disagrees with pool_enabled. Not re-picked."
            )
        flags.append(pool_enabled[idx])
        rows.append((kind, model, pool_enabled[idx], int(row.get("order", idx))))
    return tuple(rows), tuple(flags)


def _authority_model_pins(raw: Mapping[str, str]) -> Tuple[Tuple[str, str], ...]:
    pins = canonical_model_pins(raw)
    return tuple((key, pins[key]) for key in sorted(pins))


def _authority_efforts(
    raw: Mapping[str, EffortPinRecord],
) -> Tuple[Tuple[str, str, str], ...]:
    if not isinstance(raw, Mapping):
        raise CatalogError("Authority effort provenance must be typed records. Not re-picked.")
    rows: List[Tuple[str, str, str]] = []
    for key in sorted(raw):
        if key not in _SOURCE_KEYS:
            continue
        record = raw[key]
        if not isinstance(record, EffortPinRecord):
            raise CatalogError(
                f"{key}: authority effort must be an EffortPinRecord. "
                "A serialized source or effort label is not a pin."
            )
        if not is_trusted_pin_source(record.source) or record.effort not in _AUTHORITY_EFFORTS:
            raise CatalogError(
                f"{key}: authority effort provenance is not an enrolled exact effort. "
                "Not re-picked."
            )
        rows.append((str(key), record.source, record.effort))
    return tuple(rows)


def _authority_fixed(raw: Sequence[WorkerFixedRecord]) -> Tuple[WorkerFixedRecord, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise CatalogError("Authority fixed-variant provenance must be a list. Not re-picked.")
    rows: List[WorkerFixedRecord] = []
    for row in raw:
        if not isinstance(row, WorkerFixedRecord) or not is_trusted_pin_source(row.source):
            raise CatalogError(
                "Authority fixed-variant evidence must be a trusted WorkerFixedRecord. "
                "A serialized claim is not a pin."
            )
        if row.explicit_effort is not None and row.explicit_effort not in _AUTHORITY_EFFORTS:
            raise CatalogError(
                "Authority fixed-variant effort is not an exact enrolled effort. Not re-picked."
            )
        if not row.encoded_fixed and row.explicit_effort is None:
            raise CatalogError(
                "Authority fixed-variant evidence has no enrolled effort exemption. "
                "A worker-list pin does not exempt effort."
            )
        rows.append(row)
    return tuple(rows)


def establish_verified_authority_evidence(
    *,
    run_id: str,
    repository: str,
    worktree: str,
    backend: str,
    host: str,
    agy_mode: str,
    profile: str,
    role_bindings: Mapping[str, Mapping[str, str]],
    worker_bindings: Sequence[Mapping[str, Any]],
    pool_enabled: Sequence[bool],
    frozen_content_digest: str,
    model_pins: Optional[Mapping[str, str]] = None,
    effort_records: Optional[Mapping[str, EffortPinRecord]] = None,
    fixed_variants: Optional[Sequence[WorkerFixedRecord]] = None,
) -> VerifiedAuthorityEvidence:
    """Mint live evidence after G has looked up its own ledger.

    Do not call this with a public file, generated flag, or approval digest.
    This function does not compare a digest and does not accept JSON.
    """
    backend_key = str(backend or "").strip()
    if backend_key not in _AUTHORITY_BACKENDS:
        raise CatalogError("Authority backend must be herdr, core, or native. Not re-picked.")
    host_text = host if isinstance(host, str) else None
    if host_text is None or (backend_key == "native" and not host_text.strip()):
        raise CatalogError(
            "Authority host is missing for this backend. Not re-picked from live config."
        )
    if agy_mode not in {"subagents", "swarm"}:
        raise CatalogError("Authority agy mode must be the enrolled mode. Not re-picked.")
    if not isinstance(profile, str) or not profile.strip():
        raise CatalogError("Authority profile is missing. Not filled from the live default.")
    try:
        enrolled_profile = validate_routing_profile(profile)
    except ValueError as exc:
        raise CatalogError(f"{exc} Not re-picked.") from exc
    workers, flags = _authority_workers(worker_bindings, pool_enabled)
    return VerifiedAuthorityEvidence(
        run_id=_require_token(run_id, "run_id"),
        repository=_require_binding(repository, "repository"),
        worktree=_require_binding(worktree, "worktree"),
        backend=backend_key,
        host=host_text,
        agy_mode=agy_mode,
        profile=enrolled_profile,
        role_bindings=_authority_roles(role_bindings),
        worker_bindings=workers,
        pool_enabled=flags,
        frozen_content_digest=_require_digest(frozen_content_digest),
        model_pins=_authority_model_pins(model_pins or {}),
        effort_records=_authority_efforts(effort_records or {}),
        fixed_variants=_authority_fixed(fixed_variants or ()),
        origin="authority_lookup",
        _token=_AUTHORITY_TOKEN,
    )


def authority_evidence_from_serialized_claim(claim: Any) -> VerifiedAuthorityEvidence:
    """Published refusal. G, D, and E must not promote a claim into evidence."""
    del claim
    raise CatalogError(
        "A serialized claim or matching digest is not pin authority. "
        "Look up the authority-owned record."
    )


def consume_verified_authority_evidence(
    evidence: VerifiedAuthorityEvidence,
) -> VerifiedAuthorityEvidence:
    """Accept only live lookup evidence. A dict, JSON string, or digest is not enough."""
    if not isinstance(evidence, VerifiedAuthorityEvidence) or evidence.origin != "authority_lookup":
        raise CatalogError(
            "Pin exceptions require verified authority evidence from a lookup. "
            "A serialized claim or matching digest is not pin authority."
        )
    return evidence


def authority_comparison_payload(evidence: VerifiedAuthorityEvidence) -> Dict[str, Any]:
    """Canonical comparison object. Hashing it does not grant a pin."""
    live = consume_verified_authority_evidence(evidence)
    return {
        "authority_schema": AUTHORITY_EVIDENCE_SCHEMA,
        "run_id": live.run_id,
        "repository": live.repository,
        "worktree": live.worktree,
        "backend": live.backend,
        "host": live.host,
        "agy_mode": live.agy_mode,
        "profile": live.profile,
        "role_bindings": [
            {"role": role, "kind": kind, "model": model} for role, kind, model in live.role_bindings
        ],
        "worker_bindings": [
            {"kind": kind, "model": model, "enabled": enabled, "order": order}
            for kind, model, enabled, order in live.worker_bindings
        ],
        "pool_enabled": list(live.pool_enabled),
        "frozen_content_digest": live.frozen_content_digest,
        "model_list_provenance": live.model_pin_map(),
        "effort_provenance": {
            role: {"source": source, "effort": effort}
            for role, source, effort in live.effort_records
        },
        "fixed_variant_provenance": [row.to_dict() for row in live.fixed_variants],
        "pin_authority": "authority_lookup_only",
        "claims_are_pin_authority": False,
        "digest_is_pin_authority": False,
        "list_pin_affects_effort": False,
    }


def authority_role_effort(
    evidence: VerifiedAuthorityEvidence,
    role: str,
) -> Optional[EffortPinRecord]:
    """Exact enrolled role effort. A label inside frozen content is not consulted."""
    live = consume_verified_authority_evidence(evidence)
    record = live.effort_record_map().get(role)
    if record is None:
        return None
    return record


def authority_assignment_evidence(
    evidence: VerifiedAuthorityEvidence,
    *,
    kind: str,
    model: str,
) -> Dict[str, Any]:
    """Worker eligibility and effort exemption from the live enrollment only.

    A worker-list pin does not exempt effort. Only an enrolled fixed variant's
    encoded flag or exact effort does. Content labels are ignored.
    """
    live = consume_verified_authority_evidence(evidence)
    match = next(
        (row for row in live.fixed_variants if row.kind == kind and row.model == model),
        None,
    )
    explicit = match.explicit_effort if match else None
    encoded = bool(match and match.encoded_fixed)
    return {
        "worker_list_pin": live.model_pin_map().get("workers"),
        "list_pin_affects_effort": False,
        "encoded_fixed": encoded,
        "explicit_effort": explicit,
        "effort_source": match.source if match and (encoded or explicit) else None,
        "preserves_above_cap": encoded or explicit is not None,
        "digest_is_pin_authority": False,
        "claims_are_pin_authority": False,
    }


def consume_frozen_with_verified_authority(
    content: Mapping[str, Any],
    evidence: VerifiedAuthorityEvidence,
) -> ResolvedSquad:
    """Replay enrolled frozen content without reading live ratings or config.

    The digest check only selects the enrolled record. It does not create pin
    exceptions. Pins on the returned squad come from the live evidence object.
    Serialized labels inside ``content`` stay claims.
    """
    live = consume_verified_authority_evidence(evidence)
    if not isinstance(content, Mapping):
        raise CatalogError(
            "Frozen consumption requires canonical content. A file label is not content."
        )
    digest = canonical_contract_digest(content)
    if digest != live.frozen_content_digest:
        raise CatalogError(
            "Frozen content does not match the enrolled authority record. "
            "A matching label or a digest alone is not pin authority. Not re-picked."
        )
    resolved = replay_trusted_frozen(content)
    resolved.authority_evidence = live
    resolved.operator_boundary = None
    resolved.effort_pin_records = live.effort_record_map()
    resolved.effort_pins = {
        role: record.source for role, record in resolved.effort_pin_records.items()
    }
    resolved.pin_provenance = live.model_pin_map()
    resolved.worker_fixed = list(live.fixed_variants)
    return resolved


def inherited_routing_profile(
    project_path: Optional[Path] = None,
    *,
    mode: LaunchMode = "herdr",
    inherit_ancestors: Optional[bool] = None,
) -> str:
    """Project or product profile. A generated plan worker_mode is not an input."""
    mode_key = validate_mode(mode)
    should_inherit = (
        inherit_ancestors
        if inherit_ancestors is not None
        else (project_path is None or Path(project_path).is_dir())
    )
    config_path = project_path if project_path is not None else find_project_config_path()
    raw = None
    if config_path is not None and Path(config_path).exists():
        raw = (
            load_effective_project_config(config_path)
            if should_inherit
            else load_project_config(config_path)
        )
    section = None
    ai_head = None
    if raw is not None:
        ai_head = raw.ai_head.routing_profile
        if mode_key == "native":
            section = raw.orchestration.worker_mode
        elif raw.ergo is not None:
            section = raw.ergo.worker_mode
    return resolve_effective_worker_mode(None, section_mode=section, ai_head_profile=ai_head)


def describe_agent(
    binding: HarnessBinding,
    *,
    mode: LaunchMode,
    role: str,
    native_harness: Optional[str] = None,
) -> Dict[str, Any]:
    """Return a Herdr argv descriptor or a native tool descriptor for one binding."""
    mode_key = validate_mode(mode)
    effort = binding.effort.value if binding.effort else None
    if mode_key == "native":
        if not native_harness:
            raise CatalogError(
                "Native mode requires an explicit native host (--harness). "
                "There is no native default squad."
            )
        return describe_native_agent(
            binding.kind.value,
            binding.model,
            effort,
            role,
            native_harness,
        )
    if mode_key == "core":
        _ensure_core_kind(binding.kind.value)
        return describe_core_agent(binding.kind.value, binding.model, effort, role)
    return describe_herdr_agent(binding.kind.value, binding.model, effort, role)


def _role_meta(binding: HarnessBinding) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "label": binding.label or "",
        "enabled": binding.enabled,
        "order": binding.order,
    }
    if binding.description:
        meta["description"] = binding.description
    return meta


def load_run_squad(path: Path) -> Squad:
    """Load a run squad from squad.toml. Omitted roles inherit the product squad."""
    if not path.is_file():
        raise FileNotFoundError(f"Squad configuration file not found: {path}")

    with open(path, "rb") as handle:
        data = tomllib.load(handle)

    product = Squad()
    roles = data.get("roles") or {}
    meta = data.get("role_meta") or {}
    if not isinstance(roles, dict):
        roles = {}
    if not isinstance(meta, dict):
        meta = {}

    def role_binding(name: str, product_binding: HarnessBinding) -> HarnessBinding:
        row = meta.get(name) if isinstance(meta.get(name), dict) else {}
        if name not in roles or not roles.get(name):
            return product_binding
        return HarnessBinding.from_slug(
            str(roles[name]),
            label=(row or {}).get("label") or name,
            description=(row or {}).get("description") or None,
            enabled=bool((row or {}).get("enabled", True)),
            order=int((row or {}).get("order", 0)),
        )

    scout = role_binding("scout", product.scout)
    architect = role_binding("architect", product.architect)
    reviewer = role_binding("reviewer", product.reviewer)
    pool = product.worker_pool if "worker_pool" not in data else _pool_from_raw(data["worker_pool"])
    return Squad(scout=scout, architect=architect, reviewer=reviewer, worker_pool=pool)


def save_run_squad(
    squad: Squad,
    path: Path,
    *,
    mode: LaunchMode = "herdr",
    native_harness: Optional[str] = None,
    worker_mode: str = "balanced",
    pin_provenance: Optional[Mapping[str, str]] = None,
    effort_pins: Optional[Mapping[str, str]] = None,
    policy: Optional[Mapping[str, Any]] = None,
    agy_mode: Optional[str] = None,
) -> Path:
    """Save the ordered run squad to squad.toml.

    ``mode`` and ``native_harness`` are keyword-only. Older callers that pass
    only the squad and path keep working; missing resolution metadata means Herdr.
    """
    mode_key = validate_mode(mode)
    host = ""
    if native_harness:
        host = get_harness(native_harness).kind
        if mode_key == "herdr":
            raise CatalogError(
                "Herdr snapshots must not set a native host. "
                "Omit native_harness or use native mode."
            )
    policy_doc = dict(policy or {})
    frozen_agy = str(agy_mode or policy_doc.get("agy_mode") or "subagents")
    policy_doc["agy_mode"] = frozen_agy
    doc: Dict[str, Any] = {
        "roles": {
            "scout": squad.scout.to_slug(),
            "architect": squad.architect.to_slug(),
            "reviewer": squad.reviewer.to_slug(),
        },
        "role_meta": {
            "scout": _role_meta(squad.scout),
            "architect": _role_meta(squad.architect),
            "reviewer": _role_meta(squad.reviewer),
        },
        "worker_pool": [
            {
                "binding": worker.to_slug(include_effort=False),
                "label": worker.label or "",
                "description": worker.description or "",
                "enabled": worker.enabled,
                "order": worker.order,
            }
            for worker in squad.worker_pool
        ],
        "resolution": {
            "mode": mode_key,
            "native_harness": host,
            "worker_mode": validate_routing_profile(worker_mode),
            "agy_mode": frozen_agy,
            "pin_provenance": canonical_model_pins(pin_provenance),
            "effort_pins": canonical_effort_pins(
                effort_pins if effort_pins is not None else policy_doc.get("effort_pins")
            ),
            # JSON, not a TOML table: effort evidence contains nulls.
            "policy_json": json.dumps(policy_doc, default=str),
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(tomli_w.dumps(doc))
    return path


def save_squad_as_default(squad: Squad, project_config_path: Optional[Path] = None) -> Path:
    """Copy the squad back into .herdr-master.toml as the project default."""
    cfg = load_project_config(project_config_path)
    updated_cfg = squad_to_project_config(squad, existing_config=cfg)
    return save_project_config(updated_cfg, project_config_path)
