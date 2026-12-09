"""Project allowlists for harness model pickers.

Missing config inherits unrestricted. A present harness key, including an empty
list, is an explicit allowlist for that mode and harness only. These helpers do
not probe the catalog and do not reject operator overrides.

Coder scopes are a separate optional table. A missing coder field, mode, or
harness key inherits ordinary automatic eligibility. ``[]`` is intentional zero
and never widens a role allowlist or a disabled harness.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple, Union

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from herdr_master.core.catalog import HarnessKind

__all__ = [
    "AvailableModels",
    "CoderScopes",
    "EffectiveCoderScope",
    "coder_model_ids",
    "copy_available",
    "enabled_model_ids",
    "filter_model_ids",
    "format_available_models_block",
    "is_all_enabled",
    "materialize_coder_toggle",
    "materialize_coder_toggle_all",
    "materialize_toggle",
    "materialize_toggle_all",
    "reset_coder_key",
    "resolve_effective_coder_scope",
]

_MODES = ("herdr", "native", "core")
_HARNESS_VALUES = {kind.value: kind.value for kind in HarnessKind}
_EMPTY_AUTOMATIC = (
    "Automatic coders: none. Planning can continue. "
    "Implementation blocks unless a pinned eligible worker exists."
)


class CoderScopes(BaseModel):
    """Mode-to-harness automatic coder lists.

    A missing mode map inherits. A present harness key, including ``[]``, is
    explicit for that mode and harness only.
    """

    model_config = ConfigDict(extra="forbid")

    herdr: Optional[Dict[str, List[str]]] = None
    native: Optional[Dict[str, List[str]]] = None
    core: Optional[Dict[str, List[str]]] = None

    @field_validator("herdr", "native", "core", mode="before")
    @classmethod
    def _validate_mode_map(cls, value: Any) -> Optional[Dict[str, List[str]]]:
        return _clean_coder_mode_map(value)


class AvailableModels(BaseModel):
    """Saved per-mode harness allowlists.

    ``None`` on either mode map means that mode was not saved. An absent harness
    key stays unrestricted. An empty list is an explicit empty allowlist.
    ``coders`` is optional and does not change role allowlists.
    """

    model_config = ConfigDict(extra="allow")

    herdr: Optional[Dict[str, List[str]]] = None
    native: Optional[Dict[str, List[str]]] = None
    core: Optional[Dict[str, List[str]]] = None
    coders: Optional[CoderScopes] = None

    @field_validator("herdr", "native", "core", mode="before")
    @classmethod
    def _validate_mode_map(cls, value: Any) -> Optional[Dict[str, List[str]]]:
        return _clean_mode_map(value)

    @model_validator(mode="after")
    def _collapse_empty_coders(self) -> "AvailableModels":
        self.coders = _collapse_coder_table(self.coders)
        return self


@dataclass(frozen=True)
class EffectiveCoderScope:
    """Automatic coder ids after base-source selection and allowlist intersection.

    ``ids is None`` inherits ordinary automatic eligibility. ``ids == ()`` is
    intentional zero. ``by_harness`` is the per-harness result; aggregate
    ``ids`` is None unless every in-scope harness is explicit. Disabled
    harnesses are empty and cannot be enabled by a coder id. Routability stays
    with the caller. ``blocks_implementation`` is for implementation routes
    only; planning-only callers must ignore it.

    ``base_mode`` is the role-allowlist table actually selected. Read that
    table with :func:`enabled_model_ids` or :func:`selected_base_allowlist`.
    Do not assume native or core always reads ``herdr``. A trusted pin is not
    applied here and must not be used to widen either result.
    """

    ids: Optional[Tuple[str, ...]]
    by_harness: Tuple[Tuple[str, Optional[Tuple[str, ...]]], ...]
    source_mode: str
    base_mode: str
    inherited: bool
    advisories: Tuple[str, ...]
    blocks_implementation: bool


def enabled_model_ids(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
) -> Optional[List[str]]:
    """Return the explicit allowlist, or None when that scope is unrestricted.

    ``None``, a missing mode map, and an absent harness key are inherit. A
    present key, including ``[]``, is returned as a copy.
    """
    mode_map = _mode_map(available, mode)
    if mode_map is None:
        return None
    key = _lookup_harness(harness)
    if key is None or key not in mode_map:
        return None
    return list(mode_map[key])


def coder_model_ids(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
) -> Optional[List[str]]:
    """Return the raw coder list, or None when that coder key is absent.

    Does not intersect the role allowlist and does not fill a default model.
    """
    mode_name = _optional_mode(mode)
    if available is None or available.coders is None or mode_name is None:
        return None
    mapping = getattr(available.coders, mode_name)
    if not mapping:
        return None
    key = _lookup_harness(harness)
    if key is None or key not in mapping:
        return None
    return list(mapping[key])


def filter_model_ids(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    discovered: List[str],
    *,
    current: Optional[str] = None,
) -> List[str]:
    """Intersect a discovered pool with the allowlist.

    Unrestricted scopes return ``discovered`` unchanged, including its identity,
    and do not append ``current``. A restricted scope keeps discovered order,
    drops ids that are not allowlisted, then appends a non-empty ``current``
    when it is missing from that result.
    """
    allowlist = enabled_model_ids(available, mode, harness)
    if allowlist is None:
        return discovered
    allowed = set(allowlist)
    filtered = [model_id for model_id in discovered if model_id in allowed]
    if _nonempty_current(current):
        curr = current.strip()
        if curr not in filtered and current not in filtered:
            filtered.append(current)
    return filtered


def is_all_enabled(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    discovered: List[str],
) -> bool:
    """Return whether all discovered models are allowlisted.

    An unrestricted scope (missing mode or harness key) returns True.
    An explicit empty list returns False.
    Otherwise, returns True if discovered is a subset of the allowlist.
    """
    allowlist = enabled_model_ids(available, mode, harness)
    if allowlist is None:
        return True
    if not allowlist:
        return False
    return set(discovered).issubset(set(allowlist))


def materialize_toggle(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    model_id: str,
    enabled: bool,
    discovered: List[str],
) -> AvailableModels:
    """Copy-on-first-touch toggle. Does not probe the catalog.

    The first touch of a harness with no saved key copies that mode's discovered
    ids for that harness only, then applies the toggle. Other harnesses, modes,
    and coder keys stay as they were.
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    mode_name = _require_mode(mode)
    harness_key = _require_harness_key(harness)
    cleaned_id = _clean_model_id(model_id)

    maps, extras, coders = _clone_state(available)
    target = maps[mode_name]
    if target is None:
        target = {}
    if harness_key not in target:
        ids = []
        for item in discovered:
            cid = _clean_model_id(item)
            if cid not in ids:
                ids.append(cid)
    else:
        ids = list(target[harness_key])
    if enabled:
        if cleaned_id not in ids:
            ids.append(cleaned_id)
    else:
        ids = [item for item in ids if item != cleaned_id]
    target[harness_key] = ids
    maps[mode_name] = target
    return _rebuild(maps, extras, coders)


