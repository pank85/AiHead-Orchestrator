"""Immutable AiHead startup binding snapshot and Core/Ergo child propagation.

AiHead resolves its harness/model/effort once at startup.  Downstream delegated
Ergo launches inherit that exact resolved choice instead of re-reading a
possibly changed project configuration.  Explicit role pins, explicit Ergo
coordinator choices, and frozen Core enrollment remain authoritative; this
module never calls the catalog/fleet resolver while propagating a snapshot.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

def file_lock(*args, **kwargs):
    """Lazily import the POSIX file lock so startup snapshots do not couple imports."""
    from herdr_master.cockpit.fs_lock import file_lock as _file_lock

    return _file_lock(*args, **kwargs)


STARTUP_BINDING_SCHEMA_VERSION = 2
STARTUP_BINDING_ENV = "HERDR_AIHEAD_STARTUP_BINDING"
DEFAULT_SNAPSHOT_PATH = Path(".orchestration") / "aihead_startup_binding.json"


class StartupBindingError(ValueError):
    """Invalid startup snapshot, digest, or conflicting binding authority."""


class ResolvedBinding(NamedTuple):
    harness: str
    model: str
    effort: str | None


class CapturedStartupBinding(NamedTuple):
    snapshot: dict[str, Any]
    resolved: ResolvedBinding
    path: Path


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_binding(value: Any, *, default_provenance: str | None = None) -> dict[str, Any]:
    if value is None:
        raise StartupBindingError("Binding cannot be null")
    if isinstance(value, Mapping):
        harness = _text(value.get("harness", value.get("kind")))
        model = _text(value.get("model"))
        effort = _text(_value(value.get("effort", value.get("applied_effort"))))
        provenance = _text(value.get("provenance", value.get("source"))) or default_provenance
    else:
        harness = _text(_value(getattr(value, "kind", getattr(value, "harness", None))))
        model = _text(getattr(value, "model", None))
        effort = _text(_value(getattr(value, "effort", None)))
        provenance = default_provenance
    if not harness:
        raise StartupBindingError("Binding requires a non-empty harness")
    if not model:
        raise StartupBindingError("Binding requires a non-empty model")
    result: dict[str, Any] = {
        "harness": harness,
        "model": model,
        "effort": effort,
        "sources": {"harness": provenance or "explicit", "model": provenance or "explicit", "effort": provenance or "explicit"},
    }
    if provenance:
        result["provenance"] = provenance
    if isinstance(value, Mapping):
        raw_sources = value.get("sources")
        if isinstance(raw_sources, Mapping):
            for field in ("harness", "model", "effort"):
                if _text(raw_sources.get(field)):
                    result["sources"][field] = _text(raw_sources.get(field))
    return result


def _normalize_head_binding(value: Any) -> dict[str, Any]:
    binding = _normalize_binding(value)
    return {
        "harness": binding["harness"],
        "model": binding["model"],
        "effort": binding["effort"],
    }


def default_snapshot_path(project_root: str | Path) -> Path:
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        raise StartupBindingError(f"startup binding project root is not a directory: {root}")
    return root / DEFAULT_SNAPSHOT_PATH


def _snapshot_payload(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": STARTUP_BINDING_SCHEMA_VERSION,
        "project_root": snapshot["project_root"],
        "coordinator": snapshot["coordinator"],
        "ergo": snapshot["ergo"],
        "head": snapshot["head"],
    }


def _with_digest(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    result["snapshot_digest"] = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return result


def verify_startup_binding(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise StartupBindingError("Startup binding snapshot must be an object")
    version = snapshot.get("schema_version")
    if not (isinstance(version, int) and not isinstance(version, bool) and version == 2):
        raise StartupBindingError(f"Unsupported startup binding schema_version {version!r}")
    try:
        payload = _snapshot_payload(snapshot)
    except KeyError as exc:
        raise StartupBindingError(f"Startup binding snapshot missing {exc.args[0]}") from exc
    project_root = payload.get("project_root")
    if (
        not isinstance(project_root, str)
        or not project_root
        or not Path(project_root).is_absolute()
        or any(part in (".", "..") for part in Path(project_root).parts)
    ):
        raise StartupBindingError("Startup binding snapshot requires a canonical absolute project_root")
    # Plan §1.2: the digest covers the whole payload exactly as captured or as
    # stored.  Writers always persist the normalized verify output, so both
    # raw captures and stored documents verify against their own bytes; the
    # normalization below never feeds the digest.
    expected = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    coordinator = _normalize_binding(payload.get("coordinator"))
    payload["coordinator"] = coordinator
    ergo = payload.get("ergo")
    if not isinstance(ergo, Mapping):
        raise StartupBindingError("Startup binding snapshot ergo section must be an object")
    ergo_coordinator = ergo.get("coordinator")
    if ergo_coordinator is not None:
        ergo = {
            **ergo,
            "coordinator": _normalize_binding(ergo_coordinator, default_provenance="ergo.coordinator"),
        }
    payload["ergo"] = dict(ergo)
    head = payload.get("head")
    if head is not None:
        if not isinstance(head, Mapping):
            raise StartupBindingError("Startup binding snapshot head must be an object or null")
        address = head.get("address")
        generation = head.get("generation")
        core_id = head.get("core_id")
        core_name = head.get("core_name")
        if not isinstance(address, str) or not address.strip():
            raise StartupBindingError("Startup binding snapshot head requires a non-empty address")
        if not isinstance(generation, str) or not generation.isdigit():
            raise StartupBindingError("Startup binding snapshot head requires a digit-only generation")
        if not isinstance(core_id, str) or not core_id.strip():
            raise StartupBindingError("Startup binding snapshot head requires a non-empty core_id")
        if not isinstance(core_name, str) or not core_name.strip():
            raise StartupBindingError("Startup binding snapshot head requires a non-empty core_name")
        head_binding = _normalize_head_binding(head.get("binding"))
        if not _same_binding(coordinator, head_binding):
            raise StartupBindingError("Startup binding snapshot head binding does not match coordinator")
        payload["head"] = {
            "address": address,
            "generation": generation,
            "core_id": core_id,
            "core_name": core_name,
            "binding": head_binding,
        }
    if snapshot.get("snapshot_digest") != expected:
        raise StartupBindingError("Startup binding snapshot digest mismatch")
    return _with_digest(payload)


def capture_startup_binding(
    config: Any,
    *,
    project_root: str | Path,
    harness: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    resolver=None,
) -> CapturedStartupBinding:
    """Resolve and freeze the AiHead coordinator choice exactly once.

    CLI fields take precedence over ``config.ai_head.binding`` field-by-field.
    The snapshot records the source of each field and the applied resolved
    tuple.  An omitted effort remains ``None``; it is never invented from a
    matching model's product default.
    """
    ai_head = getattr(config, "ai_head", None)
    binding = getattr(ai_head, "binding", None) if ai_head is not None else None
    if binding is None and isinstance(config, Mapping):
        raw_ai_head = config.get("ai_head") or {}
        binding = raw_ai_head.get("binding") if isinstance(raw_ai_head, Mapping) else None
    if binding is None:
        raise StartupBindingError("AiHead configuration has no startup binding")

    def cfg_value(field: str) -> Any:
        if isinstance(binding, Mapping):
            if field == "harness":
                return _value(binding.get("kind", binding.get("harness")))
            return _value(binding.get(field))
        if field == "harness":
            return _value(getattr(binding, "kind", getattr(binding, "harness", None)))
        return _value(getattr(binding, field, None))

    explicit = {"harness": harness, "model": model, "effort": effort}
    effective: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for field in ("harness", "model", "effort"):
        supplied = explicit[field]
        if supplied is not None:
            effective[field] = _text(supplied)
            sources[field] = "aihead_cli"
        else:
            effective[field] = _text(cfg_value(field))
            sources[field] = "ai_head.binding"
    if resolver is None:
        from herdr_master.pipeline.launcher import resolve_coordinator_binding

        resolver = resolve_coordinator_binding
    try:
        resolved_kind, resolved_model, resolved_effort = resolver(
            effective["harness"], effective["model"], effective["effort"]
        )
    except Exception as exc:
        raise StartupBindingError(f"Cannot capture AiHead startup binding: {exc}") from exc
    resolved = ResolvedBinding(
        _text(_value(resolved_kind)) or "",
        _text(resolved_model) or "",
        _text(_value(resolved_effort)),
    )
    if not resolved.harness or not resolved.model:
        raise StartupBindingError("Resolved AiHead startup binding is incomplete")
    coordinator = {
        "harness": resolved.harness,
        "model": resolved.model,
        "effort": resolved.effort,
        "sources": dict(sources),
    }

    ergo_cfg = getattr(config, "ergo", None)
    if ergo_cfg is None and isinstance(config, Mapping):
        ergo_cfg = config.get("ergo")
    raw_ergo_coordinator = (
        ergo_cfg.get("coordinator") if isinstance(ergo_cfg, Mapping)
        else getattr(ergo_cfg, "coordinator", None)
    )
    ergo_section: dict[str, Any] = {"coordinator": None}
    if raw_ergo_coordinator is not None:
        ergo_section["coordinator"] = _normalize_binding(
            raw_ergo_coordinator, default_provenance="ergo.coordinator"
        )
    path = default_snapshot_path(project_root)
    snapshot = _with_digest(
        _snapshot_payload(
            {
                "project_root": str(path.parent.parent),
                "coordinator": coordinator,
                "ergo": ergo_section,
                "head": None,
            }
        )
    )
    return CapturedStartupBinding(snapshot=snapshot, resolved=resolved, path=path)


def serialize_startup_binding(snapshot: Mapping[str, Any]) -> str:
    verified = verify_startup_binding(snapshot)
    return _canonical(verified)


def parse_startup_binding(value: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return verify_startup_binding(value)
    if isinstance(value, Path):
        try:
            raw = value.read_text(encoding="utf-8")
        except OSError as exc:
            raise StartupBindingError(f"Cannot read startup binding snapshot {value}: {exc}") from exc
        return verify_startup_binding(json.loads(raw))
    text = str(value).strip()
    if not text:
        raise StartupBindingError("Empty startup binding reference")
    if text.startswith("{"):
        return verify_startup_binding(json.loads(text))
    path = Path(text).expanduser()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StartupBindingError(f"Cannot read startup binding snapshot {path}: {exc}") from exc
    return verify_startup_binding(json.loads(raw))


def load_startup_binding_from_env(env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    source = os.environ if env is None else env
    raw = source.get(STARTUP_BINDING_ENV)
    if raw is None or not str(raw).strip():
        return None
    try:
        return parse_startup_binding(raw)
    except Exception as exc:
        if isinstance(exc, StartupBindingError):
            raise
        raise StartupBindingError(f"Invalid {STARTUP_BINDING_ENV}: {exc}") from exc


def _write_locked(target: Path, snapshot: Mapping[str, Any]) -> Path:
    """Write a verified snapshot without taking a lock."""
    _ensure_parent(target)
    payload = serialize_startup_binding(snapshot) + "\n"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(os.fspath(tmp), flags, 0o600)
    try:
        try:
            os.chmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    return target


def _ensure_parent(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass


def write_startup_binding(
    path: str | Path,
    snapshot: Mapping[str, Any],
    *,
    lock_path: str | Path | None = None,
) -> Path:
    """Persist a verified snapshot privately, atomically, and under a lock."""
    target = Path(path)
    _ensure_parent(target)
    lock = Path(lock_path) if lock_path is not None else target.with_name(target.name + ".lock")
    with file_lock(lock):
        return _write_locked(target, snapshot)


def _read_locked(target: Path) -> dict[str, Any] | None:
    """Read and verify a snapshot without taking a lock; None on any failure."""
    try:
        raw = target.read_text(encoding="utf-8")
        document = json.loads(raw)
        if not isinstance(document, Mapping):
            return None
        return verify_startup_binding(document)
    except (OSError, ValueError, StartupBindingError):
        return None


def _bind_locked(
    target: Path,
    *,
    address: str,
    generation: str,
    core_id: str,
    core_name: str,
) -> dict[str, Any]:
    payload = parse_startup_binding(target)
    if not isinstance(address, str) or not address.strip():
        raise StartupBindingError("startup binding head requires a non-empty address")
    generation_text = str(generation) if generation is not None else ""
    if not generation_text.isdigit():
        raise StartupBindingError("startup binding head requires a digit-only generation")
    if not isinstance(core_id, str) or not core_id.strip() or not isinstance(core_name, str) or not core_name.strip():
        raise StartupBindingError("startup binding head requires non-empty core_id and core_name")
    requested = {
        "address": address,
        "generation": generation_text,
        "core_id": core_id,
        "core_name": core_name,
        "binding": _normalize_head_binding(payload["coordinator"]),
    }
    existing = payload.get("head")
    if existing is not None:
        if existing == requested:
            return payload
        raise StartupBindingError("startup binding is already bound to a different head")
    updated = _with_digest(
        {
            "schema_version": STARTUP_BINDING_SCHEMA_VERSION,
            "project_root": payload["project_root"],
            "coordinator": payload["coordinator"],
            "ergo": payload["ergo"],
            "head": requested,
        }
    )
    _write_locked(target, updated)
    return verify_startup_binding(updated)


def bind_startup_head(
    path: str | Path,
    *,
    address: str,
    generation: str,
    core_id: str,
    core_name: str,
) -> dict[str, Any]:
    target = Path(path)
    _ensure_parent(target)
    with file_lock(target.with_name(target.name + ".lock")):
        return _bind_locked(
            target,
            address=address,
            generation=generation,
            core_id=core_id,
            core_name=core_name,
        )


def _same_binding(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    a = _normalize_binding(left)
    b = _normalize_binding(right)
    return (a["harness"], a["model"], a["effort"]) == (
        b["harness"],
        b["model"],
        b["effort"],
    )


def resolve_delegated_coordinator(
    snapshot: Mapping[str, Any] | None,
    *,
    explicit: Mapping[str, Any] | Any | None = None,
    frozen: Mapping[str, Any] | Any | None = None,
) -> dict[str, Any] | None:
    """Resolve the delegated Ergo coordinator without re-resolving startup.

    Precedence: frozen Core enrollment (authoritative; conflicts fail closed) >
    explicit delegated coordinator > captured ``ergo.coordinator`` > None.
    The captured AiHead head tuple is only for the in-session head and is never
    used as a delegated coordinator fallback.
    """
    verified = verify_startup_binding(snapshot) if snapshot is not None else None
    frozen_binding = (
        _normalize_binding(frozen, default_provenance="frozen_enrollment")
        if frozen is not None else None
    )
    explicit_binding = (
        _normalize_binding(explicit, default_provenance="explicit_ergo_coordinator")
        if explicit is not None else None
    )
    startup_binding = (
        _normalize_binding(verified["coordinator"], default_provenance="startup_snapshot")
        if verified is not None else None
    )
    configured_ergo = (
        _normalize_binding(
            verified["ergo"]["coordinator"], default_provenance="ergo.coordinator"
        )
        if verified is not None and verified["ergo"].get("coordinator") is not None
        else None
    )
    if frozen_binding is not None:
        for label, candidate in (
            ("explicit coordinator", explicit_binding),
            ("startup ergo.coordinator", configured_ergo),
            ("startup snapshot coordinator", startup_binding),
        ):
            if candidate is not None and not _same_binding(candidate, frozen_binding):
                raise StartupBindingError(
                    f"{label} conflicts with the frozen Core enrollment binding"
                )
        return {**frozen_binding, "provenance": "frozen_enrollment"}
    if explicit_binding is not None:
        return {**explicit_binding, "provenance": "explicit_ergo_coordinator"}
    if configured_ergo is not None:
        return {**configured_ergo, "provenance": "ergo.coordinator"}
    return None


def propagate_role_bindings(
    snapshot: Mapping[str, Any] | None,
    role_bindings: Mapping[str, Any] | None,
    *,
    frozen_roles: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Preserve explicit/frozen role pins and inherit startup choice only for gaps.

    No value is re-resolved: explicit role pins keep their exact harness, model,
    and effort (including omitted effort), frozen role assignments stay
    authoritative, and only roles without either inherit the startup
    coordinator binding.
    """
    verified = verify_startup_binding(snapshot) if snapshot is not None else None
    startup = (
        _normalize_binding(verified["coordinator"], default_provenance="startup_snapshot")
        if verified is not None else None
    )
    roles = dict(role_bindings or {})
    frozen = dict(frozen_roles or {})
    result: dict[str, dict[str, Any]] = {}
    for role in sorted(set(roles) | set(frozen)):
        if role in frozen and frozen[role] is not None:
            binding = _normalize_binding(frozen[role], default_provenance="frozen_role_pin")
            binding["provenance"] = "frozen_role_pin"
            result[role] = binding
        elif roles.get(role) is not None:
            binding = _normalize_binding(roles[role], default_provenance="explicit_role_pin")
            binding["provenance"] = "explicit_role_pin"
            result[role] = binding
        elif startup is not None:
            binding = {**startup, "provenance": "inherited_from_startup_snapshot"}
            result[role] = binding
        else:
            continue
    return result


def write_default_startup_binding(
    project_root: str | Path, snapshot: Mapping[str, Any]
) -> Path:
    target = default_snapshot_path(project_root)
    new = verify_startup_binding(snapshot)
    if new["head"] is not None:
        raise StartupBindingError("phase-1 capture must carry head: null")
    root = str(target.parent.parent)
    if new["project_root"] != root:
        raise StartupBindingError("startup binding snapshot project_root does not match project root")
    _ensure_parent(target)
    with file_lock(target.with_name(target.name + ".lock")):
        existing = _read_locked(target)
        if (
            existing is not None
            and existing["head"] is not None
            and existing["project_root"] == new["project_root"]
            and existing["coordinator"] == new["coordinator"]
            and existing["ergo"] == new["ergo"]
        ):
            return target
        return _write_locked(target, new)
