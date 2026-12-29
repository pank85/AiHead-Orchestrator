"""Fail-closed contracts for controlled worker dispatch.

This is an application-level cooperative boundary, not a sandbox. Option 1
enforces tiers only on the controlled dispatch path; direct agent launches are
not intercepted. A caller with independent shell or tool access can launch agents
outside this boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_serializer,
)

from herdr_master.core.available_models import (
    enabled_model_ids,
    resolve_effective_coder_scope,
    selected_base_allowlist,
)
from herdr_master.core.catalog import (
    CORE_BYPASS_FLAGS,
    CatalogError,
    describe_core_agent,
    ensure_herdr_routable,
)
from herdr_master.core.config import load_effective_models_state
from herdr_master.core.model_ratings import effective_worker_tier, lookup_rating

if TYPE_CHECKING:
    from herdr_master.pipeline.ergo_core_transport import CoreRpcPin


class WorkerDispatchError(RuntimeError):
    """Structured dispatch rejection; never implies a worker was started."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("schema_version", "classifier_version", mode="before", check_fields=False)
    @classmethod
    def _strict_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("version must be an integer")
        return value


class Difficulty(_Strict):
    cross_system_invariant: StrictBool
    security_or_data_loss: StrictBool
    novel_algorithm_or_ambiguous_architecture: StrictBool
    multiple_concurrent_state_boundaries: StrictBool


def classify_difficulty(facts: Difficulty | dict) -> bool:
    """Return very-hard from all four declared, independently reviewed facts."""
    try:
        facts = Difficulty.model_validate(facts)
    except ValidationError as exc:
        raise WorkerDispatchError("invalid_difficulty", str(exc)) from exc
    return (
        facts.security_or_data_loss
        or sum(
            (
                facts.cross_system_invariant,
                facts.novel_algorithm_or_ambiguous_architecture,
                facts.multiple_concurrent_state_boundaries,
            )
        )
        >= 2
    )


class WorkerTask(_Strict):
    id: StrictStr = Field(min_length=1)
    scope: StrictStr = Field(min_length=1)
    prompt: StrictStr = Field(min_length=1)
    kind: StrictStr = Field(min_length=1)
    model: StrictStr = Field(min_length=1)
    effort: StrictStr | None
    difficulty: Difficulty
    attempt: StrictInt = Field(ge=1)


class WorkerManifest(_Strict):
    schema_version: Literal[1]
    classifier_version: Literal[1]
    run_id: StrictStr = Field(min_length=1)
    workspace_id: StrictStr = Field(min_length=1)
    worktree: StrictStr = Field(min_length=1)
    mode: Literal["herdr", "native"]
    worker_mode: Literal["balanced", "quality", "fast", "frugal"] = "balanced"
    native_host: StrictStr | None
    parent_pane_id: StrictStr = Field(min_length=1)
    session: StrictStr = Field(min_length=1)
    socket_path: StrictStr = Field(min_length=1)
    snapshot_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    run_policy_path: StrictStr = Field(min_length=1)
    run_policy_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    frozen_content_digest: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    tasks: list[WorkerTask] = Field(min_length=1)

    @model_serializer(mode="wrap")
    def _omit_unbound_frozen_digest(self, handler):
        data = handler(self)
        if data.get("frozen_content_digest") is None:
            data.pop("frozen_content_digest", None)
        return data


class WorkerRoute(_Strict):
    kind: StrictStr = Field(min_length=1)
    model: StrictStr = Field(min_length=1)
    enabled: StrictBool


class WorkerRunPolicy(_Strict):
    schema_version: Literal[1]
    run_id: StrictStr = Field(min_length=1)
    worktree: StrictStr = Field(min_length=1)
    mode: Literal["herdr", "native"]
    native_host: StrictStr | None
    run_squad_path: StrictStr | None
    workers_override: StrictStr | None
    override_provenance: Literal["explicit", "none"]
    worker_pool: list[WorkerRoute]
    frozen_content: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _omit_unbound_frozen_content(self, handler):
        data = handler(self)
        if data.get("frozen_content") is None:
            data.pop("frozen_content", None)
        return data


class WorkerApproval(_Strict):
    schema_version: Literal[1]
    approver_type: Literal["human", "aihead"]
    approver: StrictStr = Field(min_length=1)
    manifest_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


_CORE_RUN_ID = r"^[0-9a-f]{32}$"
_LAUNCH_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")


class CoreEndpointRecord(_Strict):
    """Exact Core socket identity. This is not a Herdr session or tab."""

    socket_path: StrictStr = Field(min_length=1)
    identity: StrictStr = Field(min_length=1)
    session: StrictStr | None = None
    dev: int = Field(ge=0)
    ino: int = Field(ge=0)
    generation: int = Field(ge=0)

    @field_validator("socket_path")
    @classmethod
    def _absolute_socket(cls, value: str) -> str:
        if not Path(value).is_absolute() or value != value.strip():
            raise ValueError("Core socket path must be absolute and unpadded.")
        return value

    @field_validator("identity", "session")
    @classmethod
    def _no_whitespace(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ch.isspace() for ch in value)):
            raise ValueError("Core identity fields must be nonblank and contain no whitespace.")
        return value


class CoreWorkerTask(WorkerTask):
    """Approved task plus the exact launch fingerprint that was approved."""

    launch_fingerprint: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class CoreWorkerManifest(_Strict):
    schema_version: Literal[2]
    classifier_version: Literal[1]
    run_id: StrictStr = Field(pattern=_CORE_RUN_ID)
    worktree: StrictStr = Field(min_length=1)
    run_dir: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    mode: Literal["core"]
    worker_mode: Literal["balanced", "quality", "fast", "frugal"] = "balanced"
    parent_terminal_id: StrictStr = Field(min_length=1)
    parent_generation: StrictStr = Field(min_length=1)
    endpoint: CoreEndpointRecord
    snapshot_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    run_policy_path: StrictStr = Field(min_length=1)
    run_policy_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    tasks: list[CoreWorkerTask] = Field(min_length=1)


class CoreWorkerRunPolicy(_Strict):
    schema_version: Literal[2]
    run_id: StrictStr = Field(pattern=_CORE_RUN_ID)
    worktree: StrictStr = Field(min_length=1)
    run_dir: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    mode: Literal["core"]
    parent_terminal_id: StrictStr = Field(min_length=1)
    parent_generation: StrictStr = Field(min_length=1)
    endpoint: CoreEndpointRecord
    run_squad_path: StrictStr | None
    workers_override: StrictStr | None
    override_provenance: Literal["explicit", "none"]
    worker_pool: list[WorkerRoute]
    frozen_content: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _omit_unbound_frozen_content(self, handler):
        data = handler(self)
        if data.get("frozen_content") is None:
            data.pop("frozen_content", None)
        return data


class CoreWorkerApproval(_Strict):
    schema_version: Literal[2]
    approver_type: Literal["human"]
    approver: StrictStr = Field(min_length=1)
    manifest_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: StrictStr = Field(pattern=_CORE_RUN_ID)


def canonical_digest(value: object) -> str:
    """SHA256 of UTF-8 canonical JSON (sorted keys, no whitespace)."""
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def policy_snapshot(worktree: Path) -> dict[str, object]:
    """Resolve current inherited model policy; hash this for manifest approval."""
    state = load_effective_models_state(worktree)
    return {
        "available": state.available.model_dump(mode="json") if state.available else None,
        "harnesses": dict(state.harnesses),
        "ratings": {
            h: {m: r.model_dump(mode="json") for m, r in models.items()}
            for h, models in state.ratings.items()
        },
    }


POOL_REPRESENTATION = "canonical_frozen_worker_pool"
_AGY_TIER_IDS = frozenset({"flash", "flash_lite", "pro"})


def canonical_frozen_worker_pool(content: object) -> list[dict[str, Any]]:
    """Return the frozen worker_pool D/E hash. A route dump is not this list."""
    squad = content.get("squad") if isinstance(content, dict) else None
    pool = squad.get("worker_pool") if isinstance(squad, dict) else None
    if not isinstance(pool, list) or not pool:
        raise WorkerDispatchError(
            "unverified_context",
            "Canonical frozen worker pool is missing. Not re-picked.",
        )
    rows: list[dict[str, Any]] = []
    for row in pool:
        if not isinstance(row, dict) or any(key not in row for key in ("kind", "model", "enabled")):
            raise WorkerDispatchError(
                "unverified_context",
                "Canonical worker pool row is incomplete. Not re-picked.",
            )
        rows.append(row)
    return rows


def _routes_from_canonical_pool(pool: list[dict[str, Any]]) -> list[WorkerRoute]:
    return [
        WorkerRoute(kind=str(row["kind"]), model=str(row["model"]), enabled=bool(row["enabled"]))
        for row in pool
    ]


def _trusted_pin_label(label: object) -> str | None:
    if not isinstance(label, str) or not label:
        return None
    from herdr_master.core.selection_policy import NON_PIN_AUTHORITIES, is_trusted_pin_source

    if not is_trusted_pin_source(label) or label in NON_PIN_AUTHORITIES:
        return None
    return label