def materialize_toggle_all(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    enabled: bool,
    discovered: List[str],
) -> AvailableModels:
    """Materialize an all-enabled or all-disabled allowlist for a harness.

    Toggling to True sets target[harness_key] to all cleaned, deduplicated
    discovered ids. Toggling to False sets target[harness_key] to an explicit
    empty list []. Untouched harnesses, modes, and coder keys remain unaffected.
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    mode_name = _require_mode(mode)
    harness_key = _require_harness_key(harness)

    maps, extras, coders = _clone_state(available)
    target = maps[mode_name]
    if target is None:
        target = {}

    if enabled:
        cleaned: List[str] = []
        for item in discovered:
            cid = _clean_model_id(item)
            if cid not in cleaned:
                cleaned.append(cid)
        target[harness_key] = cleaned
    else:
        target[harness_key] = []

    maps[mode_name] = target
    return _rebuild(maps, extras, coders)


def materialize_coder_toggle(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    model_id: str,
    enabled: bool,
    discovered: List[str],
) -> AvailableModels:
    """Copy-on-first-touch toggle for one coder key.

    Does not change role allowlists or sibling coder keys. When a coder key is
    absent (inheriting), toggling a model ON starts an explicit list containing
    only that model; toggling a model OFF copies ``discovered`` minus that
    model.
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    mode_name = _require_mode(mode)
    harness_key = _require_harness_key(harness)
    cleaned_id = _clean_model_id(model_id)
    maps, extras, coders = _clone_state(available)
    table = _coder_table(coders)
    target = table[mode_name]
    if target is None:
        target = {}
    if harness_key not in target:
        if enabled:
            ids: List[str] = []
        else:
            ids = []
            for item in discovered:
                cid = _clean_model_id(item)
                if cid not in ids:
                    ids.append(cid)
    else:
        ids = list(target[harness_key])
    if enabled:
        if cleaned_id not in ids:
            ids.append(cleaned_id)
    else:
        ids = [item for item in ids if item != cleaned_id]
    target[harness_key] = ids
    table[mode_name] = target
    return _rebuild(maps, extras, _coder_scopes_from_table(table))


