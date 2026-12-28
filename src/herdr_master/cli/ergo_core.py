"""Core Ergo coordinator commands."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Mapping, Optional

import typer

from herdr_master.herdr.core_client import CoreClientError
from herdr_master.pipeline.ergo_core_transport import CoreTransportError

app = typer.Typer(help="Coordinate Ergo runs in Herdr Core.")

ROLES = ("scout", "architect", "reviewer")
INSPECT_TYPES = ("Plan", "Update", "Info", "Q")
MAX_REPORT_BYTES = 64 * 1024
MAX_INSPECT_BYTES = 1024 * 1024
_FAILURES = (
    CoreClientError,
    CoreTransportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    RuntimeError,
)


def _fail(prefix: str, exc: BaseException) -> "typer.Exit":
    typer.echo(f"{prefix}: {exc}", err=True)
    return typer.Exit(1)


def _worker_preflight_launch(row: dict, executable: str, label: str) -> dict:
    """Report a worker launch without guessing omitted Flash effort.

    Pinned roles stay on the exact fingerprint path. Only the dynamic
    ``agy:gemini-3.8-flash`` row, whose effort is chosen per task, is deferred.
    The deferred record is not a digest and cannot satisfy a task fingerprint.
    """
    from herdr_master.core.catalog import ensure_herdr_routable
    from herdr_master.pipeline.worker_dispatch import core_launch_fingerprint

    record = {
        "executable": executable,
        "model": row["model"],
        "effort": row["effort"],
    }
    if row["kind"] == "agy" and row["model"] == "gemini-3.8-flash" and row["effort"] is None:
        ensure_herdr_routable(
            row["kind"], row["model"], None, role=label, require_effort=False
        )
        record["fingerprint"] = None
        record["fingerprint_status"] = "deferred_until_task_effort"
        return record
    record["fingerprint"] = core_launch_fingerprint(
        row["kind"], row["model"], row["effort"], executable
    )
    return record


def _endpoint(binding, socket_path: Path | None = None):
    from herdr_master.herdr.core_client import CoreEndpoint, _validate_socket_path

    data = binding.endpoint
    pinned = CoreEndpoint(Path(data["socket_path"]), data["dev"], data["ino"])
    if socket_path is not None:
        requested = _validate_socket_path(socket_path, label="socket path")
        if requested != pinned.socket_path:
            raise CoreClientError(
                "conflicting socket: --socket does not match the pinned run endpoint"
            )
    return pinned


def _rpc(binding):
    from herdr_master.pipeline.ergo_core_transport import CoreRpcPin

    data = dict(binding.rpc or {})
    data["methods"] = frozenset(data.get("methods", ()))
    return CoreRpcPin(**data)


def _adapter(binding, executables=None, *, socket_path: Path | None = None):
    from herdr_master.pipeline.ergo_core_transport import CoreErgoAdapter

    return CoreErgoAdapter(
        _endpoint(binding, socket_path),
        trusted_executables=executables or {"bash": Path("/bin/bash")},
    )


async def _parent(adapter, rpc, binding):
    """Return the live coordinator terminal or refuse to continue."""
    parent = await adapter.get_terminal(rpc, binding.parent)
    if (
        parent is None
        or parent.state != "live"
        or str(parent.created_ms) != binding.parent_generation
    ):
        raise ValueError("Core parent is absent or replaced")
    return parent


async def _close(conn) -> None:
    closer = getattr(conn, "aclose", None)
    if closer is not None:
        await closer()


def _private_file(path: Path, limit: int) -> bytes:
    """Read one owned, regular, non-symlink file; refuse anything else."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("file must be a regular file owned by the caller")
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("file is too large")
    return content


def _inside(path: Path, root: Path) -> Path:
    """Canonicalize a path that must stay inside the run directory."""
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise ValueError("path must be absolute and canonical")
    real = Path(os.path.realpath(path))
    if real != path:
        raise ValueError("path must not contain symlinks")
    real.relative_to(Path(os.path.realpath(root)))
    return real


def _report_path(run_dir: Path, role: str, task_id: str, attempt: int) -> Path:
    """Expected report path is derived from the ledger key, never from caller text."""
    return Path(run_dir) / "reports" / f"{role}-{task_id}-{attempt}.md"


def _attempt(state, role: str, task_id: str, attempt: int):
    for record in state.attempts():
        if (record.role, record.task_id, record.attempt) == (role, task_id, attempt):
            return record
    for row in state.unknown_attempts():
        if (row.get("role"), row.get("task_id"), row.get("attempt")) == (
            role,
            task_id,
            attempt,
        ):
            schema = row.get("schema_version")
            if schema is None:
                schema = 0
            raise ValueError(
                f"attempt {role}/{task_id}/{attempt} uses unsupported lifecycle schema {schema}"
            )
    raise KeyError("unknown attempt")


