"""Orchestration launcher for Herdr Master and Ergo Pipeline sessions."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from herdr_master.core.catalog import (
    CatalogError,
    LaunchMode,
    _is_agy_tier,
    build_agent_args,
    describe_herdr_agent,
    get_harness,
    normalize_effort,
    supported_harnesses,
)
from herdr_master.core.config import (
    CouncilConfig,
    find_project_config_path,
    load_effective_models_state,
    load_effective_project_config,
    resolve_effective_worker_mode,
)
from herdr_master.core.context import HerdrContext, resolve_herdr_context
from herdr_master.core.models import EffortLevel, HarnessBinding, HarnessKind, Squad
from herdr_master.herdr.client import HerdrClient
from herdr_master.pipeline.ai_head import (
    AiHeadDiscovery,
    build_ai_head_discovery,
    build_interactive_ai_head_prompt,
    ensure_herdr_ai_head,
)
from herdr_master.pipeline.bootstrap import (
    FrozenRunReference,
    build_bootstrap_prompt,
    downstream_handoff_contract,
    parse_frozen_run_reference,
)
from herdr_master.pipeline.parent_contract import (
    ParentRouteError,
    classify_launch_caller,
    launch_and_prompt,
    validate_parent_pane,
)
from herdr_master.pipeline.squad import (
    ResolvedSquad,
    format_allowed_coder_models,
    parse_squad_overrides,
    resolve_squad,
    save_run_squad,
)

# Herdr agent names are RPC identifiers, not display labels: [a-z][a-z0-9_-]{0,31}.
ORCHESTRATOR_NAME = "ergo-orchestrator"
ORCHESTRATION_NAME = "orchestrator"
COUNCIL_COORDINATOR_NAME = "council-coordinator"


class LaunchContextError(RuntimeError):
    """Explicit session cannot adopt the inherited workspace."""


async def ensure_herdr_server(socket_path: Path, session_name: str = "default") -> None:
    """Ensure the Herdr server daemon is running and reachable for this session."""
    if socket_path.exists():
        try:
            test_client = HerdrClient(session=session_name, socket_path=socket_path, timeout=2.0)
            await test_client.ping()
            return
        except Exception:
            try:
                socket_path.unlink()
            except Exception:
                pass

    cmd = (
        ["herdr", "server"]
        if session_name == "default"
        else ["herdr", "--session", session_name, "server"]
    )
    await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    for _ in range(30):
        await asyncio.sleep(0.2)
        if socket_path.exists():
            try:
                test_client = HerdrClient(
                    session=session_name, socket_path=socket_path, timeout=1.0
                )
                await test_client.ping()
                return
            except Exception:
                pass
    raise RuntimeError(
        f"Failed to start Herdr server for session '{session_name}'; "
        f"socket not responding at {socket_path}"
    )


async def _safe_await(fn: Any, *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


def resolve_launch_context(session: str | None = None) -> HerdrContext:
    """Adopt the inherited session, or fail before a different server is used.

    Omitted ``session`` preserves the inherited socket and session name. An
    explicit different session inside an inherited workspace is refused so a
    workspace id is not reused on another server. This wraps
    :func:`resolve_herdr_context`; it does not reimplement environment lookup.
    """
    inherited = resolve_herdr_context(explicit_session=None)
    selected = session.strip() if isinstance(session, str) else None
    if not selected:
        return inherited
    if inherited.is_inside_herdr and selected != inherited.session_name:
        workspace = inherited.workspace_id or "(none)"
        raise LaunchContextError(
            f"Refusing session '{selected}' inside inherited workspace {workspace} "
            f"on session '{inherited.session_name}' (socket {inherited.socket_path}). "
            "Selecting a different session would reuse this workspace id on another "
            "server. Omit --session to adopt the inherited session and socket."
        )
    if inherited.is_inside_herdr and selected == inherited.session_name:
        return inherited
    return resolve_herdr_context(explicit_session=selected)


def _effort_text(effort: EffortLevel | str | None) -> str | None:
    if effort is None:
        return None
    if isinstance(effort, EffortLevel):
        return effort.value
    return str(effort)


def _kind_name(harness: HarnessKind | str | None) -> str | None:
    if harness is None:
        return None
    if isinstance(harness, HarnessKind):
        return harness.value
    text = str(harness).strip()
    return text or None


def resolve_coordinator_binding(
    harness: HarnessKind | str | None = None,
    model: str | None = None,
    effort: EffortLevel | str | None = None,
) -> tuple[HarnessKind, str, EffortLevel | None]:
    """Resolve an explicit coordinator. There is no catalog Scout default.

    A missing harness or model fails closed. Effort is used only when the caller
    passed it; a matching product model does not copy a product effort.
    """
    kind_name = _kind_name(harness)
    model_text = model.strip() if isinstance(model, str) else None
    if model is not None and not model_text:
        raise CatalogError("--model is empty. Refusing to invent a model.")
    if kind_name is None or model_text is None:
        raise CatalogError("Pass --harness and --model. There is no catalog Scout default.")
    spec = get_harness(kind_name)
    if not spec.supports_herdr:
        raise CatalogError(
            f"Harness '{spec.kind}' cannot launch a Herdr coordinator. "
            "Choose a harness with Herdr support and pass --model."
        )
    effort_text = normalize_effort(_effort_text(effort))
    effort_level = EffortLevel(effort_text) if effort_text else None
    return HarnessKind(spec.kind), model_text, effort_level


def resolve_master_binding(harness=None, model=None, effort=None, *, config_path=None):
    """Use the configured master binding unless explicitly overridden."""
    configured = load_effective_project_config(config_path).master_coordinator
    if configured is not None:
        if harness is not None and _kind_name(harness) != configured.kind.value:
            return resolve_coordinator_binding(harness, model, effort)
        return resolve_coordinator_binding(
            harness or configured.kind,
            model if model is not None else configured.model,
            effort if effort is not None else configured.effort,
        )
    return resolve_coordinator_binding(harness, model, effort)


def resolve_ergo_coordinator(
    override: str | None = None, *, config_path=None
) -> HarnessBinding | None:
    """Resolve the Ergo coordinator pane binding, or None to keep the Scout host.

    Only a new-pane launch (``aihead ergo``, ``aihead --ergo``) consults this.
    An ``/ergo`` run inside an open harness session is already the coordinator.
    """
    if override is not None:
        binding = HarnessBinding.from_slug(override, label="ergo-coordinator")
    else:
        configured = load_effective_project_config(config_path).ergo
        if configured is None or configured.coordinator is None:
            return None
        binding = configured.coordinator
    kind, model, effort = resolve_coordinator_binding(binding.kind, binding.model, binding.effort)
    return binding.model_copy(
        update={
            "kind": kind,
            "model": model,
            "effort": effort,
            "label": "ergo-coordinator",
        }
    )


def _build_agent_args(
    harness: str,
    model: str,
    effort: EffortLevel | None = None,
) -> list[str]:
    """Catalog argv with ``--kind <kind> --`` prepended.

    The catalog returns only the post-``--`` tail. Callers that start an agent
    pass this full list as ``args`` and the same kind as ``kind``.
    """
    kind = get_harness(harness).kind
    effort_text = effort.value if isinstance(effort, EffortLevel) else effort
    tail = build_agent_args(kind, model, effort_text, skip_permissions=False)
    return ["--kind", kind, "--", *tail]


def _host_launch(
    kind: str,
    model: str,
    effort: EffortLevel | None,
    role: str,
    *,
    dangerously_skip_permissions: bool = False,
) -> dict[str, Any]:
    effort_text = effort.value if isinstance(effort, EffortLevel) else effort
    descriptor = describe_herdr_agent(
        kind, model, effort_text, role, skip_permissions=dangerously_skip_permissions
    )
    descriptor["launch_args"] = ["--kind", descriptor["kind"], "--", *descriptor["argv"]]
    return descriptor


def _binding_payload(binding: HarnessBinding) -> dict[str, Any]:
    return {
        "kind": binding.kind.value,
        "model": binding.model,
        "effort": binding.effort.value if binding.effort else None,
        "label": binding.label,
        "description": binding.description,
        "enabled": binding.enabled,
        "order": binding.order,
    }


def _squad_payload(squad: Squad) -> dict[str, Any]:
    return {
        "scout": _binding_payload(squad.scout),
        "architect": _binding_payload(squad.architect),
        "reviewer": _binding_payload(squad.reviewer),
        "worker_pool": [_binding_payload(worker) for worker in squad.worker_pool],
    }


def _with_prompt_prefix(prompt: str, descriptor: dict[str, Any]) -> str:
    prefix = descriptor.get("prompt_prefix")
    if not prefix:
        return prompt
    return f"{prefix}\n\n{prompt}"


def _isolated_session_name(session: str | None, fallback: str) -> str:
    if session and session != "default":
        return session
    return fallback


def _session_socket(session_name: str) -> Path:
    root = Path.home() / ".config" / "herdr"
    if session_name == "default":
        return root / "herdr.sock"
    return root / "sessions" / session_name / "herdr.sock"


def _adopt_client(client: HerdrClient, ctx: HerdrContext) -> HerdrClient:
    sock = getattr(client, "socket_path", None)
    if isinstance(sock, (str, Path)) and Path(sock) != Path(ctx.socket_path):
        return HerdrClient(session=ctx.session_name, socket_path=ctx.socket_path)
    return client


@dataclass
class _Allocated:
    client: HerdrClient
    session_name: str
    socket_path: Path
    workspace_id: Optional[str]
    pane_id: Optional[str]
    tab_id: Optional[str]
    owns_workspace: bool
    parent_pane_id: Optional[str] = None
    delegated: bool = False
    parent_generation: str | None = None
    child_watch_run_dir: Path | None = None


def _pane_id(payload: dict[str, Any]) -> Optional[str]:
    root = payload.get("root_pane") if isinstance(payload.get("root_pane"), dict) else {}
    return root.get("pane_id") or payload.get("pane_id")


def _tab_id(payload: dict[str, Any]) -> Optional[str]:
    tab = payload.get("tab") if isinstance(payload.get("tab"), dict) else {}
    root = payload.get("root_pane") if isinstance(payload.get("root_pane"), dict) else {}
    return tab.get("tab_id") or root.get("tab_id")


async def _create_owned_workspace(
    active: HerdrClient,
    *,
    session_name: str,
    socket_path: Path,
    workspace_label: str,
    cwd: str,
    focus: bool,
    parent_pane_id: Optional[str] = None,
    tab_label: Optional[str] = None,
) -> _Allocated:
    created = await active.create_workspace(
        label=workspace_label,
        focus=focus,
        cwd=cwd,
    )
    if tab_label:
        workspace_id = (created.get("workspace") or {}).get("workspace_id")
        if not workspace_id:
            raise RuntimeError("Could not allocate workspace")
        tab = await active.create_tab(
            workspace_id=workspace_id,
            label=tab_label,
            focus=focus,
            cwd=cwd,
            env={"HERDR_PARENT_PANE_ID": parent_pane_id} if parent_pane_id else None,
        )
        return _Allocated(
            client=active,
            session_name=session_name,
            socket_path=socket_path,
            workspace_id=workspace_id,
            pane_id=_pane_id(tab),
            tab_id=_tab_id(tab),
            owns_workspace=True,
            parent_pane_id=parent_pane_id,
            delegated=True,
        )
    return _Allocated(
        client=active,
        session_name=session_name,
        socket_path=socket_path,
        workspace_id=(created.get("workspace") or {}).get("workspace_id"),
        pane_id=_pane_id(created),
        tab_id=_tab_id(created),
        owns_workspace=True,
        parent_pane_id=parent_pane_id,
    )


async def _allocate_launch_target(
    client: HerdrClient,
    ctx: HerdrContext,
    *,
    session: str | None,
    isolated_name: str,
    tab_label: str,
    workspace_label: str,
    cwd: str,
    fresh_workspace: bool = False,
    focus: bool = True,
    parent_pane_id: Optional[str] = None,
    delegated: bool = False,
    adopt_invoker: bool = True,
) -> _Allocated:
    """Adopt an inside workspace, or provision an isolated outside session.

    Inside launches never close existing tabs. ``owns_workspace`` is true only
    for a workspace this call created. Reusing ``snap.workspaces[0]`` does not
    mark that workspace owned. ``fresh_workspace`` creates a new workspace in
    the current session and leaves the caller's workspace untouched. Failures
    propagate to the caller.
    """
    delegated = delegated or parent_pane_id is not None
    inside = getattr(ctx, "is_inside_herdr", False)
    if parent_pane_id is not None and not inside:
        raise ParentRouteError("A delegated parent must be on the inherited Herdr transport.")
    caller = os.environ.get("HERDR_PANE_ID") if inside and adopt_invoker else None
    active_client = _adopt_client(client, ctx) if inside else client
    eff_parent_pane, parent_generation = await classify_launch_caller(
        active_client,
        caller_pane_id=caller,
        parent_pane_id=parent_pane_id,
        delegated=delegated,
    )
    delegated = eff_parent_pane is not None
    tab_env = {"HERDR_PARENT_PANE_ID": str(eff_parent_pane)} if eff_parent_pane else None

    if not fresh_workspace and "open_pane" in getattr(client, "__dict__", {}):
        tab_res = await _safe_await(
            client.open_pane,
            workspace_id=getattr(ctx, "workspace_id", None) or "w_open",
            label=tab_label,
            focus=focus,
            cwd=cwd,
        )
        pane_id = _pane_id(tab_res) or (
            tab_res.get("pane_id") if isinstance(tab_res, dict) else None
        )
        tab_id = _tab_id(tab_res) or (tab_res.get("tab_id") if isinstance(tab_res, dict) else None)
        return _Allocated(
            client=client,
            session_name=str(getattr(ctx, "session_name", "default")),
            socket_path=Path(getattr(ctx, "socket_path", "/tmp/herdr.sock")),
            workspace_id=getattr(ctx, "workspace_id", None) or "w_open",
            pane_id=pane_id,
            tab_id=tab_id,
            owns_workspace=False,
            parent_pane_id=eff_parent_pane,
            delegated=delegated,
            parent_generation=parent_generation,
        )

    if fresh_workspace and ctx.is_inside_herdr:
        active = _adopt_client(client, ctx)
        allocated = await _create_owned_workspace(
            active,
            session_name=str(ctx.session_name),
            socket_path=Path(ctx.socket_path),
            workspace_label=workspace_label,
            cwd=cwd,
            focus=focus,
            parent_pane_id=eff_parent_pane,
            tab_label=tab_label if delegated else None,
        )
        allocated.parent_generation = parent_generation
        return allocated

    if ctx.is_inside_herdr:
        active = _adopt_client(client, ctx)
        create_kwargs: Dict[str, Any] = {
            "workspace_id": ctx.workspace_id,
            "label": tab_label,
            "focus": focus,
            "cwd": cwd,
        }
        if tab_env:
            create_kwargs["env"] = tab_env
        tab_res = await active.create_tab(**create_kwargs)
        return _Allocated(
            client=active,
            session_name=str(ctx.session_name),
            socket_path=Path(ctx.socket_path),
            workspace_id=ctx.workspace_id,
            pane_id=_pane_id(tab_res),
            tab_id=_tab_id(tab_res),
            owns_workspace=False,
            parent_pane_id=eff_parent_pane,
            delegated=delegated,
            parent_generation=parent_generation,
        )

    session_name = _isolated_session_name(session, isolated_name)
    socket_path = _session_socket(session_name)
    await ensure_herdr_server(socket_path, session_name=session_name)
    active = HerdrClient(session=session_name, socket_path=socket_path)
    snap = await active.get_snapshot()
    if fresh_workspace or not snap.workspaces:
        return await _create_owned_workspace(
            active,
            session_name=session_name,
            socket_path=socket_path,
            workspace_label=workspace_label,
            cwd=cwd,
            focus=focus,
            parent_pane_id=eff_parent_pane,
            tab_label=tab_label if delegated else None,
        )
    workspace_id = snap.workspaces[0].workspace_id
    create_kwargs = {
        "workspace_id": workspace_id,
        "label": tab_label,
        "focus": focus,
        "cwd": cwd,
    }
    if tab_env:
        create_kwargs["env"] = tab_env
    tab_res = await active.create_tab(**create_kwargs)
    return _Allocated(
        client=active,
        session_name=session_name,
        socket_path=socket_path,
        workspace_id=workspace_id,
        pane_id=_pane_id(tab_res),
        tab_id=_tab_id(tab_res),
        owns_workspace=False,
        parent_pane_id=eff_parent_pane,
        delegated=delegated,
    )


async def _start_and_prompt(
    allocated: _Allocated,
    *,
    name: str,
    kind: str,
    args: List[str],
    prompt: str,
    cwd: str,
    focus: bool = True,
) -> None:
    """Start one agent and deliver one prompt. Do not retry or delete resources.

    ``args`` is the agent argv after ``--``. ``kind`` is a separate RPC field.
    """
    if not allocated.pane_id:
        raise RuntimeError("Launch allocation has no child pane ID.")
    allocated.child_watch_run_dir = await launch_and_prompt(
        allocated.client,
        pane_id=allocated.pane_id,
        tab_id=allocated.tab_id,
        socket_path=allocated.socket_path,
        parent_pane_id=allocated.parent_pane_id,
        delegated=allocated.delegated,
        bound_parent_generation=allocated.parent_generation,
        name=name,
        kind=kind,
        args=args,
        cwd=cwd,
        prompt=prompt,
    )
    if not focus:
        return
    try:
        if allocated.workspace_id:
            await _safe_await(allocated.client.focus_workspace, allocated.workspace_id)
        if allocated.tab_id:
            await _safe_await(allocated.client.focus_tab, allocated.tab_id)
    except Exception:
        return


async def _resolve_and_wire_ai_head(
    allocated: _Allocated,
    target_cwd: str,
    ai_head_override: bool | None,
) -> tuple[Optional[AiHeadDiscovery], Optional[Path]]:
    config_path = find_project_config_path(target_cwd)
    try:
        project_cfg = load_effective_project_config(target_cwd)
        head_config = project_cfg.ai_head
    except Exception:
        head_config = None

    if head_config is None:
        return None, config_path

    if allocated.parent_pane_id is not None or allocated.delegated:
        # The immediate caller may not be AiHead. Never replace its route with discovery
        # or create an unrelated supervisor for a delegated child.
        return None, config_path

    if ai_head_override is not None:
        head_config = head_config.model_copy(update={"enabled": ai_head_override})

    if not head_config.enabled:
        return None, config_path

    if allocated.workspace_id and allocated.client:
        try:
            head_info = await ensure_herdr_ai_head(
                allocated.client,
                allocated.workspace_id,
                head_config,
                target_cwd,
                available=project_cfg.models.available,
            )
            head_pane_id = head_info.get("pane_id")
            is_busy = bool(head_info.get("busy", False))
            is_reconciled = bool(head_info.get("reconciled", True))
            actual_model = (
                head_info.get("model")
                if (is_busy or not is_reconciled)
                else head_config.binding.model
            )
            discovery_status = "busy" if is_busy else ("ready" if is_reconciled else "pending")

            discovery = build_ai_head_discovery(
                head_config,
                target_cwd,
                mode="herdr",
                session_name=allocated.session_name,
                socket_path=allocated.socket_path,
                workspace_id=allocated.workspace_id,
                tab_id=head_info.get("tab_id"),
                pane_id=head_pane_id,
                status=discovery_status,
                reconciled=is_reconciled,
                actual_model=actual_model,
            )
            return discovery, config_path
        except Exception:
            pass

    try:
        discovery = build_ai_head_discovery(
            head_config,
            target_cwd,
            mode="cli",
        )
        return discovery, config_path
    except Exception:
        return None, config_path


def _handoff_context(
    *,
    entrypoint: str,
    intent: str | None,
    allocated: _Allocated,
    cwd: str,
    squad: Squad | None = None,
    mode: LaunchMode = "herdr",
    native_harness: str | None = None,
    models: str | None = None,
    dangerously_skip_permissions: bool | None = None,
    council: CouncilConfig | None = None,
    ai_head: AiHeadDiscovery | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "entrypoint": entrypoint,
        "intent": intent,
        "origin_cwd": cwd,
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "owns_workspace": allocated.owns_workspace,
    }
    if allocated.parent_pane_id is not None:
        context["parent_pane_id"] = allocated.parent_pane_id
    config = load_effective_project_config(cwd)
    models_state = load_effective_models_state(cwd, project_cfg=config)
    is_orchestration = entrypoint == "orchestration"
    worker_mode = resolve_effective_worker_mode(
        section_mode=(
            config.orchestration.worker_mode
            if is_orchestration
            else (config.ergo.worker_mode if config.ergo else None)
        ),
        ai_head_profile=config.ai_head.routing_profile,
    )
    if squad is not None:
        context["squad"] = _squad_payload(squad)
        context["allowed_coder_models"] = format_allowed_coder_models(
            squad,
            mode=mode,
            native_harness=native_harness,
            ratings=models_state.ratings,
            worker_mode=worker_mode,
        )
    if models is not None:
        context["models"] = models
    if native_harness is not None:
        context["native_harness"] = native_harness
    if dangerously_skip_permissions is not None:
        context["dangerously_skip_permissions"] = dangerously_skip_permissions
    if council is not None:
        context["council"] = council
    if ai_head is not None:
        context["ai_head"] = ai_head
    context["worker_mode"] = worker_mode
    context["ratings"] = {
        harness: {
            model: rating.model_dump(exclude_none=True) for model, rating in model_ratings.items()
        }
        for harness, model_ratings in models_state.ratings.items()
    }
    if is_orchestration:
        context["agy_mode"] = config.orchestration.agy_mode
        if native_harness:
            context["selected_harness"] = native_harness
    if config_path is not None:
        context["config_path"] = config_path
    return context


async def launch_master(
    client: HerdrClient,
    name: str = "master-coordinator",
    harness: HarnessKind | None = None,
    model: str | None = None,
    initial_task: str | None = None,
    cwd: str | None = None,
    session: str | None = None,
    *,
    effort: EffortLevel | None = None,
    ai_head: bool | None = None,
    fresh_workspace: bool = False,
    focus: bool = True,
    delegated: bool = False,
    parent_pane_id: Optional[str] = None,
    config_path: Path | None = None,
    frozen_run: FrozenRunReference | None = None,
) -> Dict[str, Any]:
    """Launch a Herdr Master coordinator with the canonical skill body.

    The harness and model must already be explicit. Inside Herdr, the inherited
    workspace is adopted and existing tabs are left open unless
    ``fresh_workspace`` is set. Outside Herdr, an isolated session is
    provisioned and marked owned.
    """
    kind, model_slug, effort_level = resolve_master_binding(
        harness, model, effort, config_path=config_path or cwd
    )
    descriptor = _host_launch(kind.value, model_slug, effort_level, "master")
    ctx = resolve_launch_context(session)
    target_cwd = str(Path(cwd or os.getcwd()).resolve())
    allocated = await _allocate_launch_target(
        client,
        ctx,
        session=session,
        isolated_name=f"master-{name}",
        tab_label=name,
        workspace_label=name,
        cwd=target_cwd,
        fresh_workspace=fresh_workspace,
        focus=focus,
        delegated=delegated,
        parent_pane_id=parent_pane_id,
    )
    if not allocated.pane_id:
        raise RuntimeError(f"Could not allocate pane in workspace {allocated.workspace_id}")
    head_discovery, config_path = await _resolve_and_wire_ai_head(allocated, target_cwd, ai_head)
    master_handoff = _handoff_context(
        entrypoint="herdr-master",
        intent=initial_task,
        allocated=allocated,
        cwd=target_cwd,
        ai_head=head_discovery,
        config_path=config_path,
    )
    attach_frozen_run(master_handoff, frozen_run)
    prompt = _with_prompt_prefix(
        build_bootstrap_prompt(
            "herdr-master",
            master_handoff,
            ai_head=head_discovery,
            config_path=config_path,
        ),
        descriptor,
    )
    await _start_and_prompt(
        allocated,
        name=name,
        kind=descriptor["kind"],
        args=descriptor["argv"],
        prompt=prompt,
        cwd=target_cwd,
        focus=focus,
    )
    return {
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "child_watch_run_dir": allocated.child_watch_run_dir,
        "agent_name": name,
        "owns_workspace": allocated.owns_workspace,
        "origin_cwd": target_cwd,
        "harness": descriptor["kind"],
        "model": model_slug,
        "effort": effort_level.value if effort_level else None,
        "ai_head": head_discovery if (head_discovery and head_discovery.enabled) else None,
    }


_PLANNING_ROLES = ("scout", "architect", "reviewer")


def certified_role_launch(resolved: ResolvedSquad, role: str) -> dict[str, Any]:
    """Return the certified model and applied effort for a planning role.

    Product defaults and rewritten model ids fail closed. This does not launch.
    """
    source = resolved.sources.get(role)
    if source == "product_default":
        raise CatalogError(
            f"{role} is a product default. Pass an explicit pin or project binding. "
            "Refusing to launch a product-default model."
        )
    evidence = (resolved.policy.get("efforts") or {}).get(role) or {}
    model = evidence.get("model")
    if not evidence.get("legal") or not isinstance(model, str) or not model.strip():
        raise CatalogError(f"{role} launch is not certified. Refusing to invent a model or effort.")
    binding = getattr(resolved.squad, role)
    if binding.model != model:
        raise CatalogError("Launch payload rewrote the requested model id.")
    applied = evidence.get("applied_effort")
    if applied is not None and not isinstance(applied, str):
        raise CatalogError(f"{role} applied effort is not a string. Refusing to rewrite it.")
    kind = evidence.get("kind") or binding.kind.value
    return {
        "role": role,
        "kind": str(kind),
        "model": model,
        "applied_effort": applied,
        "source": source,
    }


def selected_launch_agy_mode(resolved: ResolvedSquad) -> str:
    """Return the mode resolution actually selected. Do not invent one."""
    raw = (resolved.policy or {}).get("agy_mode")
    if raw not in {"subagents", "swarm"}:
        raise CatalogError(
            "Resolved squad has no selected agy mode. Refusing to invent subagents or swarm."
        )
    return str(raw)


def live_operator_boundary(resolved: ResolvedSquad) -> Any:
    """Return the boundary established while reading operator or config input.

    A missing boundary is not rebuilt from frozen labels, a file, or an approval
    digest. Serialized claims are rejected rather than promoted.
    """
    from herdr_master.pipeline.squad import consume_operator_boundary

    boundary = getattr(resolved, "operator_boundary", None)
    if boundary is None:
        return None
    return consume_operator_boundary(boundary)


def frozen_handoff_fields(
    resolved: ResolvedSquad,
    run_squad_path: Path,
) -> dict[str, Any]:
    """Build the frozen bootstrap contract. This does not approve anything.

    ``frozen_content`` is ``canonical_frozen_content``. Its digest is what an
    external approver must approve. A path, a pin label, or a digest match is
    not operator identity and is not pin authority. ``policy_digest`` is omitted
    on purpose.
    """
    from herdr_master.pipeline.squad import (
        canonical_contract_digest,
        canonical_frozen_content,
        canonical_provenance_payload,
        frozen_assignment_contract,
        operator_boundary_digest,
        serialized_boundary_claims,
    )

    agy_mode = selected_launch_agy_mode(resolved)
    content = canonical_frozen_content(resolved, agy_mode=agy_mode)
    pool = content["squad"]["worker_pool"]
    provenance = canonical_provenance_payload(resolved.pin_provenance)
    profile = resolved.worker_mode
    boundary = live_operator_boundary(resolved)
    boundary_digest = operator_boundary_digest(boundary) if boundary is not None else None
    if content.get("operator_boundary_digest") != boundary_digest:
        raise CatalogError(
            "Frozen content boundary digest does not match the live operator boundary. "
            "Refusing to bind generated pin claims."
        )
    claims = serialized_boundary_claims(content)
    claims["authority"] = False
    return {
        "run_squad_path": str(run_squad_path),
        "pin_provenance": dict(resolved.pin_provenance),
        "effort_pins": dict(getattr(resolved, "effort_pins", {}) or {}),
        "policy": content["policy"],
        "effective_profile": profile,
        "worker_mode": profile,
        "agy_mode": agy_mode,
        "frozen_content": content,
        "frozen_content_digest": canonical_contract_digest(content),
        "pool_representation": "canonical_frozen_worker_pool",
        "pool_digest": canonical_contract_digest(pool),
        "provenance_payload": provenance,
        "provenance_digest": canonical_contract_digest(provenance),
        "operator_boundary_digest": boundary_digest,
        "pin_authority": "operator_boundary_only",
        "claims_are_pin_authority": False,
        "boundary_claims": claims,
        "assignment_contract": frozen_assignment_contract(content),
        "worker_fixed_evidence": (
            [row.to_dict() for row in boundary.worker_fixed] if boundary is not None else []
        ),
        "role_launch": {role: certified_role_launch(resolved, role) for role in _PLANNING_ROLES},
        "trusted_snapshot": False,
        "external_approval": external_approval_interface(),
        "downstream_handoff": downstream_handoff_contract(),
        "ordinary_cli_is_operator": False,
        "core_resolves_independently": False,
        "pin_exception_granted": False,
        "frozen_run_reference": None,
    }


def external_approval_interface() -> dict[str, Any]:
    """Fields E/F consume. This launcher does not create or approve an artifact."""
    return {
        "required": True,
        "authenticated": False,
        "producer": "aihead worker approval create",
        "bind_field": "frozen_content_digest",
        "bind_fields": ["frozen_content_digest", "operator_boundary_digest"],
        "replay": "herdr_master.pipeline.squad.replay_trusted_frozen",
        "assignment_pool": "herdr_master.pipeline.squad.frozen_assignment_contract",
        "pin_evidence": "herdr_master.pipeline.squad.assignment_pin_evidence",
        "manifest_path": None,
        "approval_path": None,
        "digest_is_approval": False,
        "digest_is_pin_authority": False,
        "claims_are_pin_authority": False,
        "live_boundary_required_for_pin_exception": True,
        "public_run_squad_trusted": False,
    }


def freeze_resolved_squad(resolved: ResolvedSquad, cwd: str, label: str) -> Path:
    """Write the resolved squad before any pane is allocated."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in label)[:80] or "run"
    path = Path(cwd) / ".orchestration" / f"{safe}-squad.toml"
    agy_mode = selected_launch_agy_mode(resolved)
    return save_run_squad(
        resolved.squad,
        path,
        mode=resolved.mode,
        native_harness=resolved.native_harness,
        worker_mode=resolved.worker_mode,
        pin_provenance=resolved.pin_provenance,
        effort_pins=getattr(resolved, "effort_pins", None),
        policy=resolved.policy,
        agy_mode=agy_mode,
    )


