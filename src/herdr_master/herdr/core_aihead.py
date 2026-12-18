"""Experimental, explicitly selected Core-hosted AiHead lifecycle.

Harnesses receive the initial prompt via argv or a private mode-0600 query file
(for query_file harnesses such as Hermes). Core exposes terminal argv in
metadata. A successful spawn does not establish that the harness processed the
prompt.
"""

import os
import uuid
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import which

from herdr_master.core.catalog import (
    CatalogError,
    build_core_argv,
    effective_launch_model,
    get_harness,
    supported_harnesses,
)
from herdr_master.core.config import (
    load_effective_models_state,
    load_effective_project_config,
    load_project_config,
)
from herdr_master.core.run_config import (
    RUN_CONFIG_ENV,
    apply_run_config_to_models_state,
    load_active_run_config,
    parse_run_config,
)
from herdr_master.herdr import core_client
from herdr_master.herdr.core_delegation import core_allowlist_for_harness
from herdr_master.pipeline.core_prompt import build_core_aihead_prompt


class CoreAiHeadError(Exception):
    """Discovery or lifecycle could not be completed safely."""


@dataclass(frozen=True)
class CoreAiHeadResult:
    address: str
    created: bool
    state: str
    prompt_status: str


def write_private_core_query_file(
    prompt: str,
    *,
    prefix: str = "core-query",
    query_dir: str | Path | None = None,
) -> Path:
    """Write a prompt to a mode-0600 file inside a mode-0700 state directory."""
    target_dir = (
        Path(query_dir).expanduser().resolve()
        if query_dir is not None
        else (Path.home() / ".local" / "state" / "herdr-master" / "core-queries")
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)
    if target_dir.is_symlink():
        raise CoreAiHeadError(f"refusing to write Core query file into symlink dir: {target_dir}")
    safe_prefix = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in prefix)
    filename = f"{safe_prefix}-{uuid.uuid4().hex}.md"
    query_path = target_dir / filename
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(query_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt)
    except Exception:
        try:
            query_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return query_path


def _resolve_core_project_dir(cwd: str | Path | None, *, verify_cwd: bool) -> Path:
    """Resolve or validate the Core AiHead project directory."""
    if verify_cwd:
        project = Path(cwd or Path.cwd()).expanduser().resolve()
        if not project.is_dir():
            raise CoreAiHeadError(f"project directory does not exist: {project}")
        return project
    if not isinstance(cwd, (str, Path)):
        raise CoreAiHeadError("project directory must be a non-empty absolute path")
    raw = str(cwd).strip()
    if not raw or "\x00" in raw:
        raise CoreAiHeadError("project directory must be a non-empty absolute path")
    project = Path(raw)
    if not project.is_absolute() or ".." in project.parts:
        raise CoreAiHeadError(f"project directory must be an absolute path without '..': {raw}")
    return project


