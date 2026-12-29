"""Import-cycle-safe harness catalog and the sole product default squad.

This module must not import Pydantic or ``herdr_master.core.models``. Domain
models re-export :class:`HarnessKind` from here. There is one product squad and
no per-host or native default squad.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal

SCHEMA_VERSION = 1
CANONICAL_SKILLS = ("council", "ergo", "orchestration", "aihead", "expertcreator", "crons")
LaunchMode = Literal["herdr", "native", "core"]
PromptDelivery = Literal["positional_sep", "flag", "query_file"]

_EFFORT_ALIASES = {"xhigh": "max"}
_VALID_EFFORTS = ("low", "medium", "high", "max")
_EFFORT_PHRASES = {
    "low": "think",
    "medium": "think hard",
    "high": "think harder",
    "max": "ultrathink",
}
_AGY_TIERS = ("flash_lite", "flash", "pro")
_AGY_TIER_ALIASES = {"flash-lite": "flash_lite"}
_FLASH_BASE = "gemini-3.8-flash"
_FLASH_BY_EFFORT = {
    "low": "gemini-3.8-flash-low",
    "medium": "gemini-3.8-flash-medium",
    "high": "gemini-3.8-flash-high",
}
_EFFORT_BY_FLASH = {slug: effort for effort, slug in _FLASH_BY_EFFORT.items()}
_ROLES = ("scout", "architect", "coder", "reviewer", "master", "watcher")
_ROLE_ALIASES = {"worker": "coder", "coders": "coder"}


class CatalogError(ValueError):
    """Actionable catalog, routing, or resolution error."""


class HarnessKind(str, Enum):
    """Supported agent harness kinds. Iteration order is part of the UI contract."""

    AGY = "agy"
    PI = "pi"
    CLAUDE = "claude"
    OPENCODE = "opencode"
    CODEX = "codex"
    GEMINI = "gemini"
    HERMES = "hermes"
    KILO = "kilo"


@dataclass(frozen=True)
class InstallTarget:
    """Skill or command install destination. Paths use ``{home}`` and ``{skill}``."""

    harness: str
    kind: str
    path_template: str
    description: str
    windows_path_template: str | None = None

    def resolve_path(self, *, home: str, skill: str, target_os: str = "linux") -> str:
        """Resolve this target path for a Unix or Windows host."""
        return resolve_install_target_path(self, home=home, skill=skill, target_os=target_os)


def resolve_install_target_path(
    target: InstallTarget,
    *,
    home: str,
    skill: str,
    target_os: str = "linux",
) -> str:
    """Resolve an :class:`InstallTarget` path with PurePosixPath or PureWindowsPath."""
    is_windows = str(target_os).strip().lower() in {"windows", "win32", "nt"}
    template = (
        target.windows_path_template
        if is_windows and target.windows_path_template
        else target.path_template
    )
    rel = template.format(home="", skill=skill).lstrip("/\\")
    parts = [part for part in re.split(r"[/\\]+", rel) if part]
    if not parts or ".." in parts:
        raise CatalogError(f"Invalid skill install target template: {template!r}")
    if is_windows:
        if not home or not PureWindowsPath(home).is_absolute():
            raise CatalogError(f"Invalid Windows home directory: {home!r}")
        return str(PureWindowsPath(home, *parts))
    if not home or not PurePosixPath(home).is_absolute():
        raise CatalogError(f"Invalid Unix home directory: {home!r}")
    return str(PurePosixPath(home, *parts))


@dataclass(frozen=True)
class NativeAdapter:
    """Descriptor for a host that can spawn native subagents. Not a default squad."""

    tool: str
    prompt_param: str
    setup: tuple[str, ...]
    model_param: str
    role_param: str
    accepted_models: tuple[str, ...] | None
    effort_encoding: str
    reviewer_read_only: bool
    watcher_tool: str
    watcher_setup: tuple[str, ...]
    role_agents: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class CorePolicy:
    """How a harness is launched in Herdr Core mode. Ordinary launches omit bypass flags."""

    prompt_delivery: PromptDelivery
    prompt_flag: str | None
    prompt_separator: str
    effort_flag: str | None
    effort_config_key: str | None
    prompt_effort: bool
    interactive: bool
    head_supported: bool
    worker_supported: bool
    prompt_visibility: str
    route_verified: bool = False


@dataclass(frozen=True)
class HarnessSpec:
    """One harness identity. ``default_model`` is always None; the product squad is separate."""

    kind: str
    label: str
    summary: str
    supports_native: bool
    supports_core: bool
    default_model: str | None
    native: NativeAdapter | None
    core: CorePolicy | None
    install_targets: tuple[InstallTarget, ...]


def _install(
    harness: str,
    kind: str,
    path_template: str,
    description: str,
    *,
    windows_path_template: str | None = None,
) -> InstallTarget:
    return InstallTarget(
        harness=harness,
        kind=kind,
        path_template=path_template,
        description=description,
        windows_path_template=windows_path_template,
    )


def _core(
    *,
    prompt_delivery: PromptDelivery,
    prompt_flag: str | None = None,
    prompt_separator: str = "--",
    effort_flag: str | None = None,
    effort_config_key: str | None = None,
    prompt_effort: bool = False,
    interactive: bool = True,
    head_supported: bool = True,
    worker_supported: bool = True,
    prompt_visibility: str = "argv",
    route_verified: bool = False,
) -> CorePolicy:
    return CorePolicy(
        prompt_delivery=prompt_delivery,
        prompt_flag=prompt_flag,
        prompt_separator=prompt_separator,
        effort_flag=effort_flag,
        effort_config_key=effort_config_key,
        prompt_effort=prompt_effort,
        interactive=interactive,
        head_supported=head_supported,
        worker_supported=worker_supported,
        prompt_visibility=prompt_visibility,
        route_verified=route_verified,
    )


def _build_specs() -> dict[str, HarnessSpec]:
    agy_native = NativeAdapter(
        tool="invoke_subagent",
        prompt_param="Prompt",
        setup=("define_subagent", "EnableSubagentTools=false"),
        model_param="Model",
        role_param="Role",
        accepted_models=_AGY_TIERS,
        effort_encoding="prompt_prefix",
        reviewer_read_only=True,
        watcher_tool="invoke_subagent",
        watcher_setup=(
            "define_subagent herdr-watcher with EnableSubagentTools=false",
            "Model is flash_lite or flash (tier ID, not an exact CLI slug)",
            "or run_command herdr agent wait with WaitMsBeforeAsync=500",
            "Watcher must not send input or start a coordinator",
        ),
        role_agents=(
            ("scout", "ergo-scout"),
            ("architect", "ergo-architect"),
            ("coder", "ergo-worker"),
            ("reviewer", "ergo-reviewer"),
            ("watcher", "herdr-watcher"),
        ),
    )
    pi_native = NativeAdapter(
        tool="subagent",
        prompt_param="task",
        setup=(
            "subagents_enable if the harness is not already configured",
            "subagent tool",
        ),
        model_param="model",
        role_param="agent",
        accepted_models=None,
        effort_encoding="model_suffix",
        reviewer_read_only=True,
        watcher_tool="subagent",
        watcher_setup=(
            "subagent with a read-only agent and async true",
            "run herdr agent wait; do not send input",
        ),
        role_agents=(
            ("scout", "scout"),
            ("architect", "delegate"),
            ("coder", "worker"),
            ("reviewer", "reviewer"),
            ("watcher", "reviewer"),
        ),
    )
    claude_native = NativeAdapter(
        tool="Agent",
        prompt_param="prompt",
        setup=("Agent tool",),
        model_param="model",
        role_param="subagent_type",
        accepted_models=None,
        effort_encoding="prompt_prefix",
        reviewer_read_only=True,
        watcher_tool="Agent",
        watcher_setup=(
            "Agent subagent_type general-purpose, run_in_background true",
            "or Bash run_in_background herdr agent wait",
            "Do not invent a model; the binding supplies it",
        ),
        role_agents=(),
    )
    opencode_native = NativeAdapter(
        tool="subagent",
        prompt_param="prompt",
        setup=("opencode models", "smoke-test selected model IDs before a run"),
        model_param="model",
        role_param="description",
        accepted_models=None,
        effort_encoding="prompt_prefix",
        reviewer_read_only=True,
        watcher_tool="subagent",
        watcher_setup=(
            "subagent agent general, background true",
            "run herdr agent wait; do not send input",
        ),
        role_agents=(),
    )
    specs = (
        HarnessSpec(
            kind="agy",
            label="Antigravity",
            summary="Antigravity CLI. Core uses exact model slugs; native uses tier IDs only.",
            supports_native=True,
            supports_core=True,
            default_model=None,
            native=agy_native,
            core=_core(
                prompt_delivery="flag",
                prompt_flag="--prompt-interactive",
                prompt_separator="--prompt-interactive",
                effort_flag="--effort",
                prompt_effort=False,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "agy",
                    "skill",
                    "{home}/.gemini/antigravity-cli/skills/{skill}/SKILL.md",
                    "Antigravity skill",
                ),
            ),
        ),
        HarnessSpec(
            kind="pi",
            label="Pi",
            summary=(
                "Pi CLI. Provider and model are split on the first slash; LiteLLM proxy "
                "aliases are accepted via CLI --thinking. certifies_bound denotes the "
                "chosen Pi CLI --thinking routing policy, NOT proof of proxy-side effort "
                "behavior; proxy-side behavior is unverified."
            ),
            supports_native=True,
            supports_core=True,
            default_model=None,
            native=pi_native,
            core=_core(
                prompt_delivery="positional_sep",
                prompt_flag=None,
                prompt_separator="--",
                effort_flag="--thinking",
                prompt_effort=False,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "pi",
                    "command",
                    "{home}/.pi/agent/skills/{skill}/SKILL.md",
                    "Pi command",
                ),
            ),
        ),
        HarnessSpec(
            kind="claude",
            label="Claude Code",
            summary="Claude Code CLI. Effort is a prompt phrase, not a CLI flag.",
            supports_native=True,
            supports_core=True,
            default_model=None,
            native=claude_native,
            core=_core(
                prompt_delivery="positional_sep",
                prompt_flag=None,
                prompt_separator="--",
                effort_flag=None,
                prompt_effort=True,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "claude",
                    "command",
                    "{home}/.claude/commands/{skill}.md",
                    "Claude Code command",
                ),
            ),
        ),
        HarnessSpec(
            kind="opencode",
            label="OpenCode",
            summary="OpenCode CLI. Effort is a prompt phrase, not a CLI flag.",
            supports_native=True,
            supports_core=True,
            default_model=None,
            native=opencode_native,
            core=_core(
                prompt_delivery="flag",
                prompt_flag="--prompt",
                prompt_separator="--prompt",
                effort_flag=None,
                prompt_effort=True,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "opencode",
                    "skill",
                    "{home}/.config/opencode/skills/{skill}/SKILL.md",
                    "OpenCode skill",
                ),
                _install(
                    "opencode",
                    "command",
                    "{home}/.config/opencode/commands/{skill}.md",
                    "OpenCode command",
                ),
            ),
        ),
        HarnessSpec(
            kind="hermes",
            label="Hermes",
            summary="Hermes interactive CLI. Provider/model split; effort uses --reasoning.",
            supports_native=False,
            supports_core=True,
            default_model=None,
            native=None,
            core=_core(
                prompt_delivery="query_file",
                prompt_flag="--query-file",
                prompt_separator="--query-file",
                effort_flag="--reasoning",
                prompt_effort=False,
                prompt_visibility="query_file",
            ),
            install_targets=(
                _install(
                    "hermes",
                    "skill",
                    "{home}/.hermes/skills/{skill}/SKILL.md",
                    "Hermes skill",
                ),
            ),
        ),
        HarnessSpec(
            kind="codex",
            label="Codex",
            summary=(
                "Core explicit-model passthrough; effort uses Codex config. "
                "No native adapter or default."
            ),
            supports_native=False,
            supports_core=True,
            default_model=None,
            native=None,
            core=_core(
                prompt_delivery="positional_sep",
                prompt_flag=None,
                prompt_separator="--",
                effort_flag="-c",
                effort_config_key="model_reasoning_effort",
                prompt_effort=False,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "codex",
                    "skill",
                    "{home}/.agents/skills/{skill}/SKILL.md",
                    "Codex skill",
                ),
            ),
        ),
        HarnessSpec(
            kind="gemini",
            label="Gemini",
            summary=(
                "Core explicit-model passthrough. No native adapter, install target, or default."
            ),
            supports_native=False,
            supports_core=True,
            default_model=None,
            native=None,
            core=_core(
                prompt_delivery="flag",
                prompt_flag="--prompt-interactive",
                prompt_separator="--prompt-interactive",
                effort_flag=None,
                prompt_effort=False,
                prompt_visibility="argv",
            ),
            install_targets=(),
        ),
        HarnessSpec(
            kind="kilo",
            label="Kilo",
            summary="Kilo CLI. Effort is a prompt phrase, not a CLI flag.",
            supports_native=False,
            supports_core=True,
            default_model=None,
            native=None,
            core=_core(
                prompt_delivery="positional_sep",
                prompt_flag=None,
                prompt_separator="--",
                effort_flag=None,
                prompt_effort=True,
                prompt_visibility="argv",
            ),
            install_targets=(
                _install(
                    "kilo",
                    "skill",
                    "{home}/.config/kilo/skills/{skill}/SKILL.md",
                    "Kilo skill",
                ),
            ),
        ),
    )
    return {spec.kind: spec for spec in specs}


_SPECS = _build_specs()


def _kind_key(kind: str) -> str:
    value = getattr(kind, "value", kind)
    return str(value).strip().lower()


def validate_mode(mode: str) -> str:
    """Return a normalized launch mode or raise."""
    key = str(mode).strip().lower()
    if key not in {"herdr", "native", "core"}:
        raise CatalogError(f"Unknown mode '{mode}'. Expected herdr, native, or core.")
    return key


def get_harness(kind: str) -> HarnessSpec:
    """Return one harness identity. Unknown kinds raise; there is no silent fallback."""
    key = _kind_key(kind)
    spec = _SPECS.get(key)
    if spec is None:
        valid = ", ".join(member.value for member in HarnessKind)
        raise CatalogError(f"Unknown harness '{kind}'. Expected one of: {valid}.")
    return spec


def supported_harnesses(*, mode: str) -> list[str]:
    """Harnesses that can launch in the requested mode. Derived from identities."""
    mode_key = validate_mode(mode)
    specs = [get_harness(member) for member in HarnessKind]
    if mode_key == "native":
        return [spec.kind for spec in specs if spec.supports_native]
    return [spec.kind for spec in specs if spec.supports_core]


def normalize_role(role: str) -> str:
    """Normalize a pipeline role name. ``worker`` is an alias of ``coder``."""
    key = role.strip().lower()
    key = _ROLE_ALIASES.get(key, key)
    if key not in _ROLES:
        known = ", ".join(_ROLES)
        raise CatalogError(f"Unknown role '{role}'. Expected one of: {known}.")
    return key


def normalize_effort(effort: str | None) -> str | None:
    """Normalize effort. ``xhigh`` aliases to ``max``. Empty becomes None."""
    if effort is None:
        return None
    text = str(effort).strip().lower()
    if not text:
        return None
    text = _EFFORT_ALIASES.get(text, text)
    if text not in _VALID_EFFORTS:
        raise CatalogError(
            f"Unsupported effort '{effort}'. Expected low, medium, high, or max "
            "(xhigh aliases to max)."
        )
    return text


def effort_phrase(effort: str | None) -> str | None:
    """Map effort to the canonical prompt phrase, or None when effort is unset."""
    normalized = normalize_effort(effort)
    if normalized is None:
        return None
    return _EFFORT_PHRASES[normalized]


def default_squad_data() -> dict[str, Any]:
    """Return a fresh copy of the sole product default squad.

    Workers deliberately omit effort so the Architect can choose it per task.
    """
    return {
        "scout": {
            "kind": "agy",
            "model": "gemini-3.8-flash-medium",
            "effort": "medium",
            "label": "scout",
            "description": "Product Scout — agy gemini-3.8-flash-medium at effort medium",
            "enabled": True,
            "order": 0,
        },
        "architect": {
            "kind": "pi",
            "model": "openai-codex/gpt-6.1-sol",
            "effort": "medium",
            "label": "architect",
            "description": "Product Architect — native-provider Pi Codex Sol at thinking medium",
            "enabled": True,
            "order": 0,
        },
        "reviewer": {
            "kind": "pi",
            "model": "xai/grok-4.7",
            "effort": "medium",
            "label": "reviewer",
            "description": "Product Reviewer — native-provider Pi XAI Grok at thinking medium",
            "enabled": True,
            "order": 0,
        },
        "worker_pool": [
            {
                "kind": "agy",
                "model": _FLASH_BASE,
                "effort": None,
                "label": "worker-1",
                "description": "Simple, mechanical, well-scoped jobs",
                "enabled": True,
                "order": 0,
            },
            {
                "kind": "pi",
                "model": "xai/grok-4.7",
                "effort": None,
                "label": "worker-2",
                "description": "Complex, architectural, or subtle jobs",
                "enabled": True,
                "order": 1,
            },
        ],
    }


def role_slug(role: str) -> str:
    """Product slug for scout, architect, or reviewer. Workers are not a single slug."""
    if role not in {"scout", "architect", "reviewer"}:
        raise CatalogError(f"No product role slug for '{role}'.")
    record = default_squad_data()[role]
    slug = f"{record['kind']}:{record['model']}"
    if record.get("effort"):
        return f"{slug}:{record['effort']}"
    return slug


def compatibility_presets() -> list[dict[str, Any]]:
    """Non-default examples. None of these are selected unless explicitly configured."""
    return [
        {
            "id": "agy-flash-high-legacy",
            "kind": "agy",
            "model": "gemini-3.8-flash-high",
            "effort": None,
            "default": False,
            "note": "Legacy Scout slug. Not a product default.",
        },
        {
            "id": "agy-argon-high-legacy",
            "kind": "agy",
            "model": "gemini-4-argon-high",
            "effort": None,
            "default": False,
            "note": "Legacy reviewer compatibility example. Not a product default.",
        },
        {
            "id": "claude-opus-legacy",
            "kind": "claude",
            "model": "claude-3-opus",
            "effort": None,
            "default": False,
            "note": "Legacy worker compatibility example. Not a product default.",
        },
        {
            "id": "native-agy-tiers",
            "kind": "agy",
            "models": list(_AGY_TIERS),
            "default": False,
            "note": "Native invoke_subagent tier IDs. Not Herdr CLI slugs and not a default squad.",
        },
    ]


def _is_agy_tier(model: str) -> bool:
    key = model.strip().lower()
    key = _AGY_TIER_ALIASES.get(key, key)
    return key in _AGY_TIERS


def _canonical_agy_tier(model: str) -> str:
    key = model.strip()
    lowered = _AGY_TIER_ALIASES.get(key.lower(), key.lower())
    if lowered not in _AGY_TIERS:
        raise CatalogError(
            f"Native agy rejects exact CLI slug '{model}'. "
            "invoke_subagent accepts only tier IDs flash_lite, flash, and pro. "
            "Choose --herdr to pin an exact CLI model such as gemini-3.8-flash-medium."
        )
    return lowered


def _require_model(kind: str, model: str) -> str:
    text = model.strip()
    if not text:
        raise CatalogError(
            f"Harness {kind} requires an explicit --model. "
            "There is no default model and no fabricated fallback."
        )
    _validate_identifier(kind, "model", text)
    return text


# Every model/provider value becomes exactly one argv token. Anything that could be
# read as a flag, split a token, or smuggle control characters is rejected here.
_IDENTIFIER_FORBIDDEN = re.compile(r"[\s\x00-\x1f\x7f]")


def _validate_identifier(kind: str, what: str, value: str) -> None:
    """Reject a model or provider value that is not safe as a single argv token."""
    if not value or _IDENTIFIER_FORBIDDEN.search(value) or value.startswith("-"):
        raise CatalogError(
            f"Harness {kind} {what} {value!r} is not a valid identifier: "
            "it must not be empty, start with '-', or contain whitespace or control characters."
        )


def model_authorizes_binding(kind: str, binding_model: str, requested_model: str) -> bool:
    """True when a squad binding on ``binding_model`` also authorizes ``requested_model``.

    Only agy has a Flash family that is one binding with an effort knob: the catalog
    expands the base slug plus effort into the exact variant, so the base authorizes
    its variants. Every other harness authorizes exact matches only.
    """
    if binding_model == requested_model:
        return True
    return (
        kind == "agy"
        and binding_model == _FLASH_BASE
        and requested_model in _FLASH_BY_EFFORT.values()
    )


def _normalize_opencode_model(model: str) -> str:
    exact = _require_model("opencode", model)
    if exact.startswith("openai-codex/"):
        return "openai/" + exact[len("openai-codex/") :]
    return exact


def _agy_model_args(model: str, effort: str | None) -> list[str]:
    exact = _require_model("agy", model)
    if _is_agy_tier(exact):
        raise CatalogError(
            f"Harness agy model '{model}' is a native tier ID. "
            "--herdr requires an exact CLI slug such as gemini-3.8-flash-medium. "
            "Choose --native to use flash_lite, flash, or pro."
        )
    if exact == _FLASH_BASE:
        if effort is None:
            raise CatalogError(
                "agy Flash family model gemini-3.8-flash needs per-task effort "
                "low, medium, or high so the exact slug can be selected. "
                "Refusing to guess a variant."
            )
        if effort not in _FLASH_BY_EFFORT:
            raise CatalogError(
                "agy Flash worker family supports only low, medium, and high "
                "(gemini-3.8-flash-low, gemini-3.8-flash-medium, gemini-3.8-flash-high). "
                f"Refusing to invent a fourth variant for effort '{effort}'."
            )
        return ["--model", _FLASH_BY_EFFORT[effort], "--effort", effort]
    suffix_effort = _EFFORT_BY_FLASH.get(exact)
    if suffix_effort is not None:
        if effort is not None and effort != suffix_effort:
            raise CatalogError(
                f"agy model '{exact}' already encodes effort {suffix_effort}. "
                f"Refusing conflicting effort '{effort}'. Pass the bare family "
                "gemini-3.8-flash with one effort, or omit the conflicting effort."
            )
        return ["--model", exact, "--effort", suffix_effort]
    args = ["--model", exact]
    if effort is not None:
        args.extend(["--effort", effort])
    return args


def _pi_model_args(model: str, effort: str | None) -> list[str]:
    exact = _require_model("pi", model)
    args: list[str] = []
    if "/" in exact:
        provider, rest = exact.split("/", 1)
        if not provider or not rest:
            raise CatalogError(f"Pi model '{exact}' must be provider/model.")
        _validate_identifier("pi", "provider", provider)
        _validate_identifier("pi", "model", rest)
        args.extend(["--provider", provider, "--model", rest])
    else:
        args.extend(["--model", exact])
    if effort is not None:
        args.extend(["--thinking", effort])
    return args


def _hermes_model_args(model: str, effort: str | None) -> list[str]:
    """Hermes CLI flags, not Pi's --thinking or a provider-prefixed model override."""
    exact = _require_model("hermes", model)
    args: list[str] = []
    if "/" in exact:
        provider, rest = exact.split("/", 1)
        if not provider or not rest:
            raise CatalogError(f"Hermes model '{exact}' must be provider/model.")
        _validate_identifier("hermes", "provider", provider)
        _validate_identifier("hermes", "model", rest)
        args.extend(["--provider", provider, "--model", rest])
    else:
        args.extend(["--model", exact])
    if effort is not None:
        args.extend(["--reasoning", effort])
    return args