def candidate_squad_overrides(
    *,
    models: str | None = None,
    scout: str | None = None,
    architect: str | None = None,
    workers: str | None = None,
    reviewer: str | None = None,
) -> dict[str, str]:
    """Parsed flags for an unpinned launch. Not an operator enrollment."""
    merged = parse_squad_overrides(models=models) if models else {}
    flags = parse_squad_overrides(
        scout=scout,
        architect=architect,
        workers=workers,
        reviewer=reviewer,
    )
    merged.update(flags)
    return merged


def operator_squad_overrides(
    *,
    caller: str,
    models: str | None = None,
    scout: str | None = None,
    architect: str | None = None,
    workers: str | None = None,
    reviewer: str | None = None,
) -> dict[str, str]:
    """Pins submitted on the operator-control path only.

    An ordinary command or a generated handoff that stringifies ``--models``
    is not this path and cannot enroll.
    """
    if caller != "operator_control":
        raise CatalogError(
            "Ordinary or generated CLI calls are not the operator. "
            "Refusing to treat these flags as pin authority."
        )
    return candidate_squad_overrides(
        models=models,
        scout=scout,
        architect=architect,
        workers=workers,
        reviewer=reviewer,
    )


def resolve_operator_control_squad(
    project_path: Path | str | None,
    *,
    caller: str,
    mode: str,
    native_harness: str | None = None,
    models: str | None = None,
    scout: str | None = None,
    architect: str | None = None,
    workers: str | None = None,
    reviewer: str | None = None,
    worker_mode: str | None = None,
) -> ResolvedSquad:
    """One operator-control resolve. Does not enroll and does not launch.

    Ordinary and generated callers cannot reach ``override_authority="cli"``.
    """
    overrides = operator_squad_overrides(
        caller=caller,
        models=models,
        scout=scout,
        architect=architect,
        workers=workers,
        reviewer=reviewer,
    )
    assert_operator_control_process()
    return resolve_squad(
        project_path,
        mode=mode,
        native_harness=native_harness,
        overrides=overrides or None,
        override_authority="cli",
        worker_mode=worker_mode,
        trusted_snapshot=False,
    )


