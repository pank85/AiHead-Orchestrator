"""Shared, private persona launch metadata and conservative route resolution."""

import asyncio
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import signal
import shutil
import tempfile
from typing import Any

from pydantic import ValidationError

from herdr_master.core.available_models import enabled_model_ids
from herdr_master.core.catalog import (
    CatalogError, _require_model, build_agent_args, describe_native_agent,
    get_harness, model_authorizes_binding, normalize_effort,
)
from herdr_master.core.models import PersonaLaunchSpec


MAX_REVIEW_REQUEST_BYTES = 65536


@dataclass(frozen=True)
class PersonaDefinition:
    display_name: str
    resource: str
    prompt_filename: str
    decisions_filename: str
    launch_filename: str
    review_only: bool = True


PERSONA_DEFINITIONS = {
    "human-architect": PersonaDefinition(
        "Human Architect", "human-architect.md", "human-architect.md",
        "decisions.md", "human-architect.launch.json",
    ),
}


class PersonaLaunchError(ValueError):
    def __init__(self, message: str, *, field: str = "launch_spec", code: str = "invalid_persona_launch"):
        super().__init__(message)
        self.field = field
        self.code = code

    def as_dict(self) -> dict[str, Any]:
        return {"error": str(self), "code": self.code, "field": self.field}


def _definition(persona_id: str) -> PersonaDefinition:
    try:
        return PERSONA_DEFINITIONS[persona_id]
    except (KeyError, TypeError):
        raise PersonaLaunchError("Unknown persona", field="persona_id") from None


def _directory(persona_dir: Path | None) -> Path:
    return Path(persona_dir) if persona_dir is not None else Path.home() / ".herdr-master" / "persona"


def get_persona_launch(persona_id: str, *, persona_dir: Path | None = None) -> dict[str, Any]:
    path = _directory(persona_dir) / _definition(persona_id).launch_filename
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"schema_version", "launch_spec"} or type(data["schema_version"]) is not int or data["schema_version"] != 1:
            raise ValueError("Unsupported or malformed launch metadata")
        spec = PersonaLaunchSpec.model_validate(data["launch_spec"])
    except FileNotFoundError:
        return {"launch_spec": PersonaLaunchSpec(), "launch_error": None}
    except (ValueError, TypeError, ValidationError) as exc:
        error = PersonaLaunchError(f"Invalid persona launch metadata; save or reset to repair: {exc}", code="repairable_persona_launch")
        return {"launch_spec": None, "launch_error": error.as_dict()}
    return {"launch_spec": spec, "launch_error": None}


def save_persona_launch(persona_id: str, spec: PersonaLaunchSpec | dict, *, persona_dir: Path | None = None) -> PersonaLaunchSpec:
    definition = _definition(persona_id)
    parsed = PersonaLaunchSpec.model_validate(spec)
    directory = _directory(persona_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EROFS}:
            raise
    fd, temporary = tempfile.mkstemp(prefix=".persona-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": 1, "launch_spec": parsed.model_dump(mode="json")}, handle)
            handle.write("\n")
        os.replace(temporary, directory / definition.launch_filename)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return parsed


def reset_persona_launch(persona_id: str, *, persona_dir: Path | None = None) -> None:
    (_directory(persona_dir) / _definition(persona_id).launch_filename).unlink(missing_ok=True)