def _passthrough_args(
    kind: str,
    model: str,
    effort: str | None,
    effort_config_key: str | None = None,
) -> list[str]:
    exact = _require_model(kind, model)
    if effort is not None:
        if kind != "codex" or not effort_config_key:
            raise CatalogError(
                f"Harness {kind} has no effort flag and no prompt-effort recipe. "
                "Omit effort or choose agy, pi, claude, or opencode."
            )
        return ["--model", exact, "-c", f"{effort_config_key}={effort}"]
    return ["--model", exact]


def core_effort_args(kind: str, effort: str | None) -> list[str]:
    """Return the configured effort argv tokens for a Core harness."""
    policy = get_harness(kind).core
    if policy is None or policy.effort_flag is None or effort is None:
        return []
    value = f"{policy.effort_config_key}={effort}" if policy.effort_config_key else effort
    return [policy.effort_flag, value]


# Native Pi encodes effort as a single trailing ``:effort`` token. Hyphen suffixes
# are not an adapter mapping and must not be guessed from.
_PI_NATIVE_EFFORT_SUFFIXES = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "max",
    "xhigh": "max",
}
# Exact (kind, mode, model) -> effort launched when the flag is omitted.
# Leave empty unless an adapter recipe proves the default. "*" is not consulted.
PROVEN_EFFORT_DEFAULTS: dict[tuple[str, str, str], str] = {}


