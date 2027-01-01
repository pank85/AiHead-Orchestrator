"""Minimal opt-in single-hop Core delegation helpers."""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from herdr_master.herdr import core_client


def _local_os_name() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform.lower()


async def _bridge_confirms_same_host_os(
    bridge: Any,
    *,
    on: str | None = None,
    verify_cwd: bool = True,
) -> bool:
    """Return True only when ``bridge`` is confirmed local and running the same OS."""
    if bridge is None:
        return True
    if getattr(bridge, "is_remote", False) or on is not None or not verify_cwd:
        return False
    probe = getattr(bridge, "probe_host_profile", None)
    if not callable(probe):
        return False
    try:
        profile = await probe(on=None)
    except Exception:
        return False
    if not isinstance(profile, Mapping):
        return False
    target_os = str(profile.get("os") or "").strip().lower()
    return bool(target_os) and target_os == _local_os_name()


class CoreDelegationError(Exception):
    """Raised when single-hop Core delegation fails or has an ambiguous outcome."""


@dataclass(frozen=True)
class CoreDelegationResult:
    """Verified outcome of a single-hop Core child spawn."""

    address: str
    state: str
    reason: str | None = None


@dataclass(frozen=True)
class CoreOneChildReport:
    """Verified outcome of a one-child Core delegation and wait workflow."""

    parent: str
    child: str
    exit_code: int | None
    wait_reason: str | None


async def delegate_core_child(
    argv: list[str],
    *,
    cwd: str | PurePath,
    name: str | None = None,
    labels: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    parent: str | None = None,
    allow_standalone: bool = False,
    wait: bool = False,
    timeout: float | None = None,
    executable: str = "hc",
    bridge: Any = None,
    on: str | None = None,
    keep: bool | None = None,
) -> CoreDelegationResult:
    """Spawn a single-hop child terminal on herdr-core without retrying ambiguous outcomes."""
    if not argv or not all(isinstance(arg, str) and arg for arg in argv):
        raise CoreDelegationError("argv must be a non-empty list of non-empty strings")
    cwd_str = str(cwd).strip()
    if not cwd_str:
        raise CoreDelegationError("cwd must be non-empty")
    effective_timeout = (60.0 if wait else 10.0) if timeout is None else timeout
    if effective_timeout <= 0:
        raise CoreDelegationError("timeout must be positive")

    resolved_parent = (
        parent.strip() if isinstance(parent, str) else os.environ.get("HC_TERMINAL_ID", "").strip()
    )
    if allow_standalone:
        if isinstance(parent, str) and parent.strip():
            raise CoreDelegationError("cannot combine explicit parent with allow_standalone=True")
        resolved_parent = ""
    elif not resolved_parent:
        raise CoreDelegationError(
            "Core child delegation requires a direct parent (HC_TERMINAL_ID or explicit parent)"
        )

    try:
        if bridge is not None:
            rpc_fn = getattr(bridge, "rpc", None) or getattr(bridge, "_rpc", None)
            if rpc_fn is None:
                raise CoreDelegationError("Core bridge does not support RPC terminal.run")
            params: dict[str, Any] = {
                "argv": list(argv),
                "cwd": cwd_str,
                "no_parent": allow_standalone,
                "wait": wait,
            }
            if name is not None:
                params["name"] = name
            if labels:
                params["labels"] = dict(labels)
            if env:
                params["env"] = dict(env)
            if keep is not None:
                params["keep"] = bool(keep)
            if resolved_parent and not allow_standalone:
                params["parent"] = resolved_parent
            if on is not None:
                params["on"] = on
            result = await rpc_fn("terminal.run", params, timeout=effective_timeout)
        else:
            result = await core_client.terminal_run(
                argv,
                cwd=cwd_str,
                name=name,
                labels=labels,
                env=env,
                parent=resolved_parent or None,
                no_parent=allow_standalone,
                wait=wait,
                timeout=effective_timeout,
                executable=executable,
                **({"keep": keep} if keep is not None else {}),
            )
    except CoreDelegationError:
        raise
    except Exception as exc:
        raise CoreDelegationError(
            f"Core child spawn failed or outcome unknown; inspect before retrying: {exc}"
        ) from exc

    if not isinstance(result, dict):
        raise CoreDelegationError(
            "Core child spawn returned non-object result; inspect before retrying"
        )
    address = result.get("address")
    if not isinstance(address, str) or not address.strip():
        raise CoreDelegationError(
            "Core child spawn outcome unknown (missing address); inspect before retrying"
        )
    reason = result.get("reason")
    if reason == "spawn_pending":
        raise CoreDelegationError(
            f"Core child spawn is pending for {address}; inspect before retrying"
        )
    state = result.get("state")
    if state not in ("live", "finished"):
        raise CoreDelegationError(
            f"Core child {address} reported unexpected state {state!r}; inspect before retrying"
        )
    return CoreDelegationResult(
        address=address,
        state=state,
        reason=reason if isinstance(reason, str) else None,
    )


async def send_core_child(
    target: str,
    text: str,
    *,
    timeout: float = 30.0,
    executable: str = "hc",
) -> Any:
    """Send a single message to a Core child terminal without retrying ambiguous sends."""
    if not isinstance(target, str) or not target.strip():
        raise CoreDelegationError("target must be a non-empty terminal address")
    if not isinstance(text, str) or not text:
        raise CoreDelegationError("text must be non-empty")
    if timeout <= 0:
        raise CoreDelegationError("timeout must be positive")
    try:
        return await core_client.terminal_send(
            target,
            text,
            timeout=timeout,
            executable=executable,
        )
    except core_client.CoreClientError as exc:
        raise CoreDelegationError(
            f"Core send to {target} failed or outcome unknown; inspect before retrying: {exc}"
        ) from exc


