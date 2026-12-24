"""CLI access to the shared persona launch configuration and runner."""

import asyncio
import json
import math
import sys
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from herdr_master.core.config import load_effective_project_config
from herdr_master.core.models import PersonaLaunchSpec
from herdr_master.core.persona import (
    MAX_REVIEW_REQUEST_BYTES, PersonaLaunchError, compose_persona_request,
    get_persona_launch, reset_persona_launch, resolve_persona_launch,
    run_persona_oneshot, save_persona_launch,
)

persona_app = typer.Typer(help="Configure and run a review persona.", no_args_is_help=True)


def _emit(payload, as_json):
    if as_json:
        typer.echo(json.dumps(payload, default=str))
    else:
        typer.echo(json.dumps(payload, indent=2, default=str))


def _error(exc, as_json):
    payload = exc.as_dict() if isinstance(exc, PersonaLaunchError) else {"error": str(exc)}
    if as_json:
        _emit(payload, True)
    else:
        typer.echo(payload["error"], err=True)
    raise typer.Exit(2)


@persona_app.command("config")
def config_command(
    persona_id: str,
    json_output: bool = typer.Option(False, "--json"),
    mode: Optional[str] = typer.Option(None, "--mode"),
    model_source: Optional[str] = typer.Option(None, "--model-source"),
    harness: Optional[str] = typer.Option(None, "--harness"),
    model: Optional[str] = typer.Option(None, "--model"),
    effort: Optional[str] = typer.Option(None, "--effort"),
    reset: bool = typer.Option(False, "--reset"),
):
    try:
        values = {"mode": mode, "model_source": model_source, "harness": harness, "model": model, "effort": effort}
        writing = any(value is not None for value in values.values())
        if reset and writing:
            raise PersonaLaunchError("--reset cannot be combined with launch settings")
        if reset:
            reset_persona_launch(persona_id)
        elif writing:
            if mode is None or model_source is None:
                raise PersonaLaunchError("Writes require both --mode and --model-source")
            spec = PersonaLaunchSpec.model_validate({k: v for k, v in values.items() if v is not None})
            if spec.model_source == "explicit":
                resolve_persona_launch(
                    persona_id,
                    spec=spec,
                    config=load_effective_project_config(Path.cwd()),
                    parent_harness=spec.harness if spec.mode == "subagent" else None,
                )
            save_persona_launch(persona_id, spec)
        result = get_persona_launch(persona_id)
        if result["launch_error"]:
            error = result["launch_error"]
            raise PersonaLaunchError(error["error"], field=error["field"], code=error["code"])
        _emit({"launch_spec": result["launch_spec"].model_dump(mode="json"), "launch_error": None}, json_output)
    except (PersonaLaunchError, ValidationError, OSError, ValueError) as exc:
        _error(exc, json_output)


def _read_task_file(task_file: str) -> str:
    limit = MAX_REVIEW_REQUEST_BYTES + 1
    if task_file == "-":
        if getattr(sys.stdin, "buffer", None) is not None:
            raw = sys.stdin.buffer.read(limit)
        else:
            text = sys.stdin.read(limit)
            if len(text.encode("utf-8")) > MAX_REVIEW_REQUEST_BYTES:
                raise PersonaLaunchError("Review request exceeds 64 KiB; reduce the input", field="task")
            return text
    else:
        with Path(task_file).open("rb") as handle:
            raw = handle.read(limit)
    if len(raw) > MAX_REVIEW_REQUEST_BYTES:
        raise PersonaLaunchError("Review request exceeds 64 KiB; reduce the input", field="task")
    return raw.decode("utf-8")


@persona_app.command("run")
def run_command(
    persona_id: str,
    task: Optional[str] = typer.Option(None, "--task"),
    task_file: Optional[str] = typer.Option(None, "--task-file"),
    cwd: Optional[Path] = typer.Option(None, "--cwd"),
    timeout: float = typer.Option(120.0, "--timeout"),
    prepare_native: bool = typer.Option(False, "--prepare-native"),
    parent_harness: Optional[str] = typer.Option(None, "--parent-harness"),
    parent_model: Optional[str] = typer.Option(None, "--parent-model"),
    parent_effort: Optional[str] = typer.Option(None, "--parent-effort"),
    json_output: bool = typer.Option(False, "--json"),
):
    try:
        if (task is None) == (task_file is None):
            raise PersonaLaunchError("Specify exactly one of --task and --task-file", field="task")
        if not math.isfinite(timeout) or timeout <= 0:
            raise PersonaLaunchError("Timeout must be positive and finite", field="timeout")
        directory = (cwd or Path.cwd()).resolve()
        if not directory.is_dir():
            raise PersonaLaunchError("Working directory does not exist", field="cwd")
        if task_file is not None:
            task = _read_task_file(task_file)
        stored = get_persona_launch(persona_id)
        if stored["launch_error"]:
            err = stored["launch_error"]
            raise PersonaLaunchError(err["error"], field=err["field"], code=err["code"])
        spec = stored["launch_spec"]
        if spec.mode == "subagent" and not prepare_native:
            raise PersonaLaunchError("Native persona requires --prepare-native and actual parent context", field="launch_spec.mode")
        if spec.mode == "oneshot" and prepare_native:
            raise PersonaLaunchError("--prepare-native is invalid for one-shot mode", field="launch_spec.mode")
        if not prepare_native and any(x is not None for x in (parent_harness, parent_model, parent_effort)):
            raise PersonaLaunchError("Parent context requires --prepare-native")
        if prepare_native and (not parent_harness or not parent_model):
            raise PersonaLaunchError("Native preparation requires --parent-harness and --parent-model")
        config = load_effective_project_config(directory)
        if prepare_native:
            descriptor = resolve_persona_launch(persona_id, spec=spec, config=config, parent_harness=parent_harness, parent_model=parent_model, parent_effort=parent_effort)
            result = {"status": "native_required", "descriptor": descriptor, "task": compose_persona_request(persona_id, task)}
            _emit(result, json_output)
            return
        result = asyncio.run(run_persona_oneshot(persona_id, spec=spec, config=config, task=task, cwd=directory, timeout_s=timeout))
        if json_output:
            _emit(result, True)
        else:
            sys.stdout.write(result.get("stdout", ""))
            sys.stderr.write(result.get("stderr", ""))
        status = result.get("status")
        code = 124 if status == "timeout" else 127 if status == "unavailable" else result.get("exit_code")
        if code is None:
            code = 2
        if code < 0:
            code = 128 - code
        if code:
            raise typer.Exit(code)
    except (PersonaLaunchError, ValidationError, OSError, UnicodeError, ValueError) as exc:
        _error(exc, json_output)