def split_pi_native_encoded_effort(model: str) -> tuple[str, str | None]:
    """Return ``(exact_id, effort)`` for a catalog-recognized native Pi suffix.

    The id is not rewritten. A hyphen suffix, a non-effort colon token, or a bare
    effort word is not encoded effort.
    """
    text = model.strip()
    if ":" not in text:
        return text, None
    base, suffix = text.rsplit(":", 1)
    effort = _PI_NATIVE_EFFORT_SUFFIXES.get(suffix.strip().lower())
    if not base or base.endswith(("/", ":")) or effort is None:
        return text, None
    return text, effort


def is_proxy_alias(model: str) -> bool:
    """True for LiteLLM proxy ids whose effort control is not catalog-proven."""
    text = model.strip().lower()
    if not text:
        return False
    provider = text.split("/", 1)[0] if "/" in text else ""
    if provider in {"litellm", "litellm-proxy"}:
        return True
    return text.startswith("litellm/") or "/litellm/" in f"/{text}"


def proven_effort_default(kind: str, model: str, *, mode: str) -> str | None:
    """Return a catalog-proven omitted-flag default, or None.

    Callers cannot inject a default. Only :data:`PROVEN_EFFORT_DEFAULTS` counts.
    """
    kind_key = get_harness(kind).kind
    mode_key = validate_mode(mode)
    raw = PROVEN_EFFORT_DEFAULTS.get((kind_key, mode_key, model.strip()))
    if raw is None:
        return None
    return normalize_effort(raw)