def resolve_mixed_authority_squad(
    project_path: Path | str | None,
    *,
    mode: str,
    native_harness: str | None = None,
    run_squad_path: Path | str | None = None,
    models: str | None = None,
    scout: str | None = None,
    architect: str | None = None,
    workers: str | None = None,
    reviewer: str | None = None,
    worker_mode: str | None = None,
) -> ResolvedSquad:
    """Resolve an ordinary launch. Flags are not operator pins.

    ``override_authority`` is ``generated_handoff``, never ``cli``. A public
    squad file is not trusted. This function does not enroll.
    """
    overrides = candidate_squad_overrides(
        models=models,
        scout=scout,
        architect=architect,
        workers=workers,
        reviewer=reviewer,
    )
    return resolve_squad(
        project_path,
        mode=mode,
        native_harness=native_harness,
        run_squad_path=run_squad_path,
        overrides=overrides or None,
        override_authority="generated_handoff",
        worker_mode=worker_mode,
        trusted_snapshot=False,
    )


_MAX_AUTHORITY_BYTES = 1024 * 1024


def _authority_socket(endpoint: str) -> str:
    if endpoint == "control":
        return "/run/aihead-pin-authority/control.sock"
    if endpoint == "runtime":
        return "/run/aihead-pin-authority/runtime.sock"
    raise CatalogError(f"Unknown pin-authority endpoint {endpoint!r}.")


