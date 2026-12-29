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
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from shutil import which
from typing import Any, Mapping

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
from herdr_master.herdr.core_delegation import (
    _bridge_confirms_same_host_os,
    core_allowlist_for_harness,
)
from herdr_master.pipeline.core_prompt import build_core_aihead_prompt


class CoreAiHeadError(Exception):
    """Discovery or lifecycle could not be completed safely."""


@dataclass(frozen=True)
class CoreAiHeadResult:
    address: str
    created: bool
    state: str
    prompt_status: str
    binding: dict | None = None
    snapshot_path: Path | None = None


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
    if os.name != "nt":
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
        if hasattr(os, "fchmod"):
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


async def write_remote_core_query_file(
    bridge: Any,
    prompt: str,
    *,
    prefix: str = "core-query",
    query_dir: str | Path | None = None,
    on: str | None = None,
) -> str:
    """Write a Core query file on the target host via ``CoreBridge.file_write``."""
    if not hasattr(bridge, "file_write"):
        raise CoreAiHeadError("Core bridge does not support remote file_write for query_file")
    safe_prefix = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in prefix)
    filename = f"{safe_prefix}-{uuid.uuid4().hex}.md"

    if query_dir is not None:
        raw_dir = str(query_dir).strip()
        if not raw_dir or "\x00" in raw_dir:
            raise CoreAiHeadError("Invalid remote query_dir")
        win_dir = PureWindowsPath(raw_dir)
        if win_dir.drive or ("\\" in raw_dir and not raw_dir.startswith("/")):
            target_path = str(win_dir / filename)
        else:
            target_path = str(PurePosixPath(raw_dir) / filename)
    else:
        if not hasattr(bridge, "probe_host_profile"):
            raise CoreAiHeadError(
                "Core bridge cannot probe target host home directory for query_file"
            )
        try:
            probe_kwargs = {"on": on} if on is not None else {}
            profile = await bridge.probe_host_profile(**probe_kwargs)
        except Exception as exc:
            raise CoreAiHeadError(
                f"Failed to probe target host profile for query_file: {exc}"
            ) from exc
        home = str((profile or {}).get("home") or "").strip()
        target_os = str((profile or {}).get("os") or "linux").strip().lower()
        if not home:
            raise CoreAiHeadError("Target host profile did not return a home directory")
        if target_os == "windows":
            target_path = str(
                PureWindowsPath(home) / ".herdr-master" / "core-queries" / filename
            )
        else:
            target_path = str(
                PurePosixPath(home)
                / ".local"
                / "state"
                / "herdr-master"
                / "core-queries"
                / filename
            )

    try:
        write_kwargs = {"on": on} if on is not None else {}
        written = await bridge.file_write(target_path, prompt.encode("utf-8"), **write_kwargs)
    except Exception as exc:
        raise CoreAiHeadError(
            f"Failed to write remote Core query file {target_path}: {exc}"
        ) from exc
    if isinstance(written, dict) and isinstance(written.get("path"), str) and written["path"]:
        return written["path"]
    return target_path


def _resolve_core_project_dir(cwd: str | PurePath | None, *, verify_cwd: bool) -> PurePath:
    """Resolve or validate the Core AiHead project directory."""
    if verify_cwd:
        project = Path(cwd or Path.cwd()).expanduser().resolve()
        if not project.is_dir():
            raise CoreAiHeadError(f"project directory does not exist: {project}")
        return project
    if not isinstance(cwd, (str, PurePath)):
        raise CoreAiHeadError("project directory must be a non-empty absolute path")
    raw = str(cwd).strip()
    if not raw or "\x00" in raw:
        raise CoreAiHeadError("project directory must be a non-empty absolute path")
    posix = PurePosixPath(raw)
    win = PureWindowsPath(raw)
    is_posix_abs = posix.is_absolute()
    is_win_abs = win.is_absolute() and bool(win.drive)
    if (not is_posix_abs and not is_win_abs) or ".." in posix.parts or ".." in win.parts:
        raise CoreAiHeadError(f"project directory must be an absolute path without '..': {raw}")
    return win if is_win_abs else posix


