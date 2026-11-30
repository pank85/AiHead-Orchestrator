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
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from herdr_master.core.available_models import enabled_model_ids
from herdr_master.core.catalog import (
    CORE_BYPASS_FLAGS,
    CatalogError,
    describe_herdr_agent,
    ensure_herdr_routable,
)
from herdr_master.core.config import load_effective_models_state
from herdr_master.core.model_ratings import effective_worker_tier, lookup_rating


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
    tasks: list[WorkerTask] = Field(min_length=1)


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
) -> WorkerRunPolicy | CoreWorkerRunPolicy:
    """Resolve run inputs exactly as squad creation does, without guessing overrides."""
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
        )
    from herdr_master.pipeline.squad import resolve_squad

    worktree = Path(worktree).resolve(strict=True)
    squad_path = Path(run_squad_path).resolve(strict=True) if run_squad_path is not None else None
    resolved = resolve_squad(
        worktree,
        mode=mode,
        native_harness=native_host,
        run_squad_path=squad_path,
        overrides={"workers": workers_override} if workers_override is not None else None,
    )
    return WorkerRunPolicy(
        schema_version=1,
        run_id=run_id,
        worktree=str(worktree),
        mode=mode,
        native_host=native_host,
        run_squad_path=str(squad_path) if squad_path else None,
        workers_override=workers_override,
        override_provenance="explicit" if workers_override is not None else "none",
        worker_pool=[
            WorkerRoute(kind=b.kind.value, model=b.model, enabled=b.enabled)
            for b in resolved.squad.worker_pool
        ],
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
    """Re-read and validate the approved run policy from its bound path."""
    try:
        policy = WorkerRunPolicy.model_validate(_read_json(Path(manifest.run_policy_path)))
        validate_run_policy(manifest, policy)
        resolved = create_run_policy(
            run_id=policy.run_id,
            worktree=Path(policy.worktree),
            mode=policy.mode,
            native_host=policy.native_host,
            run_squad_path=Path(policy.run_squad_path) if policy.run_squad_path else None,
            workers_override=policy.workers_override,
        )
        if resolved != policy:
            raise WorkerDispatchError("run_policy_unbound", "Resolved run pool changed; reapprove.")
        return policy
    except (OSError, ValueError, CatalogError, ValidationError, WorkerDispatchError) as exc:
        raise WorkerDispatchError("run_policy_unbound", f"Cannot bind run policy: {exc}") from exc


def validate_worker_assignment(
    manifest: WorkerManifest,
    approval: WorkerApproval,
    task_id: str,
    snapshot: dict[str, object],
    run_policy: WorkerRunPolicy,
) -> WorkerTask:
    """Pure approval and eligibility gate against one resolved policy snapshot."""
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
    if manifest.mode != "herdr":
        raise WorkerDispatchError(
            "native_unsupported",
            "Native controlled dispatch lacks tool interception; "
            "use a supported controlled Herdr run.",
        )
    from herdr_master.core.available_models import AvailableModels
    from herdr_master.core.model_ratings import validate_ratings_map

    try:
        available = (
            AvailableModels.model_validate(snapshot["available"])
            if snapshot["available"] is not None
            else None
        )
        ratings = validate_ratings_map(snapshot["ratings"])
        if task.kind != task.kind.strip().lower() or task.model != task.model.strip():
            raise WorkerDispatchError(
                "invalid_binding", "Binding must use exact normalized harness and model IDs."
            )
        harnesses_cfg = snapshot.get("harnesses")
        if isinstance(harnesses_cfg, dict) and harnesses_cfg.get(task.kind, True) is False:
            raise WorkerDispatchError(
                "harness_disabled",
                f"Harness '{task.kind}' is disabled in [models.harnesses].",
            )
        if not any(
            row.enabled and row.kind == task.kind and row.model == task.model
            for row in run_policy.worker_pool
        ):
            raise WorkerDispatchError(
                "not_in_worker_pool", "Model is not in the approved run pool."
            )
        allow = enabled_model_ids(available, "herdr", task.kind)
        if allow is not None and task.model not in allow:
            raise WorkerDispatchError(
                "not_allowed", "Model is absent from the effective allowlist."
            )
        ensure_herdr_routable(
            task.kind, task.model, task.effort, role="worker", require_effort=True
        )
        rating = lookup_rating(ratings, task.kind, task.model)
        if rating is None:
            raise WorkerDispatchError("unknown_tier", "No rating for exact worker binding.")
        tier = effective_worker_tier(rating)
        if tier not in (1, 2, 3):
            raise WorkerDispatchError("unknown_tier", "Worker tier is unknown.")
        from herdr_master.pipeline.squad import worker_tier_allowed

        very_hard = classify_difficulty(task.difficulty)
        if not worker_tier_allowed(tier, very_hard=very_hard, worker_mode=manifest.worker_mode):
            raise WorkerDispatchError(
                "ineligible_tier",
                "Tier 3 is not eligible for ordinary work unless very-hard facts qualify "
                f"the task or the approved worker_mode is quality (mode: {manifest.worker_mode}).",
            )
    except WorkerDispatchError:
        raise
    except (ValueError, TypeError, KeyError, CatalogError) as exc:
        raise WorkerDispatchError("invalid_policy", str(exc)) from exc
    return task


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerDispatchError("invalid_file", f"Cannot read {path}: {exc}") from exc


def _worker_descriptor(kind: str, model: str, effort: str | None) -> dict[str, object]:
    """Worker launch descriptor. Controlled dispatch never grants a permission bypass."""
    descriptor = describe_herdr_agent(kind, model, effort, "worker", skip_permissions=False)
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


def dispatch_worker(*, manifest_path: Path, task_id: str, approval_path: Path) -> dict[str, object]:
    """Validate and start the exact approved assignment through its declared backend."""
    manifest_doc = _read_json(manifest_path)
    approval_doc = _read_json(approval_path)
    if (
        isinstance(manifest_doc, dict)
        and type(manifest_doc.get("schema_version")) is int
        and manifest_doc["schema_version"] == 2
    ):
        return _dispatch_core(manifest_doc, approval_doc, approval_path, task_id)
    try:
        manifest = WorkerManifest.model_validate(manifest_doc)
        approval = WorkerApproval.model_validate(approval_doc)
    except ValidationError as exc:
        raise WorkerDispatchError("invalid_manifest", str(exc)) from exc
    try:
        validate_worker_assignment(
            manifest,
            approval,
            task_id,
            policy_snapshot(Path(manifest.worktree)),
            load_run_policy(manifest),
        )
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
    from herdr_master.pipeline.squad import resolve_squad

    worktree = Path(worktree).resolve(strict=True)
    run_dir_path = Path(run_dir).resolve(strict=True)
    if not run_dir_path.is_dir():
        raise ValueError("--run-dir must be an existing directory.")
    squad_path = Path(run_squad_path).resolve(strict=True) if run_squad_path is not None else None
    resolved = resolve_squad(
        worktree,
        mode="core",
        native_harness=None,
        run_squad_path=squad_path,
        overrides={"workers": workers_override} if workers_override is not None else None,
    )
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
        worker_pool=[
            WorkerRoute(kind=binding.kind.value, model=binding.model, enabled=binding.enabled)
            for binding in resolved.squad.worker_pool
        ],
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
    """Re-read and re-resolve the approved Core run policy from its bound path."""
    try:
        policy = CoreWorkerRunPolicy.model_validate(_read_json(Path(manifest.run_policy_path)))
        validate_core_policy(manifest, policy)
        resolved = create_run_policy(
            run_id=policy.run_id,
            worktree=Path(policy.worktree),
            mode="core",
            native_host=None,
            run_squad_path=Path(policy.run_squad_path) if policy.run_squad_path else None,
            workers_override=policy.workers_override,
            run_dir=Path(policy.run_dir),
            branch=policy.branch,
            parent_terminal_id=policy.parent_terminal_id,
            parent_generation=policy.parent_generation,
            endpoint_socket=policy.endpoint.socket_path,
            endpoint_identity=policy.endpoint.identity,
            endpoint_session=policy.endpoint.session,
            endpoint_dev=policy.endpoint.dev,
            endpoint_ino=policy.endpoint.ino,
            endpoint_generation=policy.endpoint.generation,
        )
        if resolved != policy:
            raise WorkerDispatchError("run_policy_unbound", "Resolved run pool changed; reapprove.")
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
    from herdr_master.core.available_models import AvailableModels
    from herdr_master.core.model_ratings import validate_ratings_map

    try:
        available = (
            AvailableModels.model_validate(snapshot["available"])
            if snapshot["available"] is not None
            else None
        )
        ratings = validate_ratings_map(snapshot["ratings"])
        if task.kind != task.kind.strip().lower() or task.model != task.model.strip():
            raise WorkerDispatchError(
                "invalid_binding", "Binding must use exact normalized harness and model IDs."
            )
        if not task.effort or task.effort != task.effort.strip():
            raise WorkerDispatchError(
                "invalid_binding", "Core worker effort must be exact and nonblank."
            )
        harnesses_cfg = snapshot.get("harnesses")
        if isinstance(harnesses_cfg, dict) and harnesses_cfg.get(task.kind, True) is False:
            raise WorkerDispatchError(
                "harness_disabled",
                f"Harness '{task.kind}' is disabled in [models.harnesses].",
            )
        if not any(
            row.enabled and row.kind == task.kind and row.model == task.model
            for row in run_policy.worker_pool
        ):
            raise WorkerDispatchError(
                "not_in_worker_pool", "Model is not in the approved run pool."
            )
        allow = enabled_model_ids(available, "core", task.kind)
        accepted = _accepted_launch_models(task.kind, task.model, task.effort)
        if allow is not None and not accepted.intersection(allow):
            raise WorkerDispatchError(
                "not_allowed", "Model is absent from the effective allowlist."
            )
        executable = resolve_core_executable(task.kind)
        approved = task.launch_fingerprint
        if core_launch_fingerprint(task.kind, task.model, task.effort, executable) != approved:
            raise WorkerDispatchError(
                "approval_mismatch",
                "Launch fingerprint differs from the approved executable, model, or flag mapping.",
            )
        ensure_herdr_routable(
            task.kind, task.model, task.effort, role="worker", require_effort=True
        )
        rating = lookup_rating(ratings, task.kind, task.model)
        if rating is None:
            raise WorkerDispatchError("unknown_tier", "No rating for exact worker binding.")
        tier = effective_worker_tier(rating)
        if tier not in (1, 2, 3):
            raise WorkerDispatchError("unknown_tier", "Worker tier is unknown.")
        from herdr_master.pipeline.squad import worker_tier_allowed

        very_hard = classify_difficulty(task.difficulty)
        if not worker_tier_allowed(tier, very_hard=very_hard, worker_mode=manifest.worker_mode):
            raise WorkerDispatchError(
                "ineligible_tier",
                "Tier 3 is not eligible for ordinary work unless very-hard facts qualify "
                f"the task or the approved worker_mode is quality (mode: {manifest.worker_mode}).",
            )
    except WorkerDispatchError:
        raise
    except (ValueError, TypeError, KeyError, CatalogError) as exc:
        raise WorkerDispatchError("invalid_policy", str(exc)) from exc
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
) -> None:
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
        raise WorkerDispatchError(
            "parent_mismatch", f"Approved parent is not live: {exc}"
        ) from exc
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
):
    await _confirm_core_parent(
        manifest.parent_terminal_id, manifest.parent_generation, manifest.endpoint
    )
    from herdr_master.herdr.core_client import CoreEndpoint
    from herdr_master.pipeline.ergo_core_transport import CoreErgoAdapter

    brief = _write_private_brief(manifest.run_dir, task)
    adapter = CoreErgoAdapter(
        CoreEndpoint(
            Path(manifest.endpoint.socket_path),
            manifest.endpoint.dev,
            manifest.endpoint.ino,
        ),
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
        labels={"ergo.token": token},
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
    if observed is None:
        return launched_address, None
    return observed.address, observed


def _uncertain_spawn(exc: BaseException) -> bool:
    """True only when a spawn RPC may already have been sent or a terminal exists."""
    from herdr_master.pipeline.ergo_core_transport import SPAWN_PENDING, CoreTransportError

    if not isinstance(exc, CoreTransportError):
        return False
    return exc.code in {SPAWN_PENDING, "rpc_failed", "launch_not_live", "identity_mismatch"} or (
        exc.address is not None
    )


def _dispatch_core(
    manifest_doc: object,
    approval_doc: object,
    approval_path: Path,
    task_id: str,
) -> dict[str, object]:
    manifest, approval = _parse_core_documents(manifest_doc, approval_doc)
    assert_approval_in_run(approval_path, manifest.run_dir)
    snapshot = policy_snapshot(Path(manifest.worktree))
    policy = load_core_run_policy(manifest)
    task = validate_core_assignment(
        manifest, approval, task_id, snapshot, policy, approval_path=approval_path
    )
    asyncio.run(
        _confirm_core_parent(
            manifest.parent_terminal_id, manifest.parent_generation, manifest.endpoint
        )
    )
    from herdr_master.pipeline.core_run_state import CoreRunState

    try:
        state = CoreRunState.open(manifest.run_dir, _core_binding(manifest))
    except ValueError as exc:
        raise WorkerDispatchError("run_unbound", str(exc)) from exc
    if not state.watcher_ready():
        raise WorkerDispatchError(
            "watcher_not_ready", "Core child watcher is not ready for this run."
        )
    try:
        reserved = state.reserve(
            "coder",
            task.id,
            task.attempt,
            approved_digest=canonical_digest(manifest.model_dump(mode="json")),
        )
    except ValueError as exc:
        if "already reserved" in str(exc) or "unresolved" in str(exc):
            raise WorkerDispatchError(
                "duplicate_attempt", "Attempt already reserved; reconcile before retry."
            ) from exc
        raise WorkerDispatchError("run_unbound", str(exc)) from exc
    try:
        snapshot = policy_snapshot(Path(manifest.worktree))
        policy = load_core_run_policy(manifest)
        task = validate_core_assignment(
            manifest, approval, task_id, snapshot, policy, approval_path=approval_path
        )
        executable = resolve_core_executable(task.kind)
        name = reserved.name if _LAUNCH_NAME.fullmatch(reserved.name) else None
        address, observed = asyncio.run(
            _launch_reserved(
                manifest,
                task,
                state,
                executable=executable,
                name=name,
                token=reserved.launch_token,
            )
        )
    except WorkerDispatchError:
        raise
    except Exception as exc:
        if not _uncertain_spawn(exc):
            raise WorkerDispatchError(
                getattr(exc, "code", "dispatch_failed"),
                f"Core launch rejected before spawn: {exc}",
            ) from exc
        address = getattr(exc, "address", None)
        try:
            state.mark_ambiguous("coder", task.id, task.attempt)
        except (ValueError, KeyError):
            pass
        return _core_receipt(
            manifest,
            task,
            state="ambiguous",
            terminal_id=address if isinstance(address, str) else None,
        )
    if observed is None or not isinstance(address, str) or not address:
        return _core_receipt(
            manifest,
            task,
            state="ambiguous",
            terminal_id=address if isinstance(address, str) else None,
        )
    return _core_receipt(manifest, task, state="confirmed", terminal_id=address)