@dataclass(frozen=True)
class EffortEvidence:
    """Adapter-proven effort behavior for one launch request.

    ``model`` is the requested id and is never rewritten. ``emitted_model`` is
    the adapter payload when Flash expansion or a native Pi suffix differs.
    Ratings and ``supported_efforts`` are not consulted.
    """

    kind: str
    mode: str
    model: str
    requested_effort: str | None
    classification: str
    control: str
    effective_effort: str | None
    applied_effort: str | None
    launch_legal: bool
    certifies_bound: bool
    recognized_efforts: tuple[str, ...]
    emitted_model: str | None
    reason: str
    cli_flag_accepted: bool = False
    proxy_behavior_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _evidence(
    *,
    kind: str,
    mode: str,
    model: str,
    requested_effort: str | None,
    classification: str,
    control: str,
    reason: str,
    effective_effort: str | None = None,
    applied_effort: str | None = None,
    launch_legal: bool = False,
    certifies_bound: bool = False,
    recognized_efforts: tuple[str, ...] = (),
    emitted_model: str | None = None,
    cli_flag_accepted: bool = False,
    proxy_behavior_verified: bool = False,
) -> EffortEvidence:
    return EffortEvidence(
        kind=kind,
        mode=mode,
        model=model,
        requested_effort=requested_effort,
        classification=classification,
        control=control,
        effective_effort=effective_effort,
        applied_effort=applied_effort,
        launch_legal=launch_legal,
        certifies_bound=certifies_bound,
        recognized_efforts=recognized_efforts,
        emitted_model=emitted_model,
        reason=reason,
        cli_flag_accepted=cli_flag_accepted,
        proxy_behavior_verified=proxy_behavior_verified,
    )


def _mode_control(kind: str, mode: str) -> str:
    """Return flag, encoded_model, prompt_only, none, or unverifiable."""
    spec = get_harness(kind)
    if mode == "native":
        if spec.native is None:
            return "unverifiable"
        if spec.native.effort_encoding == "model_suffix":
            return "encoded_model"
        if spec.native.effort_encoding == "prompt_prefix":
            return "prompt_only"
        return "unverifiable"
    policy = spec.core
    if policy is None:
        return "unverifiable"
    if policy.effort_flag:
        return "flag"
    if policy.prompt_effort:
        return "prompt_only"
    return "none"


def _native_emitted_model(desc: dict[str, Any]) -> str | None:
    kwargs = desc.get("kwargs") or {}
    if isinstance(kwargs, dict):
        if kwargs.get("model"):
            return str(kwargs["model"])
        if kwargs.get("Model"):
            return str(kwargs["Model"])
    model = desc.get("model")
    return str(model) if model else None


def _probe_launch(
    kind: str,
    model: str,
    effort: str | None,
    mode: str,
) -> tuple[bool, str | None, str | None]:
    """Return launch legality, error text, and the adapter's emitted model."""
    try:
        if mode == "native":
            desc = describe_native_agent(kind, model, effort, "coder", kind)
            return True, None, _native_emitted_model(desc)
        if mode == "core":
            build_core_argv(
                kind,
                model,
                effort,
                executable="probe",
                skip_permissions=False,
            )
        else:
            build_agent_args(kind, model, effort, skip_permissions=False)
        return True, None, effective_launch_model(kind, model, effort)
    except CatalogError as err:
        return False, str(err), None


