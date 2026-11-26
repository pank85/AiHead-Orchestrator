"""Controlled worker dispatch command; validation and launch stay together."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Annotated

import typer

worker_app = typer.Typer(
    help=(
        "Prepare and dispatch an approved worker assignment through controlled dispatch only; "
        "direct agent launches are not intercepted."
    ),
    no_args_is_help=True,
)
manifest_app = typer.Typer(help="Inspect a worker manifest.", no_args_is_help=True)
approval_app = typer.Typer(help="Record an external approval.", no_args_is_help=True)
run_policy_app = typer.Typer(help="Inspect resolved run policy records.", no_args_is_help=True)
worker_app.add_typer(run_policy_app, name="run-policy")
worker_app.add_typer(manifest_app, name="manifest")
worker_app.add_typer(approval_app, name="approval")


def _write_new_json(path: Path, document: object) -> None:
    """Publish private JSON atomically without overwriting an existing path."""
    payload = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _failure(exc: Exception) -> None:
    code = getattr(exc, "code", "invalid_input")
    sys.stdout.write(json.dumps({"ok": False, "code": code, "error": str(exc)}) + "\n")
    raise typer.Exit(1) from exc


def _load_manifest(path: Path):
    from herdr_master.pipeline.worker_dispatch import load_worker_manifest

    return load_worker_manifest(json.loads(path.read_text(encoding="utf-8")))


def _versioned_schema(*models: type) -> dict[str, object]:
    return {"oneOf": [model.model_json_schema() for model in models]}


def _inspect_manifest(manifest):
    if getattr(manifest, "schema_version", None) == 2:
        return _inspect_core_manifest(manifest)
    from herdr_master.core.model_ratings import (
        effective_worker_tier,
        lookup_rating,
        validate_ratings_map,
    )
    from herdr_master.pipeline.squad import tier_preference_rank
    from herdr_master.pipeline.worker_dispatch import (
        WorkerApproval,
        WorkerDispatchError,
        canonical_digest,
        classify_difficulty,
        load_run_policy,
        policy_snapshot,
        validate_worker_assignment,
    )

    run_policy = load_run_policy(manifest)
    snapshot = policy_snapshot(Path(manifest.worktree))
    snapshot_digest = canonical_digest(snapshot)
    manifest_digest = canonical_digest(manifest.model_dump(mode="json"))
    if snapshot_digest != manifest.snapshot_digest:
        raise WorkerDispatchError("policy_drift", "Current policy differs from manifest snapshot.")
    # A temporary object solely for preflight; it is never emitted or persisted as approval.
    preflight = WorkerApproval.model_validate(
        {
            "schema_version": 1,
            "approver_type": "human",
            "approver": "preflight only",
            "manifest_digest": manifest_digest,
            "snapshot_digest": snapshot_digest,
        }
    )
    ratings = validate_ratings_map(snapshot["ratings"])
    tasks = []
    for task in manifest.tasks:
        validate_worker_assignment(manifest, preflight, task.id, snapshot, run_policy)
        rating = lookup_rating(ratings, task.kind, task.model)
        tier = effective_worker_tier(rating) if rating is not None else None
        tasks.append(
            {
                "id": task.id,
                "scope": task.scope,
                "kind": task.kind,
                "model": task.model,
                "worker_tier": tier,
                "tier_preference_rank": tier_preference_rank(tier, manifest.worker_mode)
                if tier is not None
                else None,
                "effort": task.effort,
                "very_hard": classify_difficulty(task.difficulty),
                "difficulty": task.difficulty.model_dump(mode="json"),
            }
        )
    return {
        "worker_mode": manifest.worker_mode,
        "enforcement_scope": "controlled_dispatch_only",
        "manifest_digest": manifest_digest,
        "snapshot_digest": snapshot_digest,
        "manifest": manifest.model_dump(mode="json"),
        "run_policy": run_policy.model_dump(mode="json"),
        "tasks": tasks,
    }


def _inspect_core_manifest(manifest):
    from herdr_master.core.model_ratings import (
        effective_worker_tier,
        lookup_rating,
        validate_ratings_map,
    )
    from herdr_master.pipeline.squad import tier_preference_rank
    from herdr_master.pipeline.worker_dispatch import (
        CoreWorkerApproval,
        WorkerDispatchError,
        canonical_digest,
        classify_difficulty,
        load_core_run_policy,
        policy_snapshot,
        validate_core_assignment,
    )

    run_policy = load_core_run_policy(manifest)
    snapshot = policy_snapshot(Path(manifest.worktree))
    snapshot_digest = canonical_digest(snapshot)
    manifest_digest = canonical_digest(manifest.model_dump(mode="json"))
    if snapshot_digest != manifest.snapshot_digest:
        raise WorkerDispatchError("policy_drift", "Current policy differs from manifest snapshot.")
    preflight = CoreWorkerApproval.model_validate(
        {
            "schema_version": 2,
            "approver_type": "human",
            "approver": "preflight only",
            "manifest_digest": manifest_digest,
            "snapshot_digest": snapshot_digest,
            "run_id": manifest.run_id,
        }
    )
    ratings = validate_ratings_map(snapshot["ratings"])
    tasks = []
    for task in manifest.tasks:
        validate_core_assignment(manifest, preflight, task.id, snapshot, run_policy)
        rating = lookup_rating(ratings, task.kind, task.model)
        tier = effective_worker_tier(rating) if rating is not None else None
        tasks.append(
            {
                "id": task.id,
                "scope": task.scope,
                "kind": task.kind,
                "model": task.model,
                "worker_tier": tier,
                "tier_preference_rank": tier_preference_rank(tier, manifest.worker_mode)
                if tier is not None
                else None,
                "effort": task.effort,
                "very_hard": classify_difficulty(task.difficulty),
                "difficulty": task.difficulty.model_dump(mode="json"),
            }
        )
    return {
        "backend": "core",
        "worker_mode": manifest.worker_mode,
        "enforcement_scope": "controlled_dispatch_only",
        "manifest_digest": manifest_digest,
        "snapshot_digest": snapshot_digest,
        "manifest": manifest.model_dump(mode="json"),
        "run_policy": run_policy.model_dump(mode="json"),
        "tasks": tasks,
    }


@worker_app.command("snapshot")
def snapshot_cmd(
    worktree: Annotated[Path, typer.Option("--worktree", help="Absolute project worktree.")],
    output: Annotated[
        Path, typer.Option("--output", help="New snapshot file (never overwritten).")
    ],
) -> None:
    """Capture current policy and print the digest for the manifest."""
    from herdr_master.pipeline.worker_dispatch import canonical_digest, policy_snapshot

    try:
        if not worktree.is_absolute() or not worktree.is_dir():
            raise ValueError("--worktree must be an existing absolute directory")
        snapshot = policy_snapshot(worktree)
        digest = canonical_digest(snapshot)
        _write_new_json(output, snapshot)
        sys.stdout.write(
            json.dumps({"ok": True, "snapshot_digest": digest, "output": str(output)}) + "\n"
        )
    except (OSError, ValueError) as exc:
        _failure(exc)


@run_policy_app.command("schema")
def run_policy_schema_cmd() -> None:
    """Print the required resolved run-policy JSON schema."""
    from herdr_master.pipeline.worker_dispatch import CoreWorkerRunPolicy, WorkerRunPolicy

    schema = _versioned_schema(WorkerRunPolicy, CoreWorkerRunPolicy)
    sys.stdout.write(json.dumps(schema, indent=2) + "\n")


@run_policy_app.command("create")
def run_policy_create_cmd(
    run_id: Annotated[str, typer.Option("--run-id", help="Exact existing run ID.")],
    worktree: Annotated[Path, typer.Option("--worktree", help="Absolute run worktree.")],
    mode: Annotated[str, typer.Option("--mode", help="Actual run mode: herdr, native, or core.")],
    output: Annotated[Path, typer.Option("--output", help="New absolute run-policy file.")],
    native_host: Annotated[
        str | None, typer.Option("--native-host", help="Actual native host, if any.")
    ] = None,
    run_squad: Annotated[
        Path | None, typer.Option("--run-squad", help="Actual absolute frozen squad path, if any.")
    ] = None,
    workers: Annotated[
        str | None,
        typer.Option("--workers", help="Exact explicit workers override used by the run."),
    ] = None,
    run_dir: Annotated[Path | None, typer.Option("--run-dir", help="Core run directory.")] = None,
    branch: Annotated[str | None, typer.Option("--branch", help="Core worktree branch.")] = None,
    parent_terminal: Annotated[
        str | None, typer.Option("--parent-terminal", help="Exact Core parent terminal.")
    ] = None,
    parent_generation: Annotated[
        str | None, typer.Option("--parent-generation", help="Exact Core parent generation.")
    ] = None,
    endpoint_socket: Annotated[
        str | None, typer.Option("--endpoint-socket", help="Absolute Core socket path.")
    ] = None,
    endpoint_identity: Annotated[
        str | None, typer.Option("--endpoint-identity", help="Exact Core identity.")
    ] = None,
    endpoint_session: Annotated[
        str | None, typer.Option("--endpoint-session", help="Optional Core session label.")
    ] = None,
    endpoint_dev: Annotated[
        int | None, typer.Option("--endpoint-dev", help="Pinned Core socket device id.")
    ] = None,
    endpoint_ino: Annotated[
        int | None, typer.Option("--endpoint-ino", help="Pinned Core socket inode.")
    ] = None,
    endpoint_generation: Annotated[
        int | None,
        typer.Option("--endpoint-generation", help="Pinned Core RPC generation."),
    ] = None,
) -> None:
    """Resolve a record from actual run inputs; caller-supplied provenance is not authenticated."""
    from herdr_master.pipeline.worker_dispatch import (
        WorkerDispatchError,
        canonical_digest,
        create_run_policy,
    )

    try:
        if not run_id.strip() or mode not in ("herdr", "native", "core"):
            raise ValueError("A nonblank --run-id and --mode herdr, native, or core are required.")
        if not worktree.is_absolute() or not worktree.is_dir() or not output.is_absolute():
            raise ValueError(
                "--worktree must be an existing absolute directory and --output absolute."
            )
        if run_squad is not None and not run_squad.is_absolute():
            raise ValueError("--run-squad must be absolute.")
        core_flags = (
            run_dir,
            branch,
            parent_terminal,
            parent_generation,
            endpoint_socket,
            endpoint_identity,
            endpoint_session,
            endpoint_dev,
            endpoint_ino,
            endpoint_generation,
        )
        if mode == "core":
            if native_host:
                raise ValueError("Core mode does not take --native-host.")
            required = (
                branch,
                run_dir,
                parent_terminal,
                parent_generation,
                endpoint_socket,
                endpoint_identity,
            )
            pins = (endpoint_dev, endpoint_ino, endpoint_generation)
            if not all(required) or any(type(pin) is not int or pin < 0 for pin in pins):
                raise ValueError(
                    "Core run policy requires --run-dir, --branch, --parent-terminal, "
                    "--parent-generation, --endpoint-socket, --endpoint-identity, "
                    "--endpoint-dev, --endpoint-ino, and --endpoint-generation."
                )
        elif any(flag is not None for flag in core_flags):
            raise ValueError("Core identity flags are only valid with --mode core.")
        policy = create_run_policy(
            run_id=run_id,
            worktree=worktree,
            mode=mode,
            native_host=native_host,
            run_squad_path=run_squad,
            workers_override=workers,
            run_dir=run_dir,
            branch=branch,
            parent_terminal_id=parent_terminal,
            parent_generation=parent_generation,
            endpoint_socket=endpoint_socket,
            endpoint_identity=endpoint_identity,
            endpoint_session=endpoint_session,
            endpoint_dev=endpoint_dev,
            endpoint_ino=endpoint_ino,
            endpoint_generation=endpoint_generation,
        )
        document = policy.model_dump(mode="json")
        _write_new_json(output, document)
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "run_policy_path": str(output),
                    "run_policy_digest": canonical_digest(document),
                    "provenance_authenticated": False,
                }
            )
            + "\n"
        )
    except (OSError, ValueError, WorkerDispatchError) as exc:
        _failure(exc)


@run_policy_app.command("digest")
def run_policy_digest_cmd(
    path: Annotated[Path, typer.Option("--file", help="Resolved run-policy JSON file.")],
) -> None:
    """Compute a record digest; full provenance validation needs a bound manifest."""
    from herdr_master.pipeline.worker_dispatch import canonical_digest, load_run_policy_document

    try:
        if not path.is_absolute():
            raise ValueError("Run policy file path must be absolute.")
        policy = load_run_policy_document(json.loads(path.read_text(encoding="utf-8")))
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "run_policy_digest": canonical_digest(policy.model_dump(mode="json")),
                    "run_policy_path": str(path),
                    "provenance_validated": False,
                }
            )
            + "\n"
        )
    except (OSError, ValueError) as exc:
        _failure(exc)


@manifest_app.command("schema")
def manifest_schema_cmd() -> None:
    """Print the exact versioned manifest JSON schema; no approval is created."""
    from herdr_master.pipeline.worker_dispatch import CoreWorkerManifest, WorkerManifest

    schema = _versioned_schema(WorkerManifest, CoreWorkerManifest)
    sys.stdout.write(json.dumps(schema, indent=2) + "\n")


@manifest_app.command("validate")
def manifest_validate_cmd(
    manifest: Annotated[Path, typer.Option("--manifest", help="Manifest JSON to inspect.")],
) -> None:
    """Preflight all tasks against current policy; this does not approve them."""
    from herdr_master.pipeline.worker_dispatch import WorkerDispatchError

    try:
        result = _inspect_manifest(_load_manifest(manifest))
        sys.stdout.write(json.dumps({"ok": True, "approved": False, **result}) + "\n")
    except (OSError, ValueError, WorkerDispatchError) as exc:
        _failure(exc)


@approval_app.command("create")
def approval_create_cmd(
    manifest: Annotated[Path, typer.Option("--manifest")],
    manifest_digest: Annotated[
        str, typer.Option("--manifest-digest", help="Digest externally approved.")
    ],
    snapshot_digest: Annotated[
        str, typer.Option("--snapshot-digest", help="Policy digest externally approved.")
    ],
    approver_type: Annotated[
        str,
        typer.Option("--approver-type", help="human or aihead; self-reported, not authenticated."),
    ],
    approver: Annotated[
        str, typer.Option("--approver", help="Name of external approver; not authenticated.")
    ],
    output: Annotated[Path, typer.Option("--output", help="New approval file; never overwritten.")],
    confirm_approved: Annotated[
        bool,
        typer.Option(
            "--confirm-approved",
            help="Attest the named approver already approved both exact digests.",
        ),
    ] = False,
) -> None:
    """Record an existing external approval; this command does not authenticate it."""
    from herdr_master.pipeline.worker_dispatch import WorkerApproval, WorkerDispatchError

    try:
        if not confirm_approved:
            raise ValueError(
                "External approval of both digests must be confirmed with --confirm-approved."
            )
        if not approver.strip():
            raise ValueError("Approver must not be blank.")
        document = _load_manifest(manifest)
        inspected = _inspect_manifest(document)
        if (
            manifest_digest != inspected["manifest_digest"]
            or snapshot_digest != inspected["snapshot_digest"]
        ):
            raise WorkerDispatchError(
                "approval_mismatch",
                "Externally approved digests do not match the current manifest and policy.",
            )
        if document.schema_version == 2:
            from herdr_master.pipeline.worker_dispatch import (
                CoreWorkerApproval,
                assert_new_approval_path,
            )

            if approver_type != "human":
                raise WorkerDispatchError(
                    "invalid_approver", "Core approval requires an explicit human approver."
                )
            assert_new_approval_path(output, document.run_dir)
            approval = CoreWorkerApproval.model_validate(
                {
                    "schema_version": 2,
                    "approver_type": "human",
                    "approver": approver,
                    "manifest_digest": manifest_digest,
                    "snapshot_digest": snapshot_digest,
                    "run_id": document.run_id,
                }
            )
        else:
            approval = WorkerApproval.model_validate(
                {
                    "schema_version": 1,
                    "approver_type": approver_type,
                    "approver": approver,
                    "manifest_digest": manifest_digest,
                    "snapshot_digest": snapshot_digest,
                }
            )
        _write_new_json(output, approval.model_dump(mode="json"))
        sys.stdout.write(
            json.dumps({"ok": True, "output": str(output), "identity_authenticated": False}) + "\n"
        )
    except (OSError, ValueError, WorkerDispatchError) as exc:
        _failure(exc)


@worker_app.command("dispatch")
def dispatch_cmd(
    manifest: Annotated[Path, typer.Option("--manifest", help="Approved manifest path.")],
    task_id: Annotated[str, typer.Option("--task-id", help="Exact manifest task ID.")],
    approval: Annotated[Path, typer.Option("--approval", help="Approval record path.")],
) -> None:
    """Validate current policy and start the exact approved worker."""
    from herdr_master.pipeline.worker_dispatch import WorkerDispatchError, dispatch_worker

    try:
        result = dispatch_worker(manifest_path=manifest, task_id=task_id, approval_path=approval)
    except WorkerDispatchError as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}) + "\n")
        raise typer.Exit(1) from exc
    sys.stdout.write(json.dumps(result) + "\n")
