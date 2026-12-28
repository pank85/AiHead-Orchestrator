"""Deterministic profile, effort, tier, and diagnostic contracts.

Lane B/E integrate this module. It does not launch agents, read project config,
or treat proposal JSON, Stage-2 output, Architect output, generated handoffs,
or a public ``source``/``pinned`` field as pin authority.

Ratings' ``supported_efforts`` is never consulted. Effort legality comes only
from :func:`herdr_master.core.catalog.adapter_effort_evidence`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from herdr_master.core.catalog import (
    CatalogError,
    EffortEvidence,
    adapter_effort_evidence,
    normalize_effort,
)
from herdr_master.core.config import validate_routing_profile
from herdr_master.core.model_ratings import (
    ModelRating,
    effective_worker_tier,
    known_no_reasoning,
    registry_architect_capable,
    registry_coder_evidence,
)

PROFILES = ("balanced", "fast", "frugal", "quality")
EFFORTS = ("low", "medium", "high", "max")
ROLES = (
    "scout",
    "architect",
    "reviewer",
    "coder",
    "direct",
    "coordinator",
    "council",
    "triage",
)
# CLI > authorized run inputs > project per-harness > project global > product.
PIN_PRECEDENCE = (
    "cli",
    "authorized_run",
    "project_harness",
    "project_global",
    "product_default",
)
TRUSTED_PIN_SOURCES = frozenset(PIN_PRECEDENCE[:4])
NON_PIN_AUTHORITIES = frozenset(
    {
        "stage2_output",
        "architect_output",
        "generated_handoff",
        "public_json_source",
        "public_json_pinned",
        "manifest_assignment",
        "product_default",
    }
)
_EFFORT_RANK = {name: index for index, name in enumerate(EFFORTS)}
_CEILING_RANK = {"fast": 0, "frugal": 1, "balanced": 1, "quality": 2}
_ROLE_ALIASES = {
    "worker": "coder",
    "workers": "coder",
    "stage1": "scout",
    "stage-1": "scout",
    "stage_1": "scout",
    "stage2": "architect",
    "stage-2": "architect",
    "stage_2": "architect",
    "implementer": "direct",
}


class SelectionPolicyError(ValueError):
    """Raised for an unknown profile, role, or effort token."""


@dataclass(frozen=True)
class ProfileResolution:
    """Effective profile and whether a proposal tried to raise a frozen ceiling."""

    profile: str
    source: str
    proposed_profile: Optional[str]
    deviation: bool
    frozen: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "source": self.source,
            "proposed_profile": self.proposed_profile,
            "deviation": self.deviation,
            "frozen": self.frozen,
        }


@dataclass(frozen=True)
class TierBounds:
    """Hard tier limits. ``None`` is not a ban and is not a pass for required proof."""

    minimum: Optional[int]
    maximum: Optional[int]
    require_rated: bool
    require_registry_architect: bool


@dataclass(frozen=True)
class RoleGuidance:
    """Ranking guidance and hard bounds for one profile/role pair."""

    profile: str
    role: str
    ceiling: str
    floor: Optional[str]
    desired: str
    tier_bounds: TierBounds
    rank_notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "role": self.role,
            "ceiling": self.ceiling,
            "floor": self.floor,
            "desired": self.desired,
            "tier_minimum": self.tier_bounds.minimum,
            "tier_maximum": self.tier_bounds.maximum,
            "require_rated": self.tier_bounds.require_rated,
            "require_registry_architect": self.tier_bounds.require_registry_architect,
            "rank_notes": self.rank_notes,
        }


@dataclass(frozen=True)
class PolicyDiagnostic:
    """Field-specific rejection. Alternatives are exact effort tokens, never a rewrite."""

    role: str
    kind: str
    model: str
    code: str
    reason: str
    alternatives: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "kind": self.kind,
            "model": self.model,
            "code": self.code,
            "reason": self.reason,
            "alternatives": list(self.alternatives),
        }


@dataclass(frozen=True)
class EffortDecision:
    """Effective effort versus the effort the launcher should apply.

    ``model`` is the requested id. This decision never rewrites it. ``applied_effort``
    is None when the omitted launch is the certified choice, including a proven
    default and known no-reasoning. A rejected above-ceiling assignment also leaves
    ``applied_effort`` empty so callers cannot apply a silent rewrite.
    """

    legal: bool
    role: str
    profile: str
    kind: str
    model: str
    mode: str
    classification: str
    control: str
    requested_effort: Optional[str]
    effective_effort: Optional[str]
    applied_effort: Optional[str]
    emitted_model: Optional[str]
    ceiling: str
    floor: Optional[str]
    desired: str
    certifies_bound: bool
    preserved_pin: bool
    above_ceiling: bool
    reason: str
    alternatives: tuple[str, ...]
    diagnostics: tuple[PolicyDiagnostic, ...]
    cli_flag_accepted: bool = False
    proxy_behavior_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "legal": self.legal,
            "role": self.role,
            "profile": self.profile,
            "kind": self.kind,
            "model": self.model,
            "mode": self.mode,
            "classification": self.classification,
            "control": self.control,
            "requested_effort": self.requested_effort,
            "effective_effort": self.effective_effort,
            "applied_effort": self.applied_effort,
            "emitted_model": self.emitted_model,
            "ceiling": self.ceiling,
            "floor": self.floor,
            "desired": self.desired,
            "certifies_bound": self.certifies_bound,
            "cli_flag_accepted": self.cli_flag_accepted,
            "proxy_behavior_verified": self.proxy_behavior_verified,
            "preserved_pin": self.preserved_pin,
            "above_ceiling": self.above_ceiling,
            "reason": self.reason,
            "alternatives": list(self.alternatives),
            "diagnostics": [item.to_dict() for item in self.diagnostics],
        }
        return payload


@dataclass(frozen=True)
class SelectionCandidate:
    """One exact binding. Missing rating or tier is unknown, not a low tier."""

    kind: str
    model: str
    mode: str = "herdr"
    rating: Optional[ModelRating] = None
    tier: Optional[int] = None
    family: Optional[str] = None
    cost: Optional[float] = None
    speed: Optional[int] = None
    quota_remaining: Optional[float] = None
    pinned: bool = False
    pin_source: Optional[str] = None
    pinned_effort: Optional[str] = None
    worker_list_pin: bool = False
    approved_effort: Optional[str] = None


@dataclass(frozen=True)
class CandidateAssessment:
    candidate: SelectionCandidate
    eligible: bool
    effort: Optional[EffortDecision]
    diagnostics: tuple[PolicyDiagnostic, ...]
    rank_key: tuple[Any, ...]


@dataclass(frozen=True)
class RankedSelection:
    """Eligible candidates first. Empty ``selected`` is fail-closed, not a relaxation."""

    profile: str
    role: str
    selected: tuple[CandidateAssessment, ...]
    rejected: tuple[CandidateAssessment, ...]
    guidance: RoleGuidance

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "role": self.role,
            "selected": [item.candidate.model for item in self.selected],
            "rejected": [
                item.diagnostics[0].to_dict()
                if item.diagnostics
                else {
                    "model": item.candidate.model,
                    "code": "rejected",
                }
                for item in self.rejected
            ],
            "guidance": self.guidance.to_dict(),
        }


def normalize_profile(value: Optional[str], *, allow_inherit: bool = False) -> str:
    """Return a concrete profile. ``inherit`` is not a ceiling."""
    if value is None:
        return "inherit" if allow_inherit else "balanced"
    text = str(value).strip().lower()
    if not text:
        return "inherit" if allow_inherit else "balanced"
    if text == "inherit" and allow_inherit:
        return "inherit"
    if text not in PROFILES:
        raise SelectionPolicyError(
            f"Unsupported profile '{value}'. Expected one of: {', '.join(PROFILES)}."
        )
    return text


def normalize_role(role: str) -> str:
    key = str(role).strip().lower().replace(" ", "_")
    key = _ROLE_ALIASES.get(key, key)
    if key not in ROLES:
        raise SelectionPolicyError(
            f"Unsupported role '{role}'. Expected one of: {', '.join(ROLES)}."
        )
    return key


def resolve_boundary_profile(
    *,
    boundary: str,
    routing_profile: Optional[str] = None,
    explicit_worker_mode: Optional[str] = None,
    approved_profile: Optional[str] = None,
) -> ProfileResolution:
    """Resolve one product boundary without letting a proposal raise a frozen ceiling.

    ``standalone`` inherit is balanced. ``triage`` uses ``routing_profile``.
    ``workflow`` lets an explicit worker mode win over the inherited profile for
    squad and workers. Once ``approved_profile`` is set, that ceiling stays put.
    """
    kind = str(boundary).strip().lower()
    if kind not in {"standalone", "triage", "workflow"}:
        raise SelectionPolicyError(
            "Unsupported boundary. Expected standalone, triage, or workflow."
        )
    explicit = _optional_mode(explicit_worker_mode)
    inherited = _inherited_profile(kind, routing_profile)
    if kind == "workflow" and explicit is not None:
        proposed = explicit
        source = "explicit_worker_mode"
    else:
        proposed = inherited
        source = (
            "standalone_inherit"
            if kind == "standalone" and routing_profile in (None, "", "inherit")
            else "routing_profile"
        )
        if kind == "workflow" and routing_profile in (None, "", "inherit"):
            source = "product_default"
    if approved_profile is None:
        return ProfileResolution(
            profile=proposed,
            source=source,
            proposed_profile=None,
            deviation=False,
            frozen=False,
        )
    frozen = normalize_profile(approved_profile)
    deviation = proposed != frozen
    return ProfileResolution(
        profile=frozen,
        source="approved",
        proposed_profile=proposed if deviation else None,
        deviation=deviation,
        frozen=True,
    )


def ceiling_would_rise(current: str, proposed: str) -> bool:
    """True when ``proposed`` has a looser hard cap than ``current``."""
    return _CEILING_RANK[normalize_profile(proposed)] > _CEILING_RANK[normalize_profile(current)]


def stronger_pin(left: Optional[str], right: Optional[str]) -> Optional[str]:
    """Return the higher-precedence trusted pin source, if either is trusted."""
    ranked = [item for item in (left, right) if item in TRUSTED_PIN_SOURCES]
    if not ranked:
        return None
    return min(ranked, key=PIN_PRECEDENCE.index)


def is_trusted_pin_source(source: Optional[str]) -> bool:
    """Trusted operator/config entrypoints only. Public JSON fields are not trusted."""
    return source in TRUSTED_PIN_SOURCES


def hard_effort_ceiling(profile: str, role: str, *, very_hard: bool = False) -> str:
    """Return the hard automatic cap. Direct never receives the very-hard max exception."""
    profile_key = normalize_profile(profile)
    role_key = normalize_role(role)
    if profile_key == "fast" and role_key == "architect":
        return "medium"
    if profile_key == "quality" and role_key == "coder" and very_hard:
        return "max"
    if profile_key == "fast":
        return "low"
    if profile_key == "quality":
        return "high"
    return "medium"


def effort_floor(role: str, *, routing_only: bool = False) -> Optional[str]:
    """Architect auto effort is non-low. Routing-only Stage 2 may target low."""
    if normalize_role(role) == "architect" and not routing_only:
        return "medium"
    return None


def desired_effort(
    profile: str,
    role: str,
    *,
    complexity: str = "ordinary",
    routing_only: bool = False,
    read_only_scout: bool = False,
    role_needs_medium: bool = False,
    very_hard: bool = False,
) -> str:
    """Table target, clamped to the hard ceiling and floor. Not a launch requirement."""
    profile_key = normalize_profile(profile)
    role_key = normalize_role(role)
    hard = complexity == "very-hard" or very_hard
    if role_key == "direct":
        hard = False
    target = _table_target(
        profile_key,
        role_key,
        complexity=complexity,
        routing_only=routing_only,
        read_only_scout=read_only_scout,
        role_needs_medium=role_needs_medium,
        very_hard=hard,
    )
    ceiling = hard_effort_ceiling(profile_key, role_key, very_hard=hard)
    floor = effort_floor(role_key, routing_only=routing_only)
    if _EFFORT_RANK[target] > _EFFORT_RANK[ceiling]:
        target = ceiling
    if floor is not None and _EFFORT_RANK[target] < _EFFORT_RANK[floor]:
        target = floor
    return target


def tier_bounds(
    profile: str,
    role: str,
    *,
    very_hard: bool = False,
) -> TierBounds:
    """Hard tier window from the approved table and existing direct floor."""
    profile_key = normalize_profile(profile)
    role_key = normalize_role(role)
    minimum: Optional[int] = None
    maximum: Optional[int] = None
    require_rated = False
    require_registry = False
    if role_key == "architect":
        minimum = 2
        require_rated = True
        if profile_key == "fast":
            maximum = 2
        if profile_key == "frugal":
            maximum = 2
            require_registry = True
    elif role_key == "coder":
        if profile_key == "balanced" and not very_hard:
            maximum = 2
        elif profile_key == "balanced" and very_hard:
            maximum = 3
        elif profile_key in {"fast", "frugal"}:
            maximum = 2
        elif profile_key == "quality":
            minimum = 2
    elif role_key == "direct":
        # Ordinary coder window, plus the existing frugal/quality Tier 2 floor.
        coder_bounds = tier_bounds(profile_key, "coder", very_hard=False)
        minimum = coder_bounds.minimum
        maximum = coder_bounds.maximum
        if profile_key in {"frugal", "quality"}:
            minimum = 2
            require_rated = True
    elif role_key == "scout" and profile_key in {"balanced", "fast", "frugal"}:
        maximum = 2
    elif role_key == "reviewer" and profile_key in {"fast", "frugal"}:
        maximum = 2
    elif role_key == "reviewer" and profile_key == "quality":
        minimum = 2
    return TierBounds(minimum, maximum, require_rated, require_registry)


def role_guidance(
    profile: str,
    role: str,
    *,
    complexity: str = "ordinary",
    routing_only: bool = False,
    read_only_scout: bool = False,
    role_needs_medium: bool = False,
    very_hard: bool = False,
) -> RoleGuidance:
    """Publish the bounds and ranking note later lanes should apply before scoring."""
    profile_key = normalize_profile(profile)
    role_key = normalize_role(role)
    hard = (complexity == "very-hard" or very_hard) and role_key == "coder"
    notes = _rank_notes(profile_key, role_key)
    return RoleGuidance(
        profile=profile_key,
        role=role_key,
        ceiling=hard_effort_ceiling(profile_key, role_key, very_hard=hard),
        floor=effort_floor(role_key, routing_only=routing_only),
        desired=desired_effort(
            profile_key,
            role_key,
            complexity=complexity,
            routing_only=routing_only,
            read_only_scout=read_only_scout,
            role_needs_medium=role_needs_medium,
            very_hard=hard,
        ),
        tier_bounds=tier_bounds(profile_key, role_key, very_hard=hard),
        rank_notes=notes,
    )


def intersect_coder_scopes(
    *scopes: Optional[Sequence[str]],
) -> Optional[tuple[str, ...]]:
    """Inherit on all-None. Intersect concrete scopes. Never union. ``[]`` is empty."""
    concrete = [scope for scope in scopes if scope is not None]
    if not concrete:
        return None
    allowed = set(concrete[0])
    for scope in concrete[1:]:
        allowed &= set(scope)
    return tuple(model for model in concrete[0] if model in allowed)


def in_coder_scope(model: str, scope: Optional[Sequence[str]]) -> bool:
    """``None`` inherits. An empty scope matches nothing."""
    if scope is None:
        return True
    return model in set(scope)


def resolve_effort(
    kind: str,
    model: str,
    *,
    profile: str,
    role: str,
    mode: str = "herdr",
    rating: Optional[ModelRating] = None,
    complexity: str = "ordinary",
    routing_only: bool = False,
    read_only_scout: bool = False,
    role_needs_medium: bool = False,
    very_hard: bool = False,
    pin_source: Optional[str] = None,
    pinned_effort: Optional[str] = None,
    approved_effort: Optional[str] = None,
    encoded_pin: bool = False,
    preserve_omitted: bool = False,
) -> EffortDecision:
    """Choose a certified effort or reject. Never silently rewrite an approved assignment.

    A trusted effort pin, or a trusted pin of a catalog-recognized encoded/fixed
    id, is preserved when launch-legal even above the ceiling. A model-only pin
    of a configurable model does not authorize above-cap effort. Opaque and
    prompt-only behavior never certify an automatic bound.
    """
    profile_key = normalize_profile(profile)
    role_key = normalize_role(role)
    hard = (complexity == "very-hard" or very_hard) and role_key == "coder"
    ceiling = hard_effort_ceiling(profile_key, role_key, very_hard=hard)
    floor = effort_floor(role_key, routing_only=routing_only)
    desired = desired_effort(
        profile_key,
        role_key,
        complexity=complexity,
        routing_only=routing_only,
        read_only_scout=read_only_scout,
        role_needs_medium=role_needs_medium,
        very_hard=hard,
    )
    trusted = is_trusted_pin_source(pin_source)
    if pin_source in NON_PIN_AUTHORITIES:
        trusted = False
        pinned_effort = None
        encoded_pin = False
    cache: dict[tuple[str, Optional[str]], EffortEvidence] = {}
    if trusted and pinned_effort is not None:
        return _preserve_effort_pin(
            kind,
            model,
            mode,
            pinned_effort,
            profile_key,
            role_key,
            ceiling,
            floor,
            desired,
            cache,
        )
    omitted = _probe(cache, kind, model, None, mode)
    if (
        preserve_omitted
        and omitted.classification == "configurable"
        and omitted.control == "flag"
        and omitted.launch_legal
    ):
        return _decision(
            legal=True,
            role=role_key,
            profile=profile_key,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason="Frozen omission is preserved; no effort flag is applied.",
            code="omitted_preserved",
        )
    if (
        trusted
        and encoded_pin
        and omitted.classification == "encoded_fixed"
        and omitted.certifies_bound
    ):
        return _preserve_encoded_pin(
            omitted,
            profile_key,
            role_key,
            ceiling,
            floor,
            desired,
        )
    if (
        trusted
        and encoded_pin
        and (
            omitted.classification == "opaque" or omitted.control in {"unverifiable", "prompt_only"}
        )
    ):
        return _decision(
            legal=False,
            role=role_key,
            profile=profile_key,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=(
                "Model pin does not authorize inseparable opaque effort. "
                "An explicit exact fixed or default launch request is required."
            ),
            code="needs_explicit_fixed_request",
        )
    if approved_effort is not None:
        return _reject_or_keep_approved(
            kind,
            model,
            mode,
            approved_effort,
            profile_key,
            role_key,
            ceiling,
            floor,
            desired,
            rating,
            cache,
        )
    return _resolve_automatic(
        kind,
        model,
        mode,
        profile_key,
        role_key,
        ceiling,
        floor,
        desired,
        rating,
        cache,
        omitted,
    )


def assess_candidate(
    candidate: SelectionCandidate,
    *,
    profile: str,
    role: str,
    complexity: str = "ordinary",
    coder_scope: Optional[Sequence[str]] = None,
    routing_only: bool = False,
    read_only_scout: bool = False,
    role_needs_medium: bool = False,
    very_hard: bool = False,
    avoid_family: Optional[str] = None,
    effort_pin: Optional[str] = None,
) -> CandidateAssessment:
    """Apply eligibility before ranking. A worker-list pin skips scope, not effort policy."""
    role_key = normalize_role(role)
    diagnostics: list[PolicyDiagnostic] = []
    scope_applies = role_key in {"coder", "direct"} and not candidate.worker_list_pin
    if scope_applies and not in_coder_scope(candidate.model, coder_scope):
        diagnostics.append(
            _diag(
                role_key,
                candidate,
                "coder_scope_excluded",
                "Model is outside the intersected coder scope. Empty scope matches nothing.",
            )
        )
    tier = _candidate_tier(candidate)
    bounds = tier_bounds(
        profile,
        role_key,
        very_hard=(complexity == "very-hard" or very_hard) and role_key == "coder",
    )
    diagnostics.extend(_tier_diagnostics(candidate, role_key, profile, tier, bounds))
    if effort_pin is not None and not candidate.worker_list_pin and candidate.pinned_effort is None:
        # An effort-only pin constrains the pool. It is not inferred from a manifest.
        if not _supports_exact_effort(candidate, effort_pin):
            diagnostics.append(
                _diag(
                    role_key,
                    candidate,
                    "effort_pin_unsupported",
                    f"Effort-only pin requires exact effort {effort_pin}.",
                )
            )
    effort = None
    if not diagnostics:
        trusted_pin = (candidate.pinned or candidate.worker_list_pin) and is_trusted_pin_source(
            candidate.pin_source
        )
        effort = resolve_effort(
            candidate.kind,
            candidate.model,
            profile=profile,
            role=role_key,
            mode=candidate.mode,
            rating=candidate.rating if isinstance(candidate.rating, ModelRating) else None,
            complexity=complexity,
            routing_only=routing_only,
            read_only_scout=read_only_scout,
            role_needs_medium=role_needs_medium,
            very_hard=very_hard,
            pin_source=candidate.pin_source if trusted_pin else None,
            pinned_effort=candidate.pinned_effort if trusted_pin else None,
            approved_effort=None
            if candidate.pinned_effort and trusted_pin
            else candidate.approved_effort,
            encoded_pin=trusted_pin
            and candidate.pinned_effort is None
            and candidate.approved_effort is None,
        )
        if not effort.legal:
            diagnostics.extend(effort.diagnostics)
    eligible = not diagnostics
    return CandidateAssessment(
        candidate=candidate,
        eligible=eligible,
        effort=effort,
        diagnostics=tuple(diagnostics),
        rank_key=_rank_key(
            candidate,
            role_key,
            profile,
            tier,
            avoid_family,
            eligible,
        ),
    )


def rank_candidates(
    candidates: Sequence[SelectionCandidate],
    *,
    profile: str,
    role: str,
    complexity: str = "ordinary",
    coder_scopes: Sequence[Optional[Sequence[str]]] = (),
    routing_only: bool = False,
    read_only_scout: bool = False,
    role_needs_medium: bool = False,
    very_hard: bool = False,
    avoid_family: Optional[str] = None,
    effort_pin: Optional[str] = None,
) -> RankedSelection:
    """Eligibility first, then stable ranking. No fallback relaxes a hard bound."""
    role_key = normalize_role(role)
    guidance = role_guidance(
        profile,
        role_key,
        complexity=complexity,
        routing_only=routing_only,
        read_only_scout=read_only_scout,
        role_needs_medium=role_needs_medium,
        very_hard=very_hard,
    )
    scope = intersect_coder_scopes(*coder_scopes) if coder_scopes else None
    # A worker-list pin is the pool. It bypasses automatic ranking and scope,
    # and input order is the order. It does not bypass effort legality.
    pool = [item for item in candidates if item.worker_list_pin]
    pinned_pool = bool(pool)
    if not pinned_pool:
        pool = list(candidates)
    assessed = [
        assess_candidate(
            candidate,
            profile=guidance.profile,
            role=role_key,
            complexity=complexity,
            coder_scope=None if pinned_pool else scope,
            routing_only=routing_only,
            read_only_scout=read_only_scout,
            role_needs_medium=role_needs_medium,
            very_hard=very_hard,
            avoid_family=avoid_family,
            effort_pin=None if pinned_pool else effort_pin,
        )
        for candidate in pool
    ]
    eligible = [item for item in assessed if item.eligible]
    if pinned_pool:
        selected = tuple(eligible)
    else:
        selected = tuple(sorted(eligible, key=lambda item: item.rank_key))
    rejected = tuple(item for item in assessed if not item.eligible)
    return RankedSelection(
        profile=guidance.profile,
        role=role_key,
        selected=selected,
        rejected=rejected,
        guidance=guidance,
    )


def _optional_mode(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text == "inherit":
        return None
    return normalize_profile(text)


def _inherited_profile(boundary: str, routing_profile: Optional[str]) -> str:
    if boundary == "standalone" and routing_profile in (None, "", "inherit"):
        return "balanced"
    if routing_profile in (None, "", "inherit"):
        return "balanced"
    return normalize_profile(routing_profile)


def _table_target(
    profile: str,
    role: str,
    *,
    complexity: str,
    routing_only: bool,
    read_only_scout: bool,
    role_needs_medium: bool,
    very_hard: bool,
) -> str:
    simple = complexity == "simple"
    harder = complexity in {"hard", "very-hard"} or very_hard
    if profile == "balanced":
        if role == "coder" or role == "direct":
            return "low" if simple else "medium"
        if role == "reviewer":
            return "low" if read_only_scout else "medium"
        if role == "architect":
            return "medium"
        return "low"
    if profile == "fast":
        if role == "architect" and not routing_only:
            return "medium"
        return "low"
    if profile == "frugal":
        if role == "architect":
            return "medium"
        if role == "reviewer" and role_needs_medium:
            return "medium"
        if role in {"coder", "direct"} and harder:
            return "medium"
        return "low"
    if role == "coder" and very_hard:
        return "max"
    if role == "direct" and harder:
        return "high"
    if role in {"architect", "reviewer"}:
        return "high"
    if role in {"coder", "direct"}:
        return "high" if harder else "medium"
    return "medium"


def _rank_notes(profile: str, role: str) -> str:
    if role == "reviewer":
        return (
            "Prefer cross-family review among eligible choices, then the profile value order. "
            "Stable input order breaks ties."
        )
    if profile == "frugal" and role in {"coder", "direct"}:
        return (
            "No Tier 3. Adequate tier first, registry coder evidence within tier, "
            "then cost and quota."
        )
    if profile == "fast":
        return "Speed first inside the eligible tier window."
    if profile == "quality":
        return (
            "Strongest eligible tier first, then capability. "
            "Cross-family remains a reviewer preference."
        )
    if role == "architect":
        return "Capable value: Tier 2 before Tier 3. Hard Tier 1 rejection where rated."
    if role == "scout":
        return "Fast/value: Tier 1 then Tier 2."
    return "Value order inside the table bounds. Stable input order breaks ties."


def _probe(
    cache: dict[tuple[str, Optional[str]], EffortEvidence],
    kind: str,
    model: str,
    effort: Optional[str],
    mode: str,
) -> EffortEvidence:
    key = (mode, effort)
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        evidence = adapter_effort_evidence(kind, model, effort, mode=mode)
    except CatalogError as err:
        evidence = EffortEvidence(
            kind=str(kind),
            mode=str(mode),
            model=str(model),
            requested_effort=effort,
            classification="opaque",
            control="unverifiable",
            effective_effort=None,
            applied_effort=None,
            launch_legal=False,
            certifies_bound=False,
            recognized_efforts=(),
            emitted_model=None,
            reason=str(err),
            cli_flag_accepted=False,
            proxy_behavior_verified=False,
        )
    cache[key] = evidence
    return evidence


def _decision(
    *,
    legal: bool,
    role: str,
    profile: str,
    evidence: EffortEvidence,
    ceiling: str,
    floor: Optional[str],
    desired: str,
    effective: Optional[str],
    applied: Optional[str],
    certifies: bool,
    preserved_pin: bool,
    above_ceiling: bool,
    reason: str,
    alternatives: tuple[str, ...] = (),
    code: str = "rejected",
) -> EffortDecision:
    diagnostic = PolicyDiagnostic(
        role=role,
        kind=evidence.kind,
        model=evidence.model,
        code=code,
        reason=reason,
        alternatives=alternatives,
    )
    return EffortDecision(
        legal=legal,
        role=role,
        profile=profile,
        kind=evidence.kind,
        model=evidence.model,
        mode=evidence.mode,
        classification=evidence.classification,
        control=evidence.control,
        requested_effort=evidence.requested_effort,
        effective_effort=effective,
        applied_effort=applied if legal else None,
        emitted_model=evidence.emitted_model,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        certifies_bound=certifies,
        preserved_pin=preserved_pin,
        above_ceiling=above_ceiling,
        reason=reason,
        alternatives=alternatives,
        diagnostics=() if legal else (diagnostic,),
        cli_flag_accepted=evidence.cli_flag_accepted,
        proxy_behavior_verified=evidence.proxy_behavior_verified,
    )


def _within(effort: Optional[str], floor: Optional[str], ceiling: str) -> bool:
    if effort not in _EFFORT_RANK:
        return False
    if floor is not None and _EFFORT_RANK[effort] < _EFFORT_RANK[floor]:
        return False
    return _EFFORT_RANK[effort] <= _EFFORT_RANK[ceiling]


def _choice_order(desired: str, floor: Optional[str], ceiling: str) -> tuple[str, ...]:
    window = [effort for effort in EFFORTS if _within(effort, floor, ceiling)]

    def sort_key(effort: str) -> tuple[int, int]:
        delta = _EFFORT_RANK[effort] - _EFFORT_RANK[desired]
        if delta == 0:
            return (0, 0)
        if delta < 0:
            return (1, -delta)
        return (2, delta)

    return tuple(sorted(window, key=sort_key))


def _certified_alternatives(
    kind: str,
    model: str,
    mode: str,
    floor: Optional[str],
    ceiling: str,
    cache: dict[tuple[str, Optional[str]], EffortEvidence],
) -> tuple[str, ...]:
    found: list[str] = []
    for effort in _choice_order("medium" if "medium" in EFFORTS else "low", floor, ceiling):
        evidence = _probe(cache, kind, model, effort, mode)
        if evidence.certifies_bound and evidence.effective_effort == effort:
            found.append(effort)
    return tuple(found)


def _preserve_effort_pin(
    kind: str,
    model: str,
    mode: str,
    pinned_effort: str,
    profile: str,
    role: str,
    ceiling: str,
    floor: Optional[str],
    desired: str,
    cache: dict[tuple[str, Optional[str]], EffortEvidence],
) -> EffortDecision:
    try:
        requested = normalize_effort(pinned_effort)
    except CatalogError as err:
        evidence = _probe(cache, kind, model, None, mode)
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=str(err),
            code="pin_illegal",
        )
    evidence = _probe(cache, kind, model, requested, mode)
    if not evidence.launch_legal:
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=evidence.effective_effort,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=evidence.reason,
            code="pin_illegal",
        )
    effective = evidence.effective_effort or requested
    above = effective in _EFFORT_RANK and _EFFORT_RANK[effective] > _EFFORT_RANK[ceiling]
    reason = "Trusted effort pin preserved without substitution."
    if evidence.cli_flag_accepted:
        reason += (
            " certifies_bound denotes the chosen Pi CLI --thinking routing policy, "
            "not proof of proxy-side effort behavior; proxy-side effort behavior "
            "is not verified."
        )
    return _decision(
        legal=True,
        role=role,
        profile=profile,
        evidence=evidence,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        effective=effective,
        applied=evidence.applied_effort,
        certifies=evidence.certifies_bound or evidence.launch_legal,
        preserved_pin=True,
        above_ceiling=above,
        reason=reason,
        code="preserved_pin",
    )


def _preserve_encoded_pin(
    evidence: EffortEvidence,
    profile: str,
    role: str,
    ceiling: str,
    floor: Optional[str],
    desired: str,
) -> EffortDecision:
    effective = evidence.effective_effort
    above = bool(
        effective and effective in _EFFORT_RANK and _EFFORT_RANK[effective] > _EFFORT_RANK[ceiling]
    )
    return _decision(
        legal=True,
        role=role,
        profile=profile,
        evidence=evidence,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        effective=effective,
        applied=evidence.applied_effort,
        certifies=True,
        preserved_pin=True,
        above_ceiling=above,
        reason="Trusted encoded/fixed pin preserved. The model id is not rewritten.",
        code="preserved_pin",
    )


def _reject_or_keep_approved(
    kind: str,
    model: str,
    mode: str,
    approved_effort: str,
    profile: str,
    role: str,
    ceiling: str,
    floor: Optional[str],
    desired: str,
    rating: Optional[ModelRating],
    cache: dict[tuple[str, Optional[str]], EffortEvidence],
) -> EffortDecision:
    try:
        requested = normalize_effort(approved_effort)
    except CatalogError as err:
        evidence = _probe(cache, kind, model, None, mode)
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=str(err),
            code="launch_illegal",
        )
    evidence = _probe(cache, kind, model, requested, mode)
    effective = evidence.effective_effort
    if not evidence.launch_legal or not evidence.certifies_bound or effective is None:
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=effective,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=evidence.reason,
            code="opaque_unverified" if evidence.classification == "opaque" else "launch_illegal",
        )
    if known_no_reasoning(rating) and requested != "low":
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective="low",
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason="Known no-reasoning model. Refusing to emit an invented effort flag.",
            code="launch_illegal",
        )
    above = _EFFORT_RANK[effective] > _EFFORT_RANK[ceiling]
    if above or (floor is not None and _EFFORT_RANK[effective] < _EFFORT_RANK[floor]):
        alternatives = _certified_alternatives(kind, model, mode, floor, ceiling, cache)
        code = "above_ceiling" if above else "below_floor"
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=effective,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=above,
            reason=(
                f"Approved effort {effective} is outside {floor or 'low'}..{ceiling}. "
                "Not rewritten."
            ),
            alternatives=alternatives,
            code=code,
        )
    return _decision(
        legal=True,
        role=role,
        profile=profile,
        evidence=evidence,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        effective=effective,
        applied=evidence.applied_effort,
        certifies=True,
        preserved_pin=False,
        above_ceiling=False,
        reason=evidence.reason,
        code="approved",
    )


def _resolve_automatic(
    kind: str,
    model: str,
    mode: str,
    profile: str,
    role: str,
    ceiling: str,
    floor: Optional[str],
    desired: str,
    rating: Optional[ModelRating],
    cache: dict[tuple[str, Optional[str]], EffortEvidence],
    omitted: Optional[EffortEvidence] = None,
) -> EffortDecision:
    if omitted is None:
        omitted = _probe(cache, kind, model, None, mode)
    no_reasoning = known_no_reasoning(rating)
    if no_reasoning and omitted.control == "none":
        return _no_reasoning_decision(
            role,
            profile,
            omitted,
            ceiling,
            floor,
            desired,
        )
    if omitted.classification == "opaque" or omitted.control in {"unverifiable", "prompt_only"}:
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=omitted.reason
            or "Opaque or prompt-only effort does not certify a bounded automatic run.",
            code="opaque_unverified",
        )
    if no_reasoning:
        return _no_reasoning_decision(role, profile, omitted, ceiling, floor, desired)
    if omitted.classification == "encoded_fixed" and omitted.certifies_bound:
        effective = omitted.effective_effort
        if not _within(effective, floor, ceiling):
            above = bool(effective and _EFFORT_RANK[effective] > _EFFORT_RANK[ceiling])
            return _decision(
                legal=False,
                role=role,
                profile=profile,
                evidence=omitted,
                ceiling=ceiling,
                floor=floor,
                desired=desired,
                effective=effective,
                applied=None,
                certifies=False,
                preserved_pin=False,
                above_ceiling=above,
                reason=f"Fixed effort {effective} is outside the automatic ceiling or floor.",
                code="above_ceiling" if above else "below_floor",
            )
        return _decision(
            legal=True,
            role=role,
            profile=profile,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=effective,
            applied=omitted.applied_effort,
            certifies=True,
            preserved_pin=False,
            above_ceiling=False,
            reason="Catalog-recognized fixed effort is inside the automatic bounds. Id preserved.",
            code="encoded_fixed",
        )
    if (
        omitted.classification == "verified_default"
        and omitted.certifies_bound
        and _within(omitted.effective_effort, floor, ceiling)
    ):
        return _decision(
            legal=True,
            role=role,
            profile=profile,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=omitted.effective_effort,
            applied=None,
            certifies=True,
            preserved_pin=False,
            above_ceiling=False,
            reason=omitted.reason,
            code="verified_default",
        )
    if omitted.classification != "configurable" and not omitted.certifies_bound:
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=omitted,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=omitted.reason,
            code="opaque_unverified",
        )
    for effort in _choice_order(desired, floor, ceiling):
        evidence = _probe(cache, kind, model, effort, mode)
        if (
            evidence.launch_legal
            and evidence.certifies_bound
            and evidence.effective_effort == effort
            and evidence.model == model
        ):
            return _decision(
                legal=True,
                role=role,
                profile=profile,
                evidence=evidence,
                ceiling=ceiling,
                floor=floor,
                desired=desired,
                effective=effort,
                applied=evidence.applied_effort,
                certifies=True,
                preserved_pin=False,
                above_ceiling=False,
                reason=evidence.reason or f"Explicit legal effort {effort} selected.",
                code="explicit",
            )
    return _decision(
        legal=False,
        role=role,
        profile=profile,
        evidence=omitted,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        effective=None,
        applied=None,
        certifies=False,
        preserved_pin=False,
        above_ceiling=False,
        reason="No launch-legal effort inside the floor and ceiling. Failing closed.",
        alternatives=_certified_alternatives(kind, model, mode, floor, ceiling, cache),
        code="no_legal_effort",
    )


def _no_reasoning_decision(
    role: str,
    profile: str,
    evidence: EffortEvidence,
    ceiling: str,
    floor: Optional[str],
    desired: str,
) -> EffortDecision:
    """Known no-reasoning is low-equivalent. Never invent a flag."""
    if floor is not None and _EFFORT_RANK[floor] > _EFFORT_RANK["low"]:
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective="low",
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=(
                "Known no-reasoning is low-equivalent and misses the role floor. No invented flag."
            ),
            code="below_floor",
        )
    if evidence.control in {"unverifiable", "prompt_only"} or evidence.classification == "opaque":
        return _decision(
            legal=False,
            role=role,
            profile=profile,
            evidence=evidence,
            ceiling=ceiling,
            floor=floor,
            desired=desired,
            effective=None,
            applied=None,
            certifies=False,
            preserved_pin=False,
            above_ceiling=False,
            reason=evidence.reason or "No-reasoning rating does not certify an opaque adapter.",
            code="opaque_unverified",
        )
    return _decision(
        legal=True,
        role=role,
        profile=profile,
        evidence=evidence,
        ceiling=ceiling,
        floor=floor,
        desired=desired,
        effective="low",
        applied=None,
        certifies=True,
        preserved_pin=False,
        above_ceiling=False,
        reason="Known no-reasoning is low-equivalent. No invented flag is emitted.",
        code="no_reasoning",
    )


def _candidate_tier(candidate: SelectionCandidate) -> Optional[int]:
    if candidate.tier is not None:
        return candidate.tier
    if isinstance(candidate.rating, ModelRating):
        return effective_worker_tier(candidate.rating)
    return None


def _tier_diagnostics(
    candidate: SelectionCandidate,
    role: str,
    profile: str,
    tier: Optional[int],
    bounds: TierBounds,
) -> list[PolicyDiagnostic]:
    found: list[PolicyDiagnostic] = []
    if role == "architect" and isinstance(candidate.rating, ModelRating) and tier == 1:
        found.append(
            _diag(
                role,
                candidate,
                "tier1_architect",
                "Rated Tier 1 cannot be an automatic Architect.",
            )
        )
        return found
    if bounds.require_rated and not isinstance(candidate.rating, ModelRating):
        code = "direct_unrated" if role == "direct" else "tier_unproven"
        found.append(
            _diag(
                role,
                candidate,
                code,
                "Role floor requires a rated binding. Missing rating is not a pass.",
            )
        )
        return found
    if tier is None and (bounds.minimum is not None or bounds.maximum is not None):
        if role == "architect" or bounds.require_rated:
            found.append(
                _diag(
                    role,
                    candidate,
                    "tier_unproven",
                    "Tier is unknown. Automatic selection does not guess a tier.",
                )
            )
    if tier is not None and bounds.minimum is not None and tier < bounds.minimum:
        code = "direct_tier_floor" if role == "direct" else "tier_out_of_bounds"
        found.append(
            _diag(
                role,
                candidate,
                code,
                f"Tier {tier} is below the minimum {bounds.minimum}.",
            )
        )
    if tier is not None and bounds.maximum is not None and tier > bounds.maximum:
        found.append(
            _diag(
                role,
                candidate,
                "tier_out_of_bounds",
                f"Tier {tier} is above the profile maximum {bounds.maximum}.",
            )
        )
    if bounds.require_registry_architect:
        if not isinstance(candidate.rating, ModelRating):
            found.append(
                _diag(
                    role,
                    candidate,
                    "registry_unproven",
                    "Frugal Architect requires the registry capability threshold.",
                )
            )
        elif not registry_architect_capable(candidate.rating):
            found.append(
                _diag(
                    role,
                    candidate,
                    "registry_incapable",
                    "Rating is below the frugal Architect registry threshold.",
                )
            )
    return found


def _supports_exact_effort(candidate: SelectionCandidate, effort: str) -> bool:
    try:
        requested = normalize_effort(effort)
    except CatalogError:
        return False
    evidence = adapter_effort_evidence(
        candidate.kind,
        candidate.model,
        requested,
        mode=candidate.mode,
    )
    return bool(
        evidence.launch_legal
        and evidence.certifies_bound
        and evidence.effective_effort == requested
    )


def _diag(role: str, candidate: SelectionCandidate, code: str, reason: str) -> PolicyDiagnostic:
    return PolicyDiagnostic(role, candidate.kind, candidate.model, code, reason)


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


def _rank_key(
    candidate: SelectionCandidate,
    role: str,
    profile: str,
    tier: Optional[int],
    avoid_family: Optional[str],
    eligible: bool,
) -> tuple[Any, ...]:
    profile_key = normalize_profile(profile)
    family = candidate.family
    if family is None and isinstance(candidate.rating, ModelRating):
        family = candidate.rating.family
    cross = 0
    if role == "reviewer" and avoid_family and family and family != avoid_family:
        cross = -1
    tier_value = tier if tier is not None else 9
    cost = candidate.cost if candidate.cost is not None else 10**12
    speed = -(candidate.speed or -1)
    quota = -(candidate.quota_remaining or -1)
    evidence = 1
    if role in {"coder", "direct"} and isinstance(candidate.rating, ModelRating):
        evidence = 0 if registry_coder_evidence(candidate.rating) else 1
    capability = 0
    value = 0.0
    if isinstance(candidate.rating, ModelRating):
        capability = -(
            candidate.rating.intelligence + candidate.rating.coding + candidate.rating.agentic
        )
        # Same intra-tier value order the worker pool uses, so balanced and frugal
        # never fall back to alphabetical model ids on a cost tie.
        value = -worker_mode_rank_score(candidate.rating, profile_key)
    if profile_key == "fast":
        body: tuple[Any, ...] = (speed, tier_value, cost)
    elif profile_key == "frugal":
        body = (tier_value, evidence if role in {"coder", "direct"} else 0, cost, quota)
    elif profile_key == "quality":
        body = (-tier_value, capability, cost)
    elif role == "architect":
        body = (0 if tier_value == 2 else 1, value, cost)
    elif role == "scout":
        body = (tier_value, speed, cost)
    elif role in {"coder", "direct"}:
        body = (0 if tier_value == 2 else 1, value, cost)
    else:
        body = (0 if tier_value == 2 else 1, value, cost)
    # Worker-list pins stay visible but do not outrank eligible automatic choices
    # unless every automatic choice failed. Eligibility already bypassed scope.
    pin_last = 1 if candidate.worker_list_pin else 0
    return (0 if eligible else 1, pin_last, cross, *body, candidate.kind, candidate.model)


def binding_view(decision: EffortDecision) -> Mapping[str, Any]:
    """Integration view: exact requested id plus applied effort. No slug rewrite."""
    return {
        "kind": decision.kind,
        "model": decision.model,
        "mode": decision.mode,
        "applied_effort": decision.applied_effort,
        "effective_effort": decision.effective_effort,
        "emitted_model": decision.emitted_model,
        "legal": decision.legal,
        "preserved_pin": decision.preserved_pin,
    }