async def run_core_one_child_workflow(
    argv: list[str],
    *,
    cwd: str | Path,
    name: str | None = None,
    parent: str | None = None,
    wait_timeout: float = 30.0,
    executable: str = "hc",
) -> CoreOneChildReport:
    """Delegate work to one owned Core child terminal and wait for its completion."""
    if wait_timeout <= 0:
        raise CoreDelegationError("wait_timeout must be positive")
    resolved_parent = (
        parent.strip() if isinstance(parent, str) else os.environ.get("HC_TERMINAL_ID", "").strip()
    )
    if not resolved_parent:
        raise CoreDelegationError(
            "One-child Core workflow requires a direct parent (HC_TERMINAL_ID or explicit parent)"
        )
    spawned = await delegate_core_child(
        argv,
        cwd=cwd,
        name=name,
        labels={"aihead.role": "worker", "aihead.parent": resolved_parent},
        parent=resolved_parent,
        allow_standalone=False,
        wait=False,
        executable=executable,
    )
    try:
        wait_res = await core_client.request(
            "terminal.wait",
            {"terminal": spawned.address, "exit": True, "timeout_ms": int(wait_timeout * 1000)},
            timeout=wait_timeout + 5.0,
            executable=executable,
        )
    except core_client.CoreClientError as exc:
        raise CoreDelegationError(
            f"Core wait for child {spawned.address} failed; inspect before retrying: {exc}"
        ) from exc
    if not isinstance(wait_res, dict):
        raise CoreDelegationError("Core terminal.wait returned non-object result")
    reason = wait_res.get("reason")
    if reason != "exit":
        raise CoreDelegationError(
            f"Core child {spawned.address} did not exit cleanly (reason={reason!r})"
        )
    try:
        info = await core_client.request(
            "terminal.get",
            {"terminal": spawned.address},
            timeout=5.0,
            executable=executable,
        )
    except core_client.CoreClientError as exc:
        raise CoreDelegationError(
            f"Core terminal.get for {spawned.address} failed after exit: {exc}"
        ) from exc
    if not isinstance(info, dict):
        raise CoreDelegationError("Core terminal.get returned non-object result")
    exit_code = info.get("exit_code")
    if type(exit_code) is not int or exit_code != 0:
        raise CoreDelegationError(
            f"Core child {spawned.address} failed with exit_code={exit_code!r}"
        )
    return CoreOneChildReport(
        parent=resolved_parent,
        child=spawned.address,
        exit_code=exit_code,
        wait_reason=reason,
    )


def core_allowlist_for_harness(available: Any, kind: str) -> list[str] | None:
    """Resolve the Core allowlist for a harness, preserving explicit empty lists."""
    from herdr_master.core.available_models import enabled_model_ids

    if available is None:
        return None
    if available.core is not None:
        return enabled_model_ids(available, "core", kind)
    return enabled_model_ids(available, "herdr", kind)


def _normalize_model_for_harness(model: str, kind: str) -> str:
    """Strip matching ``kind:`` prefix and reject mismatched harness prefixes."""
    from herdr_master.core.models import HarnessKind

    text = model.strip()
    if not text:
        raise CoreDelegationError("model must be a non-empty string")
    if ":" in text:
        prefix, rest = text.split(":", 1)
        prefix_key = prefix.strip().lower()
        known = {member.value for member in HarnessKind}
        if prefix_key in known:
            if prefix_key != kind:
                raise CoreDelegationError(
                    f"Model {model!r} belongs to harness {prefix_key!r}, not {kind!r}"
                )
            text = rest.strip()
            if not text:
                raise CoreDelegationError(f"Model {model!r} is missing a model identifier")
    return text


def _effective_core_model(kind: str, model: str, effort: str | None) -> str:
    """Resolve the exact model the launch argv will run, or fail closed."""
    from herdr_master.core.catalog import CatalogError, effective_launch_model

    try:
        resolved = effective_launch_model(kind, model, effort)
    except CatalogError as exc:
        raise CoreDelegationError(f"Invalid Core binding for {kind}: {exc}") from exc
    if resolved is None:
        raise CoreDelegationError(
            f"Core binding for {kind!r} does not resolve to a launchable model; refusing to launch"
        )
    return resolved


def _build_core_launch_argv(
    *,
    kind: str,
    model: str | None = None,
    effort: str | None,
    executable: str,
    prompt: str,
    prefix: str,
    query_dir: str | Path | None = None,
) -> list[str]:
    """Build Core launch argv via catalog, using private query files for query_file harnesses."""
    from herdr_master.core.catalog import CatalogError, build_core_argv, get_harness
    from herdr_master.herdr.core_aihead import write_private_core_query_file

    spec = get_harness(kind)
    if not spec.supports_core or spec.core is None:
        raise CoreDelegationError(f"Harness {kind!r} is not supported in Core mode")
    try:
        if spec.core.prompt_delivery == "query_file":
            query_path = write_private_core_query_file(prompt, prefix=prefix, query_dir=query_dir)
            return build_core_argv(
                spec.kind,
                model,
                effort,
                executable=executable,
                query_path=str(query_path),
                skip_permissions=False,
            )
        return build_core_argv(
            spec.kind,
            model,
            effort,
            executable=executable,
            prompt_text=prompt,
            skip_permissions=False,
        )
    except CatalogError as exc:
        raise CoreDelegationError(f"Invalid Core binding for {spec.kind}: {exc}") from exc