async def ensure_core_aihead(
    *, backend: str, config_path=None, cwd=None, kind=None, model=None,
    effort=None, dangerously_skip_permissions=None, task=None, automode=None,
    use_merge_requests=None, verify_cwd: bool = True,
    executable="hc", harness_executable=None, timeout=5.0, query_dir=None,
    run_config=None,
) -> CoreAiHeadResult:
    """Find or start a head on the selected Core, without retrying mutations.

    ``argv_unconfirmed`` / ``query_file_unconfirmed`` means the prompt was
    passed to the harness, not that it was delivered or processed. Reuse never
    sends an additional message. Ordinary Core launches always omit
    permission-bypass flags.
    """
    del dangerously_skip_permissions  # Ordinary Core launches never emit bypass flags.
    if backend != "core":
        raise CoreAiHeadError("Core lifecycle requires backend='core'")
    try:
        parsed_run_config = parse_run_config(run_config)
        effective_run_config = (
            parsed_run_config if parsed_run_config is not None else load_active_run_config()
        )
    except ValueError as exc:
        raise CoreAiHeadError(f"invalid run_config: {exc}") from exc
    project = _resolve_core_project_dir(cwd, verify_cwd=verify_cwd)
    config = load_project_config(config_path or project)
    models_state = load_effective_models_state(
        config_path or project,
        project_cfg=config,
        apply_run_config=False,
    )
    if effective_run_config is not None:
        models_state = apply_run_config_to_models_state(models_state, effective_run_config)
    head = config.ai_head
    binding = head.binding
    kind = getattr(kind, "value", kind) or binding.kind.value
    model = model if model is not None else binding.model
    if effort is not None:
        effort = getattr(effort, "value", effort)
    elif kind == binding.kind.value and model == binding.model:
        effort = getattr(binding.effort, "value", binding.effort)
    else:
        effort = None
    digest = sha256(str(project).encode("utf-8")).hexdigest()
    name = f"aihead-{digest[:24]}"
    labels = {"aihead.role": "head", "aihead.project": digest}

    listing = await core_client.terminal_list(timeout=timeout, executable=executable)
    if not isinstance(listing, dict) or not isinstance(listing.get("terminals"), list):
        raise CoreAiHeadError("invalid Core terminal list; refusing to start")
    matches = []
    for terminal in listing["terminals"]:
        if not isinstance(terminal, dict) or terminal.get("state") not in ("live", "finished"):
            raise CoreAiHeadError("invalid Core terminal entry; refusing to start")
        if terminal["state"] != "live":
            continue
        terminal_labels = terminal.get("labels")
        if not isinstance(terminal_labels, dict):
            raise CoreAiHeadError("invalid Core terminal labels; refusing to start")
        by_name = terminal.get("name") == name
        by_label = all(terminal_labels.get(k) == v for k, v in labels.items())
        if by_name != by_label:
            raise CoreAiHeadError("conflicting Core AiHead identity; refusing to start")
        if by_name:
            matches.append(terminal)
    if len(matches) > 1:
        raise CoreAiHeadError("multiple Core AiHeads match this project")
    if matches:
        address = matches[0].get("address")
        if not isinstance(address, str) or not address.strip():
            raise CoreAiHeadError("existing Core AiHead has no address")
        if task is not None:
            raise CoreAiHeadError(f"existing Core AiHead {address}; task was not sent")
        if effective_run_config is not None:
            raise CoreAiHeadError(
                f"existing Core AiHead {address} is already running; cannot apply new per-run "
                "configuration without restarting it"
            )
        state = "spawn_pending" if matches[0].get("reason") == "spawn_pending" else "live"
        return CoreAiHeadResult(address, False, state, "not_sent")

    try:
        spec = get_harness(kind)
    except CatalogError as exc:
        raise CoreAiHeadError(f"unsupported Core harness: {kind}: {exc}") from exc
    if (
        not spec.supports_core
        or spec.core is None
        or not spec.core.head_supported
        or spec.kind not in supported_harnesses(mode="core")
    ):
        raise CoreAiHeadError(
            f"unsupported Core head harness: {spec.kind}"
        )
    if spec.kind in models_state.disabled_harnesses:
        raise CoreAiHeadError(f"harness '{spec.kind}' is disabled in effective/run config")
    # Same Core allowlist policy as worker delegation: an explicit empty list denies all.
    # The allowlist is checked against the model the argv builder will actually launch:
    # effort can turn a base slug into a different variant.
    allowed = core_allowlist_for_harness(models_state.available, spec.kind)
    effective_model = None
    if model is not None:
        try:
            effective_model = effective_launch_model(spec.kind, model, effort)
        except CatalogError as exc:
            raise CoreAiHeadError(f"invalid Core AiHead model '{model}': {exc}") from exc
    if allowed is not None:
        if effective_model is None:
            raise CoreAiHeadError(
                f"cannot resolve a model to check against the Core allowlist for "
                f"harness '{spec.kind}'"
            )
        if effective_model not in allowed:
            raise CoreAiHeadError(
                f"model '{effective_model}' is not permitted by the Core allowlist for "
                f"harness '{spec.kind}'"
            )
    if harness_executable:
        resolved_exe = str(harness_executable).strip()
    else:
        exe = which(spec.kind)
        if not exe:
            raise CoreAiHeadError(f"{spec.kind} executable not found")
        resolved_exe = str(Path(exe).resolve())
    if use_merge_requests is None:
        use_merge_requests = load_effective_project_config(
            config_path or project
        ).ai_head.use_merge_requests
    prompt = build_core_aihead_prompt(
        head_config=head, initial_task=task, origin_cwd=str(project),
        automode=head.automode if automode is None else automode,
        use_merge_requests=use_merge_requests,
        available=models_state.available,
        run_config=effective_run_config,
        disabled_harnesses=models_state.disabled_harnesses,
    )
    try:
        if spec.core.prompt_delivery == "query_file":
            query_path = write_private_core_query_file(
                prompt, prefix=f"aihead-{spec.kind}", query_dir=query_dir
            )
            argv = build_core_argv(
                spec.kind,
                effective_model if effective_model is not None else model,
                effort,
                executable=resolved_exe,
                query_path=str(query_path),
                skip_permissions=False,
            )
            prompt_status = "query_file_unconfirmed"
        else:
            argv = build_core_argv(
                spec.kind,
                effective_model if effective_model is not None else model,
                effort,
                executable=resolved_exe,
                prompt_text=prompt,
                skip_permissions=False,
            )
            prompt_status = "argv_unconfirmed"
    except CatalogError as exc:
        raise CoreAiHeadError(f"invalid Core AiHead launch arguments: {exc}") from exc

    run_params: dict[str, object] = {
        "argv": argv,
        "cwd": str(project),
        "name": name,
        "labels": labels,
        "no_parent": True,
        "wait": False,
    }
    if effective_run_config is not None:
        run_params["env"] = {RUN_CONFIG_ENV: effective_run_config.to_env_json()}
    try:
        result = await core_client.request(
            "terminal.run", run_params,
            timeout=timeout, executable=executable,
        )
    except core_client.CoreClientError as exc:
        raise CoreAiHeadError(
            f"Core start failed or outcome unknown for {name}; inspect before retrying: {exc}"
        ) from exc
    if (not isinstance(result, dict) or not isinstance(result.get("address"), str)
            or not result["address"].strip()):
        raise CoreAiHeadError(f"Core start outcome unknown for {name}; inspect before retrying")
    address = result["address"]
    if result.get("reason") == "spawn_pending":
        return CoreAiHeadResult(address, True, "spawn_pending", "unknown")
    state = result.get("state")
    if state not in ("live", "finished"):
        raise CoreAiHeadError(f"Core start state unknown for {address}; inspect before retrying")
    return CoreAiHeadResult(address, True, state, prompt_status)
