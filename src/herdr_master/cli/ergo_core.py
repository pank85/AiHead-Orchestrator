"""Core Ergo coordinator commands."""

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Optional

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
    raise KeyError("unknown attempt")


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

    snapshot = resolve_squad(project, mode="herdr", run_squad_path=squad).to_dict()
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
    artifact: Path = typer.Option(..., "--artifact"),
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Child-side structured report notice bound to the caller's own attempt."""
    from herdr_master.pipeline.core_run_state import CoreRunState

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
        digest = hashlib.sha256(_private_file(artifact, MAX_REPORT_BYTES)).hexdigest()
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
        await adapter.send(
            rpc,
            parent_identity,
            json.dumps(
                {
                    "run_id": binding.run_id,
                    "role": role,
                    "task_id": task,
                    "attempt": attempt,
                    "report_digest": digest,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        return {
            "run_id": binding.run_id,
            "role": role,
            "task_id": task,
            "attempt": attempt,
            "report_digest": digest,
        }

    try:
        receipt = asyncio.run(announce())
    except _FAILURES as exc:
        raise _fail("Core Ergo notify failed", exc) from exc
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("accept-report")
def accept_report(
    run_dir: Path = typer.Option(..., "--run-dir"),
    role: str = typer.Option(..., "--role"),
    task: str = typer.Option(..., "--task"),
    attempt: int = typer.Option(..., "--attempt"),
) -> None:
    """Accept one durable report artifact resolved from the ledger, not the caller."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    try:
        state = CoreRunState.load_for_coordinator(run_dir)
        record = _attempt(state, role, task, attempt)
        if record.state not in {"awaiting_start", "prompt_accepted"} or record.report_digest:
            raise ValueError("attempt is stale or already reported")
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
        state.acknowledge_report(role, task, attempt, digest)
    except _FAILURES as exc:
        raise _fail("Core Ergo accept-report refused", exc) from exc
    typer.echo(
        json.dumps(
            {
                "run_id": state.binding.run_id,
                "role": role,
                "task_id": task,
                "attempt": attempt,
                "report_digest": digest,
                "report_path": str(path),
                "verdict": verdict,
            },
            sort_keys=True,
        )
    )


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
        typer.echo(json.dumps({"run_id": binding.run_id, "attempts": attempts}))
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
    socket: Optional[Path] = typer.Option(
        None, "--socket", help="Verify against the pinned run Core socket path."
    ),
) -> None:
    """Clean up only acknowledged attempts owned by this run."""
    from herdr_master.pipeline.core_run_state import CoreRunState

    async def sweep() -> dict:
        state = CoreRunState.load_for_coordinator(run_dir)
        binding = state.binding
        adapter = _adapter(binding, socket_path=socket)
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
        cleaned = await state.cleanup_owned(adapter, _rpc(binding))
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