async def _verify_report(
    state,
    binding,
    record,
    adapter,
    rpc,
    *,
    parent_identity,
    nonce: str | None = None,
):
    """Verify a v1 report without writing; return (public result, evidence)."""
    from herdr_master.pipeline.final_report import (
        QUALIFIED_TRANSPORTS,
        FinalReport,
        classify_transcript,
        extract_final_assistant_text,
        match_final_report,
    )

    if record.schema_version != 1:
        return {"provenance": "unavailable", "reason": "legacy_attempt"}, None
    if nonce is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", nonce) or nonce != record.correlation_nonce:
            raise ValueError("nonce does not match the ledger attempt")
    report_path = _report_path(Path(state.directory), record.role, record.task_id, record.attempt)
    try:
        canonical_report = _inside(report_path, Path(state.directory))
        digest = hashlib.sha256(
            _private_file(canonical_report, MAX_REPORT_BYTES)
        ).hexdigest()
    except (OSError, ValueError, RuntimeError) as exc:
        return {
            "provenance": "unavailable",
            "reason": f"report_artifact_unreadable: {exc}",
        }, None
    if not record.address or not record.generation:
        return {"provenance": "mismatch", "reason": "owning_attempt_replaced"}, None
    try:
        child = await adapter.get_terminal(rpc, record.address)
    except CoreTransportError:
        return {"provenance": "unavailable", "reason": "terminal_read_unavailable"}, None
    if (
        child is None
        or child.state != "live"
        or str(child.created_ms) != record.generation
        or child.parent != binding.parent
        or not child.labels.contains(state.labels(record))
    ):
        return {"provenance": "mismatch", "reason": "owning_attempt_replaced"}, None
    try:
        raw = await adapter.read_terminal(rpc, record.address, lines=2000)
    except CoreTransportError:
        return {"provenance": "unavailable", "reason": "terminal_read_unavailable"}, None
    expected = FinalReport(
        run_id=binding.run_id,
        role=record.role,
        task_id=record.task_id,
        attempt=record.attempt,
        nonce=record.correlation_nonce or "",
        report_digest=digest,
    )
    harness = "unknown"
    harness_version = ""
    squad = binding.squad if isinstance(binding.squad, Mapping) else {}
    role_rows = squad.get("squad") if isinstance(squad.get("squad"), Mapping) else squad
    raw_role = role_rows.get(record.role) if isinstance(role_rows, Mapping) else None
    if isinstance(raw_role, Mapping):
        kind = raw_role.get("kind")
        if isinstance(kind, str) and kind:
            harness = kind
        version = raw_role.get("harness_version", raw_role.get("version"))
        if isinstance(version, str):
            harness_version = version
    transport_key = (str(getattr(rpc, "version", "")), harness, harness_version)
    adapter_id = QUALIFIED_TRANSPORTS.get(transport_key)
    provenance, reason = classify_transcript(
        raw, adapter_id=adapter_id, expected=expected
    )

    def wire_match(field: str):
        # Field diagnostics read the same production boundary as the classification.
        if not isinstance(raw, Mapping):
            return None
        final_text = extract_final_assistant_text(raw, adapter_id=adapter_id)
        if final_text is None:
            return None
        matched = match_final_report(final_text)[2]
        if matched is None:
            return None
        return getattr(matched, field) == getattr(expected, field)

    public = {
        "provenance": provenance,
        "reason": reason,
        "nonce_match": wire_match("nonce"),
        "digest_match": wire_match("report_digest"),
        "truncated": bool(raw.get("truncated")) if isinstance(raw, Mapping) else False,
        "report_path": str(canonical_report),
        "report_digest": digest,
    }
    if provenance != "qualified":
        return public, None
    evidence = {
        "provenance": "qualified",
        "nonce": record.correlation_nonce,
        "run_id": binding.run_id,
        "role": record.role,
        "task_id": record.task_id,
        "attempt": record.attempt,
        "report_digest": digest,
        "core_identity": f"{rpc.core_id}:{rpc.core_name}",
        "parent_address": parent_identity.address,
        "parent_generation": str(parent_identity.created_ms),
        "child_address": child.address,
        "child_generation": str(child.created_ms),
    }
    return public, evidence