def _authenticate_authority_peer(sock: Any) -> None:
    """Authenticate the actual connected listener before exchanging protocol data."""
    import pwd
    import socket
    import struct

    try:
        uid = pwd.getpwnam("aihead-pin-authority").pw_uid
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if len(credentials) != 12:
            raise ValueError("unexpected SO_PEERCRED size")
        pid, peer_uid, _ = struct.unpack("3i", credentials)
        if uid <= 0 or peer_uid != uid or pid <= 0:
            raise ValueError("unexpected authority peer")
    except (KeyError, OSError, ValueError, AttributeError, struct.error) as exc:
        raise CatalogError("Cannot authenticate pin-authority service peer. No fallback.") from exc


def authority_request(endpoint: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
    """One JSON line on an existing AF_UNIX socket. Does not bind, listen, or launch."""
    import json
    import socket

    from herdr_master.pin_authority.peer import require_linux
    from herdr_master.pin_authority.provisioning import REFUSED_OPS

    if op in REFUSED_OPS:
        raise CatalogError(f"Pin authority refuses {op}. This launcher does not launch it.")
    require_linux()
    body = (
        json.dumps(
            {"op": op, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )
    if len(body) > _MAX_AUTHORITY_BYTES:
        raise CatalogError("Pin-authority request exceeds 1 MiB.")
    path = _authority_socket(endpoint)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            sock.connect(path)
        except OSError as exc:
            raise CatalogError(
                f"Pin authority {endpoint} socket is unavailable. No fallback and no enrollment."
            ) from exc
        _authenticate_authority_peer(sock)
        sock.sendall(body)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        total = 0
        while True:
            part = sock.recv(65536)
            if not part:
                break
            total += len(part)
            if total > _MAX_AUTHORITY_BYTES:
                raise CatalogError("Pin-authority response exceeds 1 MiB.")
            chunks.append(part)
    finally:
        sock.close()
    raw = b"".join(chunks)
    line = raw.split(b"\n", 1)[0]
    try:
        parsed = json.loads(line.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CatalogError("Pin-authority response is not one JSON object.") from exc
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        code = parsed.get("code") if isinstance(parsed, dict) else "malformed"
        raise CatalogError(f"Pin authority refused {op}: {code}. No fallback.")
    wire_claim = parsed.get("wire_payload_is_live_evidence") is True
    if wire_claim or parsed.get("bearer_receipt") is not None:
        raise CatalogError("Socket JSON is not live evidence and not a bearer receipt.")
    if parsed.get("authority_launches") is True:
        raise CatalogError("Pin authority must not launch.")
    return parsed


def assert_operator_control_process() -> None:
    """Refuse enrollment unless this process is the operator principal.

    The socket peer check still runs in the authority. This local check does
    not create accounts and does not make an ordinary CLI call an operator.
    """
    import grp
    import pwd

    from herdr_master.pin_authority.peer import PeerPrincipal, authorize

    uid = os.geteuid()
    if uid == 0:
        raise CatalogError("Root is not the operator. Refusing to enroll.")
    try:
        account = pwd.getpwuid(uid)
        gids = os.getgrouplist(account.pw_name, account.pw_gid)
        groups = frozenset(grp.getgrgid(gid).gr_name for gid in gids)
    except (KeyError, OSError) as exc:
        raise CatalogError(
            "Operator principal is not configured. This package does not create accounts."
        ) from exc
    peer = PeerPrincipal(
        pid=os.getpid(),
        uid=uid,
        gid=os.getegid(),
        user=account.pw_name,
        groups=groups,
        endpoint="control",
    )
    try:
        authorize(peer, endpoint="control")
    except Exception as exc:
        raise CatalogError(
            "This process is not the operator control principal. "
            "An ordinary or generated CLI call cannot enroll."
        ) from exc


def enrollment_payload(
    resolved: ResolvedSquad,
    *,
    repository: str,
    worktree: str,
    backend: str,
    host: str = "",
) -> dict[str, Any]:
    """Enrollment body. Omits run_id and approval_digest. Does not enroll."""
    from herdr_master.pipeline.squad import canonical_contract_digest, canonical_frozen_content

    if backend not in {"herdr", "core", "native"}:
        raise CatalogError("Enrollment backend must be herdr, core, or native.")
    if backend == "native" and not host:
        raise CatalogError("Native enrollment requires the selected host.")
    if backend != resolved.mode or (backend == "native" and host != resolved.native_harness):
        raise CatalogError("Enrollment backend or host differs from the original resolution.")
    agy_mode = selected_launch_agy_mode(resolved)
    content = canonical_frozen_content(resolved, agy_mode=agy_mode)
    squad = content["squad"]
    role_bindings = {
        role: {"kind": squad[role]["kind"], "model": squad[role]["model"]}
        for role in ("scout", "architect", "reviewer")
    }
    pool = squad["worker_pool"]
    worker_bindings = [
        {
            "kind": row["kind"],
            "model": row["model"],
            "enabled": bool(row["enabled"]),
            "order": int(row.get("order", index)),
        }
        for index, row in enumerate(pool)
    ]
    effort_records = {
        role: record.to_dict() for role, record in resolved.effort_pin_records.items()
    }
    return {
        "repository": repository,
        "worktree": worktree,
        "backend": backend,
        "host": host,
        "agy_mode": agy_mode,
        "profile": resolved.worker_mode,
        "role_bindings": role_bindings,
        "worker_bindings": worker_bindings,
        "pool_enabled": [bool(row["enabled"]) for row in pool],
        "frozen_content": content,
        "frozen_content_digest": canonical_contract_digest(content),
        "model_pins": dict(resolved.pin_provenance),
        "effort_records": effort_records,
        "fixed_variants": [row.to_dict() for row in resolved.worker_fixed],
        "provenance_derived_from": "enrollment_inputs_only",
    }


def enroll_operator_run(
    resolved: ResolvedSquad,
    *,
    caller: str,
    repository: str,
    worktree: str,
    backend: str,
    host: str = "",
) -> FrozenRunReference:
    """Enroll once on the control socket. Does not launch or mint evidence."""
    if caller != "operator_control":
        raise CatalogError(
            "Ordinary or generated CLI calls are not the operator. Refusing to enroll."
        )
    assert_operator_control_process()
    payload = enrollment_payload(
        resolved,
        repository=repository,
        worktree=worktree,
        backend=backend,
        host=host,
    )
    if "run_id" in payload or "approval_digest" in payload:
        raise CatalogError("Enrollment must not supply a caller run id or approval digest.")
    ack = authority_request("control", "enroll", payload)
    if ack.get("approval_bound") is True or ack.get("authority_launches") is True:
        raise CatalogError("Enrollment is not approval and does not launch.")
    ref = FrozenRunReference(
        run_id=str(ack.get("run_id") or ""),
        revision=int(ack.get("revision") or 0),
        contract_digest=str(ack.get("contract_digest") or ""),
        frozen_content_digest=str(ack.get("frozen_content_digest") or ""),
    )
    parsed = parse_frozen_run_reference(ref)
    if parsed.frozen_content_digest != payload["frozen_content_digest"]:
        raise CatalogError("Enrollment ack digest does not match the submitted frozen content.")
    return parsed


def query_enrolled_contract(reference: FrozenRunReference | dict[str, Any]) -> dict[str, Any]:
    """Runtime query. The returned JSON is a binding hint, not live evidence."""
    ref = parse_frozen_run_reference(reference)
    ack = authority_request(
        "runtime",
        "query_contract",
        {"run_id": ref.run_id, "revision": ref.revision},
    )
    runtime_may_enroll = ack.get("runtime_may_enroll") is True
    missing_refuse = ack.get("do_not_call_establish_with_this_payload") is not True
    if runtime_may_enroll or missing_refuse:
        raise CatalogError("Runtime query must not enroll or be passed to establish.")
    comparison = ack.get("comparison")
    if not isinstance(comparison, dict):
        raise CatalogError("Authority query did not return a comparison object.")
    if comparison.get("run_id") != ref.run_id:
        raise CatalogError("Authority query run id does not match the frozen reference.")
    if comparison.get("frozen_content_digest") != ref.frozen_content_digest:
        raise CatalogError("Authority query digest does not match the frozen reference.")
    from herdr_master.pipeline.squad import canonical_contract_digest, validate_frozen_eligibility

    if canonical_contract_digest(comparison) != ref.contract_digest:
        raise CatalogError("Authority comparison does not match the enrolled contract digest.")
    eligibility = ack.get("frozen_eligibility")
    eligibility_digest = ack.get("eligibility_digest")
    if not isinstance(eligibility, dict):
        raise CatalogError("Authority query did not return frozen eligibility. Not re-picked.")
    mode = comparison.get("backend")
    native_host = comparison.get("host") if mode == "native" else None
    validate_frozen_eligibility(
        eligibility,
        mode=mode,
        native_harness=native_host,
        agy_mode=comparison.get("agy_mode"),
        profile=comparison.get("profile"),
    )
    if canonical_contract_digest(eligibility) != eligibility_digest:
        raise CatalogError("Authority query eligibility digest mismatch. Not re-picked.")
    if ack.get("frozen_content_digest") != ref.frozen_content_digest:
        raise CatalogError("Authority query frozen content digest mismatch.")
    comparison = dict(comparison)
    comparison["claims_are_pin_authority"] = False
    comparison["digest_is_pin_authority"] = False
    comparison["wire_payload_is_live_evidence"] = False
    return {
        "reference": ref.to_dict(),
        "comparison": comparison,
        "frozen_eligibility": eligibility,
        "eligibility_digest": eligibility_digest,
        "frozen_content_digest": ref.frozen_content_digest,
        "unresolved_attempts": list(ack.get("unresolved_attempts") or []),
        "wire_payload_is_live_evidence": False,
        "do_not_call_establish_with_this_payload": True,
    }


def enrolled_role_binding(comparison: dict[str, Any], role: str) -> dict[str, Any]:
    """Host binding from the authority comparison. Not a proposed CLI field."""
    rows = comparison.get("role_bindings")
    if not isinstance(rows, list):
        raise CatalogError("Enrolled comparison has no role bindings. Refusing to re-resolve.")
    match = [row for row in rows if isinstance(row, dict) and row.get("role") == role]
    if len(match) != 1:
        raise CatalogError(f"Enrolled comparison has no unique {role} binding.")
    kind = match[0].get("kind")
    model = match[0].get("model")
    if not isinstance(kind, str) or not kind or not isinstance(model, str) or not model.strip():
        raise CatalogError(f"Enrolled {role} binding is incomplete. Refusing to invent one.")
    effort = None
    provenance = comparison.get("effort_provenance")
    if isinstance(provenance, dict) and isinstance(provenance.get(role), dict):
        raw_effort = provenance[role].get("effort")
        if raw_effort is not None and not isinstance(raw_effort, str):
            raise CatalogError(f"Enrolled {role} effort is not a string.")
        effort = raw_effort
    return {
        "role": role,
        "kind": kind,
        "model": model,
        "applied_effort": effort,
        "source": "authority_query",
        "grants_pin_exception": False,
    }


def enrolled_worker_rows(comparison: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """Worker rows from the authority comparison. Not a second resolve_squad."""
    rows = comparison.get("worker_bindings")
    if not isinstance(rows, list):
        raise CatalogError("Enrolled comparison has no worker bindings. Refusing to re-resolve.")
    selected: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != kind:
            continue
        model = row.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        selected.append(
            {
                "kind": kind,
                "model": model,
                "enabled": bool(row.get("enabled", True)),
                "order": row.get("order"),
            }
        )
    return selected


def attach_frozen_run(
    handoff: dict[str, Any], reference: FrozenRunReference | None
) -> dict[str, Any]:
    """Carry one reference. Does not copy proposed task fields into a pin."""
    handoff["downstream_handoff"] = downstream_handoff_contract()
    handoff["ordinary_cli_is_operator"] = False
    handoff["core_resolves_independently"] = False
    handoff["pin_exception_granted"] = False
    if reference is None:
        handoff["frozen_run_reference"] = None
        return handoff
    ref = parse_frozen_run_reference(reference)
    handoff["frozen_run_reference"] = ref.to_dict()
    handoff["enrolled_run_id"] = ref.run_id
    handoff["enrolled_revision"] = ref.revision
    handoff["contract_digest"] = ref.contract_digest
    handoff["frozen_content_digest"] = ref.frozen_content_digest
    return handoff


def _require_planning_certification(resolved: ResolvedSquad) -> None:
    for role in _PLANNING_ROLES:
        certified_role_launch(resolved, role)


def _host_descriptor(
    kind: str,
    model: str,
    effort: EffortLevel | None,
    role: str,
    *,
    agy_tier_host: bool = False,
) -> dict[str, Any]:
    """Build a host descriptor that keeps the certified model id."""
    effort_text = effort.value if isinstance(effort, EffortLevel) else effort
    if agy_tier_host and kind == "agy" and _is_agy_tier(model):
        descriptor = {
            "schema_version": 1,
            "mode": "herdr",
            "role": "orchestrator",
            "kind": "agy",
            "argv": [],
            "prompt_prefix": None,
            "model": model,
            "effort": effort_text,
            "launch_model": None,
            "launch_args": ["--kind", "agy", "--"],
        }
    else:
        descriptor = _host_launch(kind, model, effort, role)
    if descriptor.get("model") != model:
        raise CatalogError("Launch payload rewrote the requested model id.")
    if descriptor.get("effort") != effort_text:
        raise CatalogError("Launch payload rewrote the certified effort.")
    return descriptor


async def launch_ergo(
    client: HerdrClient,
    intent: str,
    workspace_label: str,
    squad: Squad,
    cwd: str | None = None,
    session: str | None = None,
    *,
    resolved: ResolvedSquad,
    ai_head: bool | None = None,
    fresh_workspace: bool = False,
    focus: bool = True,
    delegated: bool = False,
    parent_pane_id: Optional[str] = None,
    coordinator: HarnessBinding | None = None,
    frozen_run: FrozenRunReference | None = None,
) -> Dict[str, Any]:
    """Hand an Ergo job to the canonical skill.

    The pane host is the explicit coordinator binding when one is given, and
    the certified Scout binding otherwise. The bootstrap payload carries the
    frozen squad, not a synthetic pin. Python does not run later phases and
    does not close adopted tabs or unrelated workspaces. ``scout_pane_id``
    remains as a deprecated alias of ``pane_id``.
    """
    if resolved.squad is not squad and resolved.squad != squad:
        raise CatalogError(
            "Ergo launch squad does not match the resolved squad. "
            "Refusing to launch a second, uncertified squad."
        )
    _require_planning_certification(resolved)
    if coordinator is not None:
        host_kind = coordinator.kind.value
        host_model = coordinator.model
        host_effort = coordinator.effort
        if not host_model or not str(host_model).strip():
            raise CatalogError("Coordinator model is empty. Refusing to invent a model.")
    else:
        scout = certified_role_launch(resolved, "scout")
        host_kind = str(scout["kind"])
        host_model = str(scout["model"])
        applied = scout["applied_effort"]
        host_effort = EffortLevel(applied) if applied else None
    # The catalog role vocabulary has no "coordinator"; this pane is a master host.
    descriptor = _host_descriptor(host_kind, host_model, host_effort, "master")
    descriptor["role"] = "coordinator"
    ctx = resolve_launch_context(session)
    target_cwd = str(Path(cwd or os.getcwd()).resolve())
    frozen_path = freeze_resolved_squad(resolved, target_cwd, workspace_label)
    allocated = await _allocate_launch_target(
        client,
        ctx,
        session=session,
        isolated_name=workspace_label,
        tab_label=ORCHESTRATOR_NAME,
        workspace_label=workspace_label,
        cwd=target_cwd,
        fresh_workspace=fresh_workspace,
        focus=focus,
        delegated=delegated,
        parent_pane_id=parent_pane_id,
    )
    if not allocated.pane_id:
        raise RuntimeError(
            f"Could not allocate orchestrator pane in workspace {allocated.workspace_id}"
        )
    head_discovery, config_path = await _resolve_and_wire_ai_head(allocated, target_cwd, ai_head)
    handoff = _handoff_context(
        entrypoint="ergo",
        intent=intent,
        allocated=allocated,
        cwd=target_cwd,
        squad=resolved.squad,
        mode=resolved.mode,
        native_harness=resolved.native_harness,
        ai_head=head_discovery,
        config_path=config_path,
    )
    handoff.update(frozen_handoff_fields(resolved, frozen_path))
    attach_frozen_run(handoff, frozen_run)
    prompt = _with_prompt_prefix(
        build_bootstrap_prompt(
            "ergo",
            handoff,
            ai_head=head_discovery,
            config_path=config_path,
        ),
        descriptor,
    )
    await _start_and_prompt(
        allocated,
        name=ORCHESTRATOR_NAME,
        kind=descriptor["kind"],
        args=descriptor["argv"],
        prompt=prompt,
        cwd=target_cwd,
        focus=focus,
    )
    return {
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "orchestrator_pane_id": allocated.pane_id,
        "scout_pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "child_watch_run_dir": allocated.child_watch_run_dir,
        "agent_name": ORCHESTRATOR_NAME,
        "owns_workspace": allocated.owns_workspace,
        "origin_cwd": target_cwd,
        "intent": intent,
        "harness": descriptor["kind"],
        "model": host_model,
        "effort": host_effort.value if host_effort else None,
        "run_squad_path": str(frozen_path),
        "frozen_content_digest": handoff["frozen_content_digest"],
        "effective_profile": handoff["effective_profile"],
        "agy_mode": handoff["agy_mode"],
        "coordinator": {
            "kind": host_kind,
            "model": host_model,
            "effort": host_effort.value if host_effort else None,
        },
        "coordinator_source": "explicit" if coordinator is not None else "scout",
        "ai_head": head_discovery if (head_discovery and head_discovery.enabled) else None,
    }


async def launch_orchestration(
    client: HerdrClient,
    intent: str,
    workspace_label: str,
    resolved: ResolvedSquad,
    cwd: str | None = None,
    session: str | None = None,
    *,
    ai_head: bool | None = None,
    dangerously_skip_permissions: bool = False,
    fresh_workspace: bool = False,
    focus: bool = True,
    delegated: bool = False,
    parent_pane_id: Optional[str] = None,
    frozen_run: FrozenRunReference | None = None,
) -> Dict[str, Any]:
    """Launch native orchestration from an already resolved squad.

    The host pane uses the certified Scout model and applied effort. Intent is
    not prefixed with a synthetic ``--models`` pin. The squad is frozen before
    a pane is allocated. The permission flag matches baseline ``70a9d4d``:
    the CLI may accept it, but the handoff stays false. This path does not
    enable a bypass. Workflow launch is not coder assignment.
    """
    del dangerously_skip_permissions
    if resolved.mode != "native" or not resolved.native_harness:
        raise CatalogError(
            "Native orchestration requires a resolved native squad. "
            "There is no native default squad."
        )
    kind_str = get_harness(resolved.native_harness).kind
    native_allowed = supported_harnesses(mode="native")
    if kind_str not in native_allowed:
        allowed_str = ", ".join(native_allowed)
        raise CatalogError(
            f"Harness '{kind_str}' is not supported in native mode. Expected one of: {allowed_str}."
        )
    _require_planning_certification(resolved)
    scout = certified_role_launch(resolved, "scout")
    if str(scout["kind"]) != kind_str:
        raise CatalogError(
            "Certified scout harness does not match the native host. Refusing to fall back."
        )
    applied = scout["applied_effort"]
    scout_effort = EffortLevel(applied) if applied else None
    descriptor = _host_descriptor(
        kind_str,
        str(scout["model"]),
        scout_effort,
        "scout",
        agy_tier_host=True,
    )
    descriptor["role"] = "orchestrator"

    ctx = resolve_launch_context(session)
    target_cwd = str(Path(cwd or os.getcwd()).resolve())
    frozen_path = freeze_resolved_squad(resolved, target_cwd, workspace_label)
    allocated = await _allocate_launch_target(
        client,
        ctx,
        session=session,
        isolated_name=workspace_label,
        tab_label=ORCHESTRATION_NAME,
        workspace_label=workspace_label,
        cwd=target_cwd,
        fresh_workspace=fresh_workspace,
        focus=focus,
        delegated=delegated,
        parent_pane_id=parent_pane_id,
    )
    if not allocated.pane_id:
        raise RuntimeError(
            f"Could not allocate orchestrator pane in workspace {allocated.workspace_id}"
        )
    head_discovery, config_path = await _resolve_and_wire_ai_head(allocated, target_cwd, ai_head)
    handoff = _handoff_context(
        entrypoint="orchestration",
        intent=intent,
        allocated=allocated,
        cwd=target_cwd,
        squad=resolved.squad,
        mode="native",
        native_harness=kind_str,
        dangerously_skip_permissions=False,
        ai_head=head_discovery,
        config_path=config_path,
    )
    handoff.update(frozen_handoff_fields(resolved, frozen_path))
    attach_frozen_run(handoff, frozen_run)
    prompt = _with_prompt_prefix(
        build_bootstrap_prompt(
            "orchestration",
            handoff,
            ai_head=head_discovery,
            config_path=config_path,
        ),
        descriptor,
    )
    await _start_and_prompt(
        allocated,
        name=ORCHESTRATION_NAME,
        kind=descriptor["kind"],
        args=descriptor["argv"],
        prompt=prompt,
        cwd=target_cwd,
        focus=focus,
    )
    return {
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "orchestrator_pane_id": allocated.pane_id,
        "scout_pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "child_watch_run_dir": allocated.child_watch_run_dir,
        "agent_name": ORCHESTRATION_NAME,
        "owns_workspace": allocated.owns_workspace,
        "origin_cwd": target_cwd,
        "intent": intent,
        "harness": descriptor["kind"],
        "model": scout["model"],
        "effort": applied,
        "run_squad_path": str(frozen_path),
        "frozen_content_digest": handoff["frozen_content_digest"],
        "effective_profile": handoff["effective_profile"],
        "agy_mode": handoff["agy_mode"],
        "squad": resolved.squad,
        "dangerously_skip_permissions": False,
        "ai_head": head_discovery if (head_discovery and head_discovery.enabled) else None,
    }


async def launch_council(
    client: HerdrClient,
    intent: str,
    workspace_label: str,
    council: CouncilConfig | None = None,
    cwd: str | None = None,
    session: str | None = None,
    *,
    ai_head: bool | None = None,
    fresh_workspace: bool = False,
    focus: bool = True,
    delegated: bool = False,
    parent_pane_id: Optional[str] = None,
    frozen_run: FrozenRunReference | None = None,
) -> Dict[str, Any]:
    """Launch an AI Council deliberation session hosted by the coordinator.

    Resolves effective config from selected project folder. Validates Council
    config/routability before allocating resources. Spawns coordinator pane
    hosting the canonical ``council`` skill using ``build_bootstrap_prompt('council', ...)``.
    """
    target_cwd = str(Path(cwd or os.getcwd()).resolve())
    if council is not None:
        council_cfg = council
    else:
        project_cfg = load_effective_project_config(target_cwd)
        council_cfg = project_cfg.council

    if not isinstance(council_cfg, CouncilConfig):
        council_cfg = CouncilConfig.model_validate(council_cfg)
    enabled_members = [m for m in council_cfg.members if m.enabled]
    if len(enabled_members) < 2:
        raise ValueError(
            f"Council requires at least 2 enabled members (excluding coordinator and Scout), "
            f"but found {len(enabled_members)} enabled."
        )

    coord_binding = council_cfg.coordinator
    coord_kind = (
        coord_binding.kind.value
        if isinstance(coord_binding.kind, HarnessKind)
        else str(coord_binding.kind)
    )
    descriptor = _host_launch(
        coord_kind,
        coord_binding.model,
        coord_binding.effort,
        "master",
    )
    ctx = resolve_launch_context(session)
    allocated = await _allocate_launch_target(
        client,
        ctx,
        session=session,
        isolated_name=workspace_label,
        tab_label=COUNCIL_COORDINATOR_NAME,
        workspace_label=workspace_label,
        cwd=target_cwd,
        fresh_workspace=fresh_workspace,
        focus=focus,
        delegated=delegated,
        parent_pane_id=parent_pane_id,
    )
    if not allocated.pane_id:
        raise RuntimeError(
            f"Could not allocate coordinator pane in workspace {allocated.workspace_id}"
        )

    head_discovery, config_path = await _resolve_and_wire_ai_head(allocated, target_cwd, ai_head)
    handoff = _handoff_context(
        entrypoint="council",
        intent=intent,
        allocated=allocated,
        cwd=target_cwd,
        council=council_cfg,
        ai_head=head_discovery,
        config_path=config_path,
    )
    attach_frozen_run(handoff, frozen_run)
    prompt = _with_prompt_prefix(
        build_bootstrap_prompt(
            "council",
            handoff,
            council=council_cfg,
            ai_head=head_discovery,
            config_path=config_path,
        ),
        descriptor,
    )
    await _start_and_prompt(
        allocated,
        name=COUNCIL_COORDINATOR_NAME,
        kind=descriptor["kind"],
        args=descriptor["argv"],
        prompt=prompt,
        cwd=target_cwd,
        focus=focus,
    )
    return {
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "coordinator_pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "child_watch_run_dir": allocated.child_watch_run_dir,
        "agent_name": COUNCIL_COORDINATOR_NAME,
        "owns_workspace": allocated.owns_workspace,
        "ownership": allocated.owns_workspace,
        "origin_cwd": target_cwd,
        "origin": target_cwd,
        "intent": intent,
        "harness": descriptor["kind"],
        "model": coord_binding.model,
        "effort": coord_binding.effort.value if coord_binding.effort else None,
        "council": council_cfg,
        "ai_head": head_discovery if (head_discovery and head_discovery.enabled) else None,
    }


async def launch_ai_head(
    client: HerdrClient,
    harness: Optional[HarnessKind] = None,
    model: Optional[str] = None,
    effort: Optional[EffortLevel] = None,
    split: bool = True,
    workspace: Optional[str] = None,
    initial_task: Optional[str] = None,
    session: Optional[str] = None,
    cwd: Optional[str] = None,
    config_path: Optional[Path] = None,
    name: str = "ai-head",
    focus: bool = True,
    dangerously_skip_permissions: Optional[bool] = None,
    automode: Optional[bool] = None,
    use_merge_requests: Optional[bool] = None,
    parent_pane_id: Optional[str] = None,
    delegated: bool = False,
    frozen_run: FrozenRunReference | None = None,
) -> Dict[str, Any]:
    """Launch an interactive AiHead terminal session.

    Resolves configuration from .herdr-master.toml ([ai_head]) with CLI overrides.
    Resolves coordinator binding using AiHead settings.
    Adopts or allocates launch context.

    Layout Management:
    - If split=True and inside Herdr (ctx.is_inside_herdr and active pane):
      Calls client.split_pane(direction="right", target_pane_id=active_pane, cwd=target_cwd,\
 focus=True).
      Extracts newly created pane ID.
      Calls client.swap_panes(source_pane_id=active_pane, target_pane_id=new_pane_id) so caller's\
 pane
      moves to the right (secondary) and newly spawned AiHead pane becomes primary/main screen.
      Calls client.focus_pane(new_pane_id) if focus is True.
    - Else (split=False, workspace specified, or outside Herdr):
      Allocates standalone tab or workspace via _allocate_launch_target or workspace creation.

    Spawns interactive agent and delivers interactive bootstrap prompt.
    Returns dict with keys: session, socket, workspace_id, pane_id, tab_id, agent_name, split,\
 secondary_pane_id (if split).
    """
    initial_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())

    head_config = None
    project_cfg = None
    try:
        project_cfg = load_effective_project_config(config_path or initial_cwd)
        head_config = project_cfg.ai_head
    except Exception:
        head_config = None
        project_cfg = None

    effective_cwd = cwd or (head_config.cwd if head_config and head_config.cwd else None)
    target_cwd = str(Path(effective_cwd or initial_cwd).expanduser().resolve())

    eff_harness = (
        harness
        if harness is not None
        else (head_config.binding.kind if head_config and head_config.binding else None)
    )
    eff_model = (
        model
        if model is not None
        else (head_config.binding.model if head_config and head_config.binding else None)
    )
    eff_effort = (
        effort
        if effort is not None
        else (head_config.binding.effort if head_config and head_config.binding else None)
    )
    effective_split = (
        split if split is not None else (head_config.split if head_config is not None else True)
    )
    if automode is not None:
        effective_automode = automode
    elif head_config is not None:
        effective_automode = head_config.automode
    else:
        effective_automode = False
    available_models = project_cfg.models.available if project_cfg is not None else None

    kind, model_slug, effort_level = resolve_coordinator_binding(eff_harness, eff_model, eff_effort)
    descriptor = _host_launch(
        kind.value,
        model_slug,
        effort_level,
        "master",
    )

    ctx = resolve_launch_context(session)
    if (parent_pane_id is not None or delegated) and not ctx.is_inside_herdr:
        raise ParentRouteError("A delegated parent must be on the inherited Herdr transport.")
    active_client = _adopt_client(client, ctx) if ctx.is_inside_herdr else client
    parent, parent_generation = await classify_launch_caller(
        active_client,
        caller_pane_id=os.environ.get("HERDR_PANE_ID") if ctx.is_inside_herdr else None,
        parent_pane_id=parent_pane_id,
        delegated=delegated,
    )
    delegated = parent is not None

    is_split_applied = False
    secondary_pane_id: Optional[str] = None
    allocated: Optional[_Allocated] = None

    active_pane = ctx.pane_id
    if not active_pane and ctx.is_inside_herdr:
        try:
            curr = await _safe_await(active_client.current_pane)
            if isinstance(curr, dict):
                active_pane = curr.get("pane_id") or (curr.get("pane") or {}).get("pane_id")
        except Exception:
            pass

    if effective_split and not workspace and ctx.is_inside_herdr and active_pane:
        active = _adopt_client(client, ctx)
        snapshot = await _safe_await(active.get_snapshot)
        panes = getattr(snapshot, "panes", None)
        if not isinstance(panes, list):
            raise RuntimeError("Cannot verify pre-split pane inventory; no split attempted.")
        inventory = {}
        for pane in panes:
            pane_id = (
                pane.get("pane_id") if isinstance(pane, dict) else getattr(pane, "pane_id", None)
            )
            tab_id = pane.get("tab_id") if isinstance(pane, dict) else getattr(pane, "tab_id", None)
            if not isinstance(pane_id, str) or pane_id in inventory:
                raise RuntimeError("Ambiguous pre-split pane inventory; no split attempted.")
            inventory[pane_id] = tab_id
        if active_pane not in inventory or (ctx.tab_id and inventory[active_pane] != ctx.tab_id):
            raise RuntimeError(
                "Cannot verify pre-split target in the expected tab; no split attempted."
            )
        split_res = await _safe_await(
            active.split_pane,
            direction="right",
            target_pane_id=active_pane,
            cwd=target_cwd,
            focus=True,
        )
        candidates = []
        if isinstance(split_res, dict):
            candidates.extend(split_res.get(key) for key in ("pane_id", "new_pane_id", "id"))
            for key in ("pane", "root_pane"):
                if isinstance(split_res.get(key), dict):
                    candidates.append(split_res[key].get("pane_id"))
        candidates = [value for value in candidates if value is not None]
        new_pane_id = (
            candidates[0]
            if candidates and all(value == candidates[0] for value in candidates)
            else None
        )
        try:
            validate_parent_pane(new_pane_id)
            validate_parent_pane(active_pane)
            if (
                new_pane_id in inventory
                or new_pane_id.split(":", 1)[0] != active_pane.split(":", 1)[0]
            ):
                raise ValueError("Split returned a pre-existing or cross-workspace pane")
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                f"Could not determine new pane ID from split_pane result: {split_res}"
            ) from exc

        await _safe_await(active.swap_panes, source_pane_id=active_pane, target_pane_id=new_pane_id)
        if focus:
            await _safe_await(active.focus_pane, new_pane_id)

        is_split_applied = True
        secondary_pane_id = active_pane
        allocated = _Allocated(
            client=active,
            session_name=str(ctx.session_name or "default"),
            socket_path=Path(ctx.socket_path or "/tmp/herdr.sock"),
            workspace_id=ctx.workspace_id,
            pane_id=new_pane_id,
            tab_id=ctx.tab_id,
            owns_workspace=False,
        )
    else:
        if workspace:
            if ctx.is_inside_herdr:
                active = _adopt_client(client, ctx)
                snap = await _safe_await(active.get_snapshot)
                target_ws_id = None
                if hasattr(snap, "workspaces"):
                    for ws in snap.workspaces:
                        if (
                            getattr(ws, "workspace_id", None) == workspace
                            or getattr(ws, "label", None) == workspace
                        ):
                            target_ws_id = ws.workspace_id
                            break
                if target_ws_id:
                    tab_res = await _safe_await(
                        active.create_tab,
                        workspace_id=target_ws_id,
                        label=name,
                        focus=focus,
                        cwd=target_cwd,
                    )
                    allocated = _Allocated(
                        client=active,
                        session_name=str(ctx.session_name),
                        socket_path=Path(ctx.socket_path),
                        workspace_id=target_ws_id,
                        pane_id=_pane_id(tab_res),
                        tab_id=_tab_id(tab_res),
                        owns_workspace=False,
                    )
                else:
                    allocated = await _create_owned_workspace(
                        active,
                        session_name=str(ctx.session_name),
                        socket_path=Path(ctx.socket_path),
                        workspace_label=workspace,
                        cwd=target_cwd,
                        focus=focus,
                    )
            else:
                session_name = _isolated_session_name(session, workspace)
                socket_path = _session_socket(session_name)
                await ensure_herdr_server(socket_path, session_name=session_name)
                active = HerdrClient(session=session_name, socket_path=socket_path)
                snap = await active.get_snapshot()
                target_ws_id = None
                if hasattr(snap, "workspaces"):
                    for ws in snap.workspaces:
                        if (
                            getattr(ws, "workspace_id", None) == workspace
                            or getattr(ws, "label", None) == workspace
                        ):
                            target_ws_id = ws.workspace_id
                            break
                if target_ws_id:
                    tab_res = await active.create_tab(
                        workspace_id=target_ws_id,
                        label=name,
                        focus=focus,
                        cwd=target_cwd,
                    )
                    allocated = _Allocated(
                        client=active,
                        session_name=session_name,
                        socket_path=socket_path,
                        workspace_id=target_ws_id,
                        pane_id=_pane_id(tab_res),
                        tab_id=_tab_id(tab_res),
                        owns_workspace=False,
                    )
                else:
                    allocated = await _create_owned_workspace(
                        active,
                        session_name=session_name,
                        socket_path=socket_path,
                        workspace_label=workspace,
                        cwd=target_cwd,
                        focus=focus,
                    )
        else:
            allocated = await _allocate_launch_target(
                client,
                ctx,
                session=session,
                isolated_name=f"aihead-{name}",
                tab_label=name,
                workspace_label=name,
                cwd=target_cwd,
                fresh_workspace=False,
                focus=focus,
                parent_pane_id=parent,
                delegated=delegated,
                adopt_invoker=False,
            )

    if parent is not None:
        allocated.parent_generation = parent_generation
        allocated.parent_pane_id = parent
        allocated.delegated = True
    if not allocated.pane_id:
        raise RuntimeError(f"Could not allocate AiHead pane in workspace {allocated.workspace_id}")

    prompt_text = build_interactive_ai_head_prompt(
        head_config=head_config,
        initial_task=initial_task,
        origin_cwd=target_cwd,
        automode=effective_automode,
        use_merge_requests=use_merge_requests,
        available=available_models,
    )
    carried = attach_frozen_run({}, frozen_run)
    prompt_text = (
        prompt_text
        + "\n\nDOWNSTREAM_HANDOFF\n```json\n"
        + json.dumps(carried, indent=2, sort_keys=True)
        + "\n```"
    )
    prompt = _with_prompt_prefix(prompt_text, descriptor)

    await _start_and_prompt(
        allocated,
        name=name,
        kind=descriptor["kind"],
        args=descriptor["argv"],
        prompt=prompt,
        cwd=target_cwd,
        focus=focus,
    )

    res: Dict[str, Any] = {
        "session": allocated.session_name,
        "socket": str(allocated.socket_path),
        "workspace_id": allocated.workspace_id,
        "pane_id": allocated.pane_id,
        "tab_id": allocated.tab_id,
        "child_watch_run_dir": allocated.child_watch_run_dir,
        "agent_name": name,
        "split": is_split_applied,
        "origin_cwd": target_cwd,
        "harness": descriptor["kind"],
        "model": model_slug,
        "effort": effort_level.value if effort_level else None,
    }
    if is_split_applied:
        res["secondary_pane_id"] = secondary_pane_id

    return res