def adapter_effort_evidence(
    kind: str,
    model: str,
    effort: str | None = None,
    *,
    mode: str = "herdr",
) -> EffortEvidence:
    """Classify effort by what the adapter launches, not by slug spelling.

    Hyphen suffixes are not encoded effort. Native Pi ``:effort`` and the agy
    Flash family map are the only catalog-recognized encodings. Pi Core/CLI
    proxy aliases accept ``--thinking`` as the chosen CLI routing policy only,
    not proof of proxy-side effort behavior; other proxy aliases and prompt-only
    phrases never certify an automatic bound.
    """
    requested = str(model).strip()
    try:
        kind_key = get_harness(kind).kind
        mode_key = validate_mode(mode)
        effort_key = normalize_effort(effort)
    except CatalogError as err:
        return _evidence(
            kind=str(kind),
            mode=str(mode),
            model=requested,
            requested_effort=None,
            classification="opaque",
            control="unverifiable",
            reason=str(err),
        )

    if is_proxy_alias(requested):
        legal, err, emitted = _probe_launch(kind_key, requested, effort_key, mode_key)
        if (
            kind_key == "pi"
            and mode_key in ("herdr", "core")
            and get_harness("pi").core is not None
            and get_harness("pi").core.effort_flag == "--thinking"
        ):
            if effort_key is not None:
                reason = (
                    "Pi CLI accepts --thinking for LiteLLM proxy aliases; "
                    "certifies_bound denotes the chosen Pi CLI --thinking routing policy, "
                    "not proof of proxy-side effort behavior; routing uses the CLI flag. "
                    "Proxy-side effort behavior is not verified."
                )
                if err:
                    reason = f"{reason} {err}"
                return _evidence(
                    kind=kind_key,
                    mode=mode_key,
                    model=requested,
                    requested_effort=effort_key,
                    classification="configurable",
                    control="flag",
                    effective_effort=effort_key if legal else None,
                    applied_effort=effort_key if legal else None,
                    launch_legal=legal,
                    certifies_bound=legal,
                    recognized_efforts=_VALID_EFFORTS,
                    emitted_model=emitted,
                    reason=reason,
                    cli_flag_accepted=True,
                    proxy_behavior_verified=False,
                )
            reason = (
                "Pi CLI accepts --thinking for LiteLLM proxy aliases, but omitted effort "
                "cannot certify a bound; certifies_bound denotes the chosen Pi CLI "
                "--thinking routing policy, not proof of proxy-side effort behavior. "
                "Proxy-side effort behavior is not verified."
            )
            if err:
                reason = f"{reason} {err}"
            return _evidence(
                kind=kind_key,
                mode=mode_key,
                model=requested,
                requested_effort=None,
                classification="configurable",
                control="flag",
                effective_effort=None,
                applied_effort=None,
                launch_legal=legal,
                certifies_bound=False,
                recognized_efforts=_VALID_EFFORTS,
                emitted_model=emitted,
                reason=reason,
                cli_flag_accepted=True,
                proxy_behavior_verified=False,
            )
        reason = "Proxy alias effort control is not catalog-proven."
        if err:
            reason = f"{reason} {err}"
        return _evidence(
            kind=kind_key,
            mode=mode_key,
            model=requested,
            requested_effort=effort_key,
            classification="opaque",
            control="unverifiable",
            launch_legal=legal,
            emitted_model=emitted,
            reason=reason,
        )

    if mode_key == "native":
        return _native_effort_evidence(kind_key, requested, effort_key)
    return _controlled_effort_evidence(kind_key, requested, effort_key, mode_key)


def _native_effort_evidence(
    kind: str,
    model: str,
    effort: str | None,
) -> EffortEvidence:
    control = _mode_control(kind, "native")
    if control == "unverifiable":
        return _evidence(
            kind=kind,
            mode="native",
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="unverifiable",
            reason=f"Harness {kind} has no native effort adapter.",
        )
    if kind == "agy" and not _is_agy_tier(model):
        _legal, err, _emitted = _probe_launch(kind, model, effort, "native")
        return _evidence(
            kind=kind,
            mode="native",
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="none",
            reason=err or "Native agy accepts tier IDs only. CLI slugs are not rewritten.",
        )
    if kind == "pi":
        _exact, encoded = split_pi_native_encoded_effort(model)
        if encoded is not None:
            conflict = effort is not None and effort != encoded
            legal, err, emitted = _probe_launch(kind, model, effort, "native")
            reason = (
                f"Native Pi id already encodes effort {encoded}. "
                "The id is preserved and a second suffix is not appended."
            )
            if conflict:
                reason = err or (
                    f"Native Pi model '{model}' already encodes effort {encoded}. "
                    f"Refusing conflicting effort '{effort}'."
                )
            return _evidence(
                kind=kind,
                mode="native",
                model=model,
                requested_effort=effort,
                classification="encoded_fixed",
                control="encoded_model",
                effective_effort=encoded,
                applied_effort=None,
                launch_legal=legal and not conflict,
                certifies_bound=legal and not conflict,
                recognized_efforts=(encoded,),
                emitted_model=emitted or model,
                reason=reason,
            )
        recognized = _VALID_EFFORTS
        if effort is None:
            return _omitted_configurable(
                kind,
                model,
                "native",
                "encoded_model",
                recognized,
                "Omitted native Pi effort has no proven default.",
            )
        legal, err, emitted = _probe_launch(kind, model, effort, "native")
        return _evidence(
            kind=kind,
            mode="native",
            model=model,
            requested_effort=effort,
            classification="configurable",
            control="encoded_model",
            effective_effort=effort if legal else None,
            applied_effort=effort if legal else None,
            launch_legal=legal,
            certifies_bound=legal,
            recognized_efforts=recognized,
            emitted_model=emitted,
            reason=err or "Native Pi encodes the requested effort as one :effort suffix.",
        )
    legal, err, emitted = _probe_launch(kind, model, effort, "native")
    return _evidence(
        kind=kind,
        mode="native",
        model=model,
        requested_effort=effort,
        classification="opaque",
        control="prompt_only",
        applied_effort=effort if legal else None,
        launch_legal=legal,
        emitted_model=emitted,
        reason=(
            "Native effort is a prompt prefix and does not certify a bounded "
            "automatic run. The model id is preserved."
        ),
    )


def _controlled_effort_evidence(
    kind: str,
    model: str,
    effort: str | None,
    mode: str,
) -> EffortEvidence:
    spec = get_harness(kind)
    if mode == "core" and not spec.supports_core:
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="unverifiable",
            reason=f"Harness {kind} cannot launch in core mode.",
        )
    if kind == "agy" and _is_agy_tier(model):
        _legal, err, _emitted = _probe_launch(kind, model, effort, mode)
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="none",
            reason=err or "Herdr agy requires a CLI slug. Tier IDs are not rewritten.",
        )
    if kind == "agy" and model in _EFFORT_BY_FLASH:
        fixed = _EFFORT_BY_FLASH[model]
        conflict = effort is not None and effort != fixed
        legal, err, emitted = _probe_launch(kind, model, effort, mode)
        reason = (
            f"agy Flash slug encodes effort {fixed}. Launch emits the matching "
            "--effort and does not rewrite the slug."
        )
        if conflict:
            reason = err or (
                f"agy model '{model}' already encodes effort {fixed}. "
                f"Refusing conflicting effort '{effort}'."
            )
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="encoded_fixed",
            control="encoded_model",
            effective_effort=fixed,
            applied_effort=fixed,
            launch_legal=legal and not conflict,
            certifies_bound=legal and not conflict,
            recognized_efforts=(fixed,),
            emitted_model=emitted or model,
            reason=reason,
        )
    if kind == "agy" and model == _FLASH_BASE:
        recognized = ("low", "medium", "high")
        if effort is None:
            return _evidence(
                kind=kind,
                mode=mode,
                model=model,
                requested_effort=None,
                classification="configurable",
                control="flag",
                recognized_efforts=recognized,
                reason=(
                    "agy Flash family gemini-3.8-flash needs an explicit effort "
                    "low, medium, or high. Refusing to guess a variant."
                ),
            )
        if effort not in recognized:
            return _evidence(
                kind=kind,
                mode=mode,
                model=model,
                requested_effort=effort,
                classification="configurable",
                control="flag",
                recognized_efforts=recognized,
                reason=(
                    "agy Flash family supports only low, medium, and high. "
                    f"Refusing effort '{effort}'."
                ),
            )
        legal, err, emitted = _probe_launch(kind, model, effort, mode)
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="configurable",
            control="flag",
            effective_effort=effort if legal else None,
            applied_effort=effort if legal else None,
            launch_legal=legal,
            certifies_bound=legal,
            recognized_efforts=recognized,
            emitted_model=emitted,
            reason=err or "agy Flash base expands to the exact variant and --effort.",
        )

    control = _mode_control(kind, mode)
    if control == "prompt_only":
        legal, _err, emitted = _probe_launch(kind, model, effort, mode)
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="prompt_only",
            applied_effort=effort if legal else None,
            launch_legal=legal,
            emitted_model=emitted,
            reason=(
                "Prompt-only effort does not certify a bounded automatic run. "
                "The model id is preserved."
            ),
        )
    if control == "none":
        legal, err, emitted = _probe_launch(kind, model, effort, mode)
        reason = (
            "Harness has no effort flag. An omitted effort is uncontrolled, and "
            "an explicit effort is not launch-legal."
        )
        if effort is not None and err:
            reason = err
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="none",
            launch_legal=legal and effort is None,
            emitted_model=emitted,
            reason=reason,
        )
    if control != "flag":
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=effort,
            classification="opaque",
            control="unverifiable",
            reason=f"Harness {kind} has no catalog-proven effort control in {mode} mode.",
        )
    if effort is None:
        return _omitted_configurable(
            kind,
            model,
            mode,
            "flag",
            _VALID_EFFORTS,
            "Omitted effort has no proven default. Choose an explicit legal effort.",
        )
    legal, err, emitted = _probe_launch(kind, model, effort, mode)
    return _evidence(
        kind=kind,
        mode=mode,
        model=model,
        requested_effort=effort,
        classification="configurable",
        control="flag",
        effective_effort=effort if legal else None,
        applied_effort=effort if legal else None,
        launch_legal=legal,
        certifies_bound=legal,
        recognized_efforts=_VALID_EFFORTS,
        emitted_model=emitted,
        reason=err or "Effort flag is catalog-honored. The model id is preserved.",
    )