async def _preflight(
    project: Path,
    squad: Path,
    *,
    socket_path: Path | None = None,
) -> dict:
    """Verify the pinned Core, parent, squad bindings and helpers. No mutation."""
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client
    from herdr_master.pipeline.ergo_core_transport import pin_rpc, pin_terminal
    from herdr_master.pipeline.squad import resolve_squad
    from herdr_master.pipeline.worker_dispatch import (
        core_launch_fingerprint,
        resolve_core_executable,
    )

    parent_id = os.environ["HC_TERMINAL_ID"]
    resolved_socket = core_client.resolve_pinned_socket(socket_path)
    conn = await core_client.open_pinned_core(resolved_socket, timeout=5.0)
    try:
        rpc = pin_rpc(await conn.call("hello", {"framed": False}))
        parent = pin_terminal(await conn.call("terminal.get", {"terminal": parent_id}))
    finally:
        await _close(conn)
    if parent.address != parent_id or parent.state != "live":
        raise ValueError("Core parent is not the live coordinator terminal")
    script = skill_resources.get_herdr_ask_script()
    if not script.is_file():
        raise ValueError(f"inspection helper is missing at {script}")
    hc = shutil.which("hc")
    if not hc:
        raise ValueError("Core CLI helper 'hc' is not on PATH")

    snapshot = resolve_squad(project, mode="core", run_squad_path=squad).to_dict()
    binding: dict = {}
    launch: dict = {}
    for role in ROLES:
        row = snapshot["squad"][role]
        if not row["enabled"]:
            continue
        executable = resolve_core_executable(row["kind"])
        binding[role] = row
        launch[role] = {
            "executable": executable,
            "model": row["model"],
            "effort": row["effort"],
            "fingerprint": core_launch_fingerprint(
                row["kind"], row["model"], row["effort"], executable
            ),
        }
    workers: dict = {}
    for index, row in enumerate(snapshot["squad"]["worker_pool"]):
        if not row["enabled"]:
            continue
        label = f"worker-{index + 1}"
        executable = resolve_core_executable(row["kind"])
        workers[label] = _worker_preflight_launch(row, executable, label)
    return {
        "status": "ok",
        "endpoint": {
            "socket_path": str(resolved_socket),
            "identity": rpc.core_id,
            "generation": rpc.generation,
            "version": rpc.version,
            "methods": sorted(rpc.methods),
        },
        "parent": {"address": parent.address, "generation": str(parent.created_ms)},
        "binding": binding,
        "launch": launch,
        "workers": workers,
        "helpers": {"ask_script": str(script), "hc": hc},
        "squad_snapshot": snapshot,
    }


@app.command("preflight")
def preflight(
    project: Path = typer.Option(..., "--project"),
    squad: Path = typer.Option(..., "--squad"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Explicit pinned Core socket path."
    ),
) -> None:
    """Reject unsafe or unverified Core Ergo launches without mutation."""
    if not os.environ.get("HC_TERMINAL_ID"):
        typer.echo("Core Ergo requires HC_TERMINAL_ID", err=True)
        raise typer.Exit(1)
    try:
        coro = (
            _preflight(project, squad)
            if socket is None
            else _preflight(project, squad, socket_path=socket)
        )
        report = asyncio.run(coro)
    except _FAILURES as exc:
        raise _fail("Core Ergo preflight failed at pinned socket", exc) from exc
    typer.echo(json.dumps(report, sort_keys=True))


@app.command("init")
def init(
    run_dir: Path = typer.Option(..., "--run-dir"),
    worktree: Path = typer.Option(..., "--worktree"),
    squad: Path = typer.Option(..., "--squad"),
    project: Optional[Path] = typer.Option(None, "--project"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Explicit pinned Core socket path."
    ),
) -> None:
    """Create a fresh run binding after preflight and worktree verification."""
    from herdr_master.herdr import core_client
    from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState

    if not os.environ.get("HC_TERMINAL_ID"):
        typer.echo("Core Ergo requires HC_TERMINAL_ID", err=True)
        raise typer.Exit(1)
    target = Path(project) if project is not None else worktree
    try:
        coro = (
            _preflight(target, squad)
            if socket is None
            else _preflight(target, squad, socket_path=socket)
        )
        report = asyncio.run(coro)
    except _FAILURES as exc:
        raise _fail("Core Ergo init refused by preflight", exc) from exc
    try:
        worktree = Path(os.path.realpath(worktree))
        if not worktree.is_dir():
            raise ValueError("worktree must be an existing directory")
        branch = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not branch or branch == "HEAD":
            raise ValueError("worktree must be on a named branch")
        endpoint = core_client.pin_endpoint(Path(report["endpoint"]["socket_path"]))
        run_dir = Path(os.path.realpath(run_dir))
        run_dir.mkdir(mode=0o700, exist_ok=True)
        run_dir.chmod(0o700)
        binding = CoreRunBinding(
            run_id=secrets.token_hex(16),
            endpoint={
                "socket_path": str(endpoint.socket_path),
                "identity": report["endpoint"]["identity"],
                "dev": endpoint.dev,
                "ino": endpoint.ino,
            },
            parent=report["parent"]["address"],
            parent_generation=report["parent"]["generation"],
            worktree=str(worktree),
            branch=branch,
            rpc={
                "core_id": report["endpoint"]["identity"],
                "core_name": report["endpoint"]["identity"],
                "generation": report["endpoint"]["generation"],
                "version": report["endpoint"]["version"],
                "methods": report["endpoint"]["methods"],
                "framed": False,
            },
            squad=report["squad_snapshot"],
            phase_recipes={"phases": list(ROLES)},
            project=str(Path(os.path.realpath(target))),
            brief_paths={},
            report_paths={},
        )
        CoreRunState.create(run_dir, binding)
    except _FAILURES as exc:
        raise _fail("Core Ergo init failed", exc) from exc
    typer.echo(
        json.dumps(
            {
                "run_id": binding.run_id,
                "run_dir": str(run_dir),
                "parent": binding.parent,
                "parent_generation": binding.parent_generation,
                "worktree": binding.worktree,
                "branch": binding.branch,
                "phases": binding.phase_recipes["phases"],
            },
            sort_keys=True,
        )
    )