async def _core_hello_identity(bridge: Any, executable: str, timeout: float) -> tuple[str, str]:
    if bridge is not None:
        rpc_fn = getattr(bridge, "rpc", None) or getattr(bridge, "_rpc", None)
        if rpc_fn is None:
            raise CoreAiHeadError("Core bridge does not support RPC hello")
        hello = await rpc_fn("hello", {"framed": False}, timeout=timeout)
    else:
        hello = await core_client.request(
            "hello", {"framed": False}, timeout=timeout, executable=executable
        )
    if not isinstance(hello, Mapping):
        raise CoreAiHeadError("Core hello has no core identity")
    generation = hello.get("generation")
    version = hello.get("version")
    if type(generation) is not int or generation < 0:
        raise CoreAiHeadError("Core hello lacks a valid pin_rpc generation")
    if not isinstance(version, str) or not version:
        raise CoreAiHeadError("Core hello lacks a valid pin_rpc version")
    core = hello.get("core")
    if not isinstance(core, Mapping):
        raise CoreAiHeadError("Core hello has no core identity")
    core_id = core.get("id")
    core_name = core.get("name")
    if not isinstance(core_id, str) or not core_id or not isinstance(core_name, str) or not core_name:
        raise CoreAiHeadError("Core hello lacks core.id or core.name")
    return core_id, core_name


async def _terminal_get(bridge: Any, executable: str, address: str, timeout: float) -> Any:
    if bridge is not None:
        rpc_fn = getattr(bridge, "rpc", None) or getattr(bridge, "_rpc", None)
        if rpc_fn is None:
            raise CoreAiHeadError("Core bridge does not support RPC terminal.get")
        return await rpc_fn("terminal.get", {"terminal": address}, timeout=timeout)
    return await core_client.request(
        "terminal.get", {"terminal": address}, timeout=timeout, executable=executable
    )