def _omitted_configurable(
    kind: str,
    model: str,
    mode: str,
    control: str,
    recognized: tuple[str, ...],
    unknown_reason: str,
) -> EffortEvidence:
    proven = proven_effort_default(kind, model, mode=mode)
    legal, err, emitted = _probe_launch(kind, model, None, mode)
    if proven is not None and legal:
        return _evidence(
            kind=kind,
            mode=mode,
            model=model,
            requested_effort=None,
            classification="verified_default",
            control=control,
            effective_effort=proven,
            launch_legal=True,
            certifies_bound=True,
            recognized_efforts=recognized,
            emitted_model=emitted,
            reason=f"Catalog-proven omitted-flag default is {proven}.",
        )
    return _evidence(
        kind=kind,
        mode=mode,
        model=model,
        requested_effort=None,
        classification="configurable",
        control=control,
        launch_legal=legal,
        recognized_efforts=recognized,
        emitted_model=emitted,
        reason=err or unknown_reason,
    )


def build_agent_args(
    harness: str,
    model: str,
    effort: str | None = None,
    *,
    skip_permissions: bool = False,
) -> list[str]:
    """Build the harness CLI model/effort argv flags for Core launches."""
    spec = get_harness(harness)
    if not spec.supports_core:
        raise CatalogError(f"Harness '{spec.kind}' cannot launch in --core mode.")
    if skip_permissions:
        raise _core_bypass_error(spec.kind)
    effort_key = normalize_effort(effort)
    kind = spec.kind
    if kind == "agy":
        args = _agy_model_args(model, effort_key)
    elif kind == "pi":
        args = _pi_model_args(model, effort_key)
    elif kind == "hermes":
        args = _hermes_model_args(model, effort_key)
    elif kind == "claude":
        args = ["--model", _require_model(kind, model)]
    elif kind == "opencode":
        args = ["mini", "--model", _normalize_opencode_model(model)]
    elif kind == "kilo":
        args = ["--model", _require_model(kind, model)]
    elif kind in {"codex", "gemini"}:
        args = _passthrough_args(kind, model, effort_key, spec.core.effort_config_key)
    else:
        raise CatalogError(f"Harness '{kind}' has no argv recipe.")
    return args


# Shared cross-module contract: no controlled launch or routing note may teach these.
CORE_BYPASS_FLAGS = frozenset(
    {
        "--yolo",
        "--dangerously-skip-permissions",
        "--auto",
        "--print",
        "--oneshot",
    }
)


def _core_bypass_error(kind: str) -> CatalogError:
    return CatalogError(
        f"Harness '{kind}' cannot emit permission-bypass flags when skip_permissions=False."
    )


def build_core_argv(
    kind: str,
    model: str | None = None,
    effort: str | None = None,
    *,
    executable: str,
    prompt_text: str | None = None,
    query_path: str | None = None,
    skip_permissions: bool = False,
) -> list[str]:
    """Build the full argv for a Herdr Core terminal launch.

    Ordinary launches keep ``skip_permissions=False`` and never emit
    permission-bypass flags or shell wrappers. When ``model`` is ``None`` or
    empty, model selection flags are omitted so the harness uses its own default
    model while still honoring effort and prompt delivery.
    """
    spec = get_harness(kind)
    if not spec.supports_core or spec.core is None:
        raise CatalogError(f"Harness '{spec.kind}' cannot launch in --core mode.")
    exe = str(executable).strip()
    if not exe:
        raise CatalogError(f"Harness '{spec.kind}' requires a non-empty executable.")
    if skip_permissions:
        raise _core_bypass_error(spec.kind)
    policy = spec.core
    effort_key = normalize_effort(effort)
    if model is not None and not isinstance(model, str):
        raise CatalogError(f"Harness '{spec.kind}' model must be a string or None.")
    if any(
        isinstance(item, str) and item.strip() in CORE_BYPASS_FLAGS for item in (model, effort)
    ):
        raise _core_bypass_error(spec.kind)

    cleaned_model = model.strip() if isinstance(model, str) else ""
    if cleaned_model:
        agent_args = list(
            build_agent_args(
                spec.kind, cleaned_model, effort_key, skip_permissions=skip_permissions
            )
        )
        effort_args = core_effort_args(spec.kind, effort_key)
        if effort_args and policy.effort_flag not in agent_args:
            agent_args.extend(effort_args)
    else:
        agent_args = []
        if effort_key:
            if policy.effort_flag:
                agent_args.extend(core_effort_args(spec.kind, effort_key))
            elif not policy.prompt_effort:
                raise CatalogError(
                    f"Harness {spec.kind} has no effort flag and no prompt-effort recipe. "
                    "Omit effort or choose agy, pi, claude, opencode, hermes, or kilo."
                )

    if any(item in CORE_BYPASS_FLAGS for item in agent_args):
        raise _core_bypass_error(spec.kind)

    if policy.prompt_delivery == "query_file":
        if prompt_text is not None and query_path is None:
            raise CatalogError(
                f"Harness '{spec.kind}' delivers prompts via {policy.prompt_flag}; "
                "pass query_path instead of prompt_text."
            )
        argv = [exe, "chat", *agent_args]
        if query_path is not None:
            qpath = str(query_path).strip()
            if not qpath:
                raise CatalogError(f"Harness '{spec.kind}' query_path must be non-empty.")
            argv.extend([policy.prompt_flag or "--query-file", qpath])
        return argv

    if query_path is not None:
        raise CatalogError(
            f"Harness '{spec.kind}' does not accept query_path "
            f"(prompt_delivery={policy.prompt_delivery})."
        )

    effective_prompt = prompt_text
    if effective_prompt is not None and policy.prompt_effort:
        phrase = effort_phrase(effort_key)
        if phrase and not effective_prompt.startswith(f"{phrase}\n"):
            effective_prompt = f"{phrase}\n\n{effective_prompt}"

    argv = [exe, *agent_args]
    if effective_prompt is not None:
        if policy.prompt_delivery == "flag":
            if not policy.prompt_flag:
                raise CatalogError(f"Harness '{spec.kind}' is missing prompt_flag.")
            argv.extend([policy.prompt_flag, effective_prompt])
        elif policy.prompt_delivery == "positional_sep":
            argv.extend([policy.prompt_separator, effective_prompt])
        else:
            raise CatalogError(
                f"Unsupported prompt_delivery '{policy.prompt_delivery}' for harness '{spec.kind}'."
            )
    return argv