@app.command("spawn")
def spawn(
    run_dir: Path = typer.Option(..., "--run-dir"),
    role: str = typer.Option(..., "--role"),
    brief: Path = typer.Option(..., "--brief"),
    attempt: int = typer.Option(..., "--attempt"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Launch one phase role from the frozen run binding and a private brief."""
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.ergo_core_transport import _private_brief
    from herdr_master.pipeline.worker_dispatch import resolve_core_executable

    if role not in ROLES:
        typer.echo(f"Core Ergo spawn role must be one of {', '.join(ROLES)}", err=True)
        raise typer.Exit(1)
    task_id = role

    async def launch() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        _endpoint(binding, socket)
        phases = list((binding.phase_recipes or {}).get("phases") or ROLES)
        if role not in phases:
            raise ValueError("role is not part of the frozen phase recipes")
        if not state.watcher_ready():
            raise ValueError("Core watcher is not ready; start it before spawning")
        accepted = {r.role for r in state.attempts() if r.state in {"reported", "cleaned"}}
        missing = [phase for phase in phases[: phases.index(role)] if phase not in accepted]
        if missing:
            raise ValueError(f"phase prerequisites are not accepted: {', '.join(missing)}")
        row = (binding.squad or {}).get("squad", {}).get(role)
        if not row or not row.get("enabled"):
            raise ValueError("role binding is missing or disabled in the frozen squad")
        executable = resolve_core_executable(row["kind"])
        brief_path = _private_brief(_inside(brief, Path(run_dir) / "briefs"))
        adapter = _adapter(binding, {row["kind"]: Path(executable)}, socket_path=socket)
        rpc = _rpc(binding)
        await _parent(adapter, rpc, binding)
        record = state.reserve(role, task_id, attempt)
        launched = await adapter.launch(
            kind=row["kind"],
            model=row["model"],
            brief_path=brief_path,
            cwd=binding.worktree,
            worktree=binding.worktree,
            parent=binding.parent,
            parent_created_ms=int(binding.parent_generation),
            executable=executable,
            run_id=binding.run_id,
            task_id=task_id,
            attempt=attempt,
            role=role,
            effort=row["effort"],
            name=f"ergo-{role}-{attempt}",
            labels=state.labels(record),
        )
        identity = await state.record_launch(
            adapter, rpc, role, task_id, attempt, launched.identity
        )
        return {
            "run_id": binding.run_id,
            "role": role,
            "task_id": task_id,
            "attempt": attempt,
            "terminal_id": identity.address,
            "state": identity.state,
        }

    try:
        receipt = asyncio.run(launch())
    except _FAILURES as exc:
        raise _fail("Core Ergo spawn failed", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("inspect")
def inspect(
    run_dir: Path = typer.Option(..., "--run-dir"),
    kind: str = typer.Option("Plan", "--type"),
    file: Path = typer.Option(..., "--file"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Show one run file in a single non-LLM inspection terminal."""
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.ergo_core_transport import (
        RPC_TERMINAL_GET,
        RPC_TERMINAL_RUN,
        assert_same_core,
        pin_terminal,
    )

    if kind not in INSPECT_TYPES:
        typer.echo(f"Core Ergo inspect type must be one of {', '.join(INSPECT_TYPES)}", err=True)
        raise typer.Exit(1)

    async def show() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        target = _inside(file, Path(run_dir))
        from herdr_master.pipeline.core_inspect import inspection_argv, inspection_labels, inspection_name

        digest = hashlib.sha256(_private_file(target, MAX_INSPECT_BYTES)).hexdigest()
        request_id = secrets.token_hex(8)
        script = skill_resources.get_herdr_ask_script()
        # Display-only. The shared builder never adds --answer, so this is not an approval source.
        argv = inspection_argv(
            script, target, binding.parent, kind, request_id,
            f"ergo {kind} {request_id} {digest}",
        )
        labels = inspection_labels(kind, request_id, {
            "herdr.run": binding.run_id,
            "herdr.attempt": "1",
            "ergo.run": binding.run_id,
            "ergo.role": "inspector",
            "ergo.attempt": "1",
            "ergo.request": request_id,
        })
        conn = await core_client.open_pinned_endpoint(_endpoint(binding, socket), timeout=10.0)
        try:
            assert_same_core(_rpc(binding), await conn.call("hello", {"framed": False}))
            parent = pin_terminal(
                await conn.call(RPC_TERMINAL_GET, {"terminal": binding.parent})
            )
            if parent.state != "live" or str(parent.created_ms) != binding.parent_generation:
                raise ValueError("Core parent is absent or replaced")
            identity = pin_terminal(
                await conn.call(
                    RPC_TERMINAL_RUN,
                    {
                        "argv": argv,
                        "cwd": binding.worktree,
                        "parent": binding.parent,
                        "labels": labels,
                        "wait": False,
                        "no_parent": False,
                        "name": inspection_name(kind, request_id),
                    },
                )
            )
        finally:
            await _close(conn)
        if identity.state != "live" or identity.parent != binding.parent:
            raise ValueError("inspection terminal is not live under the coordinator")
        return {
            "run_id": binding.run_id,
            "request_id": request_id,
            "terminal_id": identity.address,
            "type": kind,
            "file": str(target),
            "digest": digest,
            "state": identity.state,
        }

    try:
        receipt = asyncio.run(show())
    except _FAILURES as exc:
        raise _fail("Core Ergo inspect failed", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("notify")
def notify(
    run_dir: Path = typer.Option(..., "--run-dir"),
    run_id: str = typer.Option(..., "--run-id"),
    parent: str = typer.Option(..., "--parent"),
    role: str = typer.Option(..., "--role"),
    task: str = typer.Option(..., "--task"),
    attempt: int = typer.Option(..., "--attempt"),
    artifact: Optional[Path] = typer.Option(None, "--artifact"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Child-side structured report notice bound to the caller's own attempt."""
    from herdr_master.pipeline.core_run_state import CoreRunState
    from herdr_master.pipeline.final_report import (
        QUALIFIED_TRANSPORTS,
        build_final_report_line,
    )

    caller = os.environ.get("HC_TERMINAL_ID")
    if not caller:
        typer.echo("Core Ergo notify requires HC_TERMINAL_ID", err=True)
        raise typer.Exit(1)

    async def announce() -> dict:
        state = CoreRunState.load(run_dir, run_id=run_id, parent=parent)
        binding = state.binding
        record = _attempt(state, role, task, attempt)
        if not record.address or record.address != caller:
            raise ValueError("caller terminal is not the owning attempt")
        if record.state not in {"awaiting_start", "prompt_accepted"} or record.report_digest:
            raise ValueError("attempt is stale or already reported")
        root = Path(run_dir).resolve()
        expected = _inside(_report_path(root, role, task, attempt), root)
        if artifact is not None:
            supplied = Path(artifact)
            canonical = _inside(supplied, root)
            if canonical != expected:
                raise ValueError(
                    "notify artifact does not match the ledger-derived report path"
                )
            expected = canonical
        digest = hashlib.sha256(_private_file(expected, MAX_REPORT_BYTES)).hexdigest()
        adapter = _adapter(binding, socket_path=socket)
        rpc = _rpc(binding)
        parent_identity = await _parent(adapter, rpc, binding)
        child = await adapter.get_terminal(rpc, record.address)
        if (
            child is None
            or child.state != "live"
            or str(child.created_ms) != record.generation
            or child.parent != binding.parent
            or not child.labels.contains(state.labels(record))
        ):
            raise ValueError("owning attempt terminal no longer matches the ledger")
        payload = {
            "run_id": binding.run_id,
            "role": role,
            "task_id": task,
            "attempt": attempt,
            "report_digest": digest,
        }
        if record.schema_version == 1:
            if not record.correlation_nonce:
                raise ValueError("v1 attempt has no correlation nonce")
            payload["nonce"] = record.correlation_nonce
        await adapter.send(
            rpc,
            parent_identity,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
        )
        receipt = {
            "run_id": binding.run_id,
            "role": role,
            "task_id": task,
            "attempt": attempt,
            "report_digest": digest,
        }
        if record.schema_version == 1:
            receipt["nonce"] = record.correlation_nonce
            harness = "unknown"
            squad = binding.squad if isinstance(binding.squad, Mapping) else {}
            role_rows = squad.get("squad") if isinstance(squad.get("squad"), Mapping) else squad
            raw_role = role_rows.get(role) if isinstance(role_rows, Mapping) else None
            if isinstance(raw_role, Mapping) and isinstance(raw_role.get("kind"), str):
                harness = raw_role["kind"]
            harness_version = ""
            if isinstance(raw_role, Mapping):
                harness_version = str(raw_role.get("harness_version") or "")
            qualified = (
                str(getattr(rpc, "version", "")),
                harness,
                harness_version,
            ) in QUALIFIED_TRANSPORTS
            if qualified:
                receipt["final_report_line"] = build_final_report_line(
                    run_id=binding.run_id,
                    role=role,
                    task_id=task,
                    attempt=attempt,
                    nonce=record.correlation_nonce,
                    report_digest=digest,
                )
                receipt["provenance"] = "qualified"
            else:
                receipt["final_report_line"] = None
                receipt["provenance"] = "unavailable"
        return receipt

    try:
        receipt = asyncio.run(announce())
    except _FAILURES as exc:
        raise _fail("Core Ergo notify failed", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("verify-report")
def verify_report(
    run_dir: Path = typer.Option(..., "--run-dir"),
    run_id: str = typer.Option(..., "--run-id"),
    parent: str = typer.Option(..., "--parent"),
    role: str = typer.Option(..., "--role"),
    task: str = typer.Option(..., "--task"),
    attempt: int = typer.Option(..., "--attempt"),
    nonce: Optional[str] = typer.Option(None, "--nonce"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Read-only report provenance check; never writes the ledger."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    caller = os.environ.get("HC_TERMINAL_ID")
    if not caller:
        raise _fail(
            "Core Ergo verify-report refused",
            ValueError("verify-report requires HC_TERMINAL_ID"),
        )

    async def check() -> dict:
        try:
            state = CoreRunState.load(run_dir, run_id=run_id, parent=parent)
            state.verify_coordinator()
            binding = state.binding
            adapter = _adapter(binding, socket_path=socket)
            rpc = _rpc(binding)
            parent_identity = await _parent(adapter, rpc, binding)
            record = _attempt(state, role, task, attempt)
            public, _evidence = await _verify_report(
                state,
                binding,
                record,
                adapter,
                rpc,
                parent_identity=parent_identity,
                nonce=nonce,
            )
            return public
        except _FAILURES as exc:
            raise _fail("Core Ergo verify-report failed", exc) from exc

    typer.echo(json.dumps(asyncio.run(check()), sort_keys=True))


@app.command("accept-report")
def accept_report(
    run_dir: Path = typer.Option(..., "--run-dir"),
    role: str = typer.Option(..., "--role"),
    task: str = typer.Option(..., "--task"),
    attempt: int = typer.Option(..., "--attempt"),
    nonce: Optional[str] = typer.Option(None, "--nonce"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Accept one durable report artifact resolved from the ledger, not the caller."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    async def accept() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        record = _attempt(state, role, task, attempt)
        path = _report_path(Path(run_dir), role, task, attempt)
        content = _private_file(path, MAX_REPORT_BYTES)
        text = content.decode("utf-8").strip()
        if not text:
            raise ValueError("report is empty")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if role == "reviewer":
            verdict = lines[0]
            if verdict not in {"APPROVED", "CHANGES_REQUESTED"}:
                raise ValueError(
                    "reviewer report must start with APPROVED or CHANGES_REQUESTED"
                )
        else:
            verdict = "accepted"
        digest = hashlib.sha256(content).hexdigest()
        if record.schema_version != 1:
            if nonce is not None:
                raise ValueError("--nonce requires a v1 attempt")
            if record.state not in {"awaiting_start", "prompt_accepted"} or record.report_digest:
                raise ValueError("attempt is stale or already reported")
            state.acknowledge_report(role, task, attempt, digest)
        else:
            if record.state not in {"awaiting_start", "prompt_accepted", "reported"}:
                raise ValueError("attempt is stale or already reported")
            if nonce is not None and (
                not re.fullmatch(r"[0-9a-f]{32}", nonce)
                or nonce != record.correlation_nonce
            ):
                raise ValueError("nonce does not match the ledger attempt")
            if record.state == "reported" and record.report_digest == digest:
                pass
            else:
                adapter = _adapter(binding, socket_path=socket)
                rpc = _rpc(binding)
                parent_identity = await _parent(adapter, rpc, binding)
                public, evidence = await _verify_report(
                    state,
                    binding,
                    record,
                    adapter,
                    rpc,
                    parent_identity=parent_identity,
                    nonce=nonce,
                )
                if public.get("provenance") != "qualified" or evidence is None:
                    raise ValueError(
                        f"report provenance is {public.get('provenance')} "
                        f"({public.get('reason')})"
                    )
                outcome = None
                if role == "reviewer":
                    outcome = "approved" if verdict == "APPROVED" else "changes_requested"
                evidence["outcome"] = outcome
                state.acknowledge_report(
                    role,
                    task,
                    attempt,
                    digest,
                    evidence=evidence,
                    outcome=outcome,
                )
        return {
            "run_id": binding.run_id,
            "role": role,
            "task_id": task,
            "attempt": attempt,
            "report_digest": digest,
            "report_path": str(path),
            "verdict": verdict,
        }

    try:
        receipt = asyncio.run(accept())
    except _FAILURES as exc:
        raise _fail("Core Ergo accept-report refused", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("answer-idle")
def answer_idle(
    run_dir: Path = typer.Option(..., "--run-dir"),
    run_id: str = typer.Option(..., "--run-id"),
    parent: str = typer.Option(..., "--parent"),
    role: str = typer.Option(..., "--role"),
    task: str = typer.Option(..., "--task"),
    attempt: int = typer.Option(..., "--attempt"),
    reminder: str = typer.Option(..., "--reminder"),
    epoch: int = typer.Option(..., "--epoch"),
    answer: str = typer.Option(..., "--answer"),
    note: Optional[str] = typer.Option(None, "--note"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Persist a direct parent's durable disposition for an owned idle child."""
    from herdr_master.cockpit.activity import normalize_activity
    from herdr_master.cockpit.reminder_host import qualify as qualify_host
    from herdr_master.cockpit.reminders import (
        ReminderHostUnsupported,
        ReminderStore,
        build_idle_reminder_observation,
        idle_transition_eligible,
    )

    async def record() -> dict:
        import time

        from herdr_master.pipeline.core_run_state import CoreRunState

        allowed = {"keep", "reusable", "should_close", "resumed", "restarted", "finished"}
        if answer not in allowed:
            raise ValueError("answer must be one of: " + ", ".join(sorted(allowed)))
        if answer == "reusable":
            raise ValueError("reusable is not supported in v1")
        resolved_dir = Path(run_dir).resolve()
        if resolved_dir.parent.name != ".orchestration":
            raise ValueError("run directory must be under .orchestration")
        project_root = resolved_dir.parent.parent
        state = CoreRunState.load_for_coordinator(resolved_dir)
        binding = state.binding
        if binding.run_id != run_id:
            raise ValueError("run id does not match the pinned run")
        if parent != binding.parent:
            raise ValueError("parent does not match the run binding")
        adapter = _adapter(binding, socket_path=socket)
        rpc = _rpc(binding)
        parent_identity = await _parent(adapter, rpc, binding)
        if parent_identity.address != parent:
            raise ValueError("parent identity does not match the request")
        attempt_record = _attempt(state, role, task, attempt)
        if attempt_record.schema_version != 1:
            raise ValueError("v1 lifecycle required for answer-idle")
        if not attempt_record.address:
            raise ValueError("attempt has no terminal address")
        expected_labels = {
            "ergo.run": run_id,
            "ergo.role": role,
            "ergo.attempt": str(attempt),
            "ergo.token": attempt_record.launch_token,
        }
        child = await adapter.get_terminal(rpc, attempt_record.address)
        if (
            child is None
            or child.state != "live"
            or child.address != attempt_record.address
            or str(child.created_ms) != str(attempt_record.generation or child.created_ms)
            or child.parent != binding.parent
            or not child.labels.contains(expected_labels)
        ):
            raise ValueError("child identity is stale, replaced, or unowned")
        capability = qualify_host(project_root)
        if not capability.qualified:
            raise ReminderHostUnsupported(
                f"Cockpit reminders are host-local in v1; {capability.reason or 'host_unqualified'}"
            )
        store = ReminderStore(project_root, capability=capability)
        row = store.get(reminder, epoch=epoch)
        if row is None:
            raise ValueError("reminder not found")
        recipient = row.get("recipient")
        if not isinstance(recipient, Mapping):
            raise ValueError("reminder recipient does not match the parent")
        if (
            row.get("kind") != "idle_child_check"
            or row.get("scope") != run_id
            or row.get("state") != "active"
            or str(row.get("epoch")) != str(epoch)
            or recipient.get("address") != parent
            or str(recipient.get("generation") or "") != str(binding.parent_generation)
            or row.get("subject") != f"{run_id}/{role}-{task}-{attempt}"
        ):
            raise ValueError("reminder is not an active idle reminder for this child")
        observations = row.get("observations") or {}
        previous = observations.get("previous") if isinstance(observations, Mapping) else None
        current = observations.get("current") if isinstance(observations, Mapping) else None
        if not isinstance(previous, Mapping) or not isinstance(current, Mapping):
            raise ValueError("reminder does not have two qualifying idle observations")
        if not idle_transition_eligible(previous, current):
            raise ValueError("reminder observations do not satisfy the idle grace check")
        status_obj = child.status
        raw_status = None
        app_name = ""
        if isinstance(status_obj, Mapping):
            raw_status = status_obj.get("state")
            app_name = str(status_obj.get("app") or "")
        labels = child.labels.as_dict()
        harness = str(
            labels.get("aihead.binding.harness")
            or labels.get("aihead.harness")
            or app_name
            or ""
        )
        fresh_status = normalize_activity(harness, raw_status)
        rpc_info = binding.rpc if isinstance(binding.rpc, Mapping) else {}
        if rpc_info.get("core_id") is not None:
            core_instance = f"{rpc_info.get('core_id')}:{rpc_info.get('core_name')}"
        elif rpc_info.get("core_name") is not None:
            core_instance = str(rpc_info.get("core_name"))
        else:
            core_instance = str((binding.endpoint or {}).get("identity") or "")
        fresh = build_idle_reminder_observation(
            scope=run_id,
            subject=str(row.get("subject") or ""),
            recipient=dict(recipient),
            assignment=attempt_record.launch_token,
            child_address=attempt_record.address,
            parent_address=parent,
            core_host="local",
            core_instance=core_instance,
            child_generation=int(child.created_ms),
            parent_generation=int(binding.parent_generation),
            observed_at=time.time(),
            status=fresh_status,
            owned=True,
            completion_verified=False,
            previous=previous,
        )
        if (
            fresh.get("eligible") is not True
            or fresh.get("reason") is not None
            or fresh.get("condition_revision") != row.get("condition_revision")
            or current.get("assignment") != attempt_record.launch_token
            or current.get("child_address") != attempt_record.address
            or str(current.get("child_generation")) != str(child.created_ms)
            or current.get("parent_address") != parent
            or str(current.get("parent_generation")) != str(binding.parent_generation)
            or current.get("core_instance") != core_instance
        ):
            raise ValueError("fresh child observation is no longer eligible idle")
        context = {
            "source_revision": str(row.get("condition_revision") or ""),
            "assignment_epoch": str(current.get("assignment") or ""),
            "responder_generation": str(parent_identity.created_ms),
            "core_identity": str(current.get("core_instance") or ""),
        }
        responder = str(parent_identity.address)
        text = answer if not note else f"{answer}: {note}"
        saved = store.answer(
            reminder,
            epoch,
            responder=responder,
            text=text,
            context=context,
        )
        disposition = None
        if answer == "should_close":
            saved_disposition = state.record_disposition(
                role,
                task,
                attempt,
                "should_close",
                responder=responder,
                responder_generation=str(parent_identity.created_ms),
                reminder_id=reminder,
                epoch=epoch,
                assignment=str(current.get("assignment") or ""),
            )
            disposition = saved_disposition.get("disposition")
        return {
            "run_id": binding.run_id,
            "reminder": reminder,
            "epoch": epoch,
            "answer": saved.get("answer"),
            "state": saved.get("state"),
            "disposition": disposition,
        }

    try:
        receipt = asyncio.run(record())
    except _FAILURES as exc:
        raise _fail("Core Ergo answer-idle refused", exc) from exc
    except Exception as exc:
        raise _fail("Core Ergo answer-idle refused", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("status")
def status(
    run_dir: Path = typer.Option(..., "--run-dir"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Show recorded attempts after verifying the pinned coordinator."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    try:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        asyncio.run(_parent(_adapter(binding, socket_path=socket), _rpc(binding), binding))
        attempts = []
        for record in state.attempts():
            row = asdict(record)
            row.pop("launch_token", None)
            attempts.append(row)
        unknown = []
        for raw in state.unknown_attempts():
            row = dict(raw)
            row.pop("launch_token", None)
            row["actionable"] = False
            if row.get("schema_version") is None:
                row["schema_version"] = 0
            unknown.append(row)
        typer.echo(
            json.dumps(
                {
                    "run_id": binding.run_id,
                    "attempts": attempts,
                    "unknown_attempts": unknown,
                }
            )
        )
    except _FAILURES as exc:
        raise _fail("Core Ergo status failed", exc) from exc


@app.command("reconcile")
def reconcile(
    run_dir: Path = typer.Option(..., "--run-dir"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Adopt uniquely identified attempts from the pinned Core instance."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    async def adopt() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        adapter = _adapter(binding, socket_path=socket)
        rpc = _rpc(binding)
        await _parent(adapter, rpc, binding)
        adopted = []
        for record in state.attempts():
            if record.state not in {"reserved", "ambiguous"}:
                continue
            child = await state.reconcile(
                adapter, rpc, record.role, record.task_id, record.attempt
            )
            if child is not None:
                adopted.append(
                    {
                        "role": record.role,
                        "task_id": record.task_id,
                        "attempt": record.attempt,
                        "address": child.address,
                    }
                )
        return {"run_id": binding.run_id, "adopted": adopted}

    try:
        typer.echo(json.dumps(asyncio.run(adopt())))
    except _FAILURES as exc:
        raise _fail("Core Ergo reconcile failed", exc) from exc


@app.command("cleanup")
def cleanup(
    run_dir: Path = typer.Option(..., "--run-dir"),
    cancel: bool = typer.Option(False, "--cancel", help="Abandon unresolved attempts first."),
    role: Optional[str] = typer.Option(None, "--role"),
    task: Optional[str] = typer.Option(None, "--task"),
    attempt: Optional[int] = typer.Option(None, "--attempt"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Clean up only acknowledged or explicitly abandoned owned attempts."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    per_attempt = (role, task, attempt)
    if any(value is not None for value in per_attempt) and not all(
        value is not None for value in per_attempt
    ):
        raise _fail(
            "Core Ergo cleanup refused",
            ValueError("--role, --task and --attempt must be given together"),
        )

    async def sweep() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        adapter = _adapter(binding, socket_path=socket)
        rpc = _rpc(binding)
        if role is not None:
            if cancel:
                target = _attempt(state, role, task, attempt)
                if target.state in {
                    "reserved",
                    "ambiguous",
                    "awaiting_start",
                    "prompt_accepted",
                }:
                    state.abandon(role, task, attempt)
            result = await state.cleanup_child(adapter, rpc, role, task, attempt)
            return {"run_id": binding.run_id, **result}
        abandoned = []
        if cancel:
            for record in state.attempts():
                if record.state in {"reserved", "ambiguous", "awaiting_start", "prompt_accepted"}:
                    state.abandon(record.role, record.task_id, record.attempt)
                    abandoned.append(
                        {
                            "role": record.role,
                            "task_id": record.task_id,
                            "attempt": record.attempt,
                        }
                    )
        cleaned = await state.cleanup_owned(adapter, rpc)
        return {"run_id": binding.run_id, "cleaned": cleaned, "abandoned": abandoned}

    try:
        receipt = asyncio.run(sweep())
    except _FAILURES as exc:
        raise _fail("Core Ergo cleanup failed", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("instructions")
def instructions() -> None:
    """Print the installed Core backend instructions without contacting Core."""
    from herdr_master.core import skill_resources

    try:
        overlay = skill_resources.load_ergo_core_overlay()
    except (OSError, AttributeError) as exc:
        typer.echo(f"Core Ergo instructions unavailable: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(overlay)