async def ensure_core_aihead(
    *, backend: str, config_path=None, cwd=None, kind=None, model=None,
    effort=None, dangerously_skip_permissions=None, task=None, automode=None,
    use_merge_requests=None, verify_cwd: bool = True,
    executable="hc", harness_executable=None, timeout=5.0, query_dir=None,
    run_config=None, bridge: Any = None, on: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
    snapshot_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_multiple: bool = False,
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
    captured = None
    snapshot_file: Path | None = None
    if (snapshot is None) != (snapshot_path is None):
        raise CoreAiHeadError("snapshot and snapshot_path must be given together")
    if snapshot is not None:
        from herdr_master.pipeline import startup_binding as startup

        try:
            captured = startup.verify_startup_binding(snapshot)
            expected_path = startup.default_snapshot_path(project)
        except startup.StartupBindingError as exc:
            raise CoreAiHeadError(f"invalid startup binding snapshot: {exc}") from exc
        if captured["project_root"] != str(project):
            raise CoreAiHeadError(
                "startup binding snapshot project_root does not match the Core project"
            )
        supplied_path = Path(snapshot_path)
        if (
            not supplied_path.is_absolute()
            or Path(supplied_path).resolve() != supplied_path
            or supplied_path != expected_path
        ):
            raise CoreAiHeadError(
                "startup binding snapshot path is not the project-rooted default"
            )
        snapshot_file = supplied_path
        try:
            disk = startup.parse_startup_binding(snapshot_file)
        except Exception as exc:
            raise CoreAiHeadError(f"invalid startup binding snapshot: {exc}") from exc
        if (
            disk["project_root"] != captured["project_root"]
            or disk["coordinator"] != captured["coordinator"]
            or disk["ergo"] != captured["ergo"]
        ):
            raise CoreAiHeadError(
                f"startup binding snapshot at {snapshot_file} does not match the captured snapshot; refusing to bind"
            )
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
    name = (
        f"aihead-{digest[:24]}-{uuid.uuid4().hex[:6]}"
        if allow_multiple
        else f"aihead-{digest[:24]}"
    )
    labels = {"aihead.role": "head", "aihead.project": digest}

    matches = []
    if not allow_multiple:
        if bridge is not None:
            try:
                if hasattr(bridge, "list_terminals"):
                    listing = await bridge.list_terminals(all_terminals=True)
                else:
                    rpc_fn = getattr(bridge, "rpc", None) or bridge._rpc
                    listing = await rpc_fn("terminal.list", {"all": True}, timeout=timeout)
            except Exception as exc:
                raise CoreAiHeadError(f"Core terminal list failed: {exc}") from exc
        else:
            listing = await core_client.terminal_list(timeout=timeout, executable=executable)
        if not isinstance(listing, dict) or not isinstance(listing.get("terminals"), list):
            raise CoreAiHeadError("invalid Core terminal list; refusing to start")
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
        state = "spawn_pending" if matches[0].get("reason") == "spawn_pending" else "live"
        if task is not None:
            raise CoreAiHeadError(f"existing Core AiHead {address}; task was not sent")
        if effective_run_config is not None:
            raise CoreAiHeadError(
                f"existing Core AiHead {address} is already running; cannot apply new per-run "
                "configuration without restarting it"
            )
        recorded_binding = None
        if captured is not None:
            from herdr_master.pipeline import startup_binding as startup

            terminal_labels = matches[0].get("labels")
            if not isinstance(terminal_labels, Mapping):
                raise CoreAiHeadError("invalid Core terminal labels; refusing to start")
            keys = (
                "aihead.binding.harness",
                "aihead.binding.model",
                "aihead.binding.effort",
            )
            if any(key not in terminal_labels for key in keys):
                raise CoreAiHeadError(
                    f"existing Core AiHead {address} has no recorded startup binding; refusing to reuse or duplicate"
                )
            values = [terminal_labels[key] for key in keys]
            existing = {
                "harness": None if values[0] == "absent" else values[0],
                "model": None if values[1] == "absent" else values[1],
                "effort": None if values[2] == "absent" else values[2],
            }
            try:
                same = startup._same_binding(captured["coordinator"], existing)
            except startup.StartupBindingError:
                same = False
            if not same:
                raise CoreAiHeadError(
                    f"existing Core AiHead {address} was started with a different startup binding "
                    f"({existing['harness']}/{existing['model']}/{existing['effort']}); refusing to reuse or duplicate"
                )
            disk_head = disk.get("head") if disk is not None else None
            if disk_head is not None and (
                disk_head.get("address") != address
                or disk_head.get("generation") != str(matches[0].get("created_ms"))
            ):
                raise CoreAiHeadError(
                    f"startup binding is already bound to a different head "
                    f"({disk_head.get('address')}); refusing to reuse {address}"
                )
            if state == "live":
                created_ms = matches[0].get("created_ms")
                if isinstance(created_ms, bool) or not isinstance(created_ms, int):
                    raise CoreAiHeadError(
                        f"existing Core AiHead {address} has no recorded generation; refusing to bind"
                    )
                try:
                    core_id, core_name = await _core_hello_identity(
                        bridge, executable, timeout
                    )
                    bound = startup.bind_startup_head(
                        snapshot_file,
                        address=address,
                        generation=str(created_ms),
                        core_id=core_id,
                        core_name=core_name,
                    )
                except startup.StartupBindingError as exc:
                    raise CoreAiHeadError(f"invalid startup binding snapshot: {exc}") from exc
                recorded_binding = bound["head"]
        return CoreAiHeadResult(
            address,
            False,
            state,
            "not_sent",
            binding=recorded_binding,
            snapshot_path=snapshot_file,
        )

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
    use_remote_target = bridge is not None and (
        getattr(bridge, "is_remote", False) or on is not None or not verify_cwd
    )
    if harness_executable:
        resolved_exe = str(harness_executable).strip()
    elif bridge is not None:
        if await _bridge_confirms_same_host_os(bridge, on=on, verify_cwd=verify_cwd):
            exe = which(spec.kind)
            resolved_exe = str(Path(exe).resolve()) if exe else spec.kind
        else:
            resolved_exe = spec.kind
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
        harness=spec.kind,
        use_merge_requests=use_merge_requests,
        available=models_state.available,
        run_config=effective_run_config,
        disabled_harnesses=models_state.disabled_harnesses,
    )
    try:
        if spec.core.prompt_delivery == "query_file":
            if use_remote_target and hasattr(bridge, "file_write"):
                query_path_str = await write_remote_core_query_file(
                    bridge,
                    prompt,
                    prefix=f"aihead-{spec.kind}",
                    query_dir=query_dir,
                    on=on,
                )
            else:
                query_path_str = str(
                    write_private_core_query_file(
                        prompt, prefix=f"aihead-{spec.kind}", query_dir=query_dir
                    )
                )
            argv = build_core_argv(
                spec.kind,
                effective_model if effective_model is not None else model,
                effort,
                executable=resolved_exe,
                query_path=query_path_str,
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

    run_labels = dict(labels)
    if captured is not None:
        run_labels["aihead.binding.harness"] = captured["coordinator"]["harness"]
        run_labels["aihead.binding.model"] = captured["coordinator"]["model"]
        run_labels["aihead.binding.effort"] = (
            captured["coordinator"]["effort"]
            if captured["coordinator"]["effort"] is not None
            else "absent"
        )
    run_params: dict[str, object] = {
        "argv": argv,
        "cwd": str(project),
        "name": name,
        "labels": run_labels,
        "no_parent": True,
        "wait": False,
    }
    if on is not None:
        run_params["on"] = on
    run_env: dict[str, str] = {}
    if env:
        # Cockpit-injected vars (e.g. X-Cockpit-Token) so the head can call the API.
        run_env.update({str(k): str(v) for k, v in env.items()})
    if effective_run_config is not None:
        run_env[RUN_CONFIG_ENV] = effective_run_config.to_env_json()
    if captured is not None:
        from herdr_master.pipeline import startup_binding as startup

        run_env[startup.STARTUP_BINDING_ENV] = str(snapshot_file)
    if run_env:
        run_params["env"] = run_env
    try:
        if bridge is not None:
            rpc_fn = getattr(bridge, "rpc", None) or getattr(bridge, "_rpc", None)
            if rpc_fn is None:
                raise CoreAiHeadError("Core bridge does not support RPC terminal.run")
            result = await rpc_fn("terminal.run", run_params, timeout=timeout)
        else:
            result = await core_client.request(
                "terminal.run", run_params,
                timeout=timeout, executable=executable,
            )
    except CoreAiHeadError:
        raise
    except Exception as exc:
        raise CoreAiHeadError(
            f"Core start failed or outcome unknown for {name}; inspect before retrying: {exc}"
        ) from exc
    if (not isinstance(result, dict) or not isinstance(result.get("address"), str)
            or not result["address"].strip()):
        raise CoreAiHeadError(f"Core start outcome unknown for {name}; inspect before retrying")
    address = result["address"]
    if result.get("reason") == "spawn_pending":
        return CoreAiHeadResult(
            address,
            True,
            "spawn_pending",
            "unknown",
            binding=None,
            snapshot_path=snapshot_file,
        )
    state = result.get("state")
    if state not in ("live", "finished"):
        raise CoreAiHeadError(f"Core start state unknown for {address}; inspect before retrying")
    recorded_binding = None
    if captured is not None:
        from herdr_master.pipeline import startup_binding as startup

        try:
            identity = await _terminal_get(bridge, executable, address, timeout)
            valid = False
            created_ms = None
            if isinstance(identity, Mapping):
                created_ms = identity.get("created_ms")
                identity_labels = identity.get("labels")
                valid = (
                    identity.get("state") == "live"
                    and not identity.get("parent")
                    and isinstance(identity_labels, Mapping)
                    and all(identity_labels.get(k) == v for k, v in labels.items())
                    and isinstance(created_ms, int)
                    and not isinstance(created_ms, bool)
                )
            if valid:
                core_id, core_name = await _core_hello_identity(bridge, executable, timeout)
                bound = startup.bind_startup_head(
                    snapshot_file,
                    address=address,
                    generation=str(created_ms),
                    core_id=core_id,
                    core_name=core_name,
                )
                recorded_binding = bound["head"]
        except Exception:
            recorded_binding = None
    return CoreAiHeadResult(
        address,
        True,
        state,
        prompt_status,
        binding=recorded_binding,
        snapshot_path=snapshot_file,
    )