def materialize_coder_toggle_all(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
    enabled: bool,
    discovered: List[str],
) -> AvailableModels:
    """Write an explicit coder list. True is the discovered set; False is ``[]``.

    Selecting all does not delete the key. Inherit remains the absent key.
    Role allowlists and sibling coder keys are unchanged.
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    mode_name = _require_mode(mode)
    harness_key = _require_harness_key(harness)
    maps, extras, coders = _clone_state(available)
    table = _coder_table(coders)
    target = table[mode_name]
    if target is None:
        target = {}
    if enabled:
        cleaned: List[str] = []
        for item in discovered:
            cid = _clean_model_id(item)
            if cid not in cleaned:
                cleaned.append(cid)
        target[harness_key] = cleaned
    else:
        target[harness_key] = []
    table[mode_name] = target
    return _rebuild(maps, extras, _coder_scopes_from_table(table))


def reset_coder_key(
    available: Optional[AvailableModels],
    mode: str,
    harness: Union[HarnessKind, str],
) -> Optional[AvailableModels]:
    """Delete one coder key so that harness inherits again.

    An already absent key is left unchanged, including ``available is None``.
    Role allowlists and sibling coder keys are not touched. The last coder key
    drops ``coders`` entirely.
    """
    mode_name = _require_mode(mode)
    harness_key = _require_harness_key(harness)
    if coder_model_ids(available, mode_name, harness_key) is None:
        return available
    maps, extras, coders = _clone_state(available)
    table = _coder_table(coders)
    target = dict(table[mode_name] or {})
    target.pop(harness_key, None)
    table[mode_name] = target or None
    return _rebuild(maps, extras, _coder_scopes_from_table(table))


def copy_available(available: Optional[AvailableModels]) -> AvailableModels:
    """Deep-copy a table so an inherited object is not mutated in place."""
    maps, extras, coders = _clone_state(available)
    return _rebuild(maps, extras, coders)


def resolve_effective_coder_scope(
    available: Optional[AvailableModels],
    *,
    mode: str,
    harness: Optional[Union[HarnessKind, str]] = None,
    agy_mode: str = "subagents",
    native_harness: Optional[Union[HarnessKind, str]] = None,
    disabled_harnesses: Optional[Collection[Union[HarnessKind, str]]] = None,
    harnesses: Optional[Sequence[Union[HarnessKind, str]]] = None,
) -> EffectiveCoderScope:
    """Resolve automatic coder eligibility without widening the base scope.

    Native non-agy prefers an explicit native coder key, including ``[]``.
    Otherwise it uses the coder key of the base scope actually selected, and
    does not read Herdr coder keys when the native role key is explicit. Core
    uses the same explicit-table rule: an explicit ``core`` table does not leak
    Herdr coder keys. Agy swarm reads ``herdr.agy``. Agy subagents read
    ``native.agy`` and do not fall back. Ergo and Core aggregate the selected
    base harnesses when ``harness`` is omitted.
    """
    requested = _require_mode(mode)
    disabled = _disabled_keys(disabled_harnesses)
    if requested == "native":
        host = _native_host(harness, native_harness)
        return _resolve_native(available, host, agy_mode, disabled)
    base_mode, base_explicit = _role_base(available, requested)
    selected = _selected_harnesses(
        available,
        requested=requested,
        base_mode=base_mode,
        base_explicit=base_explicit,
        harness=harness,
        harnesses=harnesses,
    )
    return _resolve_many(
        available,
        requested=requested,
        base_mode=base_mode,
        base_explicit=base_explicit,
        harnesses=selected,
        disabled=disabled,
    )


def selected_base_allowlist(
    available: Optional[AvailableModels],
    *,
    mode: str,
    harness: Union[HarnessKind, str],
    agy_mode: str = "subagents",
    native_harness: Optional[Union[HarnessKind, str]] = None,
) -> tuple[str, Optional[List[str]]]:
    """Return ``(base_mode, allowlist)`` for the scope actually selected.

    ``None`` means that harness has no explicit base allowlist. ``[]`` is an
    explicit empty allowlist. This does not intersect coder ids and does not
    apply a trusted-pin exception. Pair it with :func:`resolve_effective_coder_scope`
    using the same mode, harness, ``agy_mode``, and ``native_harness``.
    """
    scope = resolve_effective_coder_scope(
        available,
        mode=mode,
        harness=harness,
        agy_mode=agy_mode,
        native_harness=native_harness,
    )
    host = scope.by_harness[0][0] if scope.by_harness else _require_harness_key(harness)
    return scope.base_mode, enabled_model_ids(available, scope.base_mode, host)


def format_available_models_block(available: Optional[AvailableModels]) -> str:
    """Render saved allowlists without probing.

    ``available is None`` is ``unrestricted (no allowlist saved)``. Otherwise
    only saved harness keys are listed, in mode order then ``HarnessKind``
    order. An explicit empty list is ``(empty)``. Absent keys are omitted.
    Explicit coder keys are listed as ``coders.<mode>.<harness>``.
    """
    if available is None:
        return "unrestricted (no allowlist saved)"
    lines: List[str] = []
    for mode in _MODES:
        mode_map = getattr(available, mode)
        if not mode_map:
            continue
        pending = {str(key): list(ids) for key, ids in mode_map.items()}
        for key in _ordered_harness_keys(pending):
            ids = pending[key]
            rendered = ", ".join(ids) if ids else "(empty)"
            lines.append(f"{mode}.{key}: {rendered}")
    if available.coders is not None:
        for mode in _MODES:
            mapping = getattr(available.coders, mode)
            if not mapping:
                continue
            pending = {str(key): list(ids) for key, ids in mapping.items()}
            for key in _ordered_harness_keys(pending):
                ids = pending[key]
                rendered = ", ".join(ids) if ids else "(empty)"
                lines.append(f"coders.{mode}.{key}: {rendered}")
    return "\n".join(lines)


def _known_harnesses() -> str:
    return ", ".join(kind.value for kind in HarnessKind)


def _require_mode(mode: Any) -> str:
    if not isinstance(mode, str):
        raise ValueError(f"Unknown mode {mode!r}. Expected 'herdr', 'native', or 'core'.")
    name = mode.strip().lower()
    if name not in _MODES:
        raise ValueError(f"Unknown mode {mode!r}. Expected 'herdr', 'native', or 'core'.")
    return name


def _optional_mode(mode: Any) -> Optional[str]:
    if not isinstance(mode, str):
        return None
    name = mode.strip().lower()
    if name not in _MODES:
        return None
    return name


def _lookup_harness(harness: Any) -> Optional[str]:
    try:
        return _require_harness_key(harness)
    except ValueError:
        return None


def _require_harness_key(value: Any) -> str:
    if isinstance(value, HarnessKind):
        return value.value
    if isinstance(value, str):
        key = value.strip()
        if key in _HARNESS_VALUES:
            return key
    raise ValueError(f"Unknown harness key {value!r}. Expected one of: {_known_harnesses()}.")


def _clean_model_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Model id must be a non-empty string, got {type(value).__name__}.")
    model_id = value.strip()
    if not model_id:
        raise ValueError("Model id must not be blank.")
    return model_id


def _clean_mode_map(value: Any) -> Optional[Dict[str, List[str]]]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("allowlist mode map must be a table of harness keys to model id lists")
    cleaned: Dict[str, List[str]] = {}
    for key, ids in value.items():
        harness = _require_harness_key(key)
        if not isinstance(ids, list):
            raise ValueError(f"Allowlist for harness {harness!r} must be a list of model ids.")
        cleaned[harness] = [_clean_model_id(item) for item in ids]
    return cleaned


def _clean_coder_mode_map(value: Any) -> Optional[Dict[str, List[str]]]:
    cleaned = _clean_mode_map(value)
    if not cleaned:
        return None
    return cleaned


def _mode_map(
    available: Optional[AvailableModels],
    mode: str,
) -> Optional[Dict[str, List[str]]]:
    if available is None or not isinstance(mode, str):
        return None
    name = mode.strip().lower()
    if name not in _MODES:
        return None
    return getattr(available, name)


def _nonempty_current(current: Optional[str]) -> bool:
    return isinstance(current, str) and bool(current.strip())


def _copy_mode_map(
    mode_map: Optional[Dict[str, List[str]]],
) -> Optional[Dict[str, List[str]]]:
    if mode_map is None:
        return None
    return {str(key): list(ids) for key, ids in mode_map.items()}


def _clone_state(
    available: Optional[AvailableModels],
) -> tuple[
    Dict[str, Optional[Dict[str, List[str]]]],
    Dict[str, Any],
    Optional[CoderScopes],
]:
    if available is None:
        return {mode: None for mode in _MODES}, {}, None
    return (
        {mode: _copy_mode_map(getattr(available, mode)) for mode in _MODES},
        dict(available.model_extra or {}),
        _copy_coders(available.coders),
    )


def _copy_coders(coders: Optional[CoderScopes]) -> Optional[CoderScopes]:
    if coders is None:
        return None
    return CoderScopes(
        herdr=_copy_mode_map(coders.herdr),
        native=_copy_mode_map(coders.native),
        core=_copy_mode_map(coders.core),
    )


def _collapse_coder_table(coders: Optional[CoderScopes]) -> Optional[CoderScopes]:
    if coders is None:
        return None
    if all(getattr(coders, mode) is None for mode in _MODES):
        return None
    return coders


def _coder_table(
    coders: Optional[CoderScopes],
) -> Dict[str, Optional[Dict[str, List[str]]]]:
    copied = _copy_coders(coders)
    return {mode: _copy_mode_map(getattr(copied, mode) if copied else None) for mode in _MODES}


def _coder_scopes_from_table(
    table: Dict[str, Optional[Dict[str, List[str]]]],
) -> Optional[CoderScopes]:
    return _collapse_coder_table(CoderScopes(**table))


def _rebuild(
    maps: Dict[str, Optional[Dict[str, List[str]]]],
    extras: Dict[str, Any],
    coders: Optional[CoderScopes],
) -> AvailableModels:
    payload = dict(extras)
    payload.pop("coders", None)
    return AvailableModels(**maps, coders=_collapse_coder_table(coders), **payload)


def _ordered_harness_keys(pending: Dict[str, List[str]]) -> List[str]:
    ordered = [kind.value for kind in HarnessKind if kind.value in pending]
    ordered.extend(key for key in pending if key not in ordered)
    return ordered


def _disabled_keys(
    disabled: Optional[Collection[Union[HarnessKind, str]]],
) -> set[str]:
    keys: set[str] = set()
    for item in disabled or ():
        key = _lookup_harness(item)
        if key is not None:
            keys.add(key)
    return keys


def _native_host(
    harness: Optional[Union[HarnessKind, str]],
    native_harness: Optional[Union[HarnessKind, str]],
) -> str:
    chosen = native_harness if native_harness is not None else harness
    if chosen is None:
        raise ValueError("native coder scope requires harness or native_harness")
    return _require_harness_key(chosen)


def _role_base(
    available: Optional[AvailableModels],
    requested: str,
) -> tuple[str, bool]:
    if requested == "core" and available is not None and available.core is not None:
        return "core", True
    if requested == "core":
        return "herdr", False
    return requested, True


def _selected_harnesses(
    available: Optional[AvailableModels],
    *,
    requested: str,
    base_mode: str,
    base_explicit: bool,
    harness: Optional[Union[HarnessKind, str]],
    harnesses: Optional[Sequence[Union[HarnessKind, str]]],
) -> List[str]:
    if harness is not None:
        return [_require_harness_key(harness)]
    if harnesses is not None:
        return [_require_harness_key(item) for item in harnesses]
    keys: List[str] = []
    base_map = (
        _mode_map(available, base_mode)
        if base_explicit or base_mode == requested
        else _mode_map(available, base_mode)
    )
    if base_map:
        keys.extend(_ordered_harness_keys({key: [] for key in base_map}))
    if not keys and not base_explicit:
        coder_map = None
        if available is not None and available.coders is not None:
            coder_map = getattr(available.coders, base_mode)
        if coder_map:
            keys.extend(_ordered_harness_keys({key: [] for key in coder_map}))
    return keys


def _resolve_native(
    available: Optional[AvailableModels],
    host: str,
    agy_mode: str,
    disabled: set[str],
) -> EffectiveCoderScope:
    swarm = host == "agy" and str(agy_mode).strip().lower() == "swarm"
    if swarm:
        return _resolve_many(
            available,
            requested="herdr",
            base_mode="herdr",
            base_explicit=True,
            harnesses=[host],
            disabled=disabled,
        )
    native_allow = enabled_model_ids(available, "native", host)
    if host == "agy" or native_allow is not None:
        return _resolve_many(
            available,
            requested="native",
            base_mode="native",
            base_explicit=True,
            harnesses=[host],
            disabled=disabled,
        )
    return _resolve_many(
        available,
        requested="native",
        base_mode="herdr",
        base_explicit=False,
        harnesses=[host],
        disabled=disabled,
    )


def _resolve_many(
    available: Optional[AvailableModels],
    *,
    requested: str,
    base_mode: str,
    base_explicit: bool,
    harnesses: Sequence[str],
    disabled: set[str],
) -> EffectiveCoderScope:
    rows: List[Tuple[str, Optional[Tuple[str, ...]]]] = []
    advisories: List[str] = []
    inherited_flags: List[bool] = []
    source_modes: List[str] = []
    for harness in harnesses:
        ids, source_mode, inherited, notes = _resolve_one(
            available,
            requested=requested,
            base_mode=base_mode,
            base_explicit=base_explicit,
            harness=harness,
            disabled=disabled,
        )
        rows.append((harness, ids))
        inherited_flags.append(inherited)
        source_modes.append(source_mode)
        advisories.extend(notes)
    concrete = [ids for _harness, ids in rows if ids is not None]
    if not rows:
        aggregate: Optional[Tuple[str, ...]] = None
        inherited = True
        blocks = False
    elif any(ids is None for _harness, ids in rows):
        aggregate = None
        inherited = True
        blocks = False
    else:
        merged: List[str] = []
        for ids in concrete:
            for model_id in ids:
                if model_id not in merged:
                    merged.append(model_id)
        aggregate = tuple(merged)
        inherited = False
        blocks = all(len(ids) == 0 for ids in concrete)
    if blocks:
        advisories.append(_EMPTY_AUTOMATIC)
    source_mode = source_modes[0] if len(set(source_modes)) == 1 and source_modes else requested
    return EffectiveCoderScope(
        ids=aggregate,
        by_harness=tuple(rows),
        source_mode=source_mode,
        base_mode=base_mode,
        inherited=inherited if rows else True,
        advisories=tuple(dict.fromkeys(advisories)),
        blocks_implementation=blocks,
    )


def _resolve_one(
    available: Optional[AvailableModels],
    *,
    requested: str,
    base_mode: str,
    base_explicit: bool,
    harness: str,
    disabled: set[str],
) -> tuple[Optional[Tuple[str, ...]], str, bool, List[str]]:
    notes: List[str] = []
    if harness in disabled:
        notes.append(f"Harness {harness} is disabled; coder ids cannot enable it.")
        return (), requested, False, notes
    selected, source_mode, inherited = _select_coder_ids(
        available,
        requested=requested,
        base_mode=base_mode,
        base_explicit=base_explicit,
        harness=harness,
    )
    if selected is None:
        return None, source_mode, True, notes
    allow = enabled_model_ids(available, base_mode, harness)
    if allow is None:
        return tuple(selected), source_mode, False, notes
    allowed = set(allow)
    kept = tuple(model_id for model_id in selected if model_id in allowed)
    dropped = len(selected) - len(kept)
    if dropped:
        notes.append(
            f"{dropped} coder id(s) for {source_mode}.{harness} are outside "
            "the base allowlist and were not enabled."
        )
    return kept, source_mode, inherited, notes


def _select_coder_ids(
    available: Optional[AvailableModels],
    *,
    requested: str,
    base_mode: str,
    base_explicit: bool,
    harness: str,
) -> tuple[Optional[List[str]], str, bool]:
    explicit = coder_model_ids(available, requested, harness)
    if explicit is not None:
        return explicit, requested, False
    if base_explicit or requested == base_mode:
        return None, requested, True
    fallback = coder_model_ids(available, base_mode, harness)
    if fallback is None:
        return None, base_mode, True
    return fallback, base_mode, False
