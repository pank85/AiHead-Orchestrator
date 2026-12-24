"""Coordinator binding resolution and operator enrollment for Herdr-Master."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from herdr_master.core.catalog import (
    CatalogError,
    get_harness,
    normalize_effort,
)
from herdr_master.core.config import (
    load_effective_project_config,
)
from herdr_master.core.models import EffortLevel, HarnessBinding, HarnessKind
from herdr_master.pipeline.bootstrap import (
    FrozenRunReference,
    downstream_handoff_contract,
    parse_frozen_run_reference,
)
from herdr_master.pipeline.squad import (
    ResolvedSquad,
    parse_squad_overrides,
    resolve_squad,
    save_run_squad,
)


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
    if not spec.supports_core:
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