async def _build_core_launch_argv_async(
    *,
    kind: str,
    model: str | None = None,
    effort: str | None,
    executable: str,
    prompt: str,
    prefix: str,
    query_dir: str | Path | None = None,
    bridge: Any = None,
    on: str | None = None,
    verify_cwd: bool = True,
) -> list[str]:
    """Build Core launch argv, writing query_file on remote targets via ``bridge.file_write``."""
    from herdr_master.core.catalog import CatalogError, build_core_argv, get_harness
    from herdr_master.herdr.core_aihead import CoreAiHeadError, write_remote_core_query_file

    spec = get_harness(kind)
    if not spec.supports_core or spec.core is None:
        raise CoreDelegationError(f"Harness {kind!r} is not supported in Core mode")
    use_remote_target = bridge is not None and (
        getattr(bridge, "is_remote", False) or on is not None or not verify_cwd
    )
    if spec.core.prompt_delivery == "query_file" and use_remote_target:
        if not hasattr(bridge, "file_write"):
            raise CoreDelegationError(
                f"Harness {spec.kind!r} requires remote file_write support for query_file delivery"
            )
        try:
            query_path = await write_remote_core_query_file(
                bridge, prompt, prefix=prefix, query_dir=query_dir, on=on
            )
            return build_core_argv(
                spec.kind,
                model,
                effort,
                executable=executable,
                query_path=query_path,
                skip_permissions=False,
            )
        except (CatalogError, CoreAiHeadError) as exc:
            raise CoreDelegationError(f"Invalid Core binding for {spec.kind}: {exc}") from exc
    return _build_core_launch_argv(
        kind=kind,
        model=model,
        effort=effort,
        executable=executable,
        prompt=prompt,
        prefix=prefix,
        query_dir=query_dir,
    )


