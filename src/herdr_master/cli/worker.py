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
        "approved": False,
        "identity_authenticated": False,
        "interception": False,
        "replayed": False,
    }


def _inspect_core_manifest(manifest, *, local_approval: bool = False):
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
        validate_core_assignment(
            manifest, preflight, task.id, snapshot, run_policy,
            local_human_approved=local_approval,
        )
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
    frozen_content: Annotated[
        Path | None,
        typer.Option(
            "--frozen-content",
            help=(
                "Absolute canonical frozen-content JSON. Embedded for later approval. "
                "Required for all modes. Not replayed and not authenticated."
            ),
        ),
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
        if frozen_content is not None and (
            not frozen_content.is_absolute() or not frozen_content.is_file()
        ):
            raise ValueError(
                "--frozen-content must be an absolute JSON file. "
                "A --run-squad path is not approval."
            )
        if frozen_content is None:
            raise ValueError(
                "Run policy requires --frozen-content. "
                "A public --run-squad path is not approval and is not replayed."
            )
        embedded = (
            json.loads(frozen_content.read_text(encoding="utf-8"))
            if frozen_content is not None
            else None
        )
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
            frozen_content=embedded,
        )
        document = policy.model_dump(mode="json")
        _write_new_json(output, document)
        payload = {
            "ok": True,
            "run_policy_path": str(output),
            "run_policy_digest": canonical_digest(document),
            "provenance_authenticated": False,
            "identity_authenticated": False,
            "replayed": False,
            "approved": False,
        }
        if isinstance(document.get("frozen_content"), dict):
            payload["frozen_content_digest"] = canonical_digest(document["frozen_content"])
            payload["pool_representation"] = "canonical_frozen_worker_pool"
        sys.stdout.write(json.dumps(payload) + "\n")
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
    frozen_reference: Annotated[
        Path | None,
        typer.Option("--frozen-reference", help="Verify bound Core authority approval."),
    ] = None,
    local_approval: Annotated[
        bool, typer.Option("--local-approval", help="Use self-reported local human approval for Core; identity is not authenticated.")
    ] = False,
) -> None:
    """Record an approval attestation; this command does not authenticate it."""
    from herdr_master.pipeline.worker_dispatch import WorkerApproval, WorkerDispatchError

    try:
        if not confirm_approved:
            raise ValueError(
                "External approval of both digests must be confirmed with --confirm-approved."
            )
        if not approver.strip():
            raise ValueError("Approver must not be blank.")
        document = _load_manifest(manifest)
        if local_approval:
            if frozen_reference is not None or document.schema_version != 2 or approver_type != "human":
                raise WorkerDispatchError("invalid_mode", "Local approval requires Core, a human attestation, and no frozen reference.")
            if len(document.tasks) != 1:
                raise WorkerDispatchError("invalid_manifest", "Local approval requires exactly one task.")
            inspected = _inspect_core_manifest(document, local_approval=True)
        elif frozen_reference is not None:
            from herdr_master.pipeline.worker_dispatch import (
                assert_new_approval_path,
                canonical_digest,
                verify_core_attestation_tasks,
            )

            if document.schema_version != 2 or approver_type != "human":
                raise WorkerDispatchError(
                    "invalid_approver", "Managed Core attestation requires a human approver."
                )
            assert_new_approval_path(output, document.run_dir)
            if (
                manifest_digest != canonical_digest(document.model_dump(mode="json"))
                or snapshot_digest != document.snapshot_digest
            ):
                raise WorkerDispatchError(
                    "approval_mismatch", "Externally approved digests do not match the manifest."
                )
            verify_core_attestation_tasks(document, frozen_reference)
            inspected = {"manifest_digest": manifest_digest, "snapshot_digest": snapshot_digest}
        else:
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