def resolve_persona_launch(persona_id: str, *, spec: PersonaLaunchSpec | dict, config: Any,
                           parent_harness: Any = None, parent_model: str | None = None,
                           parent_effort: Any = None) -> dict[str, Any]:
    """Resolve a policy-checked native descriptor or headless argv template.

    One-shot argv excludes the prompt; prompt_transport indicates where to put it.
    route_verified is false until a live review-only smoke verifies the route.
    """
    _definition(persona_id)
    spec = PersonaLaunchSpec.model_validate(spec)
    parent = getattr(parent_harness, "value", parent_harness)
    harness = getattr(spec.harness, "value", spec.harness) if spec.model_source == "explicit" else parent
    model = spec.model if spec.model_source == "explicit" else parent_model
    effort = spec.effort.value if spec.effort is not None else (getattr(parent_effort, "value", parent_effort) if spec.model_source == "inherit" else None)
    if spec.mode == "subagent" and not parent:
        raise PersonaLaunchError("Native launch requires the actual calling harness", field="launch_spec.harness")
    if spec.mode == "subagent" and harness != parent:
        raise PersonaLaunchError("Native harness must match the calling harness", field="launch_spec.harness")
    if not harness or not model:
        raise PersonaLaunchError("Actual harness and model are required; no model fallback is available", field="launch_spec.model")
    try:
        hs = get_harness(harness)
        model = _require_model(harness, model)
        effort = normalize_effort(effort)
    except (CatalogError, ValueError) as exc:
        raise PersonaLaunchError(str(exc), field="launch_spec.model") from exc
    if not config.models.harnesses.get(hs.kind, True):
        raise PersonaLaunchError("Harness is disabled by project policy", field="launch_spec.harness")
    try:
        if spec.mode == "subagent":
            if hs.kind not in {"agy", "pi", "claude", "opencode"}:
                raise PersonaLaunchError("Harness has no native reviewer adapter", field="launch_spec.harness")
            descriptor = describe_native_agent(hs.kind, model, effort, role="reviewer", native_harness=parent)
            actual_model = model
        else:
            if hs.kind == "gemini":
                raise PersonaLaunchError("Gemini one-shot route is unavailable", field="launch_spec.harness", code="persona_route_unavailable")
            if hs.kind in {"opencode", "kilo", "codex"} and effort is not None:
                raise PersonaLaunchError("Explicit effort is unsupported for this one-shot route", field="launch_spec.effort")
            args = build_agent_args(hs.kind, model, effort, skip_permissions=False)
            actual_model = args[args.index("--model") + 1] if hs.kind in {"agy", "opencode"} else model
            if hs.kind in {"pi", "opencode", "kilo"}:
                if "/" not in model or not all(model.split("/", 1)):
                    raise PersonaLaunchError("Model must be provider/model", field="launch_spec.model")
                from herdr_master.core.catalog import _validate_identifier
                for component in model.split("/", 1):
                    _validate_identifier(hs.kind, "model component", component)
            if hs.kind == "pi":
                if ":" in model.rsplit("/", 1)[-1]:
                    raise PersonaLaunchError("Pi model must not encode effort in its ID", field="launch_spec.model")
                argv = ["pi", "--print", "--no-session", "--no-tools", "--no-extensions", *args, "--"]
                transport = "argument"
            elif hs.kind == "claude":
                argv = ["claude", "--print", "--no-session-persistence", "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--model", model]
                if effort:
                    argv += ["--effort", effort]
                transport = "stdin"
            elif hs.kind == "agy":
                argv = ["agy", *args, "--print"]
                transport = "argument"
            elif hs.kind == "codex":
                argv = ["codex", "exec", "--ephemeral", "--sandbox", "read-only", "--model", model, "-"]
                transport = "stdin"
            elif hs.kind == "opencode":
                argv = ["opencode", "run", "--model", actual_model, "--"]
                transport = "argument"
            elif hs.kind == "kilo":
                argv = ["kilo", "run", "--model", model, "--"]
                transport = "argument"
            elif hs.kind == "hermes":
                argv = ["hermes", "chat", "--oneshot", "--quiet", "--model", args[args.index("--model") + 1]]
                if "--provider" in args:
                    argv += ["--provider", args[args.index("--provider") + 1]]
                if effort:
                    argv += ["--reasoning", effort]
                argv += ["--query-file"]
                transport = "file"
            else:
                raise PersonaLaunchError("No one-shot adapter", field="launch_spec.harness")
    except CatalogError as exc:
        raise PersonaLaunchError(str(exc), field="launch_spec.model") from exc
    allowed = enabled_model_ids(config.models.available, "native" if spec.mode == "subagent" else "herdr", hs.kind)
    if allowed is not None and not any(model_authorizes_binding(hs.kind, item, actual_model) for item in allowed):
        raise PersonaLaunchError("Model is denied by project policy", field="launch_spec.model")
    if spec.mode == "subagent":
        return {**descriptor, "route_verified": False}
    return {"mode": "oneshot", "kind": hs.kind, "model": actual_model, "effort": effort,
            "argv": argv, "prompt_transport": transport, "route_verified": False}