class _EnrolledWorker:
    """Authority comparison row. Not a locally resolved squad member."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.model = str(row["model"])
        self.enabled = bool(row.get("enabled", True))
        self.effort = None


def _queried_workers(frozen_run: dict[str, Any] | None, kind: str) -> list[_EnrolledWorker]:
    """Use the enrolled comparison. Never call resolve_squad from Core."""
    if frozen_run is None:
        return []
    from herdr_master.pipeline.launcher import enrolled_worker_rows, query_enrolled_contract

    queried = query_enrolled_contract(frozen_run)
    return [_EnrolledWorker(row) for row in enrolled_worker_rows(queried["comparison"], kind)]


def _reference_dict(frozen_run: dict[str, Any] | None) -> dict[str, Any] | None:
    if frozen_run is None:
        return None
    from herdr_master.pipeline.bootstrap import parse_frozen_run_reference

    return parse_frozen_run_reference(frozen_run).to_dict()


_COCKPIT_PROPAGATED_ENV_KEYS: tuple[str, ...] = (
    "AIHEAD_COCKPIT_MCP_URL",
    "AIHEAD_COCKPIT_MCP_TOKEN",
    "AIHEAD_COCKPIT_URL",
    "AIHEAD_COCKPIT_TOKEN",
    "X-Cockpit-Token",
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::"})


def _is_propagatable_cockpit_url(raw_url: str | None, *, is_remote: bool) -> bool:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    if host in _WILDCARD_HOSTS:
        return False
    if is_remote and host in _LOOPBACK_HOSTS:
        return False
    return True


def _inherited_cockpit_env(*, is_remote: bool) -> dict[str, str]:
    """Inherit safe Cockpit/MCP env vars from os.environ for child sessions.

    Never leaks loopback/wildcard URLs or orphan bearer tokens to remote targets
    (or from a Cockpit server process that only holds a token in os.environ).
    """
    inherited: dict[str, str] = {}
    cockpit_url = (os.environ.get("AIHEAD_COCKPIT_URL") or "").strip()
    if _is_propagatable_cockpit_url(cockpit_url, is_remote=is_remote):
        inherited["AIHEAD_COCKPIT_URL"] = cockpit_url
        for token_key in ("AIHEAD_COCKPIT_TOKEN", "X-Cockpit-Token"):
            token_val = (os.environ.get(token_key) or "").strip()
            if token_val:
                inherited[token_key] = token_val
    mcp_url = (os.environ.get("AIHEAD_COCKPIT_MCP_URL") or "").strip()
    if _is_propagatable_cockpit_url(mcp_url, is_remote=is_remote):
        inherited["AIHEAD_COCKPIT_MCP_URL"] = mcp_url
        mcp_token = (os.environ.get("AIHEAD_COCKPIT_MCP_TOKEN") or "").strip()
        if mcp_token:
            inherited["AIHEAD_COCKPIT_MCP_TOKEN"] = mcp_token
    return inherited


async def delegate_core_task(
    objective: str,
    *,
    cwd: str | PurePath,
    harness: str = "pi",
    model: str | None = None,
    effort: str | None = None,
    config_path: Path | None = None,
    name: str | None = None,
    parent: str | None = None,
    timeout: float = 10.0,
    executable: str = "hc",
    harness_executable: str | None = None,
    query_dir: str | Path | None = None,
    frozen_run: dict[str, Any] | None = None,
    bridge: Any = None,
    on: str | None = None,
    verify_cwd: bool = True,
    keep: bool | None = None,
    extra_labels: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    standalone: bool = False,
) -> CoreDelegationResult:
    """Spawn an owned Core worker. Does not resolve a squad.

    ``standalone=True`` allows a parentless spawn (cockpit cron jobs); ``keep`` /
    ``extra_labels`` / ``env`` are forwarded to the terminal.run RPC.
    """
    from herdr_master.core.catalog import (
        CatalogError,
        get_harness,
        model_authorizes_binding,
        supported_harnesses,
    )
    from herdr_master.core.config import (
        HerdrMasterConfig,
        find_project_config_path,
        load_effective_models_state,
        load_project_config,
    )
    from herdr_master.core.run_config import (
        RUN_CONFIG_ENV,
        apply_run_config_to_models_state,
        load_active_run_config,
    )

    if not isinstance(objective, str) or not objective.strip():
        raise CoreDelegationError("objective must be a non-empty string")
    try:
        spec = get_harness(harness)
    except CatalogError as exc:
        raise CoreDelegationError(f"Unsupported Core harness {harness!r}: {exc}") from exc
    if (
        not spec.supports_core
        or spec.core is None
        or not spec.core.worker_supported
        or spec.kind not in supported_harnesses(mode="core")
    ):
        raise CoreDelegationError(f"Harness {spec.kind!r} does not support Core worker delegation")

    if isinstance(parent, str) and parent.strip():
        resolved_parent = parent.strip()
    elif standalone:
        # Standalone spawns (cockpit cron runs) have no parent session to
        # report to: never inherit the Cockpit's own HC_TERMINAL_ID.
        resolved_parent = ""
    else:
        resolved_parent = os.environ.get("HC_TERMINAL_ID", "").strip()
    if not resolved_parent and not standalone:
        raise CoreDelegationError(
            "Core task delegation requires a direct parent (HC_TERMINAL_ID or explicit parent)"
        )

    effective_cfg_path = config_path or find_project_config_path(Path(cwd))
    try:
        cfg = (
            load_project_config(effective_cfg_path)
            if effective_cfg_path is not None
            else HerdrMasterConfig()
        )
        active_run = load_active_run_config()
        models_state = load_effective_models_state(
            effective_cfg_path or Path(cwd),
            project_cfg=cfg,
            apply_run_config=False,
        )
        if active_run is not None:
            models_state = apply_run_config_to_models_state(models_state, active_run)
        all_kind_workers = _queried_workers(frozen_run, spec.kind)
    except Exception as exc:
        raise CoreDelegationError(f"Invalid Core worker configuration: {exc}") from exc

    if spec.kind in models_state.disabled_harnesses:
        raise CoreDelegationError(f"Harness {spec.kind!r} is disabled in effective/run config")

    allowed = core_allowlist_for_harness(models_state.available, spec.kind)
    enabled_workers = [w for w in all_kind_workers if w.enabled]
    permitted_workers = (
        [w for w in enabled_workers if w.model in allowed]
        if allowed is not None
        else list(enabled_workers)
    )

    worker_effort = effort
    requested_model: str | None = None
    if model is not None:
        requested_model = _normalize_model_for_harness(model, spec.kind)
        matched = [w for w in permitted_workers if w.model == requested_model]
        if frozen_run is not None and not matched:
            raise CoreDelegationError("Worker model is not an enabled enrolled binding.")
        worker_model = requested_model
        if worker_effort is None and matched and matched[0].effort is not None:
            worker_effort = matched[0].effort.value
    elif permitted_workers:
        worker = permitted_workers[0]
        worker_model = worker.model
        if worker_effort is None and worker.effort is not None:
            worker_effort = worker.effort.value
    else:
        raise CoreDelegationError(
            f"No explicit model or enrolled {spec.kind} worker binding. "
            "Refusing to resolve a Core squad or invent a model from the allowlist."
        )

    # Resolve the exact model the launcher will run before authorizing anything:
    # effort turns a base family slug into one concrete variant.
    effective_model = _effective_core_model(spec.kind, worker_model, worker_effort)
    # Both the selected binding and the launch identity must survive the disable check,
    # whether the caller named a model or the squad selected one implicitly.
    authorized_models = {worker_model, effective_model}
    disabled_match = [w for w in all_kind_workers if not w.enabled and w.model in authorized_models]
    # The squad's explicit disable wins before any family/alias authorization.
    if disabled_match:
        requested_label = model if model is not None else worker_model
        requested_note = (
            "" if requested_label == effective_model else f" (requested as {requested_label!r})"
        )
        raise CoreDelegationError(
            f"Model {effective_model!r}{requested_note} is disabled in the enrolled Core "
            f"comparison for harness {spec.kind!r}"
        )
    if allowed is not None and effective_model not in allowed:
        raise CoreDelegationError(
            f"Model {effective_model!r} (effective for requested {worker_model!r}) is not "
            f"permitted by allowlist for Core harness {spec.kind!r}"
        )
    # Fail closed: a squad that binds this harness is authoritative for it, so an
    # allowlisted model outside the enabled bindings is rejected, not launched.
    if all_kind_workers and not any(
        model_authorizes_binding(spec.kind, w.model, effective_model) for w in permitted_workers
    ):
        raise CoreDelegationError(
            f"Model {effective_model!r} is not authorized by any enabled enrolled binding "
            f"for Core harness {spec.kind!r}. Refusing to re-resolve."
        )

    if harness_executable:
        resolved_worker_exe = str(harness_executable).strip()
    elif bridge is not None:
        if await _bridge_confirms_same_host_os(bridge, on=on, verify_cwd=verify_cwd):
            worker_exe = shutil.which(spec.kind)
            resolved_worker_exe = str(Path(worker_exe).resolve()) if worker_exe else spec.kind
        else:
            resolved_worker_exe = spec.kind
    else:
        worker_exe = shutil.which(spec.kind)
        if not worker_exe:
            raise CoreDelegationError(f"{spec.kind} executable not found on PATH")
        resolved_worker_exe = str(Path(worker_exe).resolve())

    if resolved_parent:
        prompt = (
            f"Report your completion to your direct parent terminal {resolved_parent} using:\n"
            f'hc send {resolved_parent} "REPORT: <summary>"\n\n'
            f"Task:\n{objective}"
        )
    else:
        prompt = objective
    argv = await _build_core_launch_argv_async(
        kind=spec.kind,
        model=effective_model,
        effort=worker_effort,
        executable=resolved_worker_exe,
        prompt=prompt,
        prefix=f"worker-{spec.kind}",
        query_dir=query_dir,
        bridge=bridge,
        on=on,
        verify_cwd=verify_cwd,
    )
    is_remote_target = on is not None or getattr(bridge, "is_remote", False) is True
    child_env_map: dict[str, str] = _inherited_cockpit_env(is_remote=is_remote_target)
    if active_run is not None:
        child_env_map[RUN_CONFIG_ENV] = active_run.to_env_json()
    if env:
        child_env_map.update(dict(env))
    child_env: dict[str, str] | None = child_env_map or None
    labels: dict[str, str] = {"aihead.role": "worker", "aihead.harness": spec.kind}
    if resolved_parent:
        labels["aihead.parent"] = resolved_parent
    if extra_labels:
        labels.update(extra_labels)
    return await delegate_core_child(
        argv,
        cwd=cwd,
        name=name,
        labels=labels,
        env=child_env,
        parent=resolved_parent,
        allow_standalone=standalone and not resolved_parent,
        wait=False,
        timeout=timeout,
        executable=executable,
        bridge=bridge,
        on=on,
        keep=keep,
    )


_CORE_WORKFLOW_SKILLS = ("ergo", "council", "orchestration")


def _build_core_workflow_prompt(
    *,
    skill: str,
    intent: str,
    project: PurePath,
    harness: str,
    parent: str | None,
    frozen_run: dict[str, Any] | None = None,
) -> str:
    """Build Core-specific bootstrap instructions for a launched workflow coordinator.

    The embedded reference is an identifier. It is not pin evidence and must
    not be passed to ``establish_verified_authority_evidence``.
    """
    from herdr_master.core import skill_resources
    from herdr_master.pipeline.bootstrap import downstream_handoff_contract

    lines = [
        f"You are launching the /{skill} workflow coordinator on Herdr Core (harness: {harness}).",
        f"Working Directory: {project}",
        "CORE SAFETY CONTRACT:",
        "- Do NOT run legacy `herdr` workspace, tab, or pane commands.",
        "- Do NOT call resolve_squad or treat this prompt as an operator enrollment.",
        "- Do NOT pass the frozen run reference to establish_verified_authority_evidence.",
        "- Inspect terminal state before retrying; never blindly retry ambiguous outcomes.",
        "- Clean up only terminals you own (`hc kill <address>`).",
        "- Never pass permission-bypass flags (`--yolo`, `--dangerously-skip-permissions`).",
        "DOWNSTREAM HANDOFF:",
        "- core_resolves_independently: false",
        "- ordinary_cli_is_operator: false",
        "- pin_exception_granted: false",
    ]
    skill_refs = [
        f"- Preferred: If Cockpit MCP (`aihead-cockpit`) is available, call "
        f"`skills_read('{skill}', backend='core', harness='{harness}')` "
        f"(and `experts_list()` as needed) for the full protocol."
    ]
    try:
        skill_md_path = skill_resources.get_skill_source(skill)
        skill_refs.append(f"- Fallback SKILL.md (no local skill required): {skill_md_path}")
        core_overlay_path = skill_md_path.parent / "backends" / "core.md"
        if core_overlay_path.is_file():
            skill_refs.append(f"- Core backend overlay: {core_overlay_path}")
    except skill_resources.SkillResourceError:
        pass
    lines.append("COCKPIT MCP & SKILL INSTRUCTIONS:\n" + "\n".join(skill_refs))
    if skill == "ergo":
        lines.append(
            "WORKFLOW PROTOCOL: Follow the Core Ergo protocol using "
            "`aihead core ergo preflight|init|spawn|status|reconcile|cleanup` and "
            "`aihead worker dispatch`."
        )
    elif skill == "council":
        lines.append(
            "WORKFLOW PROTOCOL: Follow the Core Council protocol using `aihead council-state` "
            "and Core child terminals (`hc run --bg`, `hc send`, `hc wait`, `hc read`)."
        )
    elif skill == "orchestration":
        lines.append(
            "WORKFLOW PROTOCOL: Run `/orchestration` purely on this host's native subagent tool. "
            "Do not invoke legacy `herdr` commands."
        )
    if parent:
        lines.append(
            f"DIRECT-PARENT REPORTING: Report completion, blockers, or decisions to your direct "
            f'parent terminal {parent} using: hc send {parent} "<message>"'
        )
    else:
        lines.append(
            "PERSONA CHECK (standalone/parent session): Before escalating questions or decisions "
            "to the user, consult the `human-architect` Persona via "
            '`aihead persona run human-architect --task "<question>" --cwd <dir>`.'
        )
    if intent.strip():
        lines.append(f"OBJECTIVE:\n{intent.strip()}")
    else:
        lines.append(
            f"OBJECTIVE:\nAsk the user for the objective before starting the /{skill} workflow."
        )
    import json

    contract = {
        "downstream_handoff": downstream_handoff_contract(),
        "frozen_run_reference": frozen_run,
        "core_resolves_independently": False,
        "ordinary_cli_is_operator": False,
        "pin_exception_granted": False,
        "wire_payload_is_live_evidence": False,
    }
    encoded = json.dumps(contract, indent=2, sort_keys=True, ensure_ascii=False)
    lines.append("FROZEN_RUN_REFERENCE\n```json\n" + encoded + "\n```")
    return "\n\n".join(lines)


def _resolve_core_workflow_project_dir(
    cwd: str | PurePath | None, *, verify_cwd: bool
) -> PurePath:
    """Resolve or validate the Core workflow project directory."""
    if verify_cwd:
        project = Path(cwd).expanduser().resolve()
        if not project.is_dir():
            raise CoreDelegationError(f"project directory does not exist: {project}")
        return project
    if not isinstance(cwd, (str, PurePath)):
        raise CoreDelegationError("project directory must be a non-empty absolute path")
    raw = str(cwd).strip()
    if not raw or "\x00" in raw:
        raise CoreDelegationError("project directory must be a non-empty absolute path")
    posix = PurePosixPath(raw)
    win = PureWindowsPath(raw)
    is_posix_abs = posix.is_absolute()
    is_win_abs = win.is_absolute() and bool(win.drive)
    if (not is_posix_abs and not is_win_abs) or ".." in posix.parts or ".." in win.parts:
        raise CoreDelegationError(f"project directory must be an absolute path without '..': {raw}")
    return win if is_win_abs else posix


async def _core_read_rpc(
    bridge: Any,
    *,
    on: str | None,
    executable: str,
    method: str,
    params: Mapping[str, Any],
    timeout: float,
) -> Any:
    body = dict(params)
    if on is not None:
        body["on"] = on
    try:
        if bridge is not None:
            rpc_fn = getattr(bridge, "rpc", None) or getattr(bridge, "_rpc", None)
            if rpc_fn is None:
                raise CoreDelegationError("Core bridge does not support RPC")
            return await rpc_fn(method, body, timeout=timeout)
        return await core_client.request(
            method, body, timeout=timeout, executable=executable
        )
    except CoreDelegationError:
        raise
    except Exception as exc:
        raise CoreDelegationError(
            f"Core {method} failed while checking AiHead startup binding: {exc}"
        ) from exc


async def _validated_startup_snapshot(
    project: Any,
    *,
    bridge: Any,
    on: str | None,
    executable: str,
    timeout: float,
) -> dict[str, Any] | None:
    from hashlib import sha256

    from herdr_master.pipeline import startup_binding

    try:
        snapshot = startup_binding.load_startup_binding_from_env()
    except startup_binding.StartupBindingError as exc:
        raise CoreDelegationError(f"Invalid AiHead startup binding: {exc}") from exc
    if snapshot is None:
        return None
    try:
        same_project = (
            Path(snapshot["project_root"]).resolve() == Path(project).resolve()
        )
    except (OSError, TypeError, ValueError):
        same_project = False
    if not same_project:
        raise CoreDelegationError("AiHead startup binding belongs to a different project")
    hello = await _core_read_rpc(
        bridge,
        on=on,
        executable=executable,
        method="hello",
        params={"framed": False},
        timeout=timeout,
    )
    core = hello.get("core") if isinstance(hello, Mapping) else None
    core_id = core.get("id") if isinstance(core, Mapping) else None
    if not isinstance(core_id, str) or not core_id:
        raise CoreDelegationError("Core hello has no core identity")
    head = snapshot.get("head")
    if head is None:
        raise CoreDelegationError("AiHead startup binding is not bound to a live head")
    if head["core_id"] != core_id:
        raise CoreDelegationError("AiHead startup binding was captured on a different Core")
    identity = await _core_read_rpc(
        bridge,
        on=on,
        executable=executable,
        method="terminal.get",
        params={"terminal": head["address"]},
        timeout=timeout,
    )
    digest = sha256(str(project).encode("utf-8")).hexdigest()
    created_ms = identity.get("created_ms") if isinstance(identity, Mapping) else None
    labels = identity.get("labels") if isinstance(identity, Mapping) else None
    valid = (
        isinstance(identity, Mapping)
        and identity.get("state") == "live"
        and not identity.get("parent")
        and isinstance(created_ms, int)
        and not isinstance(created_ms, bool)
        and str(created_ms) == head["generation"]
        and isinstance(labels, Mapping)
        and labels.get("aihead.role") == "head"
        and labels.get("aihead.project") == digest
    )
    if not valid:
        raise CoreDelegationError(
            "The AiHead that captured the startup binding is absent or replaced"
        )
    caller = os.environ.get("HC_TERMINAL_ID", "").strip()
    if caller and caller != head["address"]:
        raise CoreDelegationError(
            "The AiHead that captured the startup binding is absent or replaced"
        )
    return snapshot


async def launch_core_workflow(
    skill: str,
    intent: str,
    *,
    cwd: str | PurePath,
    config_path: Path | None = None,
    harness: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    overrides: dict[str, str] | None = None,
    worker_mode: str | None = None,
    parent: str | None = None,
    allow_standalone: bool = False,
    verify_cwd: bool = True,
    executable: str = "hc",
    harness_executable: str | None = None,
    timeout: float = 10.0,
    query_dir: str | Path | None = None,
    frozen_run: dict[str, Any] | None = None,
    bridge: Any = None,
    on: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CoreDelegationResult:
    """Launch a Core workflow coordinator. Does not resolve a second squad."""
    from hashlib import sha256

    from herdr_master.core.catalog import CatalogError, get_harness, supported_harnesses
    from herdr_master.core.config import (
        HerdrMasterConfig,
        find_project_config_path,
        load_effective_models_state,
        load_project_config,
    )
    from herdr_master.core.run_config import (
        RUN_CONFIG_ENV,
        apply_run_config_to_models_state,
        load_active_run_config,
    )

    if overrides is not None or worker_mode is not None:
        raise CoreDelegationError(
            "Core workflow launch does not accept squad overrides. "
            "An ordinary CLI call is not an operator enrollment."
        )
    skill_key = str(skill).strip().lower()
    if skill_key not in _CORE_WORKFLOW_SKILLS:
        raise CoreDelegationError(
            f"Unsupported Core workflow {skill!r}. Expected one of: "
            + ", ".join(_CORE_WORKFLOW_SKILLS)
        )
    if not isinstance(intent, str) or (not allow_standalone and not intent.strip()):
        raise CoreDelegationError(f"Core {skill_key} workflow requires a non-empty objective")

    project = _resolve_core_workflow_project_dir(cwd, verify_cwd=verify_cwd)
    startup_snapshot = await _validated_startup_snapshot(
        project,
        bridge=bridge,
        on=on,
        executable=executable,
        timeout=timeout,
    )

    effective_cfg_path = config_path or find_project_config_path(project)
    try:
        cfg = (
            load_project_config(effective_cfg_path)
            if effective_cfg_path is not None
            else HerdrMasterConfig()
        )
        active_run = load_active_run_config()
        models_state = load_effective_models_state(
            effective_cfg_path or project,
            project_cfg=cfg,
            apply_run_config=False,
        )
        if active_run is not None:
            models_state = apply_run_config_to_models_state(models_state, active_run)
    except Exception as exc:
        raise CoreDelegationError(f"Invalid Core workflow configuration: {exc}") from exc

    if active_run is not None and not active_run.allows_skill(skill_key):
        raise CoreDelegationError(
            f"Workflow skill {skill_key!r} is disabled by active run configuration"
        )

    enrolled_host = None
    if frozen_run is not None and skill_key in {"ergo", "orchestration"}:
        from herdr_master.pipeline.launcher import enrolled_role_binding, query_enrolled_contract

        queried = query_enrolled_contract(frozen_run)
        enrolled_host = enrolled_role_binding(queried["comparison"], "scout")

    effective_coordinator = None
    if skill_key == "ergo" and startup_snapshot is not None:
        from herdr_master.pipeline import startup_binding

        base = startup_snapshot["coordinator"]
        explicit_coordinator = None
        if harness is not None or model is not None or effort is not None:
            explicit_coordinator = {
                "harness": harness if harness is not None else base["harness"],
                "model": model if model is not None else base["model"],
                "effort": effort,
            }
        try:
            if enrolled_host is not None:
                frozen_coordinator = {
                    "harness": enrolled_host["kind"],
                    "model": enrolled_host["model"],
                    "effort": enrolled_host.get("applied_effort"),
                }
                effective_coordinator = startup_binding.resolve_delegated_coordinator(
                    startup_snapshot,
                    explicit=explicit_coordinator,
                    frozen=frozen_coordinator,
                )
            else:
                caller = os.environ.get("HC_TERMINAL_ID", "").strip()
                in_session = bool(
                    caller
                    and startup_snapshot.get("head")
                    and caller == startup_snapshot["head"]["address"]
                )
                if in_session:
                    head_binding = startup_snapshot["coordinator"]
                    if explicit_coordinator is not None and not startup_binding._same_binding(
                        explicit_coordinator, head_binding
                    ):
                        raise startup_binding.StartupBindingError(
                            "requested coordinator conflicts with the current AiHead session binding"
                        )
                    effective_coordinator = head_binding
                else:
                    effective_coordinator = startup_binding.resolve_delegated_coordinator(
                        startup_snapshot,
                        explicit=explicit_coordinator,
                        frozen=None,
                    )
        except startup_binding.StartupBindingError as exc:
            raise CoreDelegationError(str(exc)) from exc

    resolved_kind = harness
    if effective_coordinator is not None:
        resolved_kind = effective_coordinator["harness"]
    if resolved_kind is None and enrolled_host is not None:
        resolved_kind = str(enrolled_host["kind"])
    if resolved_kind is None:
        if skill_key == "orchestration":
            raise CoreDelegationError(
                "Core orchestration requires an explicit harness or an enrolled scout "
                "reference. Refusing to invent a host."
            )
        resolved_kind = cfg.ai_head.binding.kind.value
    try:
        spec = get_harness(resolved_kind)
    except CatalogError as exc:
        raise CoreDelegationError(f"Unsupported Core harness {resolved_kind!r}: {exc}") from exc
    if (
        not spec.supports_core
        or spec.core is None
        or not spec.core.head_supported
        or spec.kind not in supported_harnesses(mode="core")
    ):
        raise CoreDelegationError(f"Harness {spec.kind!r} cannot host a Core {skill_key} workflow")
    if skill_key == "orchestration" and not spec.supports_native:
        raise CoreDelegationError(
            f"Core orchestration requires a native-subagent-capable harness; "
            f"harness '{spec.kind}' does not support native subagents"
        )
    if spec.kind in models_state.disabled_harnesses:
        raise CoreDelegationError(f"Harness {spec.kind!r} is disabled in effective/run config")

    allowed = core_allowlist_for_harness(models_state.available, spec.kind)
    head_binding = cfg.ai_head.binding
    resolved_effort = effort
    if skill_key == "ergo" and startup_snapshot is not None:
        if effective_coordinator is None:
            raise CoreDelegationError(
                f"Harness {spec.kind!r} requires an explicit model or enrolled reference "
                f"for Core {skill_key} launch. Refusing to resolve a squad or use the allowlist."
            )
        resolved_model = effective_coordinator["model"]
        resolved_effort = effective_coordinator["effort"]
    elif enrolled_host is not None:
        if enrolled_host["kind"] != spec.kind:
            raise CoreDelegationError(
                "Enrolled scout harness does not match the Core host. Refusing to re-resolve."
            )
        resolved_model = str(enrolled_host["model"])
        enrolled_effort = enrolled_host.get("applied_effort")
        if model is not None and _normalize_model_for_harness(model, spec.kind) != resolved_model:
            raise CoreDelegationError("Core host model differs from enrolled scout binding.")
        if effort is not None and effort != enrolled_effort:
            raise CoreDelegationError("Core host effort differs from enrolled scout binding.")
        resolved_effort = enrolled_effort
    elif model is not None:
        resolved_model = _normalize_model_for_harness(model, spec.kind)
    elif head_binding.kind.value == spec.kind and head_binding.model:
        resolved_model = head_binding.model
    else:
        raise CoreDelegationError(
            f"Harness {spec.kind!r} requires an explicit model or enrolled reference "
            f"for Core {skill_key} launch. Refusing to resolve a squad or use the allowlist."
        )
    if (
        startup_snapshot is None
        and enrolled_host is None
        and resolved_effort is None
        and head_binding.kind.value == spec.kind
        and head_binding.model == resolved_model
        and head_binding.effort is not None
    ):
        resolved_effort = head_binding.effort.value

    # Same effective-model discipline as worker delegation: resolve once, then authorize
    # and launch exactly that model. Effort turns a base slug into one concrete variant.
    effective_model = _effective_core_model(spec.kind, resolved_model, resolved_effort)
    if allowed is not None and effective_model not in allowed:
        raise CoreDelegationError(
            f"Model {effective_model!r} (effective for requested {resolved_model!r}) is not "
            f"permitted by allowlist for Core harness {spec.kind!r}"
        )
    enrolled_workers = _queried_workers(frozen_run, spec.kind) if frozen_run is not None else []
    disabled_match = [
        w
        for w in enrolled_workers
        if not w.enabled and w.model in {resolved_model, effective_model}
    ]
    if disabled_match:
        raise CoreDelegationError(
            f"Model {effective_model!r} is disabled in the enrolled Core comparison "
            f"for harness {spec.kind!r}"
        )

    resolved_parent = (
        parent.strip() if isinstance(parent, str) else os.environ.get("HC_TERMINAL_ID", "").strip()
    )
    if allow_standalone:
        if isinstance(parent, str) and parent.strip():
            raise CoreDelegationError("cannot combine explicit parent with allow_standalone=True")
        resolved_parent = ""
    elif not resolved_parent:
        raise CoreDelegationError(
            "Core workflow launch requires a direct parent (HC_TERMINAL_ID or explicit parent) "
            "or allow_standalone=True"
        )

    if harness_executable:
        resolved_harness_exe = str(harness_executable).strip()
    elif bridge is not None:
        if await _bridge_confirms_same_host_os(bridge, on=on, verify_cwd=verify_cwd):
            harness_exe = shutil.which(spec.kind)
            resolved_harness_exe = str(Path(harness_exe).resolve()) if harness_exe else spec.kind
        else:
            resolved_harness_exe = spec.kind
    else:
        harness_exe = shutil.which(spec.kind)
        if not harness_exe:
            raise CoreDelegationError(f"{spec.kind} executable not found on PATH")
        resolved_harness_exe = str(Path(harness_exe).resolve())

    prompt = _build_core_workflow_prompt(
        skill=skill_key,
        intent=intent or "",
        project=project,
        harness=spec.kind,
        parent=resolved_parent or None,
        frozen_run=_reference_dict(frozen_run),
    )
    argv = await _build_core_launch_argv_async(
        kind=spec.kind,
        model=effective_model,
        effort=resolved_effort,
        executable=resolved_harness_exe,
        prompt=prompt,
        prefix=f"workflow-{skill_key}-{spec.kind}",
        query_dir=query_dir,
        bridge=bridge,
        on=on,
        verify_cwd=verify_cwd,
    )
    digest = sha256(str(project).encode("utf-8")).hexdigest()
    labels: dict[str, str] = {
        "aihead.role": "coordinator",
        "aihead.workflow": skill_key,
        "aihead.project": digest,
    }
    if resolved_parent:
        labels["aihead.parent"] = resolved_parent

    is_remote_target = on is not None or getattr(bridge, "is_remote", False) is True
    child_env_map: dict[str, str] = _inherited_cockpit_env(is_remote=is_remote_target)
    if env:
        child_env_map.update(dict(env))
    if active_run is not None:
        child_env_map[RUN_CONFIG_ENV] = active_run.to_env_json()
    if startup_snapshot is not None:
        from herdr_master.pipeline.startup_binding import STARTUP_BINDING_ENV

        binding_path = os.environ.get(STARTUP_BINDING_ENV)
        if binding_path:
            child_env_map[STARTUP_BINDING_ENV] = binding_path
    child_env: dict[str, str] | None = child_env_map or None
    return await delegate_core_child(
        argv,
        cwd=project,
        name=f"aihead-{skill_key}-{digest[:6]}-{uuid.uuid4().hex[:4]}",
        labels=labels,
        env=child_env,
        parent=resolved_parent or None,
        allow_standalone=allow_standalone,
        wait=False,
        timeout=timeout,
        executable=executable,
        bridge=bridge,
        on=on,
    )