@approval_app.command("bind-authority")
def approval_bind_authority_cmd(
    manifest: Annotated[Path, typer.Option("--manifest")],
    frozen_reference: Annotated[Path, typer.Option("--frozen-reference")],
) -> None:
    """Bind an exact worker approval as a human operator; never dispatch."""
    from herdr_master.pin_authority import task_binding
    from herdr_master.pin_authority.errors import AuthorityError
    from herdr_master.pipeline.bootstrap import parse_frozen_run_reference
    from herdr_master.pipeline.launcher import assert_operator_control_process, authority_request
    from herdr_master.pipeline.squad import canonical_contract_digest, validated_frozen_eligibility
    from herdr_master.pipeline.worker_dispatch import (
        WorkerDispatchError,
        canonical_digest,
        load_core_run_policy,
        load_run_policy,
    )

    try:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise ValueError("Authority approval requires an interactive controlling terminal.")
        assert_operator_control_process()
        with (
            open("/dev/tty", encoding="utf-8") as terminal_input,
            open("/dev/tty", "w", encoding="utf-8", buffering=1) as terminal,
        ):
            document = _load_manifest(manifest)
            reference = parse_frozen_run_reference(
                json.loads(frozen_reference.read_text(encoding="utf-8"))
            )
            core = document.schema_version == 2
            backend = "core" if core else document.mode
            policy = load_core_run_policy(document) if core else load_run_policy(document)
            content = policy.frozen_content
            if not isinstance(content, dict):
                raise ValueError("Original frozen content is required.")
            eligibility = validated_frozen_eligibility(content)
            run = {"run_id": reference.run_id, "revision": reference.revision}
            digests = {
                "manifest_digest": canonical_digest(document.model_dump(mode="json")),
                "snapshot_digest": document.snapshot_digest,
                "run_policy_digest": canonical_digest(policy.model_dump(mode="json")),
            }
            query = authority_request("control", "query", run)
            comparison = query.get("comparison")
            context = {
                "run_id": reference.run_id,
                "backend": backend,
                "worktree": document.worktree,
                "profile": document.worker_mode,
                "agy_mode": eligibility["agy_mode"],
            }
            if backend == "native":
                context["host"] = document.native_host
            if (
                query.get("code") != "contract"
                or query.get("runtime_query") is not False
                or not isinstance(comparison, dict)
                or any(comparison.get(key) != value for key, value in context.items())
                or canonical_contract_digest(comparison) != reference.contract_digest
                or canonical_contract_digest(content) != reference.frozen_content_digest
                or query.get("frozen_content_digest") != reference.frozen_content_digest
                or query.get("frozen_eligibility") != eligibility
                or query.get("eligibility_digest") != content["eligibility_digest"]
                or digests["run_policy_digest"] != document.run_policy_digest
                or (not core and document.run_id != reference.run_id)
            ):
                raise ValueError("Manifest and policy do not match the enrolled contract.")

            tasks = []
            expected = []
            for task in document.tasks:
                task_data = task_binding(
                    {
                        "task_id": task.id,
                        "role": "worker",
                        "kind": task.kind,
                        "model": task.model,
                        "applied_effort": task.effort,
                    }
                )
                task_digest = canonical_contract_digest(task_data)
                tasks.append({**task_data, "task_digest": task_digest})
                expected.append(
                    {
                        "task_id": task.id,
                        "task_digest": task_digest,
                        "role": "worker",
                        "binding": {"kind": task.kind, "model": task.model},
                        "applied_effort": task.effort,
                    }
                )
            if len({task["task_id"] for task in tasks}) != len(tasks):
                raise ValueError("Manifest task IDs must be unique.")
            preview = authority_request(
                "control", "approval_preview", {**run, **digests, "tasks": tasks}
            )
            display = preview.get("display")
            display_digest = preview.get("display_digest")
            preview_id = preview.get("preview_id")
            display_context = {
                **context,
                **digests,
                "repository": comparison["repository"],
                "host": comparison["host"],
                "frozen_content_digest": reference.frozen_content_digest,
                "eligibility_digest": content["eligibility_digest"],
            }
            if (
                preview.get("code") != "decision_displayed"
                or preview.get("recorded") is not False
                or not isinstance(preview_id, str)
                or not preview_id
                or not isinstance(display, dict)
                or display.get("revision_binding") != "exact"
                or any(display.get(key) != value for key, value in display_context.items())
                or display_digest != canonical_contract_digest(display)
            ):
                raise ValueError(
                    "Authority preview does not match the exact enrollment and artifacts."
                )
            displayed_tasks = display.get("tasks")
            if (
                not isinstance(displayed_tasks, list)
                or len(displayed_tasks) != len(expected)
                or any(
                    not isinstance(shown, dict)
                    or any(key not in shown or shown[key] != value for key, value in wanted.items())
                    for shown, wanted in zip(displayed_tasks, expected, strict=True)
                )
            ):
                raise ValueError("Authority preview does not match the exact manifest tasks.")
            terminal.write(
                json.dumps(
                    {
                        "authority_revision": reference.revision,
                        "local_run_id": document.run_id,
                        "manifest": document.model_dump(mode="json"),
                        "authority_preview": display,
                        "display_digest": display_digest,
                    },
                    ensure_ascii=True,
                    indent=2,
                )
                + "\n"
            )
            terminal.write("To bind this exact approval, type the full display digest: ")
            terminal.flush()
            if terminal_input.readline(66) != f"{display_digest}\n":
                raise ValueError("Authority approval not confirmed; no commit requested.")
            try:
                result = authority_request(
                    "control",
                    "approval_commit",
                    {
                        "preview_id": preview_id,
                        "display_digest": display_digest,
                    },
                )
            except Exception as exc:
                raise ValueError(
                    "Authority commit outcome is unverified; reconcile without retrying."
                ) from exc
            if (
                result.get("code") != "approval_bound"
                or result.get("run_id") != reference.run_id
                or result.get("revision") != reference.revision
                or not isinstance(result.get("approval_id"), str)
                or not result["approval_id"]
            ):
                raise ValueError("Unverified authority commit reply; reconcile without retrying.")
            typer.echo(
                json.dumps(
                    {
                        **run,
                        "approval_id": result["approval_id"],
                        "local_attestation_created": False,
                        "launched": False,
                    }
                )
            )
    except (OSError, ValueError, KeyError, TypeError, AuthorityError, WorkerDispatchError) as exc:
        _failure(exc)


@worker_app.command("dispatch")
def dispatch_cmd(
    manifest: Annotated[Path, typer.Option("--manifest", help="Approved manifest path.")],
    task_id: Annotated[str, typer.Option("--task-id", help="Exact manifest task ID.")],
    approval: Annotated[Path, typer.Option("--approval", help="Approval record path.")],
    frozen_reference: Annotated[
        Path | None, typer.Option("--frozen-reference", help="Enrolled frozen-run reference JSON.")
    ] = None,
    local_approval: Annotated[
        bool, typer.Option("--local-approval", help="Use self-reported local human approval, not service authority.")
    ] = False,
) -> None:
    """Dispatch through the selected controlled backend."""
    from herdr_master.pipeline.worker_dispatch import WorkerDispatchError, dispatch_worker

    try:
        result = dispatch_worker(
            manifest_path=manifest,
            task_id=task_id,
            approval_path=approval,
            frozen_reference_path=frozen_reference,
            local_approval=local_approval,
        )
    except WorkerDispatchError as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}) + "\n")
        raise typer.Exit(1) from exc
    sys.stdout.write(json.dumps(result) + "\n")
