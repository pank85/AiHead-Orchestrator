"""Shared pure setup state validation and building for both TUI and Web Cockpit."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from pydantic import ValidationError

from herdr_master.core.catalog import (
    _allowed_efforts,
    describe_herdr_agent,
    ensure_herdr_routable,
    get_harness,
    native_binding_error,
    supported_harnesses,
)
from herdr_master.core.config import (
    CouncilConfig,
    ErgoConfig,
    HerdrMasterConfig,
    STTConfig,
    squad_to_project_config,
)
from herdr_master.core.model_ratings import (
    BillingTier,
    ModelRating,
    derive_worker_tier,
    detect_model_family,
    infer_supported_efforts,
)
from herdr_master.core.models import EffortLevel, HarnessBinding, Squad
from herdr_master.pipeline.squad import validate_squad

ENCODED_EFFORT_SUFFIXES: Tuple[str, ...] = ("-low", "-medium", "-high", "-max", "-xhigh")

WORKER_TIER_LABELS: Dict[int, str] = {
    1: "T1 Cheap/Fast",
    2: "T2 Everyday",
    3: "T3 Frontier",
}


class SetupValidationError(ValueError):
    """Validation failure with optional per-field error map for UI feedback."""

    def __init__(self, message: str, *, field_errors: Optional[Dict[str, str]] = None) -> None:
        super().__init__(message)
        self.field_errors: Dict[str, str] = dict(field_errors or {})


def effort_enum(value: Optional[str]) -> Optional[EffortLevel]:
    return EffortLevel(value) if value else None


def effort_str(binding: HarnessBinding) -> Optional[str]:
    return binding.effort.value if binding.effort else None


def herdr_effort_separate(kind: str, model: str) -> bool:
    """Whether Herdr mode has a separate Effort selector for this binding.

    ``agy`` slugs such as ``gemini-3.8-flash-high`` or ``claude-opus-5-5-medium``
    already encode the tier. An empty allowed-effort list means the same thing:
    there is nothing to pick, so the row would only restate the slug.
    """
    if kind != "agy":
        return True
    allowed = _allowed_efforts(kind, model or "", mode="herdr")
    if not allowed:
        return False
    slug = (model or "").strip().lower()
    return not slug.endswith(ENCODED_EFFORT_SUFFIXES)


def clear_redundant_herdr_efforts(
    bindings: Sequence[HarnessBinding],
    worker_pool: Sequence[HarnessBinding],
) -> None:
    """Drop effort that an agy Herdr slug already encodes; keep worker efforts unset."""
    for binding in bindings:
        if not herdr_effort_separate(binding.kind.value, binding.model):
            binding.effort = None
    for worker in worker_pool:
        worker.effort = None


def build_worker_tier_rating(
    existing: Optional[ModelRating],
    harness: str,
    model_id: str,
    value: Any,
    *,
    billing_tier: BillingTier = "api",
    mode: str = "herdr",
) -> Tuple[ModelRating, str]:
    """Compute an updated ModelRating for a worker-tier change ('auto' | 1 | 2 | 3)."""
    if value == "auto":
        if existing is None:
            raise ValueError("No rating stored yet; evaluate or choose tier 1/2/3.")
        recomputed = derive_worker_tier(existing, model_id=model_id)
        updated = existing.model_copy(
            update={"worker_tier": recomputed, "worker_tier_override": False}
        )
        return updated, f"Auto ({WORKER_TIER_LABELS[recomputed]})"

    if value not in (1, 2, 3):
        raise ValueError(f"Invalid worker tier {value!r}.")

    if existing is not None:
        updated = existing.model_copy(update={"worker_tier": value, "worker_tier_override": True})
    else:
        eff_mode = mode if mode in ("herdr", "native") else "herdr"
        updated = ModelRating(
            intelligence=75,
            coding=75,
            agentic=75,
            speed=75,
            cost_efficiency=75,
            context_handling=75,
            family=detect_model_family(harness, model_id),
            billing_tier=billing_tier,
            worker_tier=value,
            worker_tier_override=True,
            supported_efforts=infer_supported_efforts(harness, model_id, mode=eff_mode),
            notes="Manual worker tier",
            source="manual_tier",
            confidence="low",
            manual_override=False,
        )
    return updated, WORKER_TIER_LABELS[value]


def validate_and_build_setup_config(
    *,
    cfg: HerdrMasterConfig,
    squad: Squad,
    ergo_custom_coordinator: bool,
    ergo_coordinator: HarnessBinding,
    ergo_worker_mode: str,
    master_custom_coordinator: bool,
    master_coordinator: HarnessBinding,
    reconcile_orchestration_fn: Optional[Callable[[HerdrMasterConfig], None]] = None,
) -> Tuple[HerdrMasterConfig, Squad]:
    """Validate all setup sections and return a validated ``(cfg, squad)`` pair.

    Raises ``SetupValidationError`` (a ``ValueError`` subclass) with optional
    ``field_errors`` mapping field keys to human-readable messages.
    """
    from herdr_master.pipeline.launcher import resolve_coordinator_binding

    out_cfg = cfg.model_copy(deep=True)
    out_squad = squad.model_copy(deep=True)
    ergo_coord = ergo_coordinator.model_copy(deep=True)
    master_coord = master_coordinator.model_copy(deep=True)

    clear_redundant_herdr_efforts(
        [
            out_cfg.ai_head.binding,
            out_cfg.delegation,
            out_squad.scout,
            out_squad.architect,
            out_squad.reviewer,
            ergo_coord,
            master_coord,
            out_cfg.council.coordinator,
            out_cfg.council.scout,
            *out_cfg.council.members,
        ],
        out_squad.worker_pool,
    )

    # 1. AiHead & Delegation
    ah_bind = out_cfg.ai_head.binding
    if not get_harness(ah_bind.kind.value).supports_herdr or not ah_bind.model.strip():
        raise SetupValidationError(
            "AiHead requires a valid Herdr harness and model.",
            field_errors={"aihead.binding": "Select a valid Herdr harness and model."},
        )
    try:
        resolve_coordinator_binding(ah_bind.kind, ah_bind.model, ah_bind.effort)
        describe_herdr_agent(
            ah_bind.kind.value,
            ah_bind.model,
            effort_str(ah_bind),
            "master",
        )
    except ValueError as exc:
        raise SetupValidationError(str(exc), field_errors={"aihead.binding": str(exc)}) from exc

    del_bind = out_cfg.delegation
    if not get_harness(del_bind.kind.value).supports_herdr:
        raise SetupValidationError(
            f"Delegation harness '{del_bind.kind.value}' does not support Herdr mode.",
            field_errors={"delegation.kind": "Select a supported Herdr harness."},
        )
    if del_bind.model.strip():
        try:
            ensure_herdr_routable(
                del_bind.kind.value,
                del_bind.model,
                effort_str(del_bind),
                role="delegation",
                require_effort=False,
            )
        except ValueError as exc:
            raise SetupValidationError(
                str(exc), field_errors={"delegation.model": str(exc)}
            ) from exc

    # 2. Ergo & Worker Pool
    errors = validate_squad(out_squad)
    if errors:
        msg = " ".join(errors)
        raise SetupValidationError(msg, field_errors={"ergo.squad": msg})
    for role in ("scout", "architect", "reviewer"):
        binding = getattr(out_squad, role)
        try:
            ensure_herdr_routable(
                binding.kind.value,
                binding.model,
                effort_str(binding),
                role=role,
                require_effort=True,
            )
        except ValueError as exc:
            raise SetupValidationError(str(exc), field_errors={f"ergo.{role}": str(exc)}) from exc
    for worker in out_squad.worker_pool:
        if worker.enabled:
            ensure_herdr_routable(
                worker.kind.value,
                worker.model,
                None,
                role=worker.label or "worker",
                require_effort=False,
            )
    if ergo_custom_coordinator:
        try:
            kind, model, effort = resolve_coordinator_binding(
                ergo_coord.kind,
                ergo_coord.model,
                ergo_coord.effort,
            )
            describe_herdr_agent(kind.value, model, effort.value if effort else None, "master")
        except ValueError as exc:
            raise SetupValidationError(
                str(exc), field_errors={"ergo.coordinator": str(exc)}
            ) from exc
        out_cfg.ergo = ErgoConfig(
            coordinator=HarnessBinding(
                kind=kind, model=model, effort=effort, label="ergo-coordinator"
            ),
            worker_mode=ergo_worker_mode,
        )
    elif ergo_worker_mode != "inherit":
        out_cfg.ergo = ErgoConfig(coordinator=None, worker_mode=ergo_worker_mode)
    else:
        out_cfg.ergo = None

    # 3. Orchestration
    orch = out_cfg.orchestration
    orch.sync_harness_to_active()
    if reconcile_orchestration_fn is not None:
        reconcile_orchestration_fn(out_cfg)
    host = orch.harness.value
    if host not in supported_harnesses(mode="native"):
        msg = f"Orchestration harness '{host}' does not support native mode."
        raise SetupValidationError(msg, field_errors={"orchestration.harness": msg})
    orch.default_harness = orch.harness
    is_agy_swarm = host == "agy" and orch.agy_mode == "swarm"
    for role in ("scout", "architect", "reviewer"):
        model_val = getattr(orch, f"{role}_model") or ""
        if not model_val or any(
            model_val.startswith(f"{k}:") for k in supported_harnesses(mode="herdr")
        ):
            msg = (
                f"Orchestration {role} model {model_val!r} "
                f"must be a native model ID for {host}."
            )
            raise SetupValidationError(msg, field_errors={f"orchestration.{role}": msg})
        if is_agy_swarm:
            try:
                describe_herdr_agent(host, model_val, getattr(orch, f"{role}_effort"), "master")
            except ValueError as exc:
                raise SetupValidationError(
                    str(exc), field_errors={f"orchestration.{role}": str(exc)}
                ) from exc
        else:
            problem = native_binding_error(host, model_val, role=role, native_harness=host)
            if problem:
                raise SetupValidationError(
                    problem, field_errors={f"orchestration.{role}": problem}
                )
    orch.worker_models = []
    orch.sync_active_to_harnesses()

    # 4. Council
    for label, b in (
        ("coordinator", out_cfg.council.coordinator),
        ("scout", out_cfg.council.scout),
    ):
        if not get_harness(b.kind.value).supports_herdr or not b.model.strip():
            msg = f"Council {label} requires a valid Herdr harness and model."
            raise SetupValidationError(msg, field_errors={f"council.{label}": msg})
        try:
            describe_herdr_agent(b.kind.value, b.model, effort_str(b), "master")
        except ValueError as exc:
            raise SetupValidationError(
                str(exc), field_errors={f"council.{label}": str(exc)}
            ) from exc
    for idx, member in enumerate(out_cfg.council.members):
        if not get_harness(member.kind.value).supports_herdr or not member.model.strip():
            msg = f"Council member '{member.label}' requires a valid Herdr harness and model."
            raise SetupValidationError(msg, field_errors={f"council.members.{idx}": msg})
        try:
            describe_herdr_agent(member.kind.value, member.model, effort_str(member), "master")
        except ValueError as exc:
            raise SetupValidationError(
                str(exc), field_errors={f"council.members.{idx}": str(exc)}
            ) from exc
    try:
        CouncilConfig.model_validate(out_cfg.council.model_dump())
    except ValueError as exc:
        raise SetupValidationError(str(exc), field_errors={"council.members": str(exc)}) from exc

    # 5. Herdr-Master
    if master_custom_coordinator:
        try:
            kind, model, effort = resolve_coordinator_binding(
                master_coord.kind,
                master_coord.model,
                master_coord.effort,
            )
            describe_herdr_agent(kind.value, model, effort.value if effort else None, "master")
        except ValueError as exc:
            raise SetupValidationError(
                str(exc), field_errors={"herdr_master.coordinator": str(exc)}
            ) from exc
        out_cfg.master_coordinator = HarnessBinding(kind=kind, model=model, effort=effort)
    else:
        out_cfg.master_coordinator = None

    # 6. Speech-to-Text (preserve sparse field set and extra keys)
    stt_explicit = set(out_cfg.stt.model_fields_set) | set((out_cfg.stt.model_extra or {}).keys())
    if stt_explicit:
        stt_raw = {k: v for k, v in out_cfg.stt.model_dump().items() if k in stt_explicit}
        try:
            STTConfig.model_validate(stt_raw)
        except ValidationError as exc:
            field_errors: Dict[str, str] = {}
            for err in exc.errors():
                loc = err.get("loc") or ()
                key = f"stt.{loc[0]}" if loc else "stt"
                field_errors[key] = str(err.get("msg") or "Invalid STT configuration.")
            first_msg = next(iter(field_errors.values()), str(exc))
            raise SetupValidationError(first_msg, field_errors=field_errors) from exc
        except ValueError as exc:
            raise SetupValidationError(str(exc), field_errors={"stt": str(exc)}) from exc

    # Merge squad role bindings into cfg; omit static [models.worker_pool].
    out_cfg = squad_to_project_config(out_squad, existing_config=out_cfg, include_worker_pool=False)

    dumped = out_cfg.model_dump()
    if stt_explicit:
        dumped["stt"] = {k: v for k, v in dumped["stt"].items() if k in stt_explicit}
    else:
        dumped.pop("stt", None)
    validated_cfg = type(out_cfg).model_validate(dumped)
    return validated_cfg, out_squad