def pins_from_frozen_content(
    content: dict[str, Any],
    *,
    kind: str,
    model: str,
    workers_override: str | None,
    mode: str,
    native_host: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Saved labels are not pin authority. Always returns no pin.

    Kept so older callers cannot turn ``pin_provenance``, ``effort_pins``, or a
    stored ``workers_override`` into a CLI or project pin. Live evidence is
    ``assignment_pins_from_live_boundary``.
    """
    del content, kind, model, workers_override, mode, native_host
    return None, None, None


def assignment_pins_from_live_boundary(
    boundary: object | None,
    content: dict[str, Any] | None,
    *,
    kind: str,
    model: str,
) -> dict[str, Any]:
    """Pin exceptions only from a live operator boundary matching the bound digest.

    ``boundary is None`` means this process did not read operator or config input.
    An approval digest, a saved label, and ``workers_override`` are not substitutes.
    """
    empty = {
        "worker_list_pin": None,
        "encoded_fixed": False,
        "explicit_effort": None,
        "effort_source": None,
        "available": False,
    }
    if boundary is None:
        return empty
    if not isinstance(content, dict):
        raise WorkerDispatchError(
            "pin_untrusted",
            "A live pin requires digest-bound frozen content. A saved label is not a pin.",
        )
    expected = content.get("operator_boundary_digest")
    if not isinstance(expected, str) or len(expected) != 64:
        raise WorkerDispatchError(
            "pin_untrusted",
            "Live pin evidence requires operator_boundary_digest. A saved label is not a pin.",
        )
    from herdr_master.pipeline.squad import assignment_pin_evidence, consume_operator_boundary

    try:
        live = consume_operator_boundary(boundary, expected_digest=expected)
        evidence = assignment_pin_evidence(live, kind=kind, model=model)
    except CatalogError as exc:
        raise WorkerDispatchError("pin_untrusted", f"{exc} Not re-picked.") from exc
    return {
        "worker_list_pin": evidence.get("worker_list_pin"),
        "encoded_fixed": bool(evidence.get("encoded_fixed")),
        "explicit_effort": evidence.get("explicit_effort"),
        "effort_source": evidence.get("effort_source"),
        "available": True,
    }


def replay_verified_frozen(content: dict[str, Any], *, artifact_verified: bool):
    """Replay canonical content only after the caller verified the bound artifact."""
    if not artifact_verified:
        raise WorkerDispatchError(
            "approval_required",
            "Refusing to replay frozen content before the approved digest matches. "
            "A public file label is not approval.",
        )
    from herdr_master.pipeline.squad import replay_trusted_frozen

    try:
        return replay_trusted_frozen(content)
    except CatalogError as exc:
        raise WorkerDispatchError("unverified_context", f"{exc} Not re-picked.") from exc


def agy_swarm_descriptor(
    kind: str, model: str, effort: str | None, *, role: str = "coder"
) -> dict[str, object]:
    """Skill swarm payload. Never an invoke_subagent substitution."""
    if kind != "agy":
        raise WorkerDispatchError(
            "adapter_unverifiable",
            "Frozen agy mode is swarm, but the worker kind is not agy. "
            "The registered native adapter only exposes invoke_subagent. "
            "Refusing to substitute a subagent descriptor.",
        )
    if model in _AGY_TIER_IDS:
        raise WorkerDispatchError(
            "adapter_unverifiable",
            "agy swarm requires an exact model id for swarm(action='add'). "
            "The registered native adapter cannot express swarm and only accepts tier IDs "
            "for invoke_subagent. Refusing to substitute a subagent descriptor.",
        )
    return {
        "schema": "agy_swarm",
        "tool": "swarm",
        "action": "add",
        "model": model,
        "model_param": "model",
        "workspace": "share" if role == "coder" else "inherit",
        "prompt_param": "brief",
        "effort": effort,
        "kind": kind,
        "role": role,
        "agy_mode": "swarm",
        "interception": False,
        "adapter_registered": False,
    }


def _require_canonical_frozen_shape(content: dict[str, Any]) -> None:
    """Reject incomplete frozen JSON. Shape checks do not approve or replay it."""
    from herdr_master.pipeline.squad import FROZEN_REPLAY_SCHEMA

    if content.get("frozen_schema") != FROZEN_REPLAY_SCHEMA:
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen content is not canonical frozen content. A file label is not approval.",
        )
    if content.get("mode") not in {"herdr", "native", "core"}:
        raise WorkerDispatchError(
            "unverified_context", "Frozen content mode is missing. Not re-picked."
        )
    if not isinstance(content.get("pin_provenance"), dict) or not isinstance(
        content.get("effort_pins"), dict
    ):
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen pin provenance is missing. A reloaded file label is not a pin.",
        )
    policy = content.get("policy")
    if not isinstance(policy, dict) or policy.get("agy_mode") != content.get("agy_mode"):
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen policy evidence or agy mode is incomplete. Not re-picked.",
        )
    if "worker_mode" not in content or "effort_pins" not in content:
        raise WorkerDispatchError(
            "unverified_context", "Frozen profile or effort provenance is missing. Not re-picked."
        )
    canonical_frozen_worker_pool(content)


def embed_untrusted_frozen_content(content: object) -> dict[str, Any]:
    """Store caller JSON for later approval. This call does not trust or replay it."""
    try:
        encoded = json.dumps(
            content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        parsed = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise WorkerDispatchError(
            "unverified_context", "Frozen content must be canonical JSON. Not re-picked."
        ) from exc
    if not isinstance(parsed, dict):
        raise WorkerDispatchError(
            "unverified_context", "Frozen content must be an object. A file label is not content."
        )
    _require_canonical_frozen_shape(parsed)
    return parsed


def _create_native_policy_from_frozen(
    *,
    run_id: str,
    worktree: Path,
    native_host: str | None,
    run_squad_path: Path | None,
    workers_override: str | None,
    frozen_content: object,
) -> WorkerRunPolicy:
    """Embed caller JSON in the run policy. This does not replay or approve it."""
    content = embed_untrusted_frozen_content(frozen_content)
    from herdr_master.pipeline.squad import validated_frozen_eligibility

    validated_frozen_eligibility(content)
    if content.get("mode") != "native":
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen content mode is not native. Not re-picked.",
        )
    host = content.get("native_harness") or None
    if native_host and host and native_host != host:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen native host differs from the requested host. Not re-picked.",
        )
    worktree = Path(worktree).resolve(strict=True)
    squad_path = Path(run_squad_path).resolve(strict=True) if run_squad_path is not None else None
    return WorkerRunPolicy(
        schema_version=1,
        run_id=run_id,
        worktree=str(worktree),
        mode="native",
        native_host=native_host or host,
        run_squad_path=str(squad_path) if squad_path else None,
        workers_override=workers_override,
        override_provenance="explicit" if workers_override is not None else "none",
        worker_pool=_routes_from_canonical_pool(canonical_frozen_worker_pool(content)),
        frozen_content=content,
    )


def create_run_policy(
    *,
    run_id: str,
    worktree: Path,
    mode: str,
    native_host: str | None,
    run_squad_path: Path | None,
    workers_override: str | None,
    run_dir: Path | None = None,
    branch: str | None = None,
    parent_terminal_id: str | None = None,
    parent_generation: str | None = None,
    endpoint_socket: str | None = None,
    endpoint_identity: str | None = None,
    endpoint_session: str | None = None,
    endpoint_dev: int | None = None,
    endpoint_ino: int | None = None,
    endpoint_generation: int | None = None,
    frozen_content: object | None = None,
) -> WorkerRunPolicy | CoreWorkerRunPolicy:
    """Resolve run inputs exactly as squad creation does, without guessing overrides.

    Public ``--run-squad`` stays untrusted. Passing ``frozen_content`` only embeds
    it for a later approval; it does not call ``replay_trusted_frozen``.
    """
    if frozen_content is None:
        raise WorkerDispatchError(
            "unverified_context",
            "Run policy requires digest-bound frozen content. "
            "A public --run-squad path is not approval and is not replayed.",
        )
    if mode == "native" and frozen_content is not None:
        return _create_native_policy_from_frozen(
            run_id=run_id,
            worktree=worktree,
            native_host=native_host,
            run_squad_path=run_squad_path,
            workers_override=workers_override,
            frozen_content=frozen_content,
        )
    if mode == "core":
        return _create_core_run_policy(
            run_id=run_id,
            worktree=worktree,
            native_host=native_host,
            run_squad_path=run_squad_path,
            workers_override=workers_override,
            run_dir=run_dir,
            branch=branch,
            parent_terminal_id=parent_terminal_id,
            parent_generation=parent_generation,
            endpoint_socket=endpoint_socket,
            endpoint_identity=endpoint_identity,
            endpoint_session=endpoint_session,
            endpoint_dev=endpoint_dev,
            endpoint_ino=endpoint_ino,
            endpoint_generation=endpoint_generation,
            frozen_content=frozen_content,
        )
    content = embed_untrusted_frozen_content(frozen_content)
    if (
        mode != "herdr"
        or content.get("mode") != mode
        or (content.get("native_harness") or None) != native_host
    ):
        raise WorkerDispatchError(
            "policy_drift", "Frozen mode or host differs from requested context."
        )
    from herdr_master.pipeline.squad import validated_frozen_eligibility

    validated_frozen_eligibility(content)
    worktree = Path(worktree).resolve(strict=True)
    squad_path = Path(run_squad_path).resolve(strict=True) if run_squad_path is not None else None
    return WorkerRunPolicy(
        schema_version=1,
        run_id=run_id,
        worktree=str(worktree),
        mode=mode,
        native_host=native_host,
        run_squad_path=str(squad_path) if squad_path else None,
        workers_override=workers_override,
        override_provenance="explicit" if workers_override is not None else "none",
        worker_pool=_routes_from_canonical_pool(canonical_frozen_worker_pool(content)),
        frozen_content=content,
    )


def validate_run_policy(manifest: WorkerManifest, run_policy: WorkerRunPolicy) -> None:
    """Check frozen run identity, pool and explicit override provenance."""
    if not Path(manifest.run_policy_path).is_absolute():
        raise WorkerDispatchError("run_policy_unbound", "Run policy path must be absolute.")
    if (
        run_policy.run_id != manifest.run_id
        or canonical_digest(run_policy.model_dump(mode="json")) != manifest.run_policy_digest
    ):
        raise WorkerDispatchError("run_policy_unbound", "Run policy digest or run ID differs.")
    if (
        run_policy.worktree != manifest.worktree
        or run_policy.mode != manifest.mode
        or run_policy.native_host != manifest.native_host
    ):
        raise WorkerDispatchError("run_policy_unbound", "Run policy context differs from manifest.")
    routes = [(r.kind, r.model) for r in run_policy.worker_pool]
    if not routes or len(set(routes)) != len(routes):
        raise WorkerDispatchError("run_policy_unbound", "Run pool must be nonempty and unique.")
    if any(k != k.strip().lower() or m != m.strip() or not k or not m for k, m in routes):
        raise WorkerDispatchError("run_policy_unbound", "Run pool contains non-normalized routes.")
    if run_policy.override_provenance == "none":
        if run_policy.workers_override is not None:
            raise WorkerDispatchError("run_policy_unbound", "Override provenance is inconsistent.")
    else:
        if not run_policy.workers_override:
            raise WorkerDispatchError("run_policy_unbound", "Explicit workers override is missing.")
        from herdr_master.pipeline.squad import _workers_from_override

        try:
            parsed = _workers_from_override(
                run_policy.workers_override, mode=manifest.mode, native_harness=manifest.native_host
            )
            expected = [(b.kind.value, b.model) for b in parsed]
        except (ValueError, CatalogError) as exc:
            raise WorkerDispatchError(
                "run_policy_unbound", f"Invalid workers override: {exc}"
            ) from exc
        if expected != routes or not all(r.enabled for r in run_policy.worker_pool):
            raise WorkerDispatchError(
                "run_policy_unbound", "Workers override differs from resolved pool."
            )


def load_run_policy(manifest: WorkerManifest) -> WorkerRunPolicy:
    """Re-read the digest-bound run policy. Do not reselect from live configuration."""
    try:
        policy = WorkerRunPolicy.model_validate(_read_json(Path(manifest.run_policy_path)))
        validate_run_policy(manifest, policy)
        _require_frozen_policy_match(policy, worker_mode=manifest.worker_mode)
        return policy
    except (OSError, ValueError, CatalogError, ValidationError, WorkerDispatchError) as exc:
        raise WorkerDispatchError("run_policy_unbound", f"Cannot bind run policy: {exc}") from exc


def _live_pin_kwargs(
    boundary: object | None,
    content: dict[str, Any] | None,
    *,
    kind: str,
    model: str,
) -> dict[str, object]:
    """Pin kwargs for preflight. A missing live boundary grants no exception."""
    evidence = assignment_pins_from_live_boundary(boundary, content, kind=kind, model=model)
    list_pin = evidence.get("worker_list_pin")
    explicit = evidence.get("explicit_effort")
    source = evidence.get("effort_source")
    return {
        "pin_source": list_pin,
        "workers_pinned": list_pin is not None,
        "effort_pin_source": source if isinstance(explicit, str) and explicit else None,
        "pinned_effort": explicit if isinstance(explicit, str) and explicit else None,
        "encoded_fixed": bool(evidence.get("encoded_fixed")),
        "encoded_pin_source": source if evidence.get("encoded_fixed") else None,
        "pin_evidence_available": bool(evidence.get("available")),
    }


def validate_worker_assignment(
    manifest: WorkerManifest,
    approval: WorkerApproval,
    task_id: str,
    snapshot: dict[str, object],
    run_policy: WorkerRunPolicy,
    *,
    replay: bool = False,
    operator_boundary: object | None = None,
) -> WorkerTask:
    """Pure eligibility gate. Native replay happens only when ``replay`` is set.

    ``replay=True`` is the verified consumer after an approval file matches.
    Inspection uses the default and does not call ``replay_trusted_frozen``.
    Neither path starts a pane or intercepts a native tool call. A matching
    digest does not authenticate the approver. Pin exceptions require the live
    operator boundary whose digest is already in the bound content.
    """
    validate_run_policy(manifest, run_policy)
    if len({task.id for task in manifest.tasks}) != len(manifest.tasks):
        raise WorkerDispatchError("duplicate_task", "Task IDs must be unique.")
    if not Path(manifest.worktree).is_absolute() or not Path(manifest.socket_path).is_absolute():
        raise WorkerDispatchError("invalid_path", "Worktree and socket paths must be absolute.")
    digest = canonical_digest(snapshot)
    if (
        digest != manifest.snapshot_digest
        or digest != approval.snapshot_digest
        or canonical_digest(manifest.model_dump(mode="json")) != approval.manifest_digest
    ):
        raise WorkerDispatchError(
            "approval_mismatch", "Manifest, approval or current policy digest differs; reapprove."
        )
    tasks = [task for task in manifest.tasks if task.id == task_id]
    if not tasks:
        raise WorkerDispatchError("unknown_task", f"No approved task {task_id!r}.")
    task = tasks[0]
    if manifest.mode == "native":
        content = _bound_native_content(manifest, run_policy)
        if replay:
            replay_verified_frozen(content, artifact_verified=True)
        pool_rows = canonical_frozen_worker_pool(content)
        pins = _live_pin_kwargs(operator_boundary, content, kind=task.kind, model=task.model)
        from herdr_master.pipeline.squad import canonical_provenance_payload

        raw_pins = content.get("pin_provenance")
        provenance = canonical_provenance_payload(raw_pins if isinstance(raw_pins, dict) else {})
        preflight_worker_assignment(
            mode="native",
            kind=task.kind,
            model=task.model,
            effort=task.effort,
            worker_mode=manifest.worker_mode,
            difficulty=task.difficulty,
            snapshot=snapshot,
            pool=_routes_from_canonical_pool(pool_rows),
            native_host=manifest.native_host,
            pin_source=pins["pin_source"],
            workers_pinned=bool(pins["workers_pinned"]),
            approved_profile=manifest.worker_mode,
            pool_digest=canonical_digest(pool_rows),
            canonical_pool=pool_rows,
            provenance_digest=canonical_digest(provenance) if replay else None,
            effort_pin_source=pins["effort_pin_source"],
            pinned_effort=pins["pinned_effort"],
            encoded_fixed=bool(pins["encoded_fixed"]),
            encoded_pin_source=pins["encoded_pin_source"],
            agy_mode=content.get("agy_mode")
            if manifest.native_host == "agy" and content.get("agy_mode") in {"subagents", "swarm"}
            else None,
            require_artifact=replay,
            inspection=not replay,
        )
        return task
    if manifest.mode != "herdr":
        raise WorkerDispatchError(
            "native_unsupported",
            "Only herdr and native manifests are accepted here. Native does not intercept tools.",
        )
    content = run_policy.frozen_content if isinstance(run_policy.frozen_content, dict) else None
    pool_rows = canonical_frozen_worker_pool(content) if content is not None else None
    pins = _live_pin_kwargs(operator_boundary, content, kind=task.kind, model=task.model)
    preflight_worker_assignment(
        mode="core",
        kind=task.kind,
        model=task.model,
        effort=task.effort,
        worker_mode=manifest.worker_mode,
        difficulty=task.difficulty,
        snapshot=snapshot,
        pool=_routes_from_canonical_pool(pool_rows)
        if pool_rows is not None
        else list(run_policy.worker_pool),
        pin_source=pins["pin_source"],
        workers_pinned=bool(pins["workers_pinned"]),
        effort_pin_source=pins["effort_pin_source"],
        pinned_effort=pins["pinned_effort"],
        encoded_fixed=bool(pins["encoded_fixed"]),
        encoded_pin_source=pins["encoded_pin_source"],
        approved_profile=manifest.worker_mode,
        canonical_pool=pool_rows,
        pool_digest=canonical_digest(pool_rows) if pool_rows is not None else None,
    )
    return task


def _load_frozen_layer(path: str | Path) -> dict[str, object]:
    from herdr_master.pipeline.squad import _run_layer

    layer = _run_layer(Path(path))
    if not isinstance(layer, dict):
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen squad did not return a resolution layer. Refusing to reselect.",
        )
    return layer


def _bound_native_content(manifest: WorkerManifest, policy: WorkerRunPolicy) -> dict[str, Any]:
    """Return digest-bound frozen content. A path or file label is not this object."""
    content = policy.frozen_content
    if not isinstance(content, dict) or not manifest.frozen_content_digest:
        raise WorkerDispatchError(
            "unverified_context",
            "Native manifest is missing digest-bound frozen content. A squad path is not approval.",
        )
    if canonical_digest(content) != manifest.frozen_content_digest:
        raise WorkerDispatchError(
            "approval_mismatch",
            "Frozen content digest is not bound to the manifest. Not re-picked.",
        )
    _require_canonical_frozen_shape(content)
    if content.get("mode") != manifest.mode or (content.get("native_harness") or None) != (
        manifest.native_host
    ):
        raise WorkerDispatchError(
            "policy_drift", "Frozen mode or host differs from the manifest. Not re-picked."
        )
    if str(content.get("worker_mode") or "") != manifest.worker_mode:
        raise WorkerDispatchError(
            "policy_drift", "Frozen profile differs from the manifest. Not re-picked."
        )
    if not isinstance(content.get("policy"), dict) or "pin_provenance" not in content:
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen policy evidence or pin provenance is missing. Not re-picked.",
        )
    if "effort_pins" not in content or content.get("agy_mode") not in {"subagents", "swarm", None}:
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen effort provenance or agy mode is incomplete. Not re-picked.",
        )
    return content


def _require_frozen_policy_match(
    policy: WorkerRunPolicy | CoreWorkerRunPolicy, *, worker_mode: str
) -> None:
    """Reject drifted frozen evidence. Never call resolve_squad on the live tree."""
    content = getattr(policy, "frozen_content", None)
    if isinstance(content, dict):
        if str(content.get("mode") or "") != policy.mode:
            raise WorkerDispatchError(
                "policy_drift", "Frozen mode differs from the approved policy. Not re-picked."
            )
        if (content.get("native_harness") or None) != getattr(policy, "native_host", None):
            raise WorkerDispatchError(
                "policy_drift",
                "Frozen native host differs from the approved policy. Not re-picked.",
            )
        frozen_profile = content.get("worker_mode")
        if frozen_profile is not None and str(frozen_profile) != worker_mode:
            raise WorkerDispatchError(
                "policy_drift",
                "Frozen worker mode differs from the approved manifest. Not re-picked.",
            )
        pool = canonical_frozen_worker_pool(content)
        frozen_routes = [(str(row["kind"]), str(row["model"])) for row in pool]
        stored = [(row.kind, row.model) for row in policy.worker_pool]
        if frozen_routes != stored or [bool(row["enabled"]) for row in pool] != [
            row.enabled for row in policy.worker_pool
        ]:
            raise WorkerDispatchError(
                "policy_drift",
                "Frozen pool or enabled flags differ from the approved policy. Not re-picked.",
            )
        if (
            not isinstance(content.get("policy"), dict)
            or "pin_provenance" not in content
            or "effort_pins" not in content
        ):
            raise WorkerDispatchError(
                "unverified_context",
                "Frozen policy evidence or pin provenance is outside the bound content.",
            )
        return
    if getattr(policy, "mode", None) == "native":
        raise WorkerDispatchError(
            "unverified_context",
            "Managed native policy has no digest-bound frozen content. "
            "A squad path is not approval. Refusing to reselect.",
        )
    if not policy.run_squad_path:
        return
    layer = _load_frozen_layer(policy.run_squad_path)
    if not layer.get("resolution_complete"):
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen run policy has no complete approved resolution. "
            "Refusing to reselect from live configuration.",
        )
    resolution = layer.get("resolution") if isinstance(layer.get("resolution"), dict) else {}
    if str(resolution.get("mode") or "") != policy.mode:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen mode differs from the approved policy. Not re-picked.",
        )
    frozen_host = resolution.get("native_harness") or None
    policy_host = getattr(policy, "native_host", None)
    if frozen_host != policy_host:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen native host differs from the approved policy. Not re-picked.",
        )
    frozen_profile = resolution.get("worker_mode")
    if frozen_profile is not None and str(frozen_profile) != worker_mode:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen worker mode differs from the approved manifest. Not re-picked.",
        )
    bindings = layer.get("worker_pool") or []
    frozen_routes = [(row.kind.value, row.model) for row in bindings]
    stored = [(row.kind, row.model) for row in policy.worker_pool]
    frozen_enabled = [bool(row.enabled) for row in bindings]
    stored_enabled = [row.enabled for row in policy.worker_pool]
    if frozen_routes != stored or frozen_enabled != stored_enabled:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen pool or enabled flags differ from the approved policy. Not re-picked.",
        )
    # File labels are not pins. Digest-bound pin_provenance is the only pin source.


def trusted_worker_pin(
    *,
    workers_override: str | None = None,
    run_squad_path: str | None = None,
    approved: bool = False,
) -> str | None:
    """Return None. A stored override or file label is not pin evidence.

    Live pin exceptions go through ``assignment_pins_from_live_boundary``.
    A list pin is not an effort pin.
    """
    # A stored workers_override string is not a live operator boundary.
    # File dispatch cannot grant a pin from that string or a squad-file label.
    del workers_override, approved, run_squad_path
    return None


def exact_pinned_worker_effort(
    *,
    workers_override: str | None,
    mode: str,
    native_host: str | None,
    kind: str,
    model: str,
) -> str | None:
    """Return the effort encoded on the trusted override slug, or None.

    Frozen squad bindings are saved without effort, so a list pin or an
    ``effort_pins`` label is not enough to preserve an above-cap effort.
    """
    if not workers_override:
        return None
    from herdr_master.core.catalog import qualify_binding_slug, split_worker_bindings
    from herdr_master.core.slug import parse_binding

    try:
        parts = split_worker_bindings(workers_override)
    except CatalogError:
        return None
    for idx, part in enumerate(parts):
        try:
            qualified = qualify_binding_slug(part, mode=mode, native_harness=native_host)
            binding = parse_binding(qualified, label=f"worker-{idx + 1}", order=idx)
        except (CatalogError, ValueError):
            continue
        if binding.kind.value == kind and binding.model == model and binding.effort is not None:
            return binding.effort.value
    return None


def frozen_agy_mode(layer: dict[str, object]) -> str | None:
    """Read agy mode only from frozen evidence. Live config is not a source."""
    resolution = layer.get("resolution") if isinstance(layer.get("resolution"), dict) else {}
    policy = layer.get("policy") if isinstance(layer.get("policy"), dict) else {}
    raw = resolution.get("agy_mode") or policy.get("agy_mode")
    if raw in {"subagents", "swarm"}:
        return str(raw)
    return None


def load_managed_native_context(*, manifest_path: Path, approval_path: Path) -> dict[str, object]:
    """Bind native preflight to digest-checked manifest, approval, policy, and squad.

    Caller JSON, a public squad-file label, and self-reported digests are not
    approval. A missing or incomplete frozen resolution fails closed.
    """
    manifest = load_worker_manifest(_read_json(manifest_path))
    if (
        not isinstance(manifest, WorkerManifest)
        or manifest.mode != "native"
        or not manifest.native_host
    ):
        raise WorkerDispatchError(
            "approval_required",
            "Managed native preflight requires a native manifest with a frozen host. "
            "Caller data is not approval.",
        )
    try:
        approval = WorkerApproval.model_validate(_read_json(approval_path))
    except ValidationError as exc:
        raise WorkerDispatchError(
            "approval_required", "Managed native approval artifact is missing or invalid."
        ) from exc
    if approval.manifest_digest != canonical_digest(manifest.model_dump(mode="json")):
        raise WorkerDispatchError("approval_mismatch", "Approval is not bound to this manifest.")
    if approval.snapshot_digest != manifest.snapshot_digest:
        raise WorkerDispatchError(
            "approval_mismatch", "Approval snapshot digest is not bound to the manifest."
        )
    policy = load_run_policy(manifest)
    content = _bound_native_content(manifest, policy)
    pool_rows = canonical_frozen_worker_pool(content)
    agy_mode = content.get("agy_mode")
    return {
        "manifest": manifest,
        "approval": approval,
        "policy": policy,
        "frozen_content": content,
        "canonical_pool": pool_rows,
        "pool": _routes_from_canonical_pool(pool_rows),
        "pool_representation": POOL_REPRESENTATION,
        "agy_mode": agy_mode if agy_mode in {"subagents", "swarm"} else None,
        "identity_authenticated": False,
        "replayed": True,
    }


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerDispatchError("invalid_file", f"Cannot read {path}: {exc}") from exc


def preflight_worker_assignment(
    *,
    mode: str,
    kind: str,
    model: str,
    effort: str | None,
    worker_mode: str,
    difficulty: Difficulty | dict,
    snapshot: dict[str, object],
    pool: list[WorkerRoute],
    native_host: str | None = None,
    pin_source: str | None = None,
    workers_pinned: bool = False,
    approved_profile: str | None = None,
    policy_digest: str | None = None,
    pool_digest: str | None = None,
    provenance_digest: str | None = None,
    effort_pin_source: str | None = None,
    pinned_effort: str | None = None,
    encoded_fixed: bool = False,
    encoded_pin_source: str | None = None,
    agy_mode: str | None = None,
    require_artifact: bool = False,
    inspection: bool = False,
    canonical_pool: list[dict[str, Any]] | None = None,
    local_human_approved: bool = False,
) -> dict[str, object]:
    """Validate one exact worker task against frozen policy. Never re-picks or launches.

    Native callers use this before each tool call. It does not intercept an
    external tool. A public JSON pin field is not authority; pass ``pin_source``
    only from a trusted operator or config entrypoint. A worker-list pin is not
    an effort pin. Missing provenance is not permission. An above-ceiling effort
    is preserved only when a trusted entrypoint pinned that exact effort.
    """
    from herdr_master.core.available_models import AvailableModels
    from herdr_master.core.catalog import (
        describe_core_agent,
        describe_native_agent,
        normalize_effort,
    )
    from herdr_master.core.model_ratings import validate_ratings_map
    from herdr_master.core.selection_policy import (
        NON_PIN_AUTHORITIES,
        binding_view,
        is_trusted_pin_source,
        resolve_boundary_profile,
        resolve_effort,
    )
    from herdr_master.pipeline.squad import worker_tier_allowed

    if mode not in {"herdr", "native", "core"}:
        raise WorkerDispatchError("invalid_mode", "Mode must be herdr, native, or core.")
    if mode == "native" and not native_host:
        raise WorkerDispatchError(
            "native_unsupported",
            "Native preflight requires the frozen native host. "
            "This does not intercept an arbitrary native tool call.",
        )
    if kind != kind.strip().lower() or model != model.strip() or not kind or not model:
        raise WorkerDispatchError(
            "invalid_binding", "Binding must use exact normalized harness and model IDs."
        )
    if effort is not None and effort != effort.strip():
        raise WorkerDispatchError("invalid_binding", "Effort must be exact and unpadded.")
    if mode == "core" and not effort:
        raise WorkerDispatchError(
            "invalid_binding", "Core worker effort must be exact and nonblank."
        )
    if mode == "native" and not approved_profile:
        raise WorkerDispatchError(
            "approval_required",
            "Managed native preflight requires the approved frozen profile. "
            "Caller worker_mode is not approval.",
        )
    if mode == "native" and not require_artifact and not inspection:
        raise WorkerDispatchError(
            "approval_required",
            "Managed native preflight requires a verified approval artifact. "
            "Inspection may validate digest-bound content before that artifact exists. "
            "A matching digest does not authenticate the approver.",
        )
    if (
        mode == "native"
        and agy_mode not in {"subagents", "swarm"}
        and (kind == "agy" or native_host == "agy")
    ):
        raise WorkerDispatchError(
            "unverified_context",
            "Frozen native agy mode is missing. Refusing to read live configuration.",
        )
    profile = approved_profile or worker_mode
    if profile != worker_mode:
        raise WorkerDispatchError(
            "policy_drift",
            "Approved profile differs from the task worker mode. "
            "Regenerate and reapprove; the assignment is not rewritten.",
        )
    boundary = resolve_boundary_profile(
        boundary="workflow",
        routing_profile=worker_mode,
        explicit_worker_mode=worker_mode,
        approved_profile=profile,
    )
    if not boundary.frozen or boundary.profile != worker_mode:
        raise WorkerDispatchError(
            "policy_drift",
            "Frozen worker profile drifted. Regenerate and reapprove.",
        )
    very_hard = classify_difficulty(difficulty)
    complexity = "very-hard" if very_hard else "ordinary"
    trusted = is_trusted_pin_source(pin_source) and pin_source not in NON_PIN_AUTHORITIES
    if workers_pinned and not trusted:
        raise WorkerDispatchError(
            "pin_untrusted",
            "A worker-list pin requires trusted provenance. "
            "A public JSON source or pinned field is not pin authority.",
        )
    try:
        available = (
            AvailableModels.model_validate(snapshot["available"])
            if snapshot.get("available") is not None
            else None
        )
        ratings = validate_ratings_map(snapshot.get("ratings"))
    except (ValueError, TypeError, KeyError, ValidationError) as exc:
        raise WorkerDispatchError("invalid_policy", str(exc)) from exc
    harnesses_cfg = snapshot.get("harnesses")
    if isinstance(harnesses_cfg, dict) and harnesses_cfg.get(kind, True) is False:
        raise WorkerDispatchError(
            "harness_disabled",
            f"Harness '{kind}' is disabled in [models.harnesses].",
        )
    enabled_pool = [row for row in pool if row.enabled and row.kind == kind and row.model == model]
    if not enabled_pool:
        raise WorkerDispatchError("not_in_worker_pool", "Model is not in the approved run pool.")
    list_pin = bool(workers_pinned and trusted)
    if mode == "native":
        # Swarm agy_mode is an agy-host setting. Do not apply it to Pi or other hosts.
        frozen_agy = (
            agy_mode if native_host == "agy" and agy_mode in {"subagents", "swarm"} else "subagents"
        )
        _base_mode, allow = selected_base_allowlist(
            available,
            mode="native",
            harness=kind,
            agy_mode=frozen_agy,
            native_harness=native_host,
        )
        scope = resolve_effective_coder_scope(
            available,
            mode="native",
            harness=kind,
            agy_mode=frozen_agy,
            native_harness=native_host,
        )
        coder_ids = scope.ids
        in_base = allow is None or model in allow
        in_coder = coder_ids is None or model in coder_ids
        if not (in_base and in_coder) and not list_pin:
            raise WorkerDispatchError(
                "not_allowed",
                "Model is outside the frozen native base allowlist or coder scope. "
                "A Herdr-listed model is not accepted. A list pin is the only exception.",
            )
    else:
        allow = enabled_model_ids(available, mode, kind)
        if mode == "core":
            accepted = _accepted_launch_models(kind, model, effort)
            in_allow = allow is None or bool(accepted.intersection(allow))
        else:
            in_allow = allow is None or model in allow
        scope = resolve_effective_coder_scope(available, mode=mode, harness=kind)
        coder_ids = scope.ids
        in_coder = coder_ids is None or model in coder_ids
        if not (in_allow and in_coder) and not list_pin:
            raise WorkerDispatchError(
                "not_allowed", "Model is absent from the effective allowlist or coder scope."
            )
    rating = lookup_rating(ratings, kind, model)
    if rating is None:
        raise WorkerDispatchError("unknown_tier", "No rating for exact worker binding.")
    tier = effective_worker_tier(rating)
    if tier not in (1, 2, 3):
        raise WorkerDispatchError("unknown_tier", "Worker tier is unknown.")
    if not local_human_approved and not worker_tier_allowed(tier, very_hard=very_hard, worker_mode=worker_mode):
        raise WorkerDispatchError(
            "ineligible_tier",
            "Tier 3 is not eligible for ordinary work unless very-hard facts qualify "
            f"the task or the approved worker_mode is quality (mode: {worker_mode}).",
        )
    policy_mode = "native" if mode == "native" else "herdr"
    stated = normalize_effort(effort) if effort else None
    effort_trusted = (
        is_trusted_pin_source(effort_pin_source)
        and effort_pin_source not in NON_PIN_AUTHORITIES
        and pinned_effort is not None
        and stated == pinned_effort
    )
    # A worker-list pin is not an effort pin. Encoded preservation is only a
    # live catalog-recognized fixed variant, never a stored override slug.
    encoded_source_trusted = (
        encoded_fixed
        and is_trusted_pin_source(encoded_pin_source)
        and encoded_pin_source not in NON_PIN_AUTHORITIES
    )
    encoded_exception = not stated and not effort_trusted and encoded_source_trusted
    try:
        if effort_trusted and stated:
            decision = resolve_effort(
                kind,
                model,
                profile=worker_mode,
                role="coder",
                mode=policy_mode,
                rating=rating,
                complexity=complexity,
                very_hard=very_hard,
                pin_source=effort_pin_source,
                pinned_effort=stated,
            )
        elif encoded_exception and not stated:
            decision = resolve_effort(
                kind,
                model,
                profile=worker_mode,
                role="coder",
                mode=policy_mode,
                rating=rating,
                complexity=complexity,
                very_hard=very_hard,
                pin_source=encoded_pin_source,
                encoded_pin=True,
            )
        elif stated:
            decision = resolve_effort(
                kind,
                model,
                profile=worker_mode,
                role="coder",
                mode=policy_mode,
                rating=rating,
                complexity=complexity,
                very_hard=very_hard,
                approved_effort=stated,
            )
        else:
            decision = resolve_effort(
                kind,
                model,
                profile=worker_mode,
                role="coder",
                mode=policy_mode,
                rating=rating,
                complexity=complexity,
                very_hard=very_hard,
            )
    except (ValueError, TypeError, CatalogError) as exc:
        raise WorkerDispatchError("invalid_policy", str(exc)) from exc
    if not decision.legal:
        alternatives = ", ".join(decision.alternatives) or "none"
        raise WorkerDispatchError(
            "effort_rejected",
            f"{kind}:{model} is not launch-legal ({decision.reason}). "
            f"Alternatives: {alternatives}. Not rewritten.",
        )
    if stated and decision.applied_effort and decision.applied_effort != stated:
        raise WorkerDispatchError(
            "effort_rejected",
            "Refusing to rewrite the approved effort. Regenerate or reapprove.",
        )
    if not stated and decision.applied_effort:
        raise WorkerDispatchError(
            "effort_rejected",
            "Approved assignment omitted effort and cannot be silently re-picked "
            f"({decision.reason}). Regenerate or reapprove.",
        )
    view = dict(binding_view(decision))
    applied = view.get("applied_effort")
    if isinstance(applied, str):
        applied_effort = applied
    else:
        applied_effort = None
    try:
        if mode == "native":
            assert native_host is not None
            if native_host == "agy" and agy_mode == "swarm":
                expected = agy_swarm_descriptor(kind, model, applied_effort, role="coder")
                raise WorkerDispatchError(
                    "adapter_unverifiable",
                    "Frozen agy mode is swarm. The registered native adapter only "
                    "exposes invoke_subagent and cannot express swarm(action='add', "
                    f"model={expected['model']!r}, workspace={expected['workspace']!r}, "
                    "brief=...). Refusing to substitute a subagent descriptor. "
                    "Remediation: do not launch; reapprove with agy_mode=subagents, "
                    "or add a swarm adapter outside this lane.",
                )
            descriptor = describe_native_agent(kind, model, applied_effort, "coder", native_host)
            if descriptor.get("effort_prefix") or descriptor.get("prompt_prefix"):
                if not decision.preserved_pin:
                    raise WorkerDispatchError(
                        "adapter_unverifiable",
                        "Native adapter is prompt-only for this effort and cannot certify "
                        "an automatic bound. Pass an explicit trusted pin or choose a "
                        "controllable adapter. Not rewritten.",
                    )
        elif mode == "core":
            descriptor = describe_core_agent(kind, model, applied_effort, "coder")
            argv = descriptor.get("argv")
            if isinstance(argv, list) and any(item in CORE_BYPASS_FLAGS for item in argv):
                raise WorkerDispatchError(
                    "permission_bypass_refused",
                    "Refusing to validate a worker with a permission-bypass flag.",
                )
        else:
            ensure_herdr_routable(
                kind,
                model,
                applied_effort,
                role="coder",
                require_effort=False,
            )
            descriptor = _worker_descriptor(kind, model, applied_effort)
    except WorkerDispatchError:
        raise
    except (ValueError, TypeError, CatalogError) as exc:
        raise WorkerDispatchError("adapter_unverifiable", str(exc)) from exc
    payload_model = view.get("model")
    if payload_model != model:
        raise WorkerDispatchError(
            "policy_drift",
            "Launch payload rewrote the requested model id. Refusing to substitute it.",
        )
    evidence = {
        "mode": mode,
        "native_host": native_host,
        "worker_mode": worker_mode,
        "approved_profile": boundary.profile,
        "complexity": complexity,
        "kind": kind,
        "model": model,
        "requested_effort": effort,
        "applied_effort": applied_effort,
        "effective_effort": view.get("effective_effort"),
        "pool": (
            [dict(row) for row in canonical_pool]
            if canonical_pool is not None
            else [{"kind": row.kind, "model": row.model} for row in pool if row.enabled]
        ),
        "pin_source": pin_source if trusted else None,
        "workers_pinned": bool(workers_pinned and trusted),
    }
    evidence_digest = canonical_digest(evidence)
    if policy_digest is not None and policy_digest != evidence_digest:
        raise WorkerDispatchError(
            "policy_drift",
            "Approved policy digest differs. Regenerate and reapprove; not re-picked.",
        )
    if mode == "native":
        if canonical_pool is None:
            raise WorkerDispatchError(
                "unverified_context",
                "Native preflight requires canonical_frozen_worker_pool. Not re-picked.",
            )
        if pool_digest != canonical_digest(canonical_pool):
            raise WorkerDispatchError(
                "policy_drift",
                "Approved pool digest differs from canonical_frozen_worker_pool. "
                "A route dump is not that list.",
            )
    elif pool_digest is not None and pool_digest != canonical_digest(evidence["pool"]):
        raise WorkerDispatchError(
            "policy_drift", "Approved pool digest differs. Regenerate and reapprove."
        )
    from herdr_master.pipeline.squad import canonical_provenance_payload

    provenance_pins = {"workers": pin_source} if trusted and pin_source else {}
    provenance_payload = canonical_provenance_payload(provenance_pins)
    if require_artifact and provenance_digest is None:
        raise WorkerDispatchError(
            "approval_required",
            "Managed native preflight requires the canonical provenance digest. "
            "A self-reported digest is not approval.",
        )
    if provenance_digest is not None and provenance_digest != canonical_digest(provenance_payload):
        raise WorkerDispatchError(
            "policy_drift",
            "Approved pin provenance differs from canonical_provenance_payload. "
            "Labels are not remapped. Missing provenance is not permission.",
        )
    return {
        "ok": True,
        "approved": False,
        "launched": False,
        "interception": False,
        "identity_authenticated": False,
        "pool_representation": POOL_REPRESENTATION if mode == "native" else None,
        "schema_version": 1,
        "evidence_digest": evidence_digest,
        "binding": view,
        "descriptor": descriptor,
        "decision": decision.to_dict(),
        "evidence": evidence,
        "remediation": (
            "Launch only this descriptor. Do not switch to prompt-only reasoning. "
            "A mismatch requires regenerate and reapprove."
        ),
    }


def _worker_descriptor(kind: str, model: str, effort: str | None) -> dict[str, object]:
    """Worker launch descriptor. Controlled dispatch never grants a permission bypass."""
    descriptor = describe_core_agent(kind, model, effort, "worker")
    if any(item in CORE_BYPASS_FLAGS for item in descriptor["argv"]):
        raise WorkerDispatchError(
            "permission_bypass_refused",
            "Refusing to launch a worker with a permission-bypass flag.",
        )
    return descriptor


async def _start_worker(
    manifest: WorkerManifest, approval: WorkerApproval, task_id: str
) -> dict[str, object]:
    from herdr_master.herdr.client import HerdrClient
    from herdr_master.pipeline.parent_contract import launch_and_prompt, resolve_parent_route

    parent = resolve_parent_route(manifest.parent_pane_id, delegated=True)
    client = HerdrClient(session=manifest.session, socket_path=Path(manifest.socket_path))
    snap = await client.get_snapshot()
    if not any(w.workspace_id == manifest.workspace_id for w in snap.workspaces):
        raise WorkerDispatchError("workspace_mismatch", "Approved workspace is absent from socket.")
    if not any(p.pane_id == parent and p.workspace_id == manifest.workspace_id for p in snap.panes):
        raise WorkerDispatchError("parent_mismatch", "Direct parent is not in approved workspace.")
    task = validate_worker_assignment(
        manifest,
        approval,
        task_id,
        policy_snapshot(Path(manifest.worktree)),
        load_run_policy(manifest),
    )
    descriptor = _worker_descriptor(task.kind, task.model, task.effort)
    key = canonical_digest([manifest.run_id, task.id, task.attempt])
    directory = Path.home() / ".local" / "state" / "herdr-master" / "worker-dispatch"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(directory / key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise WorkerDispatchError(
            "duplicate_attempt", "Attempt already reserved; reconcile before retry."
        ) from exc
    with os.fdopen(fd, "w") as file:
        file.write(canonical_digest(manifest.model_dump(mode="json")))
    try:
        allocated = await client.create_tab(
            workspace_id=manifest.workspace_id, label="worker", focus=False, cwd=manifest.worktree
        )
        root = allocated.get("root_pane") or {}
        tab = allocated.get("tab") or {}
        pane_id = root.get("pane_id") or allocated.get("pane_id")
        tab_id = tab.get("tab_id") or root.get("tab_id")
        if not pane_id or not tab_id:
            raise WorkerDispatchError(
                "allocation_failed", "Missing allocated pane or tab; reconcile before retry."
            )
        validate_worker_assignment(
            manifest,
            approval,
            task_id,
            policy_snapshot(Path(manifest.worktree)),
            load_run_policy(manifest),
        )
        prefix = descriptor.get("prompt_prefix")
        prompt = f"{prefix}\n\n{task.prompt}" if prefix else task.prompt
        run_dir = await launch_and_prompt(
            client,
            pane_id=pane_id,
            tab_id=tab_id,
            socket_path=Path(manifest.socket_path),
            parent_pane_id=parent,
            delegated=True,
            name="worker-" + key[:16],
            kind=descriptor["kind"],
            args=descriptor["argv"],
            cwd=manifest.worktree,
            prompt=prompt,
        )
        return {
            "pane_id": pane_id,
            "tab_id": tab_id,
            "watch_run_dir": str(run_dir) if run_dir else None,
        }
    except WorkerDispatchError:
        raise
    except Exception as exc:
        raise WorkerDispatchError(
            "launch_failed", f"Start or prompt failed; reconcile reserved attempt: {exc}"
        ) from exc


def dispatch_worker(
    *,
    manifest_path: Path,
    task_id: str,
    approval_path: Path,
    frozen_reference_path: Path | None = None,
    local_approval: bool = False,
) -> dict[str, object]:
    """Validate and start the exact approved assignment through its declared backend."""
    manifest_doc = _read_json(manifest_path)
    approval_doc = _read_json(approval_path)
    if (
        isinstance(manifest_doc, dict)
        and type(manifest_doc.get("schema_version")) is int
        and manifest_doc["schema_version"] == 2
    ):
        if local_approval:
            if frozen_reference_path is not None:
                raise WorkerDispatchError("invalid_mode", "Local approval and frozen reference are mutually exclusive.")
            return _dispatch_core_local(manifest_doc, approval_doc, approval_path, task_id)
        return _dispatch_core(
            _prepare_core_context(
                manifest_doc, approval_doc, approval_path, task_id, frozen_reference_path
            )
        )
    if local_approval:
        raise WorkerDispatchError("invalid_mode", "Local approval is only supported for Core.")
    try:
        manifest = WorkerManifest.model_validate(manifest_doc)
        approval = WorkerApproval.model_validate(approval_doc)
    except ValidationError as exc:
        raise WorkerDispatchError("invalid_manifest", str(exc)) from exc
    try:
        policy = load_run_policy(manifest)
        snapshot = policy_snapshot(Path(manifest.worktree))
        if manifest.mode == "native":
            validate_worker_assignment(
                manifest,
                approval,
                task_id,
                snapshot,
                policy,
                replay=True,
            )
            return {
                "ok": True,
                "launched": False,
                "interception": False,
                "identity_authenticated": False,
                "approved": False,
                "approval_file_matched": True,
                "approver_authenticated": False,
                "task_id": task_id,
                "remediation": (
                    "Native dispatch validates the approval file and does not start a pane "
                    "or intercept a tool call. Use catalog validate-worker for the descriptor. "
                    "A matching digest does not authenticate the approver."
                ),
            }
        validate_worker_assignment(manifest, approval, task_id, snapshot, policy)
        return asyncio.run(_start_worker(manifest, approval, task_id))
    except WorkerDispatchError:
        raise
    except Exception as exc:
        raise WorkerDispatchError("dispatch_failed", f"Controlled dispatch failed: {exc}") from exc


def core_endpoint_binding(endpoint: CoreEndpointRecord) -> dict[str, object]:
    """Ledger endpoint pin. Omit an absent session so equality stays exact."""
    data: dict[str, object] = {
        "identity": endpoint.identity,
        "socket_path": endpoint.socket_path,
        "dev": endpoint.dev,
        "ino": endpoint.ino,
    }
    if endpoint.session is not None:
        data["session"] = endpoint.session
    return data


def resolve_core_executable(kind: str) -> str:
    """Resolve the approved harness binary. A missing binary is not a substitute."""
    from herdr_master.pipeline.ergo_core_transport import CoreTransportError, descriptor_for

    try:
        descriptor_for(kind)
    except CoreTransportError as exc:
        raise WorkerDispatchError("unsupported_harness", str(exc)) from exc
    found = shutil.which(kind)
    if not found or not found.startswith("/"):
        raise WorkerDispatchError(
            "executable_missing", f"Harness executable {kind!r} is not on PATH."
        )
    path = Path(found)
    try:
        linked = path.is_symlink()
        info = path.lstat()
    except OSError as exc:
        raise WorkerDispatchError(
            "executable_missing", f"Harness executable {kind!r} is not available."
        ) from exc
    if (
        linked
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or not os.access(path, os.X_OK)
    ):
        raise WorkerDispatchError(
            "unverified_executable",
            f"Harness executable {kind!r} is not a private runnable file.",
        )
    return str(path)


def core_launch_fingerprint(kind: str, model: str, effort: str | None, executable: str) -> str:
    """Digest the exact binary, model, effort, argv, and flag mapping that will launch."""
    from herdr_master.core.catalog import build_agent_args
    from herdr_master.pipeline.ergo_core_transport import descriptor_for

    descriptor = descriptor_for(kind)
    argv = build_agent_args(kind, model, effort, skip_permissions=False)
    return canonical_digest(
        {
            "executable": executable,
            "model": model,
            "effort": effort,
            "argv": argv,
            "effort_flag": descriptor.effort_flag,
            "effort_config_key": descriptor.effort_config_key,
            "permission_flags": list(descriptor.permission_flags),
            "prompt_separator": descriptor.prompt_separator,
            "prompt_visibility": descriptor.prompt_visibility,
        }
    )


def _canonical_dir(path: str, *, label: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise WorkerDispatchError("invalid_path", f"{label} must be absolute.")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise WorkerDispatchError("invalid_path", f"{label} is not an existing directory.") from exc
    if str(resolved) != path or not resolved.is_dir():
        raise WorkerDispatchError(
            "invalid_path", f"{label} must be an existing canonical directory."
        )
    return resolved


def assert_approval_in_run(approval_path: Path, run_dir: str) -> None:
    """Require a regular approval file inside the private run directory."""
    if not approval_path.is_absolute():
        raise WorkerDispatchError("approval_unbound", "Approval path must be absolute.")
    if approval_path.is_symlink() or not approval_path.is_file():
        raise WorkerDispatchError(
            "approval_unbound", "Approval must be a regular file inside the run directory."
        )
    root = _canonical_dir(run_dir, label="Run directory")
    resolved = approval_path.resolve(strict=True)
    if root not in resolved.parents:
        raise WorkerDispatchError(
            "approval_unbound", "Approval must be stored inside the run directory."
        )
    current = root
    for part in resolved.relative_to(root).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise WorkerDispatchError(
                "approval_unbound", "Approval path must not traverse a symlink."
            )


def assert_new_approval_path(path: Path, run_dir: str) -> None:
    """Refuse to publish an approval outside the run directory or over an existing path."""
    if not path.is_absolute():
        raise WorkerDispatchError("approval_unbound", "Approval path must be absolute.")
    if path.exists() or path.is_symlink():
        raise WorkerDispatchError(
            "approval_unbound", "Approval output must be a new non-symlink path."
        )
    root = _canonical_dir(run_dir, label="Run directory")
    parent = path.parent.resolve(strict=True)
    if parent != root and root not in parent.parents:
        raise WorkerDispatchError(
            "approval_unbound", "Approval must be stored inside the run directory."
        )


def reject_generic_phase_worker(role: str) -> None:
    """Coding workers start only through controlled dispatch, never a generic phase spawn."""
    from herdr_master.core.catalog import normalize_role

    try:
        key = normalize_role(role)
    except CatalogError as exc:
        raise WorkerDispatchError("invalid_role", str(exc)) from exc
    if key == "coder":
        raise WorkerDispatchError(
            "worker_requires_dispatch",
            "Coding workers must start through aihead worker dispatch, not a generic phase spawn.",
        )


def _accepted_launch_models(kind: str, model: str, effort: str | None) -> set[str]:
    accepted = {model}
    try:
        from herdr_master.core.catalog import build_agent_args

        argv = build_agent_args(kind, model, effort, skip_permissions=False)
    except CatalogError:
        return accepted
    if "--model" in argv:
        index = argv.index("--model")
        if index + 1 < len(argv):
            accepted.add(argv[index + 1])
    if kind == "opencode" and model.startswith("openai-codex/"):
        accepted.add("openai/" + model[len("openai-codex/") :])
    return accepted


def _create_core_run_policy(
    *,
    run_id: str,
    worktree: Path,
    native_host: str | None,
    run_squad_path: Path | None,
    workers_override: str | None,
    run_dir: Path | None,
    branch: str | None,
    parent_terminal_id: str | None,
    parent_generation: str | None,
    endpoint_socket: str | None,
    endpoint_identity: str | None,
    endpoint_session: str | None,
    endpoint_dev: int | None,
    endpoint_ino: int | None,
    endpoint_generation: int | None,
    frozen_content: object,
) -> CoreWorkerRunPolicy:
    if native_host:
        raise ValueError("Core mode does not take a native host.")
    required = {
        "run_dir": run_dir,
        "branch": branch,
        "parent_terminal_id": parent_terminal_id,
        "parent_generation": parent_generation,
        "endpoint_socket": endpoint_socket,
        "endpoint_identity": endpoint_identity,
    }
    missing = [name for name, value in required.items() if not value]
    pins = {
        "endpoint_dev": endpoint_dev,
        "endpoint_ino": endpoint_ino,
        "endpoint_generation": endpoint_generation,
    }
    missing.extend(name for name, value in pins.items() if type(value) is not int or value < 0)
    if missing:
        raise ValueError("Core run policy requires " + ", ".join(missing) + ".")
    assert branch and parent_terminal_id and parent_generation and endpoint_identity
    assert endpoint_socket and run_dir is not None
    assert type(endpoint_dev) is int and type(endpoint_ino) is int
    assert type(endpoint_generation) is int
    identities = (branch, parent_terminal_id, parent_generation, endpoint_identity)
    if any(any(ch.isspace() for ch in value) for value in identities):
        raise ValueError("Core identity fields must not contain whitespace.")
    from herdr_master.pipeline.squad import validated_frozen_eligibility

    content = embed_untrusted_frozen_content(frozen_content)
    if content.get("mode") != "core" or content.get("native_harness"):
        raise WorkerDispatchError("policy_drift", "Frozen content is not a Core resolution.")
    validated_frozen_eligibility(content)
    worktree = Path(worktree).resolve(strict=True)
    run_dir_path = Path(run_dir).resolve(strict=True)
    if not run_dir_path.is_dir():
        raise ValueError("--run-dir must be an existing directory.")
    squad_path = Path(run_squad_path).resolve(strict=True) if run_squad_path is not None else None
    return CoreWorkerRunPolicy(
        schema_version=2,
        run_id=run_id,
        worktree=str(worktree),
        run_dir=str(run_dir_path),
        branch=branch,
        mode="core",
        parent_terminal_id=parent_terminal_id,
        parent_generation=parent_generation,
        endpoint=CoreEndpointRecord(
            socket_path=endpoint_socket,
            identity=endpoint_identity,
            session=endpoint_session,
            dev=endpoint_dev,
            ino=endpoint_ino,
            generation=endpoint_generation,
        ),
        run_squad_path=str(squad_path) if squad_path else None,
        workers_override=workers_override,
        override_provenance="explicit" if workers_override is not None else "none",
        worker_pool=_routes_from_canonical_pool(canonical_frozen_worker_pool(content)),
        frozen_content=content,
    )


def validate_core_policy(manifest: CoreWorkerManifest, run_policy: CoreWorkerRunPolicy) -> None:
    """Check frozen Core run identity, pool, and explicit override provenance."""
    if not Path(manifest.run_policy_path).is_absolute():
        raise WorkerDispatchError("run_policy_unbound", "Run policy path must be absolute.")
    if (
        run_policy.run_id != manifest.run_id
        or canonical_digest(run_policy.model_dump(mode="json")) != manifest.run_policy_digest
    ):
        raise WorkerDispatchError("run_policy_unbound", "Run policy digest or run ID differs.")
    if (
        run_policy.worktree != manifest.worktree
        or run_policy.run_dir != manifest.run_dir
        or run_policy.branch != manifest.branch
        or run_policy.mode != manifest.mode
        or run_policy.parent_terminal_id != manifest.parent_terminal_id
        or run_policy.parent_generation != manifest.parent_generation
        or run_policy.endpoint != manifest.endpoint
    ):
        raise WorkerDispatchError("run_policy_unbound", "Run policy context differs from manifest.")
    routes = [(row.kind, row.model) for row in run_policy.worker_pool]
    if not routes or len(set(routes)) != len(routes):
        raise WorkerDispatchError("run_policy_unbound", "Run pool must be nonempty and unique.")
    if any(
        kind != kind.strip().lower() or model != model.strip() or not kind or not model
        for kind, model in routes
    ):
        raise WorkerDispatchError("run_policy_unbound", "Run pool contains non-normalized routes.")
    if run_policy.override_provenance == "none":
        if run_policy.workers_override is not None:
            raise WorkerDispatchError("run_policy_unbound", "Override provenance is inconsistent.")
    else:
        if not run_policy.workers_override:
            raise WorkerDispatchError("run_policy_unbound", "Explicit workers override is missing.")
        from herdr_master.pipeline.squad import _workers_from_override

        try:
            parsed = _workers_from_override(
                run_policy.workers_override, mode="core", native_harness=None
            )
            expected = [(binding.kind.value, binding.model) for binding in parsed]
        except (ValueError, CatalogError) as exc:
            raise WorkerDispatchError(
                "run_policy_unbound", f"Invalid workers override: {exc}"
            ) from exc
        if expected != routes or not all(row.enabled for row in run_policy.worker_pool):
            raise WorkerDispatchError(
                "run_policy_unbound", "Workers override differs from resolved pool."
            )


def load_core_run_policy(manifest: CoreWorkerManifest) -> CoreWorkerRunPolicy:
    """Re-read the digest-bound Core policy. Do not reselect from live configuration."""
    try:
        policy = CoreWorkerRunPolicy.model_validate(_read_json(Path(manifest.run_policy_path)))
        validate_core_policy(manifest, policy)
        _require_frozen_policy_match(policy, worker_mode=manifest.worker_mode)
        return policy
    except (OSError, ValueError, CatalogError, ValidationError, WorkerDispatchError) as exc:
        raise WorkerDispatchError("run_policy_unbound", f"Cannot bind run policy: {exc}") from exc


def validate_core_assignment(
    manifest: CoreWorkerManifest,
    approval: CoreWorkerApproval,
    task_id: str,
    snapshot: dict[str, object],
    run_policy: CoreWorkerRunPolicy,
    *,
    approval_path: Path | None = None,
    operator_boundary: object | None = None,
    local_human_approved: bool = False,
) -> CoreWorkerTask:
    """Pure Core approval and eligibility gate. Does not reserve or launch."""
    validate_core_policy(manifest, run_policy)
    if approval.run_id != manifest.run_id:
        raise WorkerDispatchError("approval_unbound", "Approval run ID differs from the manifest.")
    if len({task.id for task in manifest.tasks}) != len(manifest.tasks):
        raise WorkerDispatchError("duplicate_task", "Task IDs must be unique.")
    _canonical_dir(manifest.worktree, label="Worktree")
    _canonical_dir(manifest.run_dir, label="Run directory")
    if approval_path is not None:
        assert_approval_in_run(approval_path, manifest.run_dir)
    digest = canonical_digest(snapshot)
    if (
        digest != manifest.snapshot_digest
        or digest != approval.snapshot_digest
        or canonical_digest(manifest.model_dump(mode="json")) != approval.manifest_digest
    ):
        raise WorkerDispatchError(
            "approval_mismatch", "Manifest, approval or current policy digest differs; reapprove."
        )
    tasks = [task for task in manifest.tasks if task.id == task_id]
    if not tasks:
        raise WorkerDispatchError("unknown_task", f"No approved task {task_id!r}.")
    task = tasks[0]
    executable = resolve_core_executable(task.kind)
    approved = task.launch_fingerprint
    if core_launch_fingerprint(task.kind, task.model, task.effort, executable) != approved:
        raise WorkerDispatchError(
            "approval_mismatch",
            "Launch fingerprint differs from the approved executable, model, or flag mapping.",
        )
    content = run_policy.frozen_content if isinstance(run_policy.frozen_content, dict) else None
    pool_rows = canonical_frozen_worker_pool(content) if content is not None else None
    pins = _live_pin_kwargs(operator_boundary, content, kind=task.kind, model=task.model)
    if local_human_approved:
        from herdr_master.pipeline.squad import validated_frozen_eligibility

        if content is None:
            raise WorkerDispatchError("unverified_context", "Local approval requires frozen startup selection.")
        eligibility = validated_frozen_eligibility(content)
        if eligibility["harnesses"].get(task.kind) is False:
            raise WorkerDispatchError("harness_disabled", "Frozen harness is disabled.")
        pins = {
            "pin_source": "authorized_run", "workers_pinned": True,
            "effort_pin_source": "authorized_run", "pinned_effort": task.effort,
            "encoded_fixed": False, "encoded_pin_source": None,
        }
    preflight_worker_assignment(
        mode="core",
        kind=task.kind,
        model=task.model,
        effort=task.effort,
        worker_mode=manifest.worker_mode,
        difficulty=task.difficulty,
        snapshot=snapshot,
        pool=_routes_from_canonical_pool(pool_rows)
        if pool_rows is not None
        else list(run_policy.worker_pool),
        pin_source=pins["pin_source"],
        workers_pinned=bool(pins["workers_pinned"]),
        effort_pin_source=pins["effort_pin_source"],
        pinned_effort=pins["pinned_effort"],
        encoded_fixed=bool(pins["encoded_fixed"]),
        encoded_pin_source=pins["encoded_pin_source"],
        approved_profile=manifest.worker_mode,
        canonical_pool=pool_rows,
        pool_digest=canonical_digest(pool_rows) if pool_rows is not None else None,
        local_human_approved=local_human_approved,
    )
    return task


def load_worker_manifest(document: object) -> WorkerManifest | CoreWorkerManifest:
    """Parse a v1 or v2 manifest. Boolean schema versions are rejected."""
    if not isinstance(document, dict):
        raise WorkerDispatchError("invalid_manifest", "Manifest must be an object.")
    version = document.get("schema_version")
    if type(version) is not int:
        raise WorkerDispatchError("invalid_manifest", "schema_version must be an integer.")
    model = WorkerManifest if version == 1 else CoreWorkerManifest if version == 2 else None
    if model is None:
        raise WorkerDispatchError("invalid_manifest", "Unsupported manifest schema_version.")
    try:
        return model.model_validate(document)
    except ValidationError as exc:
        raise WorkerDispatchError("invalid_manifest", str(exc)) from exc


def load_run_policy_document(document: object) -> WorkerRunPolicy | CoreWorkerRunPolicy:
    """Parse a v1 or v2 run-policy record."""
    if not isinstance(document, dict):
        raise ValueError("Run policy must be an object.")
    version = document.get("schema_version")
    if type(version) is not int:
        raise ValueError("schema_version must be an integer.")
    model = WorkerRunPolicy if version == 1 else CoreWorkerRunPolicy if version == 2 else None
    if model is None:
        raise ValueError("Unsupported run-policy schema_version.")
    return model.model_validate(document)


def _parent_created_ms(parent_generation: str) -> int:
    if not parent_generation.isdigit():
        raise WorkerDispatchError(
            "parent_mismatch", "Parent generation must be a canonical non-negative integer."
        )
    created_ms = int(parent_generation)
    if str(created_ms) != parent_generation:
        raise WorkerDispatchError(
            "parent_mismatch", "Parent generation must be a canonical non-negative integer."
        )
    return created_ms


async def _confirm_core_parent(
    parent_id: str, parent_generation: str, endpoint: CoreEndpointRecord
) -> CoreRpcPin:
    """Recheck the approved Core and live parent immediately before launch."""
    from herdr_master.herdr.core_client import CoreEndpoint
    from herdr_master.pipeline.ergo_core_transport import (
        open_pinned_endpoint,
        pin_rpc,
        pin_terminal,
    )

    created_ms = _parent_created_ms(parent_generation)
    pinned_endpoint = CoreEndpoint(Path(endpoint.socket_path), endpoint.dev, endpoint.ino)
    try:
        conn = await open_pinned_endpoint(pinned_endpoint, timeout=10.0)
    except Exception as exc:
        raise WorkerDispatchError(
            "parent_mismatch", f"Core endpoint is not the approved core: {exc}"
        ) from exc
    try:
        hello = await conn.call("hello", {"framed": False})
        pinned = pin_rpc(hello)
        if pinned.core_id != endpoint.identity or pinned.generation != endpoint.generation:
            raise WorkerDispatchError(
                "parent_mismatch",
                "Core generation or identity differs from the approved endpoint.",
            )
        payload = await conn.call("terminal.get", {"terminal": parent_id})
        identity = pin_terminal(payload)
    except WorkerDispatchError:
        raise
    except Exception as exc:
        raise WorkerDispatchError("parent_mismatch", f"Approved parent is not live: {exc}") from exc
    finally:
        closer = getattr(conn, "aclose", None)
        if closer is not None:
            await closer()
    if (
        identity.address != parent_id
        or identity.state != "live"
        or identity.created_ms != created_ms
    ):
        raise WorkerDispatchError(
            "parent_mismatch", "Approved parent is not the live coordinator terminal."
        )
    return pinned


def _parse_core_documents(
    manifest_doc: object, approval_doc: object
) -> tuple[CoreWorkerManifest, CoreWorkerApproval]:
    if isinstance(approval_doc, dict) and approval_doc.get("approver_type") not in (None, "human"):
        raise WorkerDispatchError(
            "invalid_approver", "Core approval requires an explicit human approver."
        )
    try:
        manifest = CoreWorkerManifest.model_validate(manifest_doc)
    except ValidationError as exc:
        raise WorkerDispatchError("invalid_manifest", str(exc)) from exc
    try:
        approval = CoreWorkerApproval.model_validate(approval_doc)
    except ValidationError as exc:
        if "approver_type" in str(exc):
            raise WorkerDispatchError(
                "invalid_approver", "Core approval requires an explicit human approver."
            ) from exc
        raise WorkerDispatchError("invalid_approval", str(exc)) from exc
    return manifest, approval


def _core_receipt(
    manifest: CoreWorkerManifest,
    task: CoreWorkerTask,
    *,
    state: str,
    terminal_id: str | None,
) -> dict[str, object]:
    return {
        "backend": "core",
        "terminal_id": terminal_id,
        "state": state,
        "run_id": manifest.run_id,
        "task_id": task.id,
        "attempt": task.attempt,
    }


def _core_binding(manifest: CoreWorkerManifest):
    from herdr_master.pipeline.core_run_state import CoreRunBinding

    return CoreRunBinding(
        manifest.run_id,
        core_endpoint_binding(manifest.endpoint),
        manifest.parent_terminal_id,
        manifest.parent_generation,
        manifest.worktree,
        manifest.branch,
        {
            "core_id": manifest.endpoint.identity,
            "generation": manifest.endpoint.generation,
        },
    )


def _write_private_brief(run_dir: str, task: CoreWorkerTask) -> Path:
    """Write the approved prompt as a private brief. Never pass it as launch text."""
    root = Path(run_dir) / "briefs"
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    path = root / f"{task.id}-{task.attempt}.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(task.prompt)
    return path


async def _launch_reserved(
    manifest: CoreWorkerManifest,
    task: CoreWorkerTask,
    state: object,
    *,
    executable: str,
    name: str | None,
    token: str,
    authority_attempt_id: str,
    attempt_label: str = "ergo.authority_attempt",
) -> str:
    rpc = await _confirm_core_parent(
        manifest.parent_terminal_id, manifest.parent_generation, manifest.endpoint
    )
    from herdr_master.herdr.core_client import CoreEndpoint
    from herdr_master.pipeline.ergo_core_transport import (
        CoreErgoAdapter,
        assert_same_core,
        open_pinned_endpoint,
    )

    async def connect(pinned: CoreEndpoint) -> Any:
        conn = await open_pinned_endpoint(pinned, timeout=10.0)
        try:
            assert_same_core(rpc, await conn.call("hello", {"framed": False}))
        except BaseException:
            await conn.aclose()
            raise
        return conn

    brief = _write_private_brief(manifest.run_dir, task)
    adapter = CoreErgoAdapter(
        CoreEndpoint(
            Path(manifest.endpoint.socket_path),
            manifest.endpoint.dev,
            manifest.endpoint.ino,
        ),
        connect=connect,
        trusted_executables={task.kind: Path(executable)},
    )
    launched = await adapter.launch(
        kind=task.kind,
        model=task.model,
        brief_path=brief,
        cwd=manifest.worktree,
        worktree=manifest.worktree,
        parent=manifest.parent_terminal_id,
        parent_created_ms=_parent_created_ms(manifest.parent_generation),
        executable=executable,
        run_id=manifest.run_id,
        task_id=task.id,
        attempt=task.attempt,
        role="coder",
        effort=task.effort,
        name=name,
        labels={"ergo.token": token, attempt_label: authority_attempt_id},
    )
    launched_address = launched.identity.address
    if launched.identity.state != "live":
        from herdr_master.pipeline.ergo_core_transport import CoreTransportError

        raise CoreTransportError(
            "launch_not_live",
            "Core terminal is not live; inspect before retrying.",
            address=launched_address,
        )
    try:
        observed = await state.record_launch(
            adapter, launched.rpc, "coder", task.id, task.attempt, launched.identity
        )
    except Exception as exc:
        from herdr_master.pipeline.ergo_core_transport import CoreTransportError

        raise CoreTransportError(
            "rpc_failed",
            "Spawn was sent but the ledger observation is unknown.",
            address=launched_address,
        ) from exc
    if (
        observed is None
        or observed.state != "live"
        or not launched.identity.matches(observed)
        or not observed.labels.contains({attempt_label: authority_attempt_id})
    ):
        raise WorkerDispatchError("authority_hold", "Core launch identity could not be verified.")
    return observed.address


@dataclass(frozen=True)
class _PreparedCoreContext:
    manifest: CoreWorkerManifest
    task: CoreWorkerTask
    authority_request: dict[str, Any]
    authority_response: dict[str, Any]
    executable: str


def _prepare_core_context(
    manifest_doc: object,
    approval_doc: object,
    approval_path: Path,
    task_id: str,
    reference_path: Path | None,
) -> _PreparedCoreContext:
    """Require both the local attestation and the authority's exact task decision."""
    if reference_path is None:
        raise WorkerDispatchError("authority_required", "Core requires --frozen-reference.")
    manifest, approval = _parse_core_documents(manifest_doc, approval_doc)
    assert_approval_in_run(approval_path, manifest.run_dir)
    if (
        approval.run_id != manifest.run_id
        or approval.snapshot_digest != manifest.snapshot_digest
        or approval.manifest_digest != canonical_digest(manifest.model_dump(mode="json"))
    ):
        raise WorkerDispatchError("approval_mismatch", "Approval does not bind this Core manifest.")
    return _verify_enrolled_core_task(manifest, task_id, reference_path)


def verify_core_attestation_tasks(manifest: CoreWorkerManifest, reference_path: Path) -> None:
    """Check every task against bound authority approval before recording an attestation."""
    for task in manifest.tasks:
        _verify_enrolled_core_task(manifest, task.id, reference_path)


def _verify_enrolled_core_task(
    manifest: CoreWorkerManifest, task_id: str, reference_path: Path
) -> _PreparedCoreContext:
    """Verify exact authority approval and current safety gates without reserving or launching."""
    from herdr_master.pin_authority import task_binding
    from herdr_master.pipeline.bootstrap import parse_frozen_run_reference
    from herdr_master.pipeline.launcher import authority_request, query_enrolled_contract
    from herdr_master.pipeline.squad import canonical_contract_digest, validated_frozen_eligibility

    try:
        _canonical_dir(manifest.worktree, label="Worktree")
        _canonical_dir(manifest.run_dir, label="Run directory")
        matches = [task for task in manifest.tasks if task.id == task_id]
        if len(matches) != 1 or len({task.id for task in manifest.tasks}) != len(manifest.tasks):
            raise WorkerDispatchError("unknown_task", "Task ID must be unique in the manifest.")
        task = matches[0]
        policy = load_core_run_policy(manifest)
        content = policy.frozen_content
        if not isinstance(content, dict):
            raise WorkerDispatchError("unverified_context", "Original frozen content is required.")
        reference = parse_frozen_run_reference(_read_json(reference_path))
        enrolled = query_enrolled_contract(reference)
        comparison = enrolled["comparison"]
        eligibility = validated_frozen_eligibility(content)
        if (
            canonical_digest(content) != reference.frozen_content_digest
            or eligibility != enrolled["frozen_eligibility"]
            or content.get("eligibility_digest") != enrolled["eligibility_digest"]
            or comparison.get("worktree") != manifest.worktree
            or comparison.get("backend") != "core"
            or comparison.get("profile") != manifest.worker_mode
            or comparison.get("agy_mode") != eligibility["agy_mode"]
        ):
            raise WorkerDispatchError(
                "authority_mismatch", "Enrollment differs from Core frozen context."
            )
        pool = canonical_frozen_worker_pool(content)
        projected = [
            {
                "kind": row["kind"],
                "model": row["model"],
                "enabled": row["enabled"],
                "order": row.get("order", i),
            }
            for i, row in enumerate(pool)
        ]
        if projected != comparison.get("worker_bindings"):
            raise WorkerDispatchError("authority_mismatch", "Frozen pool differs from enrollment.")
        item = {
            "task_id": task.id,
            "role": "worker",
            "kind": task.kind,
            "model": task.model,
            "applied_effort": task.effort,
        }
        # The authority checks these exact local document digests against the
        # approval for the enrolled revision; the Core ledger keeps its own ID.
        request = {
            **item,
            "task_digest": canonical_contract_digest(task_binding(item)),
            "run_id": reference.run_id,
            "revision": reference.revision,
            "repository": comparison["repository"],
            "worktree": manifest.worktree,
            "backend": "core",
            "host": comparison["host"],
            "profile": manifest.worker_mode,
            "agy_mode": eligibility["agy_mode"],
            "manifest_digest": canonical_digest(manifest.model_dump(mode="json")),
            "snapshot_digest": manifest.snapshot_digest,
            "run_policy_digest": manifest.run_policy_digest,
        }
        decision = authority_request("runtime", "verify_approved_task", request)
        if (
            decision.get("code") != "approved_task_verified"
            or decision.get("attempt_mutated") is not False
            or decision.get("binding") != {"kind": task.kind, "model": task.model}
            or decision.get("applied_effort") != task.effort
            or decision.get("frozen_eligibility") != eligibility
            or decision.get("eligibility_digest") != enrolled["eligibility_digest"]
        ):
            raise WorkerDispatchError(
                "authority_mismatch", "Authority decision differs from exact task."
            )
        pins = decision.get("worker_list_eligibility")
        efforts = decision.get("pin_exceptions")
        if (
            not isinstance(pins, dict)
            or type(pins.get("pinned")) is not bool
            or pins.get("affects_effort") is not False
            or not isinstance(efforts, dict)
            or efforts.get("worker_list_pin_affects_effort") is not False
            or type(efforts.get("encoded_fixed")) is not bool
        ):
            raise WorkerDispatchError(
                "authority_mismatch", "Invalid authority exception decisions."
            )
        source = pins.get("source") if pins["pinned"] else None
        if pins["pinned"] and not isinstance(source, str):
            raise WorkerDispatchError("authority_mismatch", "Missing list pin source.")
        fixed, role_effort = efforts.get("explicit_effort"), efforts.get("enrolled_effort")
        if any(value is not None and value != task.effort for value in (fixed, role_effort)):
            raise WorkerDispatchError("authority_mismatch", "Effort exception differs from task.")
        explicit = fixed if fixed is not None else role_effort
        current = policy_snapshot(Path(manifest.worktree))
        if (
            isinstance(current.get("harnesses"), dict)
            and current["harnesses"].get(task.kind) is False
        ):
            raise WorkerDispatchError("harness_disabled", "Current harness is disabled.")
        executable = resolve_core_executable(task.kind)
        if (
            core_launch_fingerprint(task.kind, task.model, task.effort, executable)
            != task.launch_fingerprint
        ):
            raise WorkerDispatchError("approval_mismatch", "Core launch fingerprint differs.")
        preflight_worker_assignment(
            mode="core",
            kind=task.kind,
            model=task.model,
            effort=task.effort,
            worker_mode=manifest.worker_mode,
            difficulty=task.difficulty,
            snapshot={
                "available": eligibility["available"],
                "ratings": eligibility["ratings"],
                "harnesses": eligibility["harnesses"],
            },
            pool=_routes_from_canonical_pool(pool),
            pin_source=source,
            workers_pinned=source is not None,
            effort_pin_source="authorized_run" if explicit is not None else None,
            pinned_effort=explicit,
            encoded_fixed=efforts["encoded_fixed"],
            encoded_pin_source="authorized_run" if efforts["encoded_fixed"] else None,
            approved_profile=manifest.worker_mode,
        )
        asyncio.run(
            _confirm_core_parent(
                manifest.parent_terminal_id, manifest.parent_generation, manifest.endpoint
            )
        )
        return _PreparedCoreContext(manifest, task, request, decision, executable)
    except (CatalogError, ValueError, KeyError, TypeError, OSError) as exc:
        raise WorkerDispatchError(
            "authority_unavailable", f"Core authority gate failed: {exc}"
        ) from exc


def _core_readonly_gate(
    manifest_doc: object,
    approval_doc: object,
    approval_path: Path,
    task_id: str,
    reference_path: Path | None,
) -> dict[str, object]:
    """Authenticate the approved Core task; this slice never reserves or launches."""
    prepared = _prepare_core_context(
        manifest_doc, approval_doc, approval_path, task_id, reference_path
    )
    return {
        "ok": True,
        "approved_task_verified": True,
        "launched": False,
        "reservation": False,
        "task_id": prepared.task.id,
        "message": "Read-only Core gate; controlled launch is not enabled.",
    }


async def _observe_core_attempt(
    prepared: _PreparedCoreContext, state: Any, attempt_id: str
) -> tuple[str, str]:
    from herdr_master.herdr.core_client import CoreEndpoint
    from herdr_master.pipeline.ergo_core_transport import CoreErgoAdapter

    manifest, task = prepared.manifest, prepared.task
    endpoint = manifest.endpoint
    rpc = await _confirm_core_parent(
        manifest.parent_terminal_id, manifest.parent_generation, endpoint
    )
    records = [
        row
        for row in state.attempts()
        if (row.role, row.task_id, row.attempt) == ("coder", task.id, task.attempt)
    ]
    if len(records) != 1:
        raise WorkerDispatchError("authority_hold", "Missing unique Core attempt record.")
    record = records[0]
    if (
        not record.address
        or not record.generation
        or record.approved_digest != prepared.authority_request["manifest_digest"]
    ):
        raise WorkerDispatchError("authority_hold", "Core attempt lacks approved identity.")
    adapter = CoreErgoAdapter(
        CoreEndpoint(Path(endpoint.socket_path), endpoint.dev, endpoint.ino),
        trusted_executables={task.kind: Path(prepared.executable)},
    )
    identity = await adapter.get_terminal(rpc, record.address)
    labels = {
        **state.labels(record),
        "herdr.task": task.id,
        "ergo.authority_attempt": attempt_id,
    }
    if (
        identity is None
        or identity.address != record.address
        or identity.address == manifest.parent_terminal_id
        or str(identity.created_ms) != record.generation
        or identity.parent != manifest.parent_terminal_id
        or identity.cwd != manifest.worktree
        or identity.state != "live"
        or not identity.labels.contains(labels)
    ):
        raise WorkerDispatchError("authority_hold", "Core terminal incarnation is not verified.")
    await _confirm_core_parent(manifest.parent_terminal_id, manifest.parent_generation, endpoint)
    return identity.address, "core-v1:" + canonical_digest(
        {
            "endpoint": endpoint.model_dump(mode="json"),
            "parent": manifest.parent_terminal_id,
            "parent_generation": manifest.parent_generation,
            "address": identity.address,
            "created_ms": identity.created_ms,
            "argv": identity.argv,
            "cwd": identity.cwd,
            "program_identity": identity.program_identity,
            "labels": labels,
        }
    )


def _dispatch_core_local(manifest_doc: object, approval_doc: object, approval_path: Path, task_id: str) -> dict[str, object]:
    """Launch once using a self-reported local human approval, not service authority."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    manifest, approval = _parse_core_documents(manifest_doc, approval_doc)
    if len(manifest.tasks) != 1:
        raise WorkerDispatchError("invalid_manifest", "Local approval requires exactly one task.")
    policy = load_core_run_policy(manifest)
    task = validate_core_assignment(
        manifest, approval, task_id, policy_snapshot(Path(manifest.worktree)), policy,
        approval_path=approval_path, local_human_approved=True,
    )
    executable = resolve_core_executable(task.kind)
    asyncio.run(_confirm_core_parent(manifest.parent_terminal_id, manifest.parent_generation, manifest.endpoint))
    state = CoreRunState.open(manifest.run_dir, _core_binding(manifest))
    if not state.watcher_ready():
        raise WorkerDispatchError("watcher_not_ready", "Core child watcher is not ready.")
    if core_launch_fingerprint(task.kind, task.model, task.effort, executable) != task.launch_fingerprint:
        raise WorkerDispatchError("approval_mismatch", "Core launch executable changed.")
    try:
        reserved = state.reserve("coder", task.id, task.attempt, approved_digest=approval.manifest_digest)
        address = asyncio.run(_launch_reserved(
            manifest, task, state, executable=executable,
            name=reserved.name if _LAUNCH_NAME.fullmatch(reserved.name) else None,
            token=reserved.launch_token, authority_attempt_id=reserved.launch_token,
            attempt_label="ergo.local_attempt",
        ))
    except Exception as exc:
        raise WorkerDispatchError("local_hold", "Core attempt may be reserved or sent; reconcile before retrying.") from exc
    receipt = _core_receipt(manifest, task, state="confirmed", terminal_id=address)
    receipt.update({"approval_scope": "local_self_reported_human", "identity_authenticated": False})
    return receipt


def _dispatch_core(prepared: _PreparedCoreContext) -> dict[str, object]:
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.launcher import authority_request

    manifest, task = prepared.manifest, prepared.task
    try:
        state = CoreRunState.open(manifest.run_dir, _core_binding(manifest))
        decision = authority_request("runtime", "verify_reserve", prepared.authority_request)
    except Exception as exc:
        raise WorkerDispatchError(
            "authority_hold", "Core reservation could not be verified; do not retry blindly."
        ) from exc

    attempt_id = decision.get("attempt_id")
    if not isinstance(attempt_id, str) or re.fullmatch(r"[0-9a-f]{32}", attempt_id) is None:
        raise WorkerDispatchError("authority_hold", "Missing valid authority attempt ID.")
    code = decision.get("code")
    fresh = code == "reserved"
    try:
        exact_fields = (
            "binding",
            "applied_effort",
            "frozen_eligibility",
            "eligibility_digest",
            "worker_list_eligibility",
            "pin_exceptions",
        )
        if decision.get("reservation_is_launch") is not False or any(
            key not in decision or decision[key] != prepared.authority_response[key]
            for key in exact_fields
        ):
            raise WorkerDispatchError(
                "authority_hold", "Authority decision differs from preflight."
            )
        if code == "resume_existing" and decision.get("new_attempt_created") is False:
            address, identity = asyncio.run(_observe_core_attempt(prepared, state, attempt_id))
            if identity != decision.get("backend_identity"):
                raise WorkerDispatchError(
                    "authority_hold", "Recorded Core identity does not match."
                )
            return _core_receipt(manifest, task, state="resume_existing", terminal_id=address)
        if not fresh or decision.get("action") != "do_not_treat_as_launch":
            raise WorkerDispatchError("authority_hold", "No fresh Core reservation was granted.")
        if not state.watcher_ready():
            raise WorkerDispatchError("watcher_not_ready", "Core child watcher is not ready.")
        if (
            resolve_core_executable(task.kind) != prepared.executable
            or core_launch_fingerprint(task.kind, task.model, task.effort, prepared.executable)
            != task.launch_fingerprint
        ):
            raise WorkerDispatchError("authority_hold", "Core launch executable changed.")
        reserved = state.reserve(
            "coder",
            task.id,
            task.attempt,
            approved_digest=prepared.authority_request["manifest_digest"],
        )
        launched_address = asyncio.run(
            _launch_reserved(
                manifest,
                task,
                state,
                executable=prepared.executable,
                name=reserved.name if _LAUNCH_NAME.fullmatch(reserved.name) else None,
                token=reserved.launch_token,
                authority_attempt_id=attempt_id,
            )
        )
        address, identity = asyncio.run(_observe_core_attempt(prepared, state, attempt_id))
        if address != launched_address:
            raise WorkerDispatchError("authority_hold", "Core launch address changed.")
        observed = authority_request(
            "runtime",
            "observe_backend_identity",
            {
                "attempt_id": attempt_id,
                "backend_identity": identity,
            },
        )
        if (
            observed.get("code") != "identity_recorded"
            or observed.get("action") != "resume_existing"
            or observed.get("attempt_id") != attempt_id
            or observed.get("backend_identity") != identity
        ):
            raise WorkerDispatchError("authority_hold", "Authority did not confirm Core identity.")
        return _core_receipt(manifest, task, state="confirmed", terminal_id=address)
    except Exception as exc:
        if fresh:
            try:
                authority_request("runtime", "report_ambiguous", {"attempt_id": attempt_id})
            except Exception:
                # The durable reservation still blocks if reporting fails.
                pass
        raise WorkerDispatchError(
            "authority_hold", f"Core attempt {attempt_id} requires reconciliation; no retry."
        ) from exc