def describe_core_agent(
    kind: str,
    model: str,
    effort: str | None,
    role: str,
) -> dict[str, Any]:
    """Herdr Core launch descriptor. Ordinary launches omit permission-bypass flags."""
    role_key = normalize_role(role)
    if role_key == "watcher":
        raise CatalogError("Core watcher descriptors are not supported; use hc wait directly.")
    spec = get_harness(kind)
    if not spec.supports_core or spec.core is None:
        raise CatalogError(f"Harness '{spec.kind}' cannot launch in --core mode.")
    policy = spec.core
    effort_key = normalize_effort(effort)
    argv = build_core_argv(
        spec.kind,
        model,
        effort_key,
        executable=spec.kind,
        skip_permissions=False,
    )
    phrase = effort_phrase(effort_key) if policy.prompt_effort else None
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "core",
        "role": role_key,
        "kind": spec.kind,
        "executable": spec.kind,
        "argv": argv,
        "prompt_prefix": phrase,
        "model": model,
        "effort": effort_key,
        "launch_model": _launch_model(argv),
        "prompt_delivery": policy.prompt_delivery,
        "prompt_flag": policy.prompt_flag,
        "prompt_separator": policy.prompt_separator,
        "prompt_visibility": policy.prompt_visibility,
        "interactive": policy.interactive,
        "route_verified": policy.route_verified,
    }


def core_capability_matrix() -> dict[str, Any]:
    """Declarative Herdr Core capability matrix derived from harness identities."""
    harnesses: dict[str, dict[str, Any]] = {}
    for member in HarnessKind:
        spec = get_harness(member)
        policy = spec.core
        if policy is None:
            harnesses[spec.kind] = {
                "kind": spec.kind,
                "label": spec.label,
                "supports_core": False,
                "supports_native": spec.supports_native,
                "head_supported": False,
                "worker_supported": False,
                "route_verified": False,
            }
            continue
        harnesses[spec.kind] = {
            "kind": spec.kind,
            "label": spec.label,
            "supports_core": spec.supports_core,
            "supports_native": spec.supports_native,
            "prompt_delivery": policy.prompt_delivery,
            "prompt_flag": policy.prompt_flag,
            "prompt_separator": policy.prompt_separator,
            "effort_flag": policy.effort_flag,
            "effort_config_key": policy.effort_config_key,
            "prompt_effort": policy.prompt_effort,
            "interactive": policy.interactive,
            "head_supported": policy.head_supported,
            "worker_supported": policy.worker_supported,
            "prompt_visibility": policy.prompt_visibility,
            "route_verified": policy.route_verified,
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "supported_harnesses": supported_harnesses(mode="core"),
        "all_routes_verified": all(
            bool(entry.get("route_verified")) for entry in harnesses.values()
        ),
        "harnesses": harnesses,
    }


def _launch_model(argv: list[str]) -> str | None:
    if "--model" not in argv:
        return None
    index = argv.index("--model")
    if index + 1 >= len(argv):
        return None
    return argv[index + 1]


def effective_launch_model(kind: str, model: str, effort: str | None) -> str | None:
    """Return the exact model identity the launch argv will use.

    Applies the same resolution as the argv builder: the agy Flash family expands
    a base slug plus effort into one variant, and provider/model harnesses split
    the pair. Authorization must check this identity, never the requested slug,
    because the requested base can differ from the model that actually runs.
    Returns ``None`` when the recipe carries no ``--model`` token.
    """
    args = build_agent_args(get_harness(kind).kind, model, effort, skip_permissions=False)
    launch = _launch_model(args)
    if launch is None:
        return None
    if "--provider" in args:
        provider_index = args.index("--provider") + 1
        if provider_index < len(args):
            return f"{args[provider_index]}/{launch}"
    return launch


def _role_agent(adapter: NativeAdapter, role: str) -> str | None:
    for name, agent in adapter.role_agents:
        if name == role:
            return agent
    return None


def _phrase_fields(phrase: str | None) -> dict[str, str | None]:
    return {"effort_prefix": phrase, "prompt_prefix": phrase}


def describe_native_agent(
    kind: str,
    model: str,
    effort: str | None,
    role: str,
    native_harness: str,
) -> dict[str, Any]:
    """Native invocation descriptor. Does not rewrite product CLI slugs into tier IDs."""
    role_key = normalize_role(role)
    host = get_harness(native_harness)
    if not host.supports_native or host.native is None:
        raise CatalogError(
            f"Harness '{host.kind}' has no native adapter, install destination, or default model. "
            "Pass --herdr and an explicit --model. Refusing to fall back to another harness."
        )
    kind_key = get_harness(kind).kind
    if kind_key != host.kind:
        raise CatalogError(
            f"Role {role_key} binding {kind_key}:{model} cannot run inside native {host.kind}. "
            "Override it with a compatible binding or choose --herdr. "
            "Product bindings are not rewritten."
        )
    adapter = host.native
    effort_key = normalize_effort(effort)
    read_only = role_key in {"reviewer", "watcher"} and adapter.reviewer_read_only
    if role_key == "master":
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "native",
            "role": "master",
            "kind": host.kind,
            "tool": "parent-session",
            "setup": [
                "The invoking session is the coordinator.",
                "Do not spawn a second native default squad.",
            ],
            "prompt_param": None,
            "kwargs": {},
            "model": model,
            "effort": effort_key,
            "read_only": False,
            **_phrase_fields(None),
        }
    if host.kind == "agy":
        tier = _canonical_agy_tier(model)
        type_name = _role_agent(adapter, role_key)
        if type_name is None:
            raise CatalogError(f"Native agy has no subagent type for role '{role_key}'.")
        phrase = effort_phrase(effort_key)
        setup = list(adapter.setup)
        write_tools = not read_only
        setup.append(f"EnableWriteTools={'true' if write_tools else 'false'}")
        tool = adapter.watcher_tool if role_key == "watcher" else adapter.tool
        if role_key == "watcher":
            setup.extend(adapter.watcher_setup)
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "native",
            "role": role_key,
            "kind": "agy",
            "tool": tool,
            "setup": setup,
            "prompt_param": adapter.prompt_param,
            "kwargs": {"TypeName": type_name, "Role": role_key, "Model": tier},
            "model": tier,
            "effort": effort_key,
            "read_only": read_only,
            **_phrase_fields(phrase),
        }
    if host.kind == "pi":
        agent = _role_agent(adapter, role_key) or role_key
        _exact, encoded_effort = split_pi_native_encoded_effort(model)
        if encoded_effort is not None and effort_key is not None and effort_key != encoded_effort:
            raise CatalogError(
                f"Native pi model '{model}' already encodes effort {encoded_effort}. "
                f"Refusing conflicting effort '{effort_key}'. Pass the unsuffixed model "
                "with one effort, or omit the conflicting effort."
            )
        if encoded_effort is not None:
            # Already encoded. Do not append another suffix.
            emitted = model
        elif effort_key:
            emitted = f"{model}:{effort_key}"
        else:
            emitted = model
        kwargs: dict[str, Any] = {"agent": agent, "model": emitted}
        setup = list(adapter.setup)
        tool = adapter.tool
        if role_key == "watcher":
            kwargs["async"] = True
            setup.extend(adapter.watcher_setup)
            tool = adapter.watcher_tool
        if read_only:
            setup.append("read-only role; do not grant source-write tools")
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "native",
            "role": role_key,
            "kind": "pi",
            "tool": tool,
            "setup": setup,
            "prompt_param": adapter.prompt_param,
            "kwargs": kwargs,
            "model": emitted,
            "effort": effort_key,
            "read_only": read_only,
            **_phrase_fields(None),
        }
    if host.kind == "claude":
        exact = _require_model("claude", model)
        phrase = effort_phrase(effort_key)
        kwargs = {"subagent_type": "general-purpose", "model": exact}
        setup = list(adapter.setup)
        tool = adapter.tool
        if role_key == "watcher":
            kwargs["run_in_background"] = True
            setup.extend(adapter.watcher_setup)
            tool = adapter.watcher_tool
        if read_only:
            setup.append("read-only role; the orchestrator persists the returned report")
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "native",
            "role": role_key,
            "kind": "claude",
            "tool": tool,
            "setup": setup,
            "prompt_param": adapter.prompt_param,
            "kwargs": kwargs,
            "model": exact,
            "effort": effort_key,
            "read_only": read_only,
            **_phrase_fields(phrase),
        }
    if host.kind == "opencode":
        exact = _require_model("opencode", model)
        phrase = effort_phrase(effort_key)
        kwargs = {
            "agent": "general",
            "model": exact,
            "description": role_key,
            "background": role_key == "watcher",
        }
        setup = list(adapter.setup)
        tool = adapter.tool
        if role_key == "watcher":
            setup.extend(adapter.watcher_setup)
            tool = adapter.watcher_tool
        if read_only:
            setup.append("read-only role; do not grant source-write tools")
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "native",
            "role": role_key,
            "kind": "opencode",
            "tool": tool,
            "setup": setup,
            "prompt_param": adapter.prompt_param,
            "kwargs": kwargs,
            "model": exact,
            "effort": effort_key,
            "read_only": read_only,
            **_phrase_fields(phrase),
        }
    raise CatalogError(f"Harness '{host.kind}' has no native descriptor.")