async def _run_process(argv: list[str], prompt: bytes, *, cwd: Path, timeout_s: float) -> dict[str, Any]:
    """Run an internally constructed command, retaining bounded independent streams."""
    result = {"status": "unavailable", "exit_code": None, "stdout": "", "stderr": "",
              "stdout_truncated": False, "stderr_truncated": False}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd.resolve()), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        result["stderr"] = str(exc)
        return result
    buffers = [bytearray(), bytearray()]
    truncated = [False, False]

    async def drain(stream: asyncio.StreamReader, index: int) -> None:
        while chunk := await stream.read(65536):
            remaining = 262144 - len(buffers[index])
            buffers[index].extend(chunk[:remaining])
            truncated[index] |= len(chunk) > remaining

    async def feed() -> None:
        try:
            process.stdin.write(prompt)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    tasks = [asyncio.create_task(drain(process.stdout, 0)), asyncio.create_task(drain(process.stderr, 1)), asyncio.create_task(feed())]

    async def _wait_all() -> None:
        await asyncio.gather(*tasks, process.wait())

    gather_task = asyncio.create_task(_wait_all())

    async def kill_group(*, cancel_tasks: bool = False) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        if cancel_tasks:
            for task in tasks:
                if not task.done():
                    task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not gather_task.done():
            gather_task.cancel()
        await asyncio.gather(gather_task, return_exceptions=True)

    try:
        _, pending = await asyncio.wait((gather_task,), timeout=timeout_s)
        if pending:
            result["status"] = "timeout"
            await kill_group()
        else:
            gather_task.result()
            result["exit_code"] = process.returncode
            result["status"] = "completed" if process.returncode == 0 else "failed"
    except BaseException:
        await kill_group(cancel_tasks=True)
        raise
    result["stdout"] = buffers[0].decode("utf-8", errors="replace")
    result["stderr"] = buffers[1].decode("utf-8", errors="replace")
    result["stdout_truncated"], result["stderr_truncated"] = truncated
    return result


def compose_persona_request(persona_id: str, task: str, *, persona_dir: Path | None = None) -> str:
    """Compose a bounded review request from the persona prompt, decisions, and task."""
    definition = _definition(persona_id)
    directory = _directory(persona_dir)
    default_prompt = Path(__file__).resolve().parent.parent / "cockpit" / "personas" / definition.resource
    prompt_path = directory / definition.prompt_filename
    prompt = (prompt_path if prompt_path.is_file() else default_prompt).read_text(encoding="utf-8")
    decisions_path = directory / definition.decisions_filename
    decisions = decisions_path.read_text(encoding="utf-8") if decisions_path.is_file() else ""
    request = (prompt + "\n\nDecisions:\n" + decisions + "\n\n--- REVIEW REQUEST / ARTIFACT ---\n" + task
               + "\n--- END REVIEW REQUEST ---\nReview only. Do not edit files or delegate. Advice is not approval.\n")
    if len(request.encode("utf-8")) > MAX_REVIEW_REQUEST_BYTES:
        raise PersonaLaunchError("Review request exceeds 64 KiB; reduce the input", field="task")
    return request


async def run_persona_oneshot(persona_id: str, *, spec: PersonaLaunchSpec | dict, config: Any,
                               task: str, cwd: Path, timeout_s: float = 120,
                               persona_dir: Path | None = None) -> dict[str, Any]:
    """Execute a resolved standalone review request without a shell or HC session."""
    request = compose_persona_request(persona_id, task, persona_dir=persona_dir)
    encoded = request.encode("utf-8")
    if PersonaLaunchSpec.model_validate(spec).mode != "oneshot":
        raise PersonaLaunchError("One-shot execution requires oneshot mode", field="launch_spec.mode")
    route = resolve_persona_launch(persona_id, spec=spec, config=config)
    executable = shutil.which(route["kind"])
    if executable is None:
        return {"status": "unavailable", "exit_code": None, "stdout": "", "stderr": f"{route['kind']} executable not found", "stdout_truncated": False, "stderr_truncated": False}
    argv = [executable, *route["argv"][1:]]
    temporary = None
    try:
        if route["prompt_transport"] == "argument":
            argv.append(request)
        elif route["prompt_transport"] == "file":
            fd, temporary = tempfile.mkstemp(prefix="persona-review-")
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
            argv.append(temporary)
        return await _run_process(argv, encoded if route["prompt_transport"] == "stdin" else b"", cwd=cwd, timeout_s=timeout_s)
    finally:
        if temporary is not None:
            os.unlink(temporary)