def native_binding_error(
    kind: str,
    model: str,
    *,
    role: str,
    native_harness: str,
) -> str | None:
    """Return an actionable incompatibility message, or None when the binding can run."""
    probe = role if role in _ROLES or role in _ROLE_ALIASES else "coder"
    try:
        describe_native_agent(kind, model, None, probe, native_harness)
    except CatalogError as err:
        text = str(err)
        if probe != role:
            return f"{role}: {text}"
        return text
    return None


def ensure_herdr_routable(
    kind: str,
    model: str,
    effort: str | None,
    *,
    role: str,
    require_effort: bool,
) -> None:
    """Raise when a Herdr binding cannot be launched. Flash workers may omit effort."""
    kind_key = get_harness(kind).kind
    effort_key = normalize_effort(effort)
    if kind_key == "agy" and model == _FLASH_BASE and effort_key is None:
        if require_effort:
            raise CatalogError(
                f"{role} uses agy Flash family '{model}' and needs effort low, medium, or high. "
                "Refusing to guess a variant."
            )
        build_agent_args(kind_key, model, "low")
        return
    try:
        build_agent_args(kind_key, model, effort_key)
    except CatalogError as err:
        raise CatalogError(f"{role}: {err}") from err


def _allowed_efforts(kind: str, model: str, *, mode: str) -> list[str]:
    kind_key = get_harness(kind).kind
    mode_key = validate_mode(mode)
    if mode_key == "native":
        if not get_harness(kind_key).supports_native:
            return []
        return list(_VALID_EFFORTS)
    if kind_key == "agy" and (model == _FLASH_BASE or model in _EFFORT_BY_FLASH):
        if model in _EFFORT_BY_FLASH:
            return [_EFFORT_BY_FLASH[model]]
        return ["low", "medium", "high"]
    if kind_key == "agy":
        return list(_VALID_EFFORTS)
    if kind_key in {"pi", "hermes", "codex"}:
        return list(_VALID_EFFORTS)
    if kind_key in {"claude", "opencode", "kilo"}:
        return list(_VALID_EFFORTS)
    return []


def worker_route_note(
    kind: str,
    model: str,
    *,
    mode: str = "herdr",
    native_harness: str | None = None,
) -> str:
    """One-line per-task effort and route constraint for an allowed coder model."""
    kind_key = get_harness(kind).kind
    mode_key = validate_mode(mode)
    if mode_key == "native":
        host = native_harness or ""
        error = None
        if host:
            error = native_binding_error(kind_key, model, role="coder", native_harness=host)
        if error:
            return f"incompatible with native host {host}; override or use --herdr"
        if kind_key == "agy":
            return (
                "native tier IDs flash_lite, flash, pro; per-task effort phrases "
                "think / think hard / think harder / ultrathink"
            )
        if kind_key == "pi" and "/" in model:
            provider, rest = model.split("/", 1)
            return (
                "per-task efforts low, medium, high, max encoded as a model suffix; "
                f"native model {provider}/{rest}:<effort>"
            )
        return "per-task effort is chosen by the Architect; native descriptor supplies the encoding"
    if kind_key == "agy" and (model == _FLASH_BASE or model in _EFFORT_BY_FLASH):
        return (
            "per-task efforts: low, medium, high; "
            "routes: --model gemini-3.8-flash-low --effort low | "
            "--model gemini-3.8-flash-medium --effort medium | "
            "--model gemini-3.8-flash-high --effort high"
        )
    if kind_key == "pi" and "/" in model:
        provider, rest = model.split("/", 1)
        return (
            "per-task efforts: low, medium, high, max; "
            f"route: --provider {provider} --model {rest} --thinking <low|medium|high|max>"
        )
    if kind_key == "pi":
        return (
            "per-task efforts: low, medium, high, max; "
            f"route: --model {model} --thinking <low|medium|high|max>"
        )
    if kind_key == "hermes":
        route = " ".join(_hermes_model_args(model, None))
        return (
            "per-task efforts: low, medium, high, max; "
            f"route: {route} --reasoning <low|medium|high|max>"
        )
    if kind_key == "claude":
        return (
            "per-task efforts: low, medium, high, max via prompt prefix "
            "(think / think hard / think harder / ultrathink); "
            f"route: --model {model}"
        )
    if kind_key in {"opencode", "kilo"}:
        return (
            "per-task efforts: low, medium, high, max via prompt prefix "
            "(think / think hard / think harder / ultrathink); "
            f"route: --model {model}"
        )
    if kind_key == "codex":
        return (
            "per-task efforts: low, medium, high, max; "
            f"route: --model {model} -c model_reasoning_effort=<low|medium|high|max>"
        )
    if kind_key == "gemini":
        return f"no effort flag; route: --model {model}"
    return f"route: --model {model}"


def worker_capability(
    kind: str,
    model: str,
    *,
    mode: str = "herdr",
    native_harness: str | None = None,
) -> dict[str, Any]:
    """Allowed per-task efforts and the route constraint for one worker."""
    return {
        "allowed_efforts": _allowed_efforts(kind, model, mode=mode),
        "route_constraints": worker_route_note(
            kind,
            model,
            mode=mode,
            native_harness=native_harness,
        ),
    }


def qualify_binding_slug(raw: str, *, mode: str, native_harness: str | None) -> str:
    """Qualify an unqualified native binding. Herdr bindings must already include a kind."""
    text = raw.strip()
    if not text:
        raise CatalogError("Binding is empty.")
    mode_key = validate_mode(mode)
    head = text.split(":", 1)[0].strip().lower()
    if head in {member.value for member in HarnessKind}:
        return text
    if mode_key in {"herdr", "core"}:
        label = "Core" if mode_key == "core" else "Herdr"
        raise CatalogError(
            f"{label} binding '{text}' must include a harness kind (for example agy:{text}). "
            "Unqualified names are only valid in --native mode."
        )
    if not native_harness:
        raise CatalogError(
            "Native mode requires --harness to qualify an unqualified binding. "
            "There is no native default squad."
        )
    host = get_harness(native_harness).kind
    return f"{host}:{text}"


def split_worker_bindings(raw: str) -> list[str]:
    """Split a comma-separated worker list. Empty items are rejected."""
    parts = [part.strip() for part in raw.split(",")]
    if not raw.strip() or not parts or any(not part for part in parts):
        raise CatalogError(
            "Worker list is empty or contains an empty binding. Pass comma-separated bindings "
            "such as agy:gemini-3.8-flash,pi:xai/grok-4.7."
        )
    return parts


def catalog_document() -> dict[str, Any]:
    """Machine-readable catalog. Skill paths are resolved at call time."""
    from herdr_master.core.skill_resources import get_skill_source

    identities = [asdict(get_harness(member)) for member in HarnessKind]
    return {
        "schema_version": SCHEMA_VERSION,
        "default_mode": "herdr",
        "native_default_squad": None,
        "default_squad": default_squad_data(),
        "effort_phrases": dict(_EFFORT_PHRASES),
        "identities": identities,
        "core_capabilities": core_capability_matrix(),
        "compatibility_presets": compatibility_presets(),
        "canonical_skills": list(CANONICAL_SKILLS),
        "skill_sources": {name: str(get_skill_source(name)) for name in CANONICAL_SKILLS},
    }
