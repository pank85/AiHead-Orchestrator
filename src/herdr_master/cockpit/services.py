"""Project-scoped cockpit operations and read-only orchestration artifacts."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from pydantic import ValidationError

from herdr_master.cli.setup_catalog import (
    ChoiceOption,
    ModelCatalog,
    _parse_agy_models,
    _parse_kilo_models,
    _parse_opencode_models,
    _parse_pi_models,
    discover_harness_models,
    discover_model_catalog,
)
from herdr_master.core import skill_resources
from herdr_master.core.available_models import (
    AvailableModels,
    coder_model_ids,
    enabled_model_ids,
    resolve_effective_coder_scope,
)
from herdr_master.core.catalog import (
    _FLASH_BASE,
    CANONICAL_SKILLS,
    CatalogError,
    HarnessKind,
    _allowed_efforts,
    build_core_argv,
    catalog_document,
    core_capability_matrix,
    default_squad_data,
    get_harness,
    normalize_effort,
    resolve_install_target_path,
    supported_harnesses,
)
from herdr_master.core.config import (
    DEFAULT_ORCHESTRATION_MODELS,
    ROUTING_PROFILES,
    STT_PROVIDERS,
    WORKER_MODES,
    CouncilMember,
    HerdrMasterConfig,
    ProjectsConfig,
    STTConfig,
    find_project_config_path,
    is_harness_enabled,
    load_effective_models_state,
    load_effective_project_config,
    load_project_config,
    resolve_stt_env_overrides,
    save_project_config,
    squad_from_project_config,
    validate_routing_profile,
    validate_worker_mode,
)
from herdr_master.core.model_ratings import (
    BILLING_TIERS,
    ModelEvaluationConfig,
    ModelRating,
    default_worker_tier_for_model,
    effective_worker_tier,
    find_unrated_models,
    format_context_window,
    lookup_rating,
    merge_ratings,
    validate_ratings_map,
)
from herdr_master.core.models import HarnessBinding, PersonaLaunchSpec
from herdr_master.core.persona import (
    PersonaLaunchError,
    get_persona_launch,
    reset_persona_launch,
    resolve_persona_launch,
    save_persona_launch,
)
from herdr_master.core.run_config import RUN_CONFIG_WORKFLOW_SKILLS, parse_run_config
from herdr_master.core.setup_state import (
    ENCODED_EFFORT_SUFFIXES,
    WORKER_TIER_LABELS,
    SetupValidationError,
    build_worker_tier_rating,
    effort_enum,
    effort_str,
    validate_and_build_setup_config,
)
from herdr_master.core.slug import InvalidBindingSlugError
from herdr_master.herdr.core_aihead import ensure_core_aihead
from herdr_master.herdr.core_delegation import (
    _build_core_launch_argv_async,
    core_allowlist_for_harness,
    delegate_core_task,
    launch_core_workflow,
)
from herdr_master.pipeline.model_evaluator import evaluate_available_models
from herdr_master.pipeline.proposal import ProposalRequest, build_proposal
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import RoutingPlan, validate_route

from .agent_chat import AgentChat
from .effect_queue import EffectQueue
from .core_bridge import CockpitError, CoreBridge, probe_host_profile_via_exec
from .experts import (
    _SLUG_RE,
    ALLOWED_CREATE_FIELDS,
    ALLOWED_UPDATE_FIELDS,
    Expert,
    ExpertStore,
    build_expert_prompt,
    build_export_payload,
    filter_experts,
    parse_expert_markdown,
    plan_expert_imports,
    render_expert_markdown,
    utc_now_iso,
    validate_export_request,
    validate_slug,
)
from .harness_ops import (
    HOST_PATH_PREFIX,
    WINDOWS_PATH_PREFIX,
    HarnessJob,
    HarnessJobManager,
    list_harness_recipes,
    normalize_os_family,
    sanitize_version_line,
)
from .stt import (
    STTError,
    STTSecretsStore,
    build_stt_provider,
    resolve_provider_kind,
)
from .vault import VaultStore

logger = logging.getLogger(__name__)
MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_BROWSE_ENTRIES = 200
UNSET: Any = object()
_BROWSE_PRIVATE_TREES = tuple(map(PurePosixPath, ("/dev", "/etc", "/proc", "/run", "/sys")))
_WINDOWS_PRIVATE_DIRS = (
    "windows",
    "system volume information",
    "$recycle.bin",
    "recovery",
)
_CONTAINER_BROWSE_TREES = (PurePosixPath("/app"), PurePosixPath("/data/home"))

# Portable POSIX sh physical canonicalizer (works on Linux, macOS, BSD without GNU realpath -mz).
_UNIX_CANONICALIZE_SCRIPT = r"""
target=$1
if [ -d "$target" ]; then
  phys=$(cd -P -- "$target" 2>/dev/null && pwd -P) || exit 2
  printf '%s\0' "$phys"
  exit 0
fi
cur=$target
tail=""
hops=0
while [ "$cur" != "/" ] && [ "$cur" != "." ] && [ ! -d "$cur" ]; do
  hops=$((hops + 1))
  [ "$hops" -le 40 ] || exit 2
  base=${cur##*/}
  if [ -L "$cur" ]; then
    link=$(readlink "$cur" 2>/dev/null || true)
    case "$link" in
      /*) cur=$link ;;
      "") exit 2 ;;
      *)
        parent=${cur%/*}
        [ -z "$parent" ] && parent="/"
        cur="$parent/$link"
        ;;
    esac
    continue
  fi
  if [ -n "$tail" ]; then
    tail="$base/$tail"
  else
    tail="$base"
  fi
  parent=${cur%/*}
  [ -z "$parent" ] && parent="/"
  cur=$parent
done
phys=$(cd -P -- "$cur" 2>/dev/null && pwd -P) || exit 2
if [ -n "$tail" ]; then
  if [ "$phys" = "/" ]; then
    printf '/%s\0' "$tail"
  else
    printf '%s/%s\0' "$phys" "$tail"
  fi
else
  printf '%s\0' "$phys"
fi
"""

# Portable POSIX sh directory listing (no bash, no GNU find -printf / head -z).
_UNIX_BROWSE_LIST_SCRIPT = r"""
cd -P -- "$1" 2>/dev/null || exit 1
[ -r . ] || exit 1
actual=$(pwd -P && printf .) || exit 1
expected=$(printf '%s\n.' "$1")
[ "$actual" = "$expected" ] || exit 1
max=$2
count=0
for entry in *; do
  [ -e "$entry" ] || continue
  [ -L "$entry" ] && continue
  [ -d "$entry" ] || continue
  printf '%s\0' "$entry"
  count=$((count + 1))
  if [ "$count" -ge "$max" ]; then break; fi
done
exit 0
"""

_UNIX_RESOLVE_DIR_SCRIPT = r"""
if [ -d "$1" ]; then
  phys=$(cd -P -- "$1" 2>/dev/null && pwd -P) || { printf 'MISSING\0'; exit 0; }
  printf '%s\0' "$phys"
else
  printf 'MISSING\0'
fi
"""

_UNIX_SYMLINK_CHECK_SCRIPT = r"""
home=$1
shift
for rel in "$@"; do
  p=$home
  rest=$rel
  while [ -n "$rest" ]; do
    case "$rest" in
      */*) comp=${rest%%/*}; rest=${rest#*/} ;;
      *) comp=$rest; rest= ;;
    esac
    p="$p/$comp"
    if [ -L "$p" ]; then
      printf '%s\n' "$rel"
      break
    fi
  done
done
"""

_WINDOWS_LIST_DRIVES_SCRIPT = (
    "$ErrorActionPreference = 'SilentlyContinue'; "
    "$drives = @([char[]](65..90) | ForEach-Object { \"$($_):\\\" } | "
    "Where-Object { Test-Path -LiteralPath $_ }); "
    "ConvertTo-Json -Compress -InputObject @{ drives = $drives }"
)

_WINDOWS_BROWSE_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$p = $env:AIHEAD_TARGET; "
    "$max = [int]$env:AIHEAD_LIMIT; "
    "$item = Get-Item -LiteralPath $p -Force; "
    "if (-not $item.PSIsContainer) { exit 2 }; "
    "if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 3 }; "
    "$dirs = @(Get-ChildItem -LiteralPath $item.FullName -Directory -Force -ErrorAction Stop | "
    "Where-Object { "
    "-not $_.Name.StartsWith('.') "
    "} | Select-Object -First $max -ExpandProperty Name); "
    "ConvertTo-Json -Compress -InputObject @{ path = $item.FullName; directories = $dirs }"
)

_WINDOWS_RESOLVE_DIR_SCRIPT = (
    "$p = $env:AIHEAD_TARGET; "
    "if (Test-Path -LiteralPath $p -PathType Container) { "
    "[Console]::Out.Write((Get-Item -LiteralPath $p -Force).FullName) "
    "} else { "
    "[Console]::Out.Write('MISSING') "
    "}"
)

_UNIX_DROPBOX_LIST_SCRIPT = r"""
dir=$1
[ -d "$dir" ] && [ ! -L "$dir" ] || exit 0
cd -P -- "$dir" 2>/dev/null || exit 0
for f in *.md; do
  [ -e "$f" ] || continue
  [ -L "$f" ] && continue
  [ -f "$f" ] || continue
  meta=$(stat -c '%Y %s' -- "$f" 2>/dev/null || stat -f '%m %z' -- "$f" 2>/dev/null || echo '0 0')
  printf '%s\t%s\0' "$f" "$meta"
done
"""

_UNIX_DROPBOX_STAT_SCRIPT = r"""
dir=$1
name=$2
if [ -L "$dir" ]; then
  exit 3
fi
[ -d "$dir" ] || exit 4
target="$dir/$name"
if [ -L "$target" ]; then
  exit 3
fi
[ -f "$target" ] || exit 4
stat -c '%Y %s' -- "$target" 2>/dev/null || stat -f '%m %z' -- "$target" 2>/dev/null || echo '0 0'
"""

_UNIX_DROPBOX_DELETE_SCRIPT = r"""
dir=$1
name=$2
if [ -L "$dir" ]; then
  exit 3
fi
[ -d "$dir" ] || exit 4
target="$dir/$name"
if [ -L "$target" ]; then
  exit 3
fi
[ -f "$target" ] || exit 4
rm -- "$target"
"""

_WINDOWS_DROPBOX_LIST_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$dir = $env:AIHEAD_DROPBOX_DIR; "
    "if (-not (Test-Path -LiteralPath $dir -PathType Container)) { exit 0 }; "
    "$d = Get-Item -LiteralPath $dir -Force; "
    "if ($d.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 0 }; "
    "$files = @(Get-ChildItem -LiteralPath $d.FullName -File -Filter '*.md' -Force "
    "-ErrorAction SilentlyContinue | "
    "Where-Object { -not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) } | "
    "Sort-Object Name | "
    "ForEach-Object { "
    "$ms = [int64](([DateTimeOffset]$_.LastWriteTimeUtc).ToUnixTimeMilliseconds()); "
    "@{ name = $_.Name; mtime_ms = $ms; size = [int64]$_.Length } "
    "}); "
    "ConvertTo-Json -Compress -InputObject $files"
)

_WINDOWS_DROPBOX_STAT_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$dir = $env:AIHEAD_DROPBOX_DIR; "
    "$name = $env:AIHEAD_DROPBOX_NAME; "
    "if (-not (Test-Path -LiteralPath $dir -PathType Container)) { exit 4 }; "
    "$d = Get-Item -LiteralPath $dir -Force; "
    "if ($d.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 3 }; "
    "$target = Join-Path -Path $d.FullName -ChildPath $name; "
    "if (-not (Test-Path -LiteralPath $target)) { exit 4 }; "
    "$item = Get-Item -LiteralPath $target -Force; "
    "if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 3 }; "
    "if ($item.PSIsContainer) { exit 4 }; "
    "$ms = [int64](([DateTimeOffset]$item.LastWriteTimeUtc).ToUnixTimeMilliseconds()); "
    'Write-Output "$ms $($item.Length)"'
)

_WINDOWS_DROPBOX_DELETE_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$dir = $env:AIHEAD_DROPBOX_DIR; "
    "$name = $env:AIHEAD_DROPBOX_NAME; "
    "if (-not (Test-Path -LiteralPath $dir -PathType Container)) { exit 4 }; "
    "$d = Get-Item -LiteralPath $dir -Force; "
    "if ($d.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 3 }; "
    "$target = Join-Path -Path $d.FullName -ChildPath $name; "
    "if (-not (Test-Path -LiteralPath $target)) { exit 4 }; "
    "$item = Get-Item -LiteralPath $target -Force; "
    "if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { exit 3 }; "
    "if ($item.PSIsContainer) { exit 4 }; "
    "Remove-Item -LiteralPath $item.FullName -Force"
)


def _in_docker() -> bool:
    return Path("/.dockerenv").is_file()


def _win_is_relative_to(candidate: PureWindowsPath, base: PureWindowsPath) -> bool:
    c_parts = tuple(part.casefold() for part in candidate.parts)
    b_parts = tuple(part.casefold() for part in base.parts)
    return len(c_parts) >= len(b_parts) and c_parts[: len(b_parts)] == b_parts


_SKILLS = ("aihead", "ergo", "council", "orchestration")
_DOCKER_MODEL_PROBE_SPECS: dict[str, tuple[str, float, Any]] = {
    "opencode": ("opencode models", 10.0, _parse_opencode_models),
    "pi": ("pi --list-models", 10.0, _parse_pi_models),
    "agy": ("agy models", 10.0, _parse_agy_models),
    "kilo": ("kilo models", 20.0, _parse_kilo_models),
}


class CockpitServices:
    def __init__(
        self,
        *,
        project_root: Path,
        bridge: CoreBridge,
        config_path: Path | None = None,
        executable: str = "hc",
        persona_dir: Path | None = None,
        dropbox_dir: Path | None = None,
        auth_dir: Path | None = None,
        experts_dir: Path | None = None,
        experts_store: ExpertStore | None = None,
        effect_queue: EffectQueue | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.bridge = bridge
        self._explicit_config_path = config_path is not None
        self.config_path = (
            Path(config_path).resolve() if config_path else self.project_root / ".herdr-master.toml"
        )
        self.executable = executable
        self.persona_dir = Path(persona_dir) if persona_dir is not None else (
            Path.home() / ".herdr-master" / "persona"
        )
        self.dropbox_dir = (
            Path(dropbox_dir)
            if dropbox_dir is not None
            else (Path.home() / ".herdr-master" / "cockpit")
        )
        self._experts_store = (
            experts_store
            if experts_store is not None
            else ExpertStore(
                experts_dir
                if experts_dir is not None
                else (self.dropbox_dir / "experts" if dropbox_dir is not None else None)
            )
        )
        self._experts_lock = asyncio.Lock()
        self.stt_secrets = STTSecretsStore(auth_dir)
        self.vault = VaultStore(auth_dir)
        self.agent_chat = AgentChat(self.bridge, self.stt_secrets.auth_dir)
        self.effect_queue = (
            effect_queue
            if effect_queue is not None
            else EffectQueue(state_dir=self.dropbox_dir)
        )
        self.digest = hashlib.sha256(str(self.project_root).encode()).hexdigest()
        self._config_lock = asyncio.Lock()
        self._host_capabilities: dict[str, Any] | None = None
        self._host_capabilities_by_machine: dict[str, dict[str, Any]] = {}
        self._fallback_host_profiles: dict[str, dict[str, str]] = {}
        self._live_models_cache: dict[str, tuple[list[ChoiceOption], int]] = {}
        self._live_models_cache_lock = threading.Lock()
        self._model_discovery_locks: dict[str, threading.Lock] = {
            kind.value: threading.Lock() for kind in HarnessKind
        }
        self._async_model_discovery_locks: dict[str, asyncio.Lock] = {
            kind.value: asyncio.Lock() for kind in HarnessKind
        }
        self._harness_jobs = HarnessJobManager(
            bridge=self.bridge,
            on_complete=self._on_harness_job_complete,
        )

    def _on_harness_job_complete(self, _job: HarnessJob) -> None:
        self._host_capabilities = None
        self._host_capabilities_by_machine.clear()

    def _uses_core_host_fs(self, *, on: str | None = None) -> bool:
        """True when host probing/browsing/path resolution must go through hc."""
        return on is not None or _in_docker() or getattr(self.bridge, "is_remote", False) is True

    def _uses_remote_experts_fs(self, *, on: str | None = None) -> bool:
        """True when Experts CRUD/export/import should target the connected hc host FS."""
        return (
            self._uses_core_host_fs(on=on)
            and hasattr(self.bridge, "file_read")
            and hasattr(self.bridge, "file_write")
            and hasattr(self.bridge, "machine_exec")
        )

    async def _probe_host_profile(
        self, *, on: str | None = None, refresh: bool = False
    ) -> dict[str, str]:
        if hasattr(self.bridge, "probe_host_profile"):
            return await self.bridge.probe_host_profile(on=on, refresh=refresh)
        if hasattr(self.bridge, "machine_exec"):
            key = on or ""
            if not refresh and key in self._fallback_host_profiles:
                return dict(self._fallback_host_profiles[key])
            profile = await probe_host_profile_via_exec(self.bridge.machine_exec, on=on)
            self._fallback_host_profiles[key] = dict(profile)
            return dict(profile)
        raise CockpitError("Host OS probe is unavailable on this bridge", status_code=501)

    def start(self) -> None:
        self.agent_chat.start()

    def list_vault_secrets(self, *, scope: str | None = None) -> dict[str, Any]:
        """Return safe metadata for all vault secrets (never raw values)."""
        return {"secrets": self.vault.list_secrets(scope=scope)}

    def set_vault_secret(
        self,
        key: str,
        value: str,
        *,
        label: str | None = None,
        description: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a vault secret and return safe metadata."""
        return self.vault.set_secret(
            key,
            value,
            label=label,
            description=description,
            scope=scope,
        )

    def delete_vault_secret(self, key: str) -> dict[str, Any]:
        """Delete a vault secret by key."""
        if not self.vault.delete_secret(key):
            raise CockpitError(f"Secret not found: {key}", status_code=404, code="not_found")
        return {"deleted": key}

    async def aclose(self) -> None:
        await self.agent_chat.aclose()
        await self._harness_jobs.aclose()

    def _effective_config_for_persona(self) -> HerdrMasterConfig:
        if self._explicit_config_path:
            return (
                load_project_config(self.config_path)
                if self.config_path.is_file()
                else HerdrMasterConfig()
            )
        return load_effective_project_config(self.project_root)

    def _persona_launch_options(self, cfg: HerdrMasterConfig) -> dict[str, Any]:
        native_supported = {"agy", "pi", "claude", "opencode"}
        oneshot_no_effort = {"opencode", "kilo", "codex"}
        model_hints = {
            ("subagent", "agy"): "Use a native tier ID: flash_lite, flash, or pro.",
            ("subagent", "pi"): "Exact provider/model ID.",
            ("oneshot", "pi"): "Format: provider/model (do not encode effort suffix in model ID).",
            ("oneshot", "opencode"): "Format: provider/model.",
            ("oneshot", "kilo"): "Format: provider/model.",
            ("oneshot", "agy"): (
                f"For {_FLASH_BASE}, choose a reasoning effort; "
                "variant-suffixed slugs encode effort."
            ),
        }

        def build_mode(mode: str) -> dict[str, Any]:
            allow_mode = "native" if mode == "subagent" else "herdr"
            effort_mode = "native" if mode == "subagent" else "core"
            harnesses: list[dict[str, Any]] = []
            for kind in HarnessKind:
                hs = get_harness(kind.value)
                policy_enabled = bool(cfg.models.harnesses.get(hs.kind, True))
                if mode == "subagent":
                    supported = hs.kind in native_supported
                    blocked_reason = (
                        None
                        if supported
                        else "Harness has no native reviewer adapter."
                    )
                else:
                    supported = True
                    blocked_reason = None
                if supported and not policy_enabled:
                    blocked_reason = "Harness is disabled by project policy."
                allowed = enabled_model_ids(cfg.models.available, allow_mode, hs.kind)
                if not supported:
                    efforts: list[str] = []
                    effort_hint: str | None = blocked_reason
                elif mode == "oneshot" and hs.kind in oneshot_no_effort:
                    efforts = []
                    effort_hint = "Explicit effort is unsupported for this one-shot route."
                else:
                    efforts = _allowed_efforts(hs.kind, "", mode=effort_mode)
                    effort_hint = None
                harnesses.append(
                    {
                        "id": hs.kind,
                        "label": hs.label,
                        "supported": supported,
                        "enabled": policy_enabled,
                        "blocked_reason": blocked_reason,
                        "allowed_models": allowed,
                        "supported_efforts": efforts,
                        "effort_hint": effort_hint,
                        "model_hint": model_hints.get((mode, hs.kind)),
                        "route_verified": False,
                    }
                )
            return {
                "harnesses": harnesses,
                "flash_base": _FLASH_BASE,
                "encoded_effort_suffixes": list(ENCODED_EFFORT_SUFFIXES),
            }

        return {
            "subagent": build_mode("subagent"),
            "oneshot": build_mode("oneshot"),
        }

    def _validate_persona_launch_input(
        self, raw: Any, *, cfg: HerdrMasterConfig
    ) -> PersonaLaunchSpec:
        if not isinstance(raw, dict):
            raise PersonaLaunchError(
                "launch_spec must be an object or null",
                field="launch_spec",
            )
        allowed_keys = {"mode", "model_source", "harness", "model", "effort"}
        unknown = sorted(set(raw) - allowed_keys)
        if unknown:
            raise PersonaLaunchError(
                f"Unknown launch_spec field(s): {', '.join(unknown)}",
                field="launch_spec",
            )
        mode = raw.get("mode", "subagent")
        if mode not in {"subagent", "oneshot"}:
            raise PersonaLaunchError(
                "mode must be 'subagent' or 'oneshot'",
                field="launch_spec.mode",
            )
        model_source = raw.get("model_source", "inherit")
        if model_source not in {"inherit", "explicit"}:
            raise PersonaLaunchError(
                "model_source must be 'inherit' or 'explicit'",
                field="launch_spec.model_source",
            )
        if model_source == "inherit":
            for key in ("harness", "model", "effort"):
                if raw.get(key) is not None:
                    raise PersonaLaunchError(
                        f"Inherited launch settings cannot specify {key}",
                        field=f"launch_spec.{key}",
                    )
            if mode == "oneshot":
                raise PersonaLaunchError(
                    "One-shot launches require explicit settings",
                    field="launch_spec.model_source",
                )
        else:
            if not raw.get("harness"):
                raise PersonaLaunchError(
                    "Explicit launch settings require a harness",
                    field="launch_spec.harness",
                )
            model_val = raw.get("model")
            if not isinstance(model_val, str) or not model_val.strip():
                raise PersonaLaunchError(
                    "Explicit launch settings require a nonblank model",
                    field="launch_spec.model",
                )
            effort_val = raw.get("effort")
            if effort_val is not None and not isinstance(effort_val, str):
                raise PersonaLaunchError(
                    "effort must be a string or null",
                    field="launch_spec.effort",
                )
        try:
            parsed = PersonaLaunchSpec.model_validate(raw)
        except ValidationError as exc:
            err = exc.errors()[0] if exc.errors() else {}
            loc = err.get("loc") or ()
            field = f"launch_spec.{loc[0]}" if loc else "launch_spec"
            msg = str(err.get("msg") or exc)
            raise PersonaLaunchError(msg, field=field) from exc
        except (CatalogError, ValueError) as exc:
            field = "launch_spec.effort" if "effort" in str(exc).lower() else "launch_spec"
            raise PersonaLaunchError(str(exc), field=field) from exc

        if parsed.model_source == "explicit":
            parent_harness = parsed.harness if parsed.mode == "subagent" else None
            try:
                resolve_persona_launch(
                    "human-architect",
                    spec=parsed,
                    config=cfg,
                    parent_harness=parent_harness,
                )
            except PersonaLaunchError as exc:
                field = exc.field
                if (
                    field == "launch_spec.model"
                    and parsed.harness is not None
                    and parsed.harness.value == "agy"
                    and parsed.model == _FLASH_BASE
                    and "effort" in str(exc).lower()
                ):
                    field = "launch_spec.effort"
                raise PersonaLaunchError(
                    str(exc),
                    field=field,
                    code="invalid_persona_launch",
                ) from exc
        return parsed

    def get_persona(self) -> dict[str, Any]:
        default_path = Path(__file__).resolve().parent / "personas" / "human-architect.md"
        prompt_path = self.persona_dir / "human-architect.md"
        decisions_path = self.persona_dir / "decisions.md"
        default_prompt = default_path.read_text(encoding="utf-8")
        is_custom = prompt_path.is_file()
        launch_state = get_persona_launch("human-architect", persona_dir=self.persona_dir)
        launch_spec = launch_state["launch_spec"]
        cfg = self._effective_config_for_persona()
        return {
            "id": "human-architect",
            "name": "persona-human-architect",
            "prompt": prompt_path.read_text(encoding="utf-8") if is_custom else default_prompt,
            "default_prompt": default_prompt,
            "is_custom": is_custom,
            "prompt_path": str(prompt_path),
            "decisions": (
                decisions_path.read_text(encoding="utf-8") if decisions_path.is_file() else ""
            ),
            "decisions_path": str(decisions_path),
            "launch_spec": (
                launch_spec.model_dump(mode="json") if launch_spec is not None else None
            ),
            "launch_error": launch_state["launch_error"],
            "launch_options": self._persona_launch_options(cfg),
        }

    def _write_persona_file(self, name: str, content: str) -> None:
        self.persona_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.persona_dir, 0o700)
        fd, temporary = tempfile.mkstemp(prefix=".persona-", dir=self.persona_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temporary, self.persona_dir / name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def save_persona(
        self,
        *,
        prompt: str | None = None,
        decisions: str | None = None,
        launch_spec: Any = UNSET,
    ) -> dict[str, Any]:
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("prompt must be a string")
        if decisions is not None and not isinstance(decisions, str):
            raise ValueError("decisions must be a string")
        validated_launch: PersonaLaunchSpec | None = None
        if launch_spec is not UNSET and launch_spec is not None:
            cfg = self._effective_config_for_persona()
            validated_launch = self._validate_persona_launch_input(launch_spec, cfg=cfg)
        if prompt is not None:
            self._write_persona_file("human-architect.md", prompt)
        if decisions is not None:
            self._write_persona_file("decisions.md", decisions)
        if launch_spec is None:
            reset_persona_launch("human-architect", persona_dir=self.persona_dir)
        elif validated_launch is not None:
            save_persona_launch(
                "human-architect",
                validated_launch,
                persona_dir=self.persona_dir,
            )
        return self.get_persona()

    def reset_persona(self) -> dict:
        (self.persona_dir / "human-architect.md").unlink(missing_ok=True)
        return self.get_persona()

    def append_persona_decision(
        self, *, topic: str, decision: str, rationale: str = ""
    ) -> dict:
        if not isinstance(topic, str) or not topic.strip():
            raise ValueError("topic must be non-empty")
        if not isinstance(decision, str) or not decision.strip():
            raise ValueError("decision must be non-empty")
        if not isinstance(rationale, str):
            raise ValueError("rationale must be a string")
        existing = self.get_persona()["decisions"]
        separator = "\n" if existing and not existing.endswith("\n") else ""
        block = (f"## [{date.today().isoformat()}] {topic.strip()}\n"
                 f"- **Decision:** {decision.strip()}\n"
                 f"- **Rationale:** {rationale.strip()}\n")
        self._write_persona_file("decisions.md", existing + separator + block)
        return self.get_persona()

    async def workspace_summary(self) -> dict[str, Any]:
        listing = await self.bridge.list_terminals(all_terminals=True)
        terminals = listing.get("terminals", [])
        head = None
        inspectors = []
        for term in terminals:
            labels = term.get("labels") or {}
            if (
                term.get("state") == "live"
                and term.get("name") == f"aihead-{self.digest[:24]}"
                and labels.get("aihead.role") == "head"
                and labels.get("aihead.project") == self.digest
            ):
                head = term
            if labels.get("herdr.role") == "inspector" or labels.get("aihead.view"):
                inspectors.append(term)
        return {
            "project_root": str(self.project_root),
            "project_digest": self.digest,
            "config_path": str(self.config_path),
            "core_socket": str(self.bridge.socket_path),
            "aihead_terminal": head,
            "inspectors": inspectors,
        }

    async def list_folders(self, *, on: str | None = None) -> dict[str, Any]:
        cfg = load_effective_project_config(self.project_root)
        configured_default = cfg.projects.default_folder
        use_host = self._uses_core_host_fs(on=on)
        configured_favorites = [f.path for f in cfg.projects.favorites]
        if use_host:
            # Never expand a remote/host home path using the local/container HOME.
            raw_paths = [configured_default, *configured_favorites]
            host_home: str | None = None
            target_os = "linux"
            if self._needs_host_home(raw_paths):
                try:
                    profile = await self._probe_host_profile(on=on)
                    host_home = profile.get("home") or None
                    target_os = profile.get("os") or "linux"
                except (CockpitError, OSError, ValueError):
                    pass  # Absolute suggestions still work if host profile is unavailable.
            default = self._remote_path(configured_default, host_home, target_os=target_os) or ""
            favorites = list(dict.fromkeys(
                folder for raw in configured_favorites
                if (folder := self._remote_path(raw, host_home, target_os=target_os)) is not None
            ))
        else:
            default = str(Path(configured_default).expanduser()) if configured_default else str(
                self.project_root
            )
            favorites = list(dict.fromkeys(
                str(Path(raw).expanduser()) for raw in configured_favorites
            ))
        return {
            "default_folder": default,
            "shell_default_folder": default,
            "favorites": favorites,
            "recent": await self._recent_terminal_cwds(),
        }

    async def _recent_terminal_cwds(self) -> list[str]:
        listing = await self.bridge.list_terminals(all_terminals=False)
        return list(dict.fromkeys(t["cwd"] for t in listing.get("terminals", []) if t.get("cwd")))

    @staticmethod
    def _browse_visible(path: Path | PurePosixPath) -> bool:
        posix = PurePosixPath(path) if isinstance(path, Path) else path
        return not any(part.startswith(".") for part in posix.parts) and not any(
            posix.is_relative_to(tree) for tree in _BROWSE_PRIVATE_TREES
        )

    @staticmethod
    def _windows_browse_visible(path: PureWindowsPath) -> bool:
        if not path.is_absolute() or not path.drive or len(path.parts) < 1:
            return False
        if ".." in path.parts:
            return False
        if any(part.startswith(".") for part in path.parts[1:]):
            return False
        if len(path.parts) >= 2 and path.parts[1].casefold() in _WINDOWS_PRIVATE_DIRS:
            return False
        return True

    async def _host_exec_bytes(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        on: str | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, bytes]:
        if not hasattr(self.bridge, "machine_exec"):
            raise CockpitError(
                "Host command execution is unavailable on this bridge",
                status_code=501,
                code="core_unavailable",
            )
        reply = await self.bridge.machine_exec(
            argv=argv, cwd=cwd, env=env, on=on, timeout=timeout
        )
        if not isinstance(reply, dict):
            raise ValueError("Host command did not complete successfully")
        if reply.get("timed_out"):
            raise CockpitError("Host command timed out", status_code=504, code="probe_timeout")
        if reply.get("truncated") or not isinstance(reply.get("stdout"), str):
            raise ValueError("Host command did not complete successfully")
        code = reply.get("code")
        if not isinstance(code, int):
            raise ValueError("Host command returned no exit code")
        return code, base64.b64decode(reply["stdout"], validate=True)

    async def _host_browse_records(
        self,
        argv: list[str],
        *,
        cwd: str | None = "/",
        on: str | None = None,
    ) -> list[str]:
        code, output = await self._host_exec_bytes(argv, cwd=cwd, on=on, timeout=5.0)
        if code != 0:
            raise ValueError(f"Host command exited with status {code}")
        if not output:
            return []
        if not output.endswith(b"\0"):
            raise ValueError("Incomplete host folder response")
        return [
            record.decode("utf-8", errors="surrogateescape")
            for record in output[:-1].split(b"\0")
        ]

    @staticmethod
    def _needs_host_home(paths: list[str | None]) -> bool:
        return any(
            raw and (raw == "~" or raw.startswith(("~/", "~\\")))
            for raw in paths
        )

    @staticmethod
    def _host_path(raw: str | None, home: PurePosixPath | Path | None) -> PurePosixPath | None:
        if not raw or "\0" in raw:
            return None
        if raw == "~" or raw.startswith("~/"):
            if home is None:
                return None
            base = PurePosixPath(home)
            tail = [part for part in raw[2:].split("/") if part]
            return base.joinpath(*tail)
        path = PurePosixPath(raw)
        return path if path.is_absolute() else None

    @staticmethod
    def _windows_host_path(raw: str | None, home: PureWindowsPath | None) -> PureWindowsPath | None:
        if not raw or "\0" in raw:
            return None
        if raw == "~" or raw.startswith(("~/", "~\\")):
            if home is None:
                return None
            tail = [part for part in re.split(r"[/\\]+", raw[2:]) if part]
            return home.joinpath(*tail)
        path = PureWindowsPath(raw)
        return path if path.is_absolute() and path.drive else None

    @classmethod
    def _remote_path(
        cls, raw: str | None, home: str | None, *, target_os: str = "linux"
    ) -> str | None:
        if not raw or "\0" in raw:
            return None
        if target_os == "windows":
            win_home = PureWindowsPath(home) if home else None
            resolved = cls._windows_host_path(raw, win_home)
            return str(resolved) if resolved is not None else None
        unix_home = PurePosixPath(home) if home else None
        resolved_u = cls._host_path(raw, unix_home)
        return str(resolved_u) if resolved_u is not None else None

    async def browse_folders(self, path: str | None, *, on: str | None = None) -> dict[str, Any]:
        """List folders on the Core host (remote/Docker/peer/Windows) or local filesystem."""
        use_host = self._uses_core_host_fs(on=on) or (
            os.name == "nt" and hasattr(self.bridge, "machine_exec")
        )
        if not use_host:
            cfg = await asyncio.to_thread(load_effective_project_config, self.project_root)
            return await asyncio.to_thread(self._browse_local_folders, path, cfg.projects)
        try:
            return await self._browse_host_folders(path, on=on)
        except CockpitError as exc:
            if exc.code == "folder_forbidden":
                raise
            raise CockpitError(
                "This folder is not available from the Cockpit. It may be missing, "
                "unreadable, or the host hc connection may be unavailable.",
                status_code=404,
                code="folder_unavailable",
            ) from None
        except (OSError, ValueError):
            raise CockpitError(
                "This folder is not available from the Cockpit. It may be missing, "
                "unreadable, or the host hc connection may be unavailable.",
                status_code=404,
                code="folder_unavailable",
            ) from None

    @staticmethod
    def _windows_local_drives() -> list[str]:
        """Return all existing Windows drive roots A:\\ through Z:\\ (including mapped drives)."""
        drives: list[str] = []
        bitmask = 0
        try:
            import ctypes

            bitmask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
        except (AttributeError, ImportError, OSError):
            bitmask = 0
        if bitmask:
            for i in range(26):
                if bitmask & (1 << i):
                    drives.append(f"{chr(65 + i)}:\\")
            return drives
        for i in range(26):
            root = f"{chr(65 + i)}:\\"
            try:
                if os.path.exists(root):
                    drives.append(root)
            except OSError:
                continue
        return drives

    def _browse_local_folders(self, path: str | None, projects: ProjectsConfig) -> dict[str, Any]:
        configured = [
            self.project_root, projects.default_folder, *(f.path for f in projects.favorites)
        ]
        roots: dict[Path, Path] = {}
        for raw in configured:
            if not raw:
                continue
            try:
                folder = Path(raw).expanduser().absolute()
                resolved = folder.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if self._browse_visible(folder) and self._browse_visible(resolved):
                roots[folder] = resolved

        if path is None or not path.strip():
            if os.name == "nt":
                drives = self._windows_local_drives()
                return {
                    "path": None,
                    "parent": None,
                    "directories": [
                        {"name": drive, "path": drive}
                        for drive in drives[:MAX_BROWSE_ENTRIES]
                    ],
                    "truncated": len(drives) > MAX_BROWSE_ENTRIES,
                }
            return {
                "path": None,
                "parent": None,
                "directories": [
                    {"name": str(root), "path": str(root)}
                    for root in list(roots)[:MAX_BROWSE_ENTRIES]
                ],
                "truncated": len(roots) > MAX_BROWSE_ENTRIES,
            }

        def allowed(candidate: Path) -> bool:
            return self._browse_visible(candidate) and any(
                candidate.is_relative_to(root) for root in roots.values()
            )

        not_available = (
            "This folder is not available from the Cockpit. It may be missing, unreadable, "
            "or not a directory."
        )
        try:
            requested = Path(path).expanduser().absolute()
            if not self._browse_visible(requested):
                raise CockpitError(
                    "This folder is not available from the Cockpit: private path.",
                    status_code=403,
                    code="folder_forbidden",
                )
            current = requested.resolve()
            if not allowed(current):
                raise CockpitError(
                    "This folder is not available from the Cockpit: "
                    "outside the allowed browse roots.",
                    status_code=403,
                    code="folder_forbidden",
                )

            # Open the canonical path one component at a time without following links,
            # so replacing a directory after resolution cannot redirect the listing.
            flags = os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
            traverse = getattr(os, "O_PATH", os.O_RDONLY)
            parts = current.parts[1:]
            fd = os.open(current.anchor, flags | (traverse if parts else os.O_RDONLY))
            try:
                for index, part in enumerate(parts, start=1):
                    mode = traverse if index < len(parts) else os.O_RDONLY
                    child = os.open(part, flags | mode, dir_fd=fd)
                    os.close(fd)
                    fd = child
                directories = []
                truncated = False
                with os.scandir(fd) as entries:
                    for entry in entries:
                        child_path = current / entry.name
                        if not self._browse_visible(child_path) or not entry.is_dir(
                            follow_symlinks=False
                        ):
                            continue
                        if len(directories) == MAX_BROWSE_ENTRIES:
                            truncated = True
                            break
                        directories.append({"name": entry.name, "path": str(child_path)})
            finally:
                os.close(fd)
        except (OSError, RuntimeError, ValueError):
            raise CockpitError(not_available, status_code=404, code="folder_unavailable") from None

        parent = current.parent
        directories.sort(key=lambda entry: (entry["name"].casefold(), entry["name"]))
        return {
            "path": str(current),
            "parent": str(parent) if parent != current and allowed(parent) else None,
            "directories": directories,
            "truncated": truncated,
        }

    async def _browse_host_folders(
        self, path: str | None, *, on: str | None = None
    ) -> dict[str, Any]:
        forbidden = CockpitError(
            "This folder is not available from the Cockpit: private path or outside "
            "the host home folder.",
            status_code=403,
            code="folder_forbidden",
        )
        cleaned_path = path.strip() if isinstance(path, str) else ""
        if cleaned_path:
            if "\0" in cleaned_path:
                raise forbidden
            # Reject obviously unsafe/private/relative paths before any host I/O.
            if not self._needs_host_home([cleaned_path]):
                is_win_abs = PureWindowsPath(cleaned_path).is_absolute() and bool(
                    PureWindowsPath(cleaned_path).drive
                )
                is_unix_abs = cleaned_path.startswith("/")
                if not is_win_abs and not is_unix_abs:
                    raise forbidden
                if is_unix_abs:
                    candidate_unix = PurePosixPath(cleaned_path)
                    if (
                        candidate_unix.root != "/"
                        or "//" in cleaned_path
                        or ".." in candidate_unix.parts
                        or not self._browse_visible(candidate_unix)
                        or any(
                            candidate_unix.is_relative_to(tree)
                            for tree in _CONTAINER_BROWSE_TREES
                        )
                    ):
                        raise forbidden
                elif is_win_abs:
                    if not self._windows_browse_visible(PureWindowsPath(cleaned_path)):
                        raise forbidden

        profile = await self._probe_host_profile(on=on)
        target_os = profile.get("os") or "linux"
        home_str = profile.get("home") or ""
        if target_os == "windows":
            return await self._browse_windows_host_folders(
                cleaned_path or None, home_str=home_str, on=on, forbidden=forbidden
            )
        return await self._browse_unix_host_folders(
            cleaned_path or None, home_str=home_str, on=on, forbidden=forbidden
        )

    async def _browse_unix_host_folders(
        self,
        path: str | None,
        *,
        home_str: str,
        on: str | None,
        forbidden: CockpitError,
    ) -> dict[str, Any]:
        def visible(candidate: PurePosixPath) -> bool:
            return (
                candidate.root == "/"
                and ".." not in candidate.parts
                and self._browse_visible(candidate)
                and not any(candidate.is_relative_to(tree) for tree in _CONTAINER_BROWSE_TREES)
            )

        tilde_path = self._needs_host_home([path])
        requested: PurePosixPath | None = None
        if path and not tilde_path:
            requested = self._host_path(path, None)
            if requested is None or not visible(requested):
                raise forbidden

        async def resolve(folder: PurePosixPath) -> PurePosixPath:
            (raw,) = await self._host_browse_records(
                ["sh", "-c", _UNIX_CANONICALIZE_SCRIPT, "cockpit-realpath", str(folder)],
                cwd="/",
                on=on,
            )
            return PurePosixPath(raw)

        home = PurePosixPath(home_str)
        if home == PurePosixPath("/") or not visible(home):
            raise forbidden
        base = await resolve(home)
        if base == PurePosixPath("/") or not visible(base):
            raise forbidden

        if tilde_path:
            requested = self._host_path(path, home)
            if requested is None:
                raise forbidden
        current = base
        if requested is not None:
            if not visible(requested) or not (
                requested.is_relative_to(home) or requested.is_relative_to(base)
            ):
                raise forbidden
            if requested not in (home, base):
                current = await resolve(requested)

        def allowed(candidate: PurePosixPath) -> bool:
            return visible(candidate) and candidate.is_relative_to(base)

        if not allowed(current):
            raise forbidden
        names = await self._host_browse_records(
            [
                "sh",
                "-c",
                _UNIX_BROWSE_LIST_SCRIPT,
                "cockpit-browse",
                str(current),
                str(MAX_BROWSE_ENTRIES + 1),
            ],
            cwd="/",
            on=on,
        )
        directories = []
        for name in names:
            if name and not name.startswith(".") and "/" not in name and allowed(current / name):
                directories.append({"name": name, "path": str(current / name)})
        truncated = len(directories) > MAX_BROWSE_ENTRIES
        directories = directories[:MAX_BROWSE_ENTRIES]
        directories.sort(key=lambda entry: (entry["name"].casefold(), entry["name"]))
        parent = current.parent
        return {
            "path": str(current),
            "parent": str(parent) if parent != current and allowed(parent) else None,
            "directories": directories,
            "truncated": truncated,
        }

    async def _browse_windows_host_folders(
        self,
        path: str | None,
        *,
        home_str: str,
        on: str | None,
        forbidden: CockpitError,
    ) -> dict[str, Any]:
        if path is None:
            code, raw_stdout = await self._host_exec_bytes(
                ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_LIST_DRIVES_SCRIPT],
                on=on,
                timeout=5.0,
            )
            if code != 0:
                raise ValueError(f"Windows drive list exited with status {code}")
            payload = json.loads(raw_stdout.decode("utf-8", errors="replace") or "{}")
            raw_drives = payload.get("drives") if isinstance(payload, dict) else None
            if isinstance(raw_drives, str):
                drive_candidates = [raw_drives]
            elif isinstance(raw_drives, list):
                drive_candidates = [item for item in raw_drives if isinstance(item, str)]
            else:
                drive_candidates = []
            drives = sorted(
                {
                    f"{d[0].upper()}:\\"
                    for d in drive_candidates
                    if len(d) >= 2 and d[0].isascii() and d[0].isalpha() and d[1] == ":"
                }
            )
            return {
                "path": None,
                "parent": None,
                "directories": [
                    {"name": d, "path": d} for d in drives[:MAX_BROWSE_ENTRIES]
                ],
                "truncated": len(drives) > MAX_BROWSE_ENTRIES,
            }

        base = PureWindowsPath(home_str)
        if not self._windows_browse_visible(base):
            raise forbidden

        def allowed(candidate: PureWindowsPath) -> bool:
            return self._windows_browse_visible(candidate)

        requested = self._windows_host_path(path, base)
        if requested is None or not allowed(requested):
            raise forbidden
        target = requested

        code, raw_stdout = await self._host_exec_bytes(
            ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_BROWSE_SCRIPT],
            env={
                "AIHEAD_TARGET": str(target),
                "AIHEAD_LIMIT": str(MAX_BROWSE_ENTRIES + 1),
            },
            on=on,
            timeout=5.0,
        )
        if code == 3:
            raise forbidden
        if code != 0:
            raise ValueError(f"Windows folder browse exited with status {code}")
        payload = json.loads(raw_stdout.decode("utf-8", errors="replace") or "{}")
        if not isinstance(payload, dict) or not isinstance(payload.get("path"), str):
            raise ValueError("Invalid Windows folder browse payload")
        actual = PureWindowsPath(payload["path"])
        if not allowed(actual):
            raise forbidden
        raw_dirs = payload.get("directories")
        if isinstance(raw_dirs, str):
            names = [raw_dirs]
        elif isinstance(raw_dirs, list):
            names = [item for item in raw_dirs if isinstance(item, str)]
        else:
            names = []
        directories = []
        for name in names:
            if (
                name
                and not name.startswith(".")
                and "/" not in name
                and "\\" not in name
                and allowed(actual / name)
            ):
                directories.append({"name": name, "path": str(actual / name)})
        truncated = len(directories) > MAX_BROWSE_ENTRIES
        directories = directories[:MAX_BROWSE_ENTRIES]
        directories.sort(key=lambda entry: (entry["name"].casefold(), entry["name"]))
        parent = actual.parent
        return {
            "path": str(actual),
            "parent": str(parent) if parent != actual and allowed(parent) else None,
            "directories": directories,
            "truncated": truncated,
        }

    async def _resolve_host_dir(
        self, target: str, *, target_os: str = "linux", on: str | None = None
    ) -> PurePath:
        try:
            if target_os == "windows":
                code, raw = await self._host_exec_bytes(
                    ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_RESOLVE_DIR_SCRIPT],
                    env={"AIHEAD_TARGET": target},
                    on=on,
                    timeout=5.0,
                )
                if code != 0:
                    raise ValueError(f"Host directory check exited with status {code}")
                text = raw.decode("utf-8", errors="replace").strip()
                if not text or text == "MISSING" or not PureWindowsPath(text).is_absolute():
                    raise CockpitError(
                        "Working directory does not exist", status_code=400, code="bad_request"
                    )
                return PureWindowsPath(text)
            records = await self._host_browse_records(
                ["sh", "-c", _UNIX_RESOLVE_DIR_SCRIPT, "cockpit-cwd", target],
                cwd="/",
                on=on,
            )
        except CockpitError as exc:
            if exc.status_code == 400:
                raise
            raise CockpitError(
                f"Core host is unavailable: {exc}",
                status_code=503,
                code="core_unavailable",
            ) from exc
        except (OSError, ValueError) as exc:
            raise CockpitError(
                f"Core host is unavailable: {exc}",
                status_code=503,
                code="core_unavailable",
            ) from exc
        if len(records) != 1 or records[0] == "MISSING":
            raise CockpitError(
                "Working directory does not exist", status_code=400, code="bad_request"
            )
        resolved = PurePosixPath(records[0])
        if not resolved.is_absolute():
            raise CockpitError(
                "Working directory does not exist", status_code=400, code="bad_request"
            )
        return resolved

    async def _resolve_launch_cwd(self, cwd: str | None, *, on: str | None = None) -> PurePath:
        if cwd is not None and not isinstance(cwd, str):
            raise CockpitError(
                "Working directory does not exist", status_code=400, code="bad_request"
            )
        cleaned = cwd.strip() if isinstance(cwd, str) else ""
        if not self._uses_core_host_fs(on=on):
            if not cleaned:
                return self.project_root
            try:
                folder = Path(cleaned).expanduser().resolve()
                if folder.is_dir():
                    return folder
            except (OSError, RuntimeError, ValueError):
                pass
            raise CockpitError(
                "Working directory does not exist", status_code=400, code="bad_request"
            )

        profile: dict[str, str] | None = None

        async def get_profile() -> dict[str, str]:
            nonlocal profile
            if profile is None:
                try:
                    profile = await self._probe_host_profile(on=on)
                except (CockpitError, OSError, ValueError) as exc:
                    raise CockpitError(
                        f"Core host is unavailable: {exc}",
                        status_code=503,
                        code="core_unavailable",
                    ) from exc
            return profile

        if cleaned:
            if "\0" in cleaned:
                raise CockpitError(
                    "Working directory does not exist", status_code=400, code="bad_request"
                )
            host_profile = await get_profile()
            target_os = host_profile.get("os") or "linux"
            host_home = host_profile.get("home") or None
            target = self._remote_path(cleaned, host_home, target_os=target_os)
            if target is None:
                raise CockpitError(
                    "Working directory does not exist", status_code=400, code="bad_request"
                )
            return await self._resolve_host_dir(target, target_os=target_os, on=on)

        cfg = await asyncio.to_thread(load_effective_project_config, self.project_root)
        configured_default = cfg.projects.default_folder
        host_profile = await get_profile()
        target_os = host_profile.get("os") or "linux"
        host_home = host_profile.get("home") or None
        if configured_default:
            default_target = self._remote_path(configured_default, host_home, target_os=target_os)
            if default_target is not None:
                try:
                    return await self._resolve_host_dir(
                        default_target, target_os=target_os, on=on
                    )
                except CockpitError as exc:
                    if exc.status_code != 400:
                        raise

        project_root_posix = PurePosixPath(str(self.project_root))
        if (
            target_os != "windows"
            and project_root_posix.is_absolute()
            and not any(
                project_root_posix.is_relative_to(tree) for tree in _CONTAINER_BROWSE_TREES
            )
        ):
            try:
                return await self._resolve_host_dir(
                    str(project_root_posix), target_os=target_os, on=on
                )
            except CockpitError as exc:
                if exc.status_code != 400:
                    raise

        if not host_home:
            raise CockpitError(
                "Core host is unavailable: failed to resolve home directory",
                status_code=503,
                code="core_unavailable",
            )
        if target_os == "windows":
            return PureWindowsPath(host_home)
        return PurePosixPath(host_home)

    def _effective_config_path_for_launch(
        self, resolved_cwd: PurePath, *, on: str | None = None
    ) -> Path:
        if (
            self._uses_core_host_fs(on=on)
            or not isinstance(resolved_cwd, Path)
            or self._explicit_config_path
            or self.config_path.is_file()
        ):
            return self.config_path
        return find_project_config_path(resolved_cwd) or self.config_path

    def _apply_live_models_cache(self, catalog: ModelCatalog) -> None:
        with self._live_models_cache_lock:
            snapshot = list(self._live_models_cache.items())
        for kind_key, (options, _refreshed_at) in snapshot:
            if options:
                catalog.merge_live_models(kind_key, options)

    def _build_model_catalog(
        self,
        cfg: HerdrMasterConfig | None = None,
        squad: Any = None,
    ) -> ModelCatalog:
        catalog = discover_model_catalog(cfg, squad, probe_live=False)
        self._apply_live_models_cache(catalog)
        return catalog

    def _cached_live_model_ids(self, harness: str) -> list[str]:
        with self._live_models_cache_lock:
            entry = self._live_models_cache.get(harness)
        if not entry:
            return []
        return [str(opt.value) for opt in entry[0] if opt.value]

    def _cached_live_refreshed_at(self) -> dict[str, int]:
        with self._live_models_cache_lock:
            return {k: ts for k, (_opts, ts) in self._live_models_cache.items()}

    def _effective_harness_models(self, state: Any) -> dict[str, list[str]]:
        """Resolve suggested models per harness (core -> ratings/live fallback)."""
        result: dict[str, list[str]] = {}
        for kind in HarnessKind:
            harness = kind.value
            if harness in state.disabled_harnesses:
                continue
            allowed = core_allowlist_for_harness(state.available, harness)
            if allowed is not None:
                result[harness] = list(allowed)
            else:
                rated = sorted((state.ratings.get(harness) or {}).keys())
                cached_live = self._cached_live_model_ids(harness)
                combined = list(dict.fromkeys([*rated, *cached_live]))
                if combined:
                    result[harness] = combined
        return result

    def _known_harness_models(self, cfg: Any, state: Any) -> dict[str, list[str]]:
        """Resolve known selectable models across all catalog harnesses (including disabled)."""
        catalog = self._build_model_catalog(cfg)
        result: dict[str, list[str]] = {}
        for kind in HarnessKind:
            harness = kind.value
            seen: set[str] = set()
            models: list[str] = []
            for model_id in (
                *(opt.value for opt in catalog.models(harness, mode="core")),
                *(core_allowlist_for_harness(state.available, harness) or ()),
                *sorted((state.ratings.get(harness) or {}).keys()),
            ):
                if model_id and model_id not in seen:
                    seen.add(model_id)
                    models.append(model_id)
            result[harness] = models
        return result

    def _settings_config_path(self) -> Path:
        """Resolve the editable .herdr-master.toml target, matching `aihead --setup`."""
        if self._explicit_config_path or self.config_path.is_file():
            return self.config_path
        return find_project_config_path(self.project_root) or self.config_path

    @staticmethod
    def _config_revision(path: Path) -> str:
        if not path.is_file():
            return ""
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _binding_dict(binding: HarnessBinding) -> dict[str, Any]:
        return {
            "kind": binding.kind.value,
            "model": binding.model,
            "effort": effort_str(binding),
        }

    @staticmethod
    def _serialize_rating(rating: ModelRating) -> dict[str, Any]:
        data = rating.model_dump(mode="json")
        data["effective_worker_tier"] = effective_worker_tier(rating)
        data["context_window_formatted"] = format_context_window(rating.context_window)
        return data

    @staticmethod
    def _serialize_model_options(options: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for opt in options:
            val = str(opt.value)
            out.append(
                {
                    "value": val,
                    "label": str(opt.label),
                    "detail": str(opt.detail or ""),
                    "default_worker_tier": default_worker_tier_for_model(val),
                }
            )
        return out

    @staticmethod
    def _parse_binding_input(
        raw: Any,
        *,
        field_key: str,
        label: str | None = None,
        allow_empty_model: bool = False,
    ) -> HarnessBinding:
        if not isinstance(raw, dict):
            raise SetupValidationError(
                f"Invalid binding payload for {field_key}.",
                field_errors={field_key: "Expected a binding object with kind and model."},
            )
        raw_kind = str(raw.get("kind") or "").strip().lower()
        try:
            kind = HarnessKind(raw_kind)
        except ValueError as exc:
            raise SetupValidationError(
                f"Unsupported harness '{raw_kind}' for {field_key}.",
                field_errors={field_key: f"Unsupported harness '{raw_kind}'."},
            ) from exc
        raw_model = raw.get("model")
        model = str(raw_model).strip() if raw_model is not None else ""
        if not model and not allow_empty_model:
            raise SetupValidationError(
                f"Model is required for {field_key}.",
                field_errors={field_key: "Model must not be empty."},
            )
        raw_effort = raw.get("effort")
        eff_text = str(raw_effort).strip().lower() if raw_effort is not None else ""
        if eff_text in ("", "none", "default"):
            effort = None
        else:
            try:
                effort = effort_enum(eff_text)
            except ValueError as exc:
                raise SetupValidationError(
                    f"Unsupported effort '{raw_effort}' for {field_key}.",
                    field_errors={field_key: f"Unsupported effort '{raw_effort}'."},
                ) from exc
        return HarnessBinding(kind=kind, model=model, effort=effort, label=label)

    @staticmethod
    def _reconcile_orchestration(cfg: HerdrMasterConfig, catalog: ModelCatalog) -> None:
        orch = cfg.orchestration
        host = orch.harness.value
        model_mode = "core" if (host == "agy" and orch.agy_mode == "swarm") else "native"
        models = catalog.models(host, mode=model_mode, current=None)
        valid_values = {str(opt.value) for opt in models}
        defaults = DEFAULT_ORCHESTRATION_MODELS.get(host, {})
        for role in ("scout", "architect", "reviewer"):
            cur_model = getattr(orch, f"{role}_model")
            if not cur_model or (valid_values and cur_model not in valid_values):
                default_for_role = defaults.get(role)
                if default_for_role and valid_values and default_for_role not in valid_values:
                    default_for_role = None
                fallback = default_for_role or (str(models[0].value) if models else "")
                setattr(orch, f"{role}_model", fallback)
            eff_options = catalog.efforts(
                host, getattr(orch, f"{role}_model") or "", mode=model_mode, allow_none=True
            )
            allowed_effs = [opt.value for opt in eff_options]
            if getattr(orch, f"{role}_effort") not in allowed_effs:
                setattr(orch, f"{role}_effort", None)

    def _effective_stt_config(self) -> tuple[STTConfig, list[str]]:
        target = self._settings_config_path()
        eff_cfg = load_effective_project_config(target)
        return resolve_stt_env_overrides(eff_cfg.stt)

    def get_stt_status(self) -> dict[str, Any]:
        """Lightweight STT capability/status payload for the Terminals view."""
        try:
            eff_stt, _overrides = self._effective_stt_config()
            resolved_provider = resolve_provider_kind(eff_stt)
        except (STTError, ValidationError, ValueError):
            eff_stt = STTConfig()
            resolved_provider = "wyoming"
        return {
            "enabled": bool(eff_stt.enabled),
            "provider": eff_stt.provider,
            "resolved_provider": resolved_provider,
            "auto_send": bool(eff_stt.auto_send),
            "language": eff_stt.language,
            "max_seconds": int(eff_stt.max_seconds),
        }

    async def transcribe_stt(
        self,
        audio_bytes: bytes,
        *,
        content_type: str = "",
        language: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe uploaded audio bytes via the configured STT provider."""
        try:
            eff_stt, _overrides = self._effective_stt_config()
        except (ValidationError, ValueError) as exc:
            raise STTError(str(exc), status_code=400, code="invalid_config") from exc
        if not eff_stt.enabled:
            raise STTError(
                "Speech-to-text is disabled. Enable it in Settings -> Voice / STT.",
                status_code=501,
                code="stt_disabled",
            )
        provider = build_stt_provider(eff_stt, secrets_store=self.stt_secrets)
        result = await provider.transcribe(
            audio_bytes,
            content_type=content_type,
            language=language,
        )
        return result.to_dict()

    async def test_stt_connection(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Test connectivity to the saved or draft STT backend (sanitized)."""
        data = payload if isinstance(payload, dict) else {}
        try:
            eff_stt, _overrides = self._effective_stt_config()
        except (ValidationError, ValueError) as exc:
            raise STTError(str(exc), status_code=400, code="invalid_config") from exc

        merged = eff_stt.model_dump()
        for key in (
            "provider",
            "uri",
            "model",
            "language",
            "allowed_languages",
            "timeout_seconds",
            "max_seconds",
        ):
            if key in data and data[key] is not None:
                merged[key] = data[key]
        try:
            test_cfg = STTConfig.model_validate(merged)
        except (ValidationError, ValueError) as exc:
            raise STTError(
                "Invalid STT configuration for connection test.",
                status_code=400,
                code="invalid_config",
            ) from exc

        raw_key = data.get("api_key")
        api_key_override = raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
        clear_key = bool(data.get("clear_api_key", False))
        secrets_store = None if clear_key else self.stt_secrets
        provider = build_stt_provider(
            test_cfg,
            secrets_store=secrets_store,
            api_key_override=api_key_override,
        )
        return await provider.test_connection()

    def get_settings(self) -> dict[str, Any]:
        """Return full editable configuration parity payload for the Web Cockpit Settings view."""
        target = self._settings_config_path()
        cfg = load_project_config(target)
        squad = squad_from_project_config(cfg)
        effective = load_effective_models_state(
            target,
            project_cfg=cfg,
            inherit_ancestors=True,
            apply_run_config=False,
        )
        catalog = self._build_model_catalog(cfg, squad)

        available_source = "none"
        if cfg.models.available is not None:
            available_source = "project file"
        elif effective.available is not None:
            available_source = "inherited"
            for anc_path in reversed(effective.inherited_paths):
                try:
                    anc_cfg = load_project_config(anc_path)
                except Exception:
                    continue
                if anc_cfg.models.available is not None:
                    available_source = f"inherited from {anc_path}"
                    break

        host_detected = (self._host_capabilities or {}).get("harnesses") or {}

        def _is_installed(kind: str) -> bool:
            if host_detected:
                return bool(host_detected.get(kind))
            return shutil.which(kind) is not None

        herdr_harnesses = [
            {
                "value": str(opt.value),
                "label": str(opt.detail or opt.label),
                "installed": _is_installed(str(opt.value)),
            }
            for opt in catalog.harnesses(mode="core")
        ]
        native_harnesses = [
            {"value": str(opt.value), "label": str(opt.detail or opt.label)}
            for opt in catalog.harnesses(mode="native")
        ]

        herdr_models: dict[str, list[dict[str, Any]]] = {}
        efforts_by_harness: dict[str, dict[str, list[str]]] = {}
        for kind in supported_harnesses(mode="core"):
            herdr_models[kind] = self._serialize_model_options(
                catalog.models(kind, mode="core", current=None)
            )
            efforts_by_harness[kind] = {
                "herdr": list(_allowed_efforts(kind, "", mode="core")),
                "native": list(_allowed_efforts(kind, "", mode="native")),
                "flash_base": list(_allowed_efforts(kind, _FLASH_BASE, mode="core"))
                if kind == "agy"
                else [],
            }
        native_models: dict[str, list[dict[str, Any]]] = {}
        for kind in supported_harnesses(mode="native"):
            native_models[kind] = self._serialize_model_options(
                catalog.models(kind, mode="native", current=None)
            )

        orch = cfg.orchestration
        orch_profiles: dict[str, dict[str, Any]] = {}
        for h_kind in supported_harnesses(mode="native"):
            settings = orch.for_harness(h_kind)
            orch_profiles[h_kind] = {
                "scout_model": settings.scout_model or "",
                "scout_effort": settings.scout_effort,
                "architect_model": settings.architect_model or "",
                "architect_effort": settings.architect_effort,
                "reviewer_model": settings.reviewer_model or "",
                "reviewer_effort": settings.reviewer_effort,
            }

        ergo_custom = bool(cfg.ergo and cfg.ergo.coordinator)
        ergo_coord = (
            cfg.ergo.coordinator
            if ergo_custom and cfg.ergo and cfg.ergo.coordinator
            else squad.scout
        )
        ergo_worker_mode = cfg.ergo.worker_mode if cfg.ergo is not None else "inherit"

        council_members = [
            {
                "label": m.label or f"council-{idx + 1}",
                "description": m.description or "",
                "kind": m.kind.value,
                "model": m.model,
                "effort": effort_str(m),
                "enabled": bool(m.enabled),
                "order": m.order,
            }
            for idx, m in enumerate(cfg.council.members)
        ]

        harnesses_map = dict(cfg.models.harnesses)
        effective_harnesses_map = {
            kind: is_harness_enabled(effective.harnesses, kind)
            for kind in supported_harnesses(mode="core")
        }

        effective_ratings_json: dict[str, dict[str, Any]] = {}
        for h_key, h_ratings in effective.ratings.items():
            effective_ratings_json[h_key] = {
                mid: self._serialize_rating(rating) for mid, rating in h_ratings.items()
            }

        local_billing = dict(cfg.models.evaluation.billing) if cfg.models.evaluation else {}
        effective_billing = {
            kind: effective.evaluation.billing_for(kind)
            for kind in supported_harnesses(mode="core")
        }

        eff_full_cfg = load_effective_project_config(target)
        try:
            eff_stt, stt_env_overrides = resolve_stt_env_overrides(eff_full_cfg.stt)
        except (ValidationError, ValueError):
            eff_stt = eff_full_cfg.stt
            stt_env_overrides = []
        stt_key_status = self.stt_secrets.status()

        return {
            "config_path": str(target),
            "config_exists": target.is_file(),
            "inherited_paths": [str(p) for p in effective.inherited_paths],
            "revision": self._config_revision(target),
            "values": {
                "aihead": {
                    "binding": self._binding_dict(cfg.ai_head.binding),
                    "enabled": bool(cfg.ai_head.enabled),
                    "autonomy": cfg.ai_head.autonomy,
                    "brief_before_action": bool(cfg.ai_head.brief_before_action),
                    "dangerously_skip_permissions": bool(cfg.ai_head.dangerously_skip_permissions),
                    "automode": bool(cfg.ai_head.automode),
                    "use_merge_requests": bool(cfg.ai_head.use_merge_requests),
                    "routing_profile": cfg.ai_head.routing_profile,
                },
                "delegation": self._binding_dict(cfg.delegation),
                "ergo": {
                    "custom_coordinator": ergo_custom,
                    "coordinator": self._binding_dict(ergo_coord),
                    "scout": self._binding_dict(squad.scout),
                    "architect": self._binding_dict(squad.architect),
                    "reviewer": self._binding_dict(squad.reviewer),
                    "worker_mode": ergo_worker_mode,
                },
                "orchestration": {
                    "harness": orch.harness.value,
                    "agy_mode": orch.agy_mode,
                    "worker_mode": orch.worker_mode,
                    "profiles": orch_profiles,
                },
                "council": {
                    "coordinator": self._binding_dict(cfg.council.coordinator),
                    "scout": self._binding_dict(cfg.council.scout),
                    "members": council_members,
                },
                "available": {
                    "local": (
                        cfg.models.available.model_dump(mode="json", exclude_none=True)
                        if cfg.models.available is not None
                        else None
                    ),
                    "effective": (
                        effective.available.model_dump(mode="json", exclude_none=True)
                        if effective.available is not None
                        else None
                    ),
                    "source": available_source,
                },
                "evaluation": {
                    "billing": local_billing,
                    "effective_billing": effective_billing,
                },
                "ratings": {
                    "effective": effective_ratings_json,
                },
                "harnesses": harnesses_map,
                "effective_harnesses": effective_harnesses_map,
                "stt": {
                    "enabled": bool(eff_stt.enabled),
                    "provider": eff_stt.provider,
                    "uri": eff_stt.uri,
                    "model": eff_stt.model,
                    "language": eff_stt.language,
                    "allowed_languages": list(eff_stt.allowed_languages),
                    "timeout_seconds": float(eff_stt.timeout_seconds),
                    "max_seconds": int(eff_stt.max_seconds),
                    "auto_send": bool(eff_stt.auto_send),
                    "api_key_set": bool(stt_key_status["api_key_set"]),
                    "api_key_source": stt_key_status["api_key_source"],
                    "env_overrides": list(stt_env_overrides),
                },
            },
            "catalog": {
                "herdr_harnesses": herdr_harnesses,
                "native_harnesses": native_harnesses,
                "herdr_models": herdr_models,
                "native_models": native_models,
                "efforts_by_harness": efforts_by_harness,
                "flash_base": _FLASH_BASE,
                "encoded_effort_suffixes": list(ENCODED_EFFORT_SUFFIXES),
                "default_orchestration_models": DEFAULT_ORCHESTRATION_MODELS,
                "worker_tier_labels": {str(k): v for k, v in WORKER_TIER_LABELS.items()},
                "billing_tiers": list(BILLING_TIERS),
                "routing_profiles": list(ROUTING_PROFILES),
                "worker_modes": list(WORKER_MODES),
                "stt_providers": list(STT_PROVIDERS),
                "live_models_refreshed_at": self._cached_live_refreshed_at(),
            },
        }

    async def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and atomically persist full Cockpit settings to .herdr-master.toml."""
        if not isinstance(payload, dict):
            raise CockpitError("Expected a JSON object.", status_code=400, code="bad_request")
        values = payload.get("values") if "values" in payload else payload
        if not isinstance(values, dict):
            raise CockpitError("values must be a JSON object.", status_code=400, code="bad_request")

        expected_revision = payload.get("expected_revision")
        if expected_revision is not None and not isinstance(expected_revision, str):
            raise CockpitError(
                "expected_revision must be a string.", status_code=400, code="bad_request"
            )

        async with self._config_lock:
            target = self._settings_config_path()
            current_rev = self._config_revision(target)
            if expected_revision is not None and expected_revision != current_rev:
                raise CockpitError(
                    "Configuration file changed on disk since it was loaded. "
                    "Reload settings and try again.",
                    status_code=409,
                    code="conflict",
                )

            cfg = load_project_config(target)
            squad = squad_from_project_config(cfg)

            ergo_custom = bool(cfg.ergo and cfg.ergo.coordinator)
            ergo_coord = (
                cfg.ergo.coordinator.model_copy(deep=True)
                if ergo_custom and cfg.ergo and cfg.ergo.coordinator
                else squad.scout.model_copy(update={"label": "ergo-coordinator"})
            )
            ergo_worker_mode = cfg.ergo.worker_mode if cfg.ergo is not None else "inherit"

            pending_stt_api_key: str | None = None
            pending_stt_clear_api_key = False

            try:
                # 1. AiHead
                if "aihead" in values:
                    ah_in = values["aihead"]
                    if not isinstance(ah_in, dict):
                        raise SetupValidationError(
                            "aihead must be an object.", field_errors={"aihead": "Invalid object."}
                        )
                    if "binding" in ah_in:
                        cfg.ai_head.binding = self._parse_binding_input(
                            ah_in["binding"], field_key="aihead.binding", label="ai-head"
                        )
                    for legacy_key in ("split", "close_foreign_tabs"):
                        if legacy_key in ah_in:
                            raise SetupValidationError(
                                f"Legacy setting 'aihead.{legacy_key}' has been removed; "
                                "Herdr Core is the only supported backend.",
                                field_errors={
                                    f"aihead.{legacy_key}": (
                                        "Removed legacy Herdr workspace/pane/tab setting."
                                    )
                                },
                            )
                    for bool_key in (
                        "enabled",
                        "brief_before_action",
                        "dangerously_skip_permissions",
                        "automode",
                        "use_merge_requests",
                    ):
                        if bool_key in ah_in:
                            if not isinstance(ah_in[bool_key], bool):
                                raise SetupValidationError(
                                    f"aihead.{bool_key} must be a boolean.",
                                    field_errors={f"aihead.{bool_key}": "Must be true or false."},
                                )
                            setattr(cfg.ai_head, bool_key, ah_in[bool_key])
                    if "mode" in ah_in:
                        raw_mode = ah_in["mode"]
                        if raw_mode in (None, "", "auto"):
                            cfg.ai_head.mode = None
                        else:
                            mode_str = str(raw_mode).strip().lower()
                            if mode_str == "herdr":
                                raise SetupValidationError(
                                    "Legacy 'herdr' execution mode has been removed; "
                                    "Herdr Core is the only supported backend.",
                                    field_errors={
                                        "aihead.mode": (
                                            "Legacy 'herdr' mode is no longer supported; "
                                            "use auto or cli."
                                        )
                                    },
                                )
                            if mode_str != "cli":
                                raise SetupValidationError(
                                    f"Unsupported execution mode '{raw_mode}'.",
                                    field_errors={"aihead.mode": "Expected auto or cli."},
                                )
                            cfg.ai_head.mode = mode_str
                    if "autonomy" in ah_in:
                        autonomy = str(ah_in["autonomy"]).strip().lower()
                        if autonomy not in ("routine", "ask"):
                            raise SetupValidationError(
                                f"Unsupported autonomy '{ah_in['autonomy']}'.",
                                field_errors={"aihead.autonomy": "Expected routine or ask."},
                            )
                        cfg.ai_head.autonomy = autonomy
                    if "routing_profile" in ah_in:
                        try:
                            cfg.ai_head.routing_profile = validate_routing_profile(
                                ah_in["routing_profile"]
                            )
                        except ValueError as exc:
                            raise SetupValidationError(
                                str(exc), field_errors={"aihead.routing_profile": str(exc)}
                            ) from exc

                # 1b. Delegation
                if "delegation" in values:
                    cfg.delegation = self._parse_binding_input(
                        values["delegation"],
                        field_key="delegation",
                        allow_empty_model=True,
                    )

                # 2. Ergo & Squad Roles
                if "ergo" in values:
                    ergo_in = values["ergo"]
                    if not isinstance(ergo_in, dict):
                        raise SetupValidationError(
                            "ergo must be an object.", field_errors={"ergo": "Invalid object."}
                        )
                    if "custom_coordinator" in ergo_in:
                        ergo_custom = bool(ergo_in["custom_coordinator"])
                    if "coordinator" in ergo_in and ergo_custom:
                        ergo_coord = self._parse_binding_input(
                            ergo_in["coordinator"],
                            field_key="ergo.coordinator",
                            label="ergo-coordinator",
                        )
                    for role in ("scout", "architect", "reviewer"):
                        if role in ergo_in:
                            setattr(
                                squad,
                                role,
                                self._parse_binding_input(
                                    ergo_in[role], field_key=f"ergo.{role}", label=role
                                ),
                            )
                    if "worker_mode" in ergo_in:
                        try:
                            ergo_worker_mode = validate_worker_mode(ergo_in["worker_mode"])
                        except ValueError as exc:
                            raise SetupValidationError(
                                str(exc), field_errors={"ergo.worker_mode": str(exc)}
                            ) from exc

                # 3. Orchestration
                if "orchestration" in values:
                    orch_in = values["orchestration"]
                    if not isinstance(orch_in, dict):
                        raise SetupValidationError(
                            "orchestration must be an object.",
                            field_errors={"orchestration": "Invalid object."},
                        )
                    if "harness" in orch_in:
                        new_h = str(orch_in["harness"]).strip().lower()
                        if new_h not in supported_harnesses(mode="native"):
                            raise SetupValidationError(
                                f"Orchestration harness '{new_h}' does not support native mode.",
                                field_errors={
                                    "orchestration.harness": (
                                        "Select a native-capable harness "
                                        "(agy, pi, claude, opencode)."
                                    )
                                },
                            )
                        if new_h != cfg.orchestration.harness.value:
                            cfg.orchestration.switch_harness(new_h, set_as_default=True)
                    if "agy_mode" in orch_in:
                        agy_mode = str(orch_in["agy_mode"]).strip().lower()
                        if agy_mode not in ("subagents", "swarm"):
                            raise SetupValidationError(
                                f"Unsupported agy_mode '{orch_in['agy_mode']}'.",
                                field_errors={
                                    "orchestration.agy_mode": "Expected subagents or swarm."
                                },
                            )
                        cfg.orchestration.agy_mode = agy_mode
                    if "worker_mode" in orch_in:
                        try:
                            cfg.orchestration.worker_mode = validate_worker_mode(
                                orch_in["worker_mode"]
                            )
                        except ValueError as exc:
                            raise SetupValidationError(
                                str(exc), field_errors={"orchestration.worker_mode": str(exc)}
                            ) from exc

                # 4. Council
                if "council" in values:
                    c_in = values["council"]
                    if not isinstance(c_in, dict):
                        raise SetupValidationError(
                            "council must be an object.",
                            field_errors={"council": "Invalid object."},
                        )
                    if "coordinator" in c_in:
                        cfg.council.coordinator = self._parse_binding_input(
                            c_in["coordinator"],
                            field_key="council.coordinator",
                            label="coordinator",
                        )
                    if "scout" in c_in:
                        cfg.council.scout = self._parse_binding_input(
                            c_in["scout"], field_key="council.scout", label="scout"
                        )
                    if "members" in c_in:
                        raw_members = c_in["members"]
                        if not isinstance(raw_members, list):
                            raise SetupValidationError(
                                "council.members must be a list.",
                                field_errors={"council.members": "Expected a list of members."},
                            )
                        members: list[CouncilMember] = []
                        for idx, raw_m in enumerate(raw_members):
                            if not isinstance(raw_m, dict):
                                raise SetupValidationError(
                                    f"Council member #{idx + 1} must be an object.",
                                    field_errors={f"council.members.{idx}": "Invalid member."},
                                )
                            label = str(raw_m.get("label") or f"council-{idx + 1}").strip()
                            parsed = self._parse_binding_input(
                                raw_m, field_key=f"council.members.{idx}", label=label
                            )
                            members.append(
                                CouncilMember(
                                    kind=parsed.kind,
                                    model=parsed.model,
                                    effort=parsed.effort,
                                    label=label,
                                    description=str(raw_m.get("description") or ""),
                                    enabled=bool(raw_m.get("enabled", True)),
                                    order=idx,
                                )
                            )
                        cfg.council.members = members

                # 5. Available allowlists & coder scopes
                if "available" in values:
                    avail_in = values["available"]
                    if avail_in is None:
                        cfg.models.available = None
                    elif isinstance(avail_in, dict):
                        # Accept either raw AvailableModels dict or wrapper {"local": ...}
                        raw_avail = avail_in["local"] if "local" in avail_in else avail_in
                        if raw_avail is None or raw_avail == {}:
                            cfg.models.available = None
                        else:
                            cfg.models.available = AvailableModels.model_validate(raw_avail)
                    else:
                        raise SetupValidationError(
                            "available must be an object or null.",
                            field_errors={"available": "Invalid available allowlist payload."},
                        )

                # 6b. Evaluation billing tiers
                if "evaluation" in values:
                    eval_in = values["evaluation"]
                    if not isinstance(eval_in, dict):
                        raise SetupValidationError(
                            "evaluation must be an object.",
                            field_errors={"evaluation": "Invalid evaluation payload."},
                        )
                    billing_in = eval_in.get("billing")
                    if billing_in is not None:
                        if not isinstance(billing_in, dict):
                            raise SetupValidationError(
                                "evaluation.billing must be a mapping.",
                                field_errors={"evaluation.billing": "Expected harness -> tier."},
                            )
                        if billing_in:
                            if cfg.models.evaluation is None:
                                cfg.models.evaluation = ModelEvaluationConfig()
                            cleaned_billing: dict[str, Any] = {}
                            valid_harnesses = set(supported_harnesses(mode="core"))
                            for h_key, tier_val in billing_in.items():
                                h_norm = str(h_key).strip().lower()
                                t_norm = str(tier_val).strip().lower()
                                if h_norm not in valid_harnesses:
                                    raise SetupValidationError(
                                        f"Unknown harness '{h_key}' in billing.",
                                        field_errors={"evaluation.billing": f"Unknown '{h_key}'."},
                                    )
                                if t_norm not in BILLING_TIERS:
                                    raise SetupValidationError(
                                        f"Unsupported billing tier '{tier_val}'.",
                                        field_errors={
                                            "evaluation.billing": (
                                                f"Expected one of {', '.join(BILLING_TIERS)}."
                                            )
                                        },
                                    )
                                cleaned_billing[h_norm] = t_norm
                            cfg.models.evaluation.billing = cleaned_billing

                # 6c. Ratings updates (e.g. from Evaluate Unrated)
                if "ratings_updates" in values and values["ratings_updates"]:
                    validated_updates = validate_ratings_map(values["ratings_updates"])
                    cfg.models.ratings = merge_ratings(cfg.models.ratings, validated_updates)

                # 6d. Worker tier overrides (applied via shared setup_state helper)
                if "worker_tier_overrides" in values and values["worker_tier_overrides"]:
                    overrides = values["worker_tier_overrides"]
                    if not isinstance(overrides, list):
                        raise SetupValidationError(
                            "worker_tier_overrides must be a list.",
                            field_errors={"available.tiers": "Expected a list of tier overrides."},
                        )
                    eff_state = load_effective_models_state(
                        target,
                        project_cfg=cfg,
                        inherit_ancestors=True,
                        apply_run_config=False,
                    )
                    for item in overrides:
                        if not isinstance(item, dict):
                            continue
                        h_key = str(item.get("harness") or "").strip().lower()
                        mid = str(item.get("model_id") or "").strip()
                        tier_val = item.get("tier")
                        mode_val = str(item.get("mode") or "core").strip().lower()
                        if not h_key or not mid:
                            continue
                        existing = lookup_rating(eff_state.ratings, h_key, mid)
                        if cfg.models.ratings and h_key in cfg.models.ratings:
                            existing = cfg.models.ratings[h_key].get(mid, existing)
                        updated_rating, _ = build_worker_tier_rating(
                            existing,
                            h_key,
                            mid,
                            tier_val,
                            billing_tier=eff_state.evaluation.billing_for(h_key),
                            mode=mode_val,
                        )
                        if cfg.models.ratings is None:
                            cfg.models.ratings = {}
                        cfg.models.ratings.setdefault(h_key, {})[mid] = updated_rating

                # 7. Harnesses On/Off
                if "harnesses" in values:
                    h_in = values["harnesses"]
                    if not isinstance(h_in, dict):
                        raise SetupValidationError(
                            "harnesses must be a mapping.",
                            field_errors={"harnesses": "Expected harness -> bool mapping."},
                        )
                    valid_harnesses = set(supported_harnesses(mode="core"))
                    for h_key, enabled_val in h_in.items():
                        h_norm = str(h_key).strip().lower()
                        if h_norm not in valid_harnesses:
                            raise SetupValidationError(
                                f"Unknown harness '{h_key}'.",
                                field_errors={"harnesses": f"Unknown harness '{h_key}'."},
                            )
                        if enabled_val is None:
                            cfg.models.harnesses.pop(h_norm, None)
                        else:
                            cfg.models.harnesses[h_norm] = bool(enabled_val)

                # 8. Speech-to-Text (non-secret TOML + write-only secrets store)
                if "stt" in values:
                    stt_in = values["stt"]
                    if not isinstance(stt_in, dict):
                        raise SetupValidationError(
                            "stt must be an object.",
                            field_errors={"stt": "Invalid STT payload."},
                        )
                    if "clear_api_key" in stt_in:
                        if not isinstance(stt_in["clear_api_key"], bool):
                            raise SetupValidationError(
                                "stt.clear_api_key must be a boolean.",
                                field_errors={
                                    "stt.api_key": "clear_api_key must be true or false."
                                },
                            )
                        pending_stt_clear_api_key = stt_in["clear_api_key"]
                    if "api_key" in stt_in and stt_in["api_key"] is not None:
                        if not isinstance(stt_in["api_key"], str):
                            raise SetupValidationError(
                                "stt.api_key must be a string.",
                                field_errors={"stt.api_key": "API key must be a string."},
                            )
                        cleaned_key = stt_in["api_key"].strip()
                        if cleaned_key:
                            if any(ch in cleaned_key for ch in ("\r", "\n", "\x00")):
                                raise SetupValidationError(
                                    "stt.api_key contains invalid control characters.",
                                    field_errors={"stt.api_key": "Invalid characters in API key."},
                                )
                            pending_stt_api_key = cleaned_key

                    readonly_or_secret = {
                        "api_key",
                        "clear_api_key",
                        "api_key_set",
                        "api_key_source",
                        "env_overrides",
                    }
                    non_secret_updates = {
                        k: v for k, v in stt_in.items() if k not in readonly_or_secret
                    }
                    if non_secret_updates:
                        existing_explicit = set(cfg.stt.model_fields_set) | set(
                            (cfg.stt.model_extra or {}).keys()
                        )
                        raw_stt = {
                            k: v
                            for k, v in cfg.stt.model_dump().items()
                            if k in existing_explicit
                        }
                        raw_stt.update(non_secret_updates)
                        try:
                            cfg.stt = STTConfig.model_validate(raw_stt)
                        except ValidationError as exc:
                            field_errors: dict[str, str] = {}
                            for err in exc.errors():
                                loc = err.get("loc") or ()
                                key = f"stt.{loc[0]}" if loc else "stt"
                                field_errors[key] = str(
                                    err.get("msg") or "Invalid STT configuration."
                                )
                            first_msg = next(iter(field_errors.values()), str(exc))
                            raise SetupValidationError(
                                first_msg, field_errors=field_errors
                            ) from exc
                        except ValueError as exc:
                            raise SetupValidationError(
                                str(exc), field_errors={"stt": str(exc)}
                            ) from exc

                catalog = self._build_model_catalog(cfg, squad)
                validated_cfg, _validated_squad = validate_and_build_setup_config(
                    cfg=cfg,
                    squad=squad,
                    ergo_custom_coordinator=ergo_custom,
                    ergo_coordinator=ergo_coord,
                    ergo_worker_mode=ergo_worker_mode,
                    reconcile_orchestration_fn=lambda c: self._reconcile_orchestration(c, catalog),
                )
            except SetupValidationError as exc:
                raise CockpitError(
                    str(exc),
                    status_code=400,
                    code="validation_error",
                    field_errors=exc.field_errors or None,
                ) from exc
            except (CatalogError, InvalidBindingSlugError, ValidationError, ValueError) as exc:
                raise CockpitError(
                    str(exc),
                    status_code=400,
                    code="validation_error",
                ) from exc

            save_project_config(validated_cfg, target)
            if pending_stt_clear_api_key:
                self.stt_secrets.clear_api_key()
            elif pending_stt_api_key is not None:
                self.stt_secrets.set_api_key(pending_stt_api_key)

        return self.get_settings()

    async def _probe_harness_models_via_host(
        self, kind_key: str, *, on: str | None = None
    ) -> list[ChoiceOption]:
        cmd, timeout, parser = _DOCKER_MODEL_PROBE_SPECS[kind_key]
        target_os = "linux"
        if hasattr(self.bridge, "probe_host_profile") or hasattr(self.bridge, "machine_exec"):
            try:
                profile = await self._probe_host_profile(on=on)
                target_os = profile.get("os") or "linux"
            except Exception:
                target_os = "linux"
        if target_os == "windows":
            ps_script = (
                f"{WINDOWS_PATH_PREFIX}; "
                "Write-Output '__AIHEAD_MODELS_START__'; "
                f"{cmd} 2>$null; "
                "$rc = $LASTEXITCODE; "
                "if ($null -eq $rc) { $rc = 0 }; "
                "Write-Output \"__AIHEAD_MODELS_END__:$rc\"; "
                "exit $rc"
            )
            argv = ["powershell.exe", "-NoProfile", "-Command", ps_script]
        else:
            script = (
                f"{HOST_PATH_PREFIX}; "
                "printf '__AIHEAD_MODELS_START__\\n'; "
                f"{{ {cmd}; }} 2>/dev/null; "
                "rc=$?; "
                "printf '\\n__AIHEAD_MODELS_END__:%s\\n' \"$rc\"; "
                "exit $rc"
            )
            argv = ["sh", "-lc", script]
        exec_kwargs: dict[str, Any] = {"timeout": timeout}
        if on is not None:
            exec_kwargs["on"] = on
        result = await self.bridge.exec_probe(argv, **exec_kwargs)
        text = str(result.get("text") or "")
        lines: list[str] = []
        in_block = False
        parsed_rc: int | None = None
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if stripped == "__AIHEAD_MODELS_START__":
                in_block = True
                continue
            if in_block and stripped.startswith("__AIHEAD_MODELS_END__"):
                _, sep, rc_part = stripped.partition(":")
                if sep:
                    try:
                        parsed_rc = int(rc_part.strip())
                    except ValueError:
                        parsed_rc = None
                break
            if in_block:
                lines.append(raw_line)
        if parsed_rc not in (0, None):
            raise RuntimeError(f"Host probe for '{kind_key}' exited with {parsed_rc}")
        exit_code = result.get("exit_code")
        if exit_code not in (0, None):
            raise RuntimeError(f"Host probe for '{kind_key}' exited with {exit_code}")
        return parser("\n".join(lines))

    async def discover_settings_models(
        self,
        *,
        harness: str | None = None,
        harnesses: list[str] | None = None,
        all_harnesses: bool = False,
        include_disabled: bool = False,
    ) -> dict[str, Any]:
        """Run on-demand live CLI model discovery for one, several, or all harnesses."""
        valid_harnesses = {kind.value for kind in HarnessKind}
        modes = (
            int(harness is not None)
            + int(harnesses is not None)
            + int(bool(all_harnesses))
        )
        if modes == 0:
            raise CockpitError(
                "Provide one of 'harness', 'harnesses', or 'all': true.",
                status_code=400,
                code="bad_request",
            )
        if modes > 1:
            raise CockpitError(
                "Provide only one of 'harness', 'harnesses', or 'all': true.",
                status_code=400,
                code="bad_request",
            )

        target = self._settings_config_path()
        cfg = load_project_config(target)
        squad = squad_from_project_config(cfg)

        single_harness: str | None = None
        target_harnesses: list[str] = []

        if harness is not None:
            if not isinstance(harness, str) or not harness.strip():
                raise CockpitError(
                    "harness must be a non-empty string.",
                    status_code=400,
                    code="bad_request",
                )
            kind_key = harness.strip().lower()
            if kind_key not in valid_harnesses:
                raise CockpitError(
                    f"Unknown harness '{harness}'.",
                    status_code=400,
                    code="bad_request",
                )
            single_harness = kind_key
            target_harnesses = [kind_key]
        elif harnesses is not None:
            if not isinstance(harnesses, list) or not harnesses:
                raise CockpitError(
                    "harnesses must be a non-empty list of harness names.",
                    status_code=400,
                    code="bad_request",
                )
            seen: set[str] = set()
            for raw_h in harnesses:
                if not isinstance(raw_h, str) or not raw_h.strip():
                    raise CockpitError(
                        "Each harness name must be a non-empty string.",
                        status_code=400,
                        code="bad_request",
                    )
                kind_key = raw_h.strip().lower()
                if kind_key not in valid_harnesses:
                    raise CockpitError(
                        f"Unknown harness '{raw_h}'.",
                        status_code=400,
                        code="bad_request",
                    )
                if kind_key not in seen:
                    seen.add(kind_key)
                    target_harnesses.append(kind_key)
        else:
            effective = load_effective_models_state(
                target,
                project_cfg=cfg,
                inherit_ancestors=True,
                apply_run_config=False,
            )
            target_harnesses = [
                kind.value
                for kind in HarnessKind
                if include_disabled or kind.value not in effective.disabled_harnesses
            ]

        use_host_probe = self._uses_core_host_fs() and hasattr(self.bridge, "exec_probe")
        docker_targets = [
            h for h in target_harnesses if use_host_probe and h in _DOCKER_MODEL_PROBE_SPECS
        ]
        local_targets = [h for h in target_harnesses if h not in docker_targets]

        outcomes: dict[str, tuple[list[ChoiceOption], str, str | None, int]] = {}

        def _probe_local_one(
            kind_key: str,
        ) -> tuple[str, list[ChoiceOption], str, str | None, int]:
            lock = self._model_discovery_locks[kind_key]
            with lock:
                try:
                    live = list(discover_harness_models(kind_key) or [])
                except Exception as exc:
                    return kind_key, [], "error", str(exc), int(time.time())
                now_ts = int(time.time())
                if live:
                    return kind_key, live, "ok", None, now_ts
                return kind_key, [], "catalog_fallback", None, now_ts

        async def _probe_docker_one(
            kind_key: str,
        ) -> tuple[str, list[ChoiceOption], str, str | None, int]:
            async with self._async_model_discovery_locks[kind_key]:
                try:
                    live = list(await self._probe_harness_models_via_host(kind_key) or [])
                except Exception as exc:
                    return kind_key, [], "error", str(exc), int(time.time())
                now_ts = int(time.time())
                if live:
                    return kind_key, live, "ok", None, now_ts
                return kind_key, [], "catalog_fallback", None, now_ts

        def _run_local_batch(
            kinds: list[str],
        ) -> list[tuple[str, list[ChoiceOption], str, str | None, int]]:
            if not kinds:
                return []
            if len(kinds) == 1:
                return [_probe_local_one(kinds[0])]
            max_workers = min(len(kinds), 8)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(_probe_local_one, k) for k in kinds]
                return [f.result() for f in futures]

        coros: list[Any] = []
        if local_targets:
            coros.append(asyncio.to_thread(_run_local_batch, local_targets))
        for dk in docker_targets:
            coros.append(_probe_docker_one(dk))

        gathered = await asyncio.gather(*coros) if coros else []
        for item in gathered:
            if isinstance(item, list):
                for k, live, st, err, ts in item:
                    outcomes[k] = (live, st, err, ts)
            else:
                k, live, st, err, ts = item
                outcomes[k] = (live, st, err, ts)

        with self._live_models_cache_lock:
            for kind_key, (live, st, _err, ts) in outcomes.items():
                if st == "ok":
                    self._live_models_cache[kind_key] = (list(live), ts)
                elif st == "catalog_fallback" and kind_key not in self._live_models_cache:
                    self._live_models_cache[kind_key] = ([], ts)

        catalog = self._build_model_catalog(cfg, squad)
        native_set = set(supported_harnesses(mode="native"))
        results: dict[str, dict[str, Any]] = {}
        total_live_count = 0
        batch_refreshed_at = int(time.time())

        for kind_key in target_harnesses:
            live, st, err, ts = outcomes[kind_key]
            total_live_count += len(live)
            results[kind_key] = {
                "live_count": len(live),
                "status": st,
                "error": err,
                "herdr_models": self._serialize_model_options(
                    catalog.models(kind_key, mode="core", current=None)
                ),
                "native_models": (
                    self._serialize_model_options(
                        catalog.models(kind_key, mode="native", current=None)
                    )
                    if kind_key in native_set
                    else []
                ),
                "refreshed_at": ts,
            }

        response: dict[str, Any] = {
            "results": results,
            "total_live_count": total_live_count,
            "refreshed_at": batch_refreshed_at,
        }
        if single_harness is not None:
            single = results[single_harness]
            response.update(
                {
                    "harness": single_harness,
                    "live_count": single["live_count"],
                    "herdr_models": single["herdr_models"],
                    "native_models": single["native_models"],
                }
            )
        return response

    async def evaluate_settings_models(
        self, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Evaluate unrated models in dry-run mode so the user can review and Save."""
        data = payload if isinstance(payload, dict) else {}
        target = self._settings_config_path()
        cfg = load_project_config(target)
        squad = squad_from_project_config(cfg)

        try:
            if "available" in data:
                raw_avail = data["available"]
                if isinstance(raw_avail, dict) and "local" in raw_avail:
                    raw_avail = raw_avail["local"]
                cfg.models.available = (
                    AvailableModels.model_validate(raw_avail) if raw_avail is not None else None
                )
            if isinstance(data.get("evaluation"), dict) and isinstance(
                data["evaluation"].get("billing"), dict
            ):
                if cfg.models.evaluation is None:
                    cfg.models.evaluation = ModelEvaluationConfig()
                cfg.models.evaluation.billing.update(data["evaluation"]["billing"])
            if isinstance(data.get("ratings_updates"), dict) and data["ratings_updates"]:
                cfg.models.ratings = merge_ratings(
                    cfg.models.ratings, validate_ratings_map(data["ratings_updates"])
                )
        except (ValidationError, ValueError) as exc:
            raise CockpitError(str(exc), status_code=400, code="bad_request") from exc

        catalog = self._build_model_catalog(cfg, squad)
        res = await asyncio.to_thread(
            evaluate_available_models,
            project_path=target,
            cfg=cfg,
            catalog=catalog,
            dry_run=True,
            probe_live_catalog=False,
            inherit_ancestors=True,
        )
        evaluated_json: dict[str, dict[str, Any]] = {}
        for h_key, h_ratings in res.evaluated.items():
            evaluated_json[h_key] = {
                mid: self._serialize_rating(rating) for mid, rating in h_ratings.items()
            }
        return {
            "evaluated": evaluated_json,
            "evaluated_count": res.evaluated_count,
            "skipped_count": res.skipped_count,
            "unresolved_count": res.unresolved_count,
            "warnings": list(res.warnings),
        }

    def preview_coder_scope(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Compute effective coder scope and advisories for the Available Models tab."""
        if not isinstance(payload, dict):
            raise CockpitError("Expected a JSON object.", status_code=400, code="bad_request")
        mode = str(payload.get("mode") or "core").strip().lower()
        if mode not in ("herdr", "native", "core"):
            raise CockpitError(
                f"Unsupported mode '{mode}'.", status_code=400, code="bad_request"
            )
        harness = str(payload.get("harness") or "").strip().lower()
        if harness not in supported_harnesses(mode="core"):
            raise CockpitError(
                f"Unknown harness '{harness}'.", status_code=400, code="bad_request"
            )
        target = self._settings_config_path()
        cfg = load_project_config(target)
        effective = load_effective_models_state(
            target, project_cfg=cfg, inherit_ancestors=True, apply_run_config=False
        )
        avail: AvailableModels | None = effective.available
        if "available" in payload:
            raw_avail = payload["available"]
            if raw_avail is None:
                avail = effective.available
            else:
                try:
                    avail = AvailableModels.model_validate(raw_avail)
                except (ValidationError, ValueError) as exc:
                    raise CockpitError(str(exc), status_code=400, code="bad_request") from exc

        disabled = set(effective.disabled_harnesses)
        if isinstance(payload.get("harnesses"), dict):
            disabled = {
                str(k).strip().lower()
                for k, enabled in payload["harnesses"].items()
                if not enabled
            }
        agy_mode = str(payload.get("agy_mode") or cfg.orchestration.agy_mode or "subagents")

        saved_key = coder_model_ids(avail, mode, harness)
        resolved = resolve_effective_coder_scope(
            avail,
            mode=mode,
            harness=harness,
            agy_mode=agy_mode,
            disabled_harnesses=disabled,
        )
        aggregate = resolve_effective_coder_scope(
            avail,
            mode=mode,
            agy_mode=agy_mode,
            native_harness=harness,
            disabled_harnesses=disabled,
        )
        return {
            "mode": mode,
            "harness": harness,
            "saved_key": saved_key,
            "effective": list(resolved.ids) if resolved.ids is not None else None,
            "base_mode": resolved.base_mode,
            "source_mode": resolved.source_mode,
            "advisories": list(resolved.advisories),
            "blocks_implementation": bool(resolved.blocks_implementation),
            "aggregate_blocks_implementation": bool(aggregate.blocks_implementation),
        }

    async def get_aihead_status(self):
        workspace = await self.workspace_summary()
        target = self._settings_config_path()
        cfg = load_effective_project_config(target)
        state = load_effective_models_state(target)
        available = state.available.model_dump(mode="json") if state.available else None
        harness_models = self._effective_harness_models(state)
        return {
            "running": workspace["aihead_terminal"] is not None,
            "terminal": workspace["aihead_terminal"],
            "automode": cfg.ai_head.automode,
            "use_merge_requests": cfg.ai_head.use_merge_requests,
            "autonomy": cfg.ai_head.autonomy,
            "routing_profile": cfg.ai_head.routing_profile,
            "binding": cfg.ai_head.binding.model_dump(mode="json"),
            "available_models": available,
            "harness_models": harness_models,
            "known_harness_models": self._known_harness_models(cfg, state),
            "available_skills": list(RUN_CONFIG_WORKFLOW_SKILLS),
            "disabled_harnesses": sorted(state.disabled_harnesses),
            "unrated_models": find_unrated_models(harness_models, state.ratings),
            "ratings_count": sum(len(v) for v in state.ratings.values()),
            "inspectors": workspace["inspectors"],
        }

    async def _label_custom_name(self, address: str | None, name: str | None) -> None:
        if not address or not name or not name.strip():
            return
        try:
            await self.bridge.label_terminal(address, {"aihead.name": name.strip()})
        except Exception:
            pass

    # The existing launch helpers resolve their own hc endpoint from the process environment;
    # an explicitly pinned bridge socket is not propagated by those helpers.
    async def discover_host_capabilities(
        self, *, refresh: bool = False, on: str | None = None
    ) -> dict[str, Any]:
        """Probe the connected Core host via `hc` for installed harnesses, versions, and tools."""
        cache_key = on or ""
        if not refresh:
            if on is None and self._host_capabilities is not None:
                return dict(self._host_capabilities)
            if cache_key in self._host_capabilities_by_machine:
                return dict(self._host_capabilities_by_machine[cache_key])
        if not hasattr(self.bridge, "exec_probe") and not hasattr(self.bridge, "machine_exec"):
            raise CockpitError("Host discovery is unavailable on this bridge", status_code=501)

        profile: dict[str, str] = {"os": "linux", "arch": "", "home": "", "shell": "sh"}
        if hasattr(self.bridge, "probe_host_profile") or hasattr(self.bridge, "machine_exec"):
            try:
                profile = await self._probe_host_profile(on=on, refresh=refresh)
            except CockpitError as exc:
                if exc.code == "core_unavailable" or exc.status_code == 503:
                    raise
                if not hasattr(self.bridge, "exec_probe"):
                    raise

        target_os = profile.get("os") or "linux"
        os_family = normalize_os_family(target_os)

        if os_family == "windows":
            skill_checks_ps: list[str] = []
            for kind in HarnessKind:
                targets = get_harness(kind.value).install_targets
                if not targets:
                    continue
                for skill in CANONICAL_SKILLS:
                    rel_checks = []
                    for target in targets:
                        tmpl = target.windows_path_template or target.path_template
                        rel = tmpl.format(home="", skill=skill).lstrip("/\\").replace("/", "\\")
                        rel_checks.append(
                            f"((Test-Path -LiteralPath (Join-Path $homeDir '{rel}') "
                            "-PathType Leaf) -and "
                            f"(Get-Item -LiteralPath (Join-Path $homeDir '{rel}')).Length -gt 0)"
                        )
                    if rel_checks:
                        cond = " -or ".join(rel_checks)
                        skill_checks_ps.append(
                            f"if ($found.ContainsKey('{kind.value}') -and -not ({cond})) {{ "
                            f"Write-Output 'MISSING_SKILL:{kind.value}={skill}' }}"
                        )
            harness_array = ",".join(f"'{kind.value}'" for kind in HarnessKind)
            ps_script = (
                f"{WINDOWS_PATH_PREFIX}; "
                "$homeDir = $env:USERPROFILE; "
                "Write-Output '__AIHEAD_PROBE_START__'; "
                "Write-Output \"HOME=$homeDir\"; "
                "Write-Output \"HOST=$env:COMPUTERNAME\"; "
                "foreach ($t in @('npm','curl','git')) { "
                "$cmd = Get-Command $t -ErrorAction SilentlyContinue; "
                "if ($cmd) { Write-Output \"TOOL:$t=1\" } else { Write-Output \"TOOL:$t=0\" } "
                "}; "
                "$found = @{}; "
                f"foreach ($h in @({harness_array})) {{ "
                "$cmd = Get-Command $h -ErrorAction SilentlyContinue; "
                "if ($cmd -and $cmd.Source) { "
                "$found[$h] = $cmd.Source; "
                "Write-Output \"HARNESS:$h=$($cmd.Source)\"; "
                "try { "
                "$v = (& $cmd.Source --version 2>&1 | Select-Object -First 1) -as [string]; "
                "if ($v) { Write-Output \"VERSION:$h=$v\" } "
                "} catch {} "
                "} "
                "}; "
                + "; ".join(skill_checks_ps)
                + ("; " if skill_checks_ps else "")
                + "Write-Output '__AIHEAD_PROBE_END__'"
            )
            probe_argv = ["powershell.exe", "-NoProfile", "-Command", ps_script]
        else:
            harness_list = " ".join(kind.value for kind in HarnessKind)
            skill_checks = []
            for kind in HarnessKind:
                targets = get_harness(kind.value).install_targets
                for skill in CANONICAL_SKILLS:
                    checks = []
                    for target in targets:
                        relative = target.path_template.format(home="", skill=skill).lstrip("/")
                        checks.append(f'[ -s "$HOME"/{shlex.quote(relative)} ]')
                    if checks:
                        skill_checks.append(
                            f'if command -v {shlex.quote(kind.value)} >/dev/null 2>&1 '
                            f'&& ! {{ {" || ".join(checks)}; }}; then '
                            f"printf 'MISSING_SKILL:%s=%s\\n' {shlex.quote(kind.value)} "
                            f'{shlex.quote(skill)}; fi; '
                        )
            script = (
                f"{HOST_PATH_PREFIX}; "
                'vdir=$(mktemp -d "${TMPDIR:-/tmp}/aihead-ver-XXXXXX" 2>/dev/null || true); '
                '[ -n "$vdir" ] && trap \'rm -rf "$vdir"\' EXIT; '
                "printf '__AIHEAD_PROBE_START__\\n'; "
                "printf 'HOME=%s\\n' \"$HOME\"; "
                "printf 'HOST=%s\\n' \"$(hostname 2>/dev/null || echo unknown)\"; "
                "for t in npm curl git; do "
                "if command -v \"$t\" >/dev/null 2>&1; then printf 'TOOL:%s=1\\n' \"$t\"; "
                "else printf 'TOOL:%s=0\\n' \"$t\"; fi; "
                "done; "
                "has_timeout=0; command -v timeout >/dev/null 2>&1 && has_timeout=1; "
                f"for h in {harness_list}; do "
                "p=$(command -v \"$h\" 2>/dev/null || true); "
                "if [ -n \"$p\" ]; then "
                "printf 'HARNESS:%s=%s\\n' \"$h\" \"$p\"; "
                "if [ -n \"$vdir\" ]; then "
                "(if [ \"$has_timeout\" = 1 ]; then "
                "v=$(timeout 2 \"$p\" --version 2>&1 </dev/null "
                "| head -n 1 | tr '\\r' ' ' || true); "
                "else "
                "v=$(\"$p\" --version 2>&1 </dev/null | head -n 1 | tr '\\r' ' ' || true); "
                "fi; "
                "[ -n \"$v\" ] && printf 'VERSION:%s=%s\\n' \"$h\" \"$v\" > \"$vdir/$h\") & "
                "fi; "
                "fi; "
                "done; "
                "wait; "
                f"if [ -n \"$vdir\" ]; then for h in {harness_list}; do "
                "[ -f \"$vdir/$h\" ] && cat \"$vdir/$h\"; "
                "done; rm -rf \"$vdir\"; fi; "
                + "".join(skill_checks)
                + "printf '__AIHEAD_PROBE_END__\\n'"
            )
            probe_argv = ["sh", "-lc", script]

        if hasattr(self.bridge, "exec_probe"):
            exec_kwargs: dict[str, Any] = {"timeout": 15.0}
            if on is not None:
                exec_kwargs["on"] = on
            result = await self.bridge.exec_probe(probe_argv, **exec_kwargs)
        else:
            reply = await self.bridge.machine_exec(argv=probe_argv, on=on, timeout=15.0)
            result = CoreBridge._decode_exec_reply(reply, separate_stderr=False)

        text = str(result.get("text") or "")
        home = profile.get("home") or ""
        hostname = ""
        harnesses: dict[str, str] = {}
        versions: dict[str, str] = {}
        tools: dict[str, bool] = {}
        missing_skills: dict[str, list[str]] = {}
        known_kinds = {k.value for k in HarnessKind}
        complete = False
        in_block = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if line == "__AIHEAD_PROBE_START__":
                in_block = True
                continue
            if in_block and line == "__AIHEAD_PROBE_END__":
                complete = True
                break
            if not in_block:
                continue
            if line.startswith("HOME="):
                home = line[5:].strip()
            elif line.startswith("HOST="):
                hostname = line[5:].strip()
            elif line.startswith("TOOL:") and "=" in line:
                tool_name, flag = line[5:].split("=", 1)
                tool_name = tool_name.strip()
                if tool_name in {"npm", "curl", "git"}:
                    tools[tool_name] = flag.strip() == "1"
            elif line.startswith("HARNESS:") and "=" in line:
                kind, path_val = line[8:].split("=", 1)
                kind = kind.strip()
                path_val = path_val.strip()
                if kind in known_kinds and path_val:
                    harnesses[kind] = path_val
            elif line.startswith("VERSION:") and "=" in line:
                kind, version_val = line[8:].split("=", 1)
                kind = kind.strip()
                cleaned = sanitize_version_line(version_val)
                if kind in known_kinds and cleaned:
                    versions[kind] = cleaned
            elif home and line.startswith("MISSING_SKILL:") and "=" in line:
                kind, skill = line.removeprefix("MISSING_SKILL:").split("=", 1)
                if kind in harnesses and skill in CANONICAL_SKILLS:
                    missing_skills.setdefault(kind, []).append(skill)
        payload = {
            "hostname": hostname or "unknown",
            "home": home,
            "os": target_os,
            "os_family": os_family,
            "arch": profile.get("arch") or "",
            "harnesses": harnesses,
            "versions": versions,
            "tools": tools,
            "detected_count": len(harnesses),
            "missing_skills": missing_skills if complete and home else None,
            "discovered_at": int(time.time()),
        }
        self._host_capabilities_by_machine[cache_key] = payload
        if on is None:
            self._host_capabilities = payload
        return dict(payload)

    async def list_host_harnesses(
        self, *, refresh: bool = False, on: str | None = None
    ) -> dict[str, Any]:
        """Return catalog harnesses enriched with host detection, versions, recipes, and jobs."""
        caps = await self.discover_host_capabilities(refresh=refresh, on=on)
        detected = caps.get("harnesses") or {}
        versions = caps.get("versions") or {}
        tools = caps.get("tools") or {}
        missing_skills_map = caps.get("missing_skills") or {}
        os_family = normalize_os_family(caps.get("os_family") or caps.get("os"))
        items: list[dict[str, Any]] = []
        for recipe in list_harness_recipes(os_family=os_family):
            path_val = detected.get(recipe.kind)
            installed = bool(path_val)
            missing_install = [
                tool for tool in recipe.install_prerequisites if tools.get(tool) is False
            ]
            missing_update = [
                tool for tool in recipe.update_prerequisites if tools.get(tool) is False
            ]
            items.append(
                {
                    **recipe.to_metadata(),
                    "installed": installed,
                    "path": path_val,
                    "version": versions.get(recipe.kind),
                    "missing_skills": list(missing_skills_map.get(recipe.kind) or []),
                    "missing_install_prerequisites": missing_install,
                    "missing_update_prerequisites": missing_update,
                    "active_job": self._harness_jobs.active_job_for(recipe.kind, on=on),
                    "last_job": self._harness_jobs.latest_job_for(recipe.kind, on=on),
                }
            )
        return {
            "hostname": caps.get("hostname") or "unknown",
            "home": caps.get("home") or "",
            "os": caps.get("os") or "linux",
            "os_family": os_family,
            "arch": caps.get("arch") or "",
            "tools": tools,
            "detected_count": caps.get("detected_count", len(detected)),
            "discovered_at": caps.get("discovered_at"),
            "harnesses": items,
            "jobs": self._harness_jobs.list_jobs(),
        }

    async def start_harness_op(
        self, kind: str, action: str, *, on: str | None = None
    ) -> dict[str, Any]:
        """Launch an allowlisted install or update job for a harness on the connected host."""
        cache_key = on or ""
        caps = (
            self._host_capabilities_by_machine.get(cache_key)
            or (self._host_capabilities if on is None else None)
            or {}
        )
        os_name = caps.get("os_family") or caps.get("os")
        if not os_name and (
            hasattr(self.bridge, "probe_host_profile") or hasattr(self.bridge, "machine_exec")
        ):
            try:
                profile = await self._probe_host_profile(on=on)
                os_name = profile.get("os")
            except CockpitError:
                os_name = None
        os_family = normalize_os_family(os_name)
        tools = caps.get("tools")
        return await self._harness_jobs.start_operation(
            kind,
            action,
            host_tools=tools if isinstance(tools, dict) else None,
            os_family=os_family,
            on=on,
        )

    async def list_harness_jobs(self) -> dict[str, Any]:
        return {"jobs": self._harness_jobs.list_jobs()}

    async def get_harness_job(self, job_id: str) -> dict[str, Any]:
        return await self._harness_jobs.get_job(job_id)

    async def cancel_harness_job(self, job_id: str) -> dict[str, Any]:
        return await self._harness_jobs.cancel_job(job_id)

    def _bridge_for_core_launch(self) -> Any | None:
        if (
            hasattr(self.bridge, "rpc")
            or hasattr(self.bridge, "_rpc")
            or getattr(self.bridge, "is_remote", False) is True
        ):
            return self.bridge
        return None

    async def _resolve_host_harness_executable(
        self, harness: str | None, *, on: str | None = None
    ) -> str | None:
        if not harness:
            return None
        local_os = (
            "windows"
            if sys.platform == "win32"
            else ("darwin" if sys.platform == "darwin" else "linux")
        )
        target_os: str | None = None
        if hasattr(self.bridge, "probe_host_profile") or hasattr(self.bridge, "machine_exec"):
            try:
                profile = await self._probe_host_profile(on=on)
                raw_os = str(profile.get("os") or "").strip().lower()
                target_os = raw_os or None
            except Exception:
                target_os = None
        if (
            not self._uses_core_host_fs(on=on)
            and target_os == local_os
            and shutil.which(harness)
        ):
            return None
        if not hasattr(self.bridge, "exec_probe") and not hasattr(self.bridge, "machine_exec"):
            return None
        try:
            caps = await self.discover_host_capabilities(refresh=False, on=on)
        except Exception:
            return harness if target_os == "windows" else None
        caps_os = str(caps.get("os") or "").strip().lower() or target_os
        exe = caps.get("harnesses", {}).get(harness)
        if not exe or (
            caps_os == "windows" and isinstance(exe, str) and exe.strip().startswith("/")
        ):
            try:
                caps = await self.discover_host_capabilities(refresh=True, on=on)
                caps_os = str(caps.get("os") or "").strip().lower() or target_os
                exe = caps.get("harnesses", {}).get(harness)
            except Exception:
                return harness if (caps_os == "windows" or target_os == "windows") else None
        if isinstance(exe, str):
            exe = exe.strip()
        if caps_os == "windows" and isinstance(exe, str) and exe.startswith("/"):
            return harness
        if not exe and caps_os == "windows":
            return harness
        return exe or None

    async def install_skills_to_host(
        self,
        *,
        harnesses: list[str] | None = None,
        skills: list[str] | None = None,
        all_harnesses: bool = False,
        on: str | None = None,
    ) -> dict[str, Any]:
        """Write rendered canonical skills atomically via ``file.write`` on the target host."""
        if not hasattr(self.bridge, "file_write"):
            raise CockpitError("Host skill sync is unavailable on this bridge", status_code=501)
        caps = await self.discover_host_capabilities(refresh=True, on=on)
        home = str(caps.get("home") or "").strip()
        target_os = str(caps.get("os") or "").strip().lower()
        if not home or not target_os:
            profile = await self._probe_host_profile(on=on, refresh=True)
            home = home or profile["home"]
            target_os = target_os or profile["os"]
        os_family = normalize_os_family(target_os)

        known_kinds = {kind.value for kind in HarnessKind}
        if harnesses is not None:
            target_harnesses = [h for h in harnesses if isinstance(h, str) and h in known_kinds]
            if not target_harnesses:
                raise CockpitError("No valid harnesses selected", code="bad_request")
        elif all_harnesses:
            target_harnesses = [kind.value for kind in HarnessKind]
        else:
            target_harnesses = list(caps.get("harnesses", {}).keys())
            if not target_harnesses:
                target_harnesses = [kind.value for kind in HarnessKind]

        target_skills = (
            [s for s in skills if isinstance(s, str) and s in CANONICAL_SKILLS]
            if skills is not None
            else list(CANONICAL_SKILLS)
        )
        if not target_skills:
            raise CockpitError("No valid skills selected", code="bad_request")

        candidates: list[tuple[str, str, bytes]] = []
        seen_paths: set[str] = set()
        for skill_name in target_skills:
            for harness_kind in target_harnesses:
                spec = get_harness(harness_kind)
                if not spec.install_targets:
                    continue
                rendered = skill_resources.render_skill_for_harness(skill_name, harness_kind)
                data = rendered.encode("utf-8")
                for target in spec.install_targets:
                    full_path = resolve_install_target_path(
                        target,
                        home=home,
                        skill=skill_name,
                        target_os=target_os,
                    )
                    rel = target.path_template.format(home="", skill=skill_name).lstrip("/\\")
                    if full_path in seen_paths:
                        continue
                    seen_paths.add(full_path)
                    candidates.append((rel, full_path, data))

        if not candidates:
            raise CockpitError("No skill install targets matched", code="bad_request")

        skipped_rel: set[str] = set()
        if os_family == "unix" and hasattr(self.bridge, "machine_exec"):
            # Pre-check via machine_exec so dev symlinked skill repos are never overwritten.
            code, raw_stdout = await self._host_exec_bytes(
                [
                    "sh",
                    "-c",
                    _UNIX_SYMLINK_CHECK_SCRIPT,
                    "cockpit-symlink-check",
                    home,
                    *(rel for rel, _full, _data in candidates),
                ],
                cwd="/",
                on=on,
                timeout=10.0,
            )
            if code != 0:
                raise CockpitError(
                    f"Host symlink pre-check failed (exit={code})",
                    status_code=502,
                    code="host_sync_failed",
                )
            skipped_rel = {
                line.strip()
                for line in raw_stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            }

        installed_paths: list[str] = []
        skipped_paths: list[str] = []
        for rel, full_path, data in candidates:
            if rel in skipped_rel:
                skipped_paths.append(full_path)
                continue
            await self.bridge.file_write(full_path, data, on=on)
            installed_paths.append(full_path)

        self._host_capabilities = None
        self._host_capabilities_by_machine.clear()
        return {
            "ok": True,
            "hostname": caps.get("hostname") or "unknown",
            "home": home,
            "os": target_os,
            "harnesses": target_harnesses,
            "skills": target_skills,
            "installed_paths": installed_paths,
            "skipped_paths": skipped_paths,
            "count": len(installed_paths),
        }

    async def ensure_aihead(
        self, *, kind=None, model=None, effort=None, task=None, automode=None,
        use_merge_requests=None,
        cwd: str | None = None, name: str | None = None,
        run_config=None, on: str | None = None, env: dict | None = None,
    ):
        if name is not None and not isinstance(name, str):
            raise ValueError("name must be a string")
        parsed_run_config = parse_run_config(run_config)
        resolved_cwd = await self._resolve_launch_cwd(cwd, on=on)
        effective_config_path = self._effective_config_path_for_launch(resolved_cwd, on=on)
        cfg = load_project_config(effective_config_path)
        raw_kind = (
            kind
            or getattr(getattr(cfg.ai_head, "binding", None), "kind", None)
            or getattr(cfg.ai_head, "harness", None)
        )
        effective_kind = getattr(raw_kind, "value", raw_kind)
        if on is not None:
            host_exe = await self._resolve_host_harness_executable(effective_kind, on=on)
        else:
            host_exe = await self._resolve_host_harness_executable(effective_kind)
        extra: dict[str, Any] = {}
        launch_bridge = self._bridge_for_core_launch()
        if launch_bridge is not None:
            extra["bridge"] = launch_bridge
        if on is not None:
            extra["on"] = on
        if on is not None or self._uses_core_host_fs(on=on):
            # Host-fs launches run on the hc host; the local process cannot
            # publish a binding file there, so the head launches without a
            # frozen capture (plan §1.4: snapshot/snapshot_path both-or-neither).
            extra["snapshot"] = None
            extra["snapshot_path"] = None
        else:
            from herdr_master.pipeline import startup_binding

            captured = startup_binding.capture_startup_binding(
                cfg,
                project_root=resolved_cwd,
                harness=kind,
                model=model,
                effort=effort,
            )
            snapshot_file = startup_binding.write_default_startup_binding(
                resolved_cwd, captured.snapshot
            )
            kind = captured.resolved.harness
            model = captured.resolved.model
            effort = captured.resolved.effort
            extra["snapshot"] = captured.snapshot
            extra["snapshot_path"] = snapshot_file
        result = await ensure_core_aihead(
            backend="core",
            config_path=effective_config_path,
            cwd=resolved_cwd,
            verify_cwd=not self._uses_core_host_fs(on=on),
            kind=kind,
            model=model,
            effort=effort,
            task=task,
            automode=automode,
            use_merge_requests=use_merge_requests,
            executable=self.executable,
            harness_executable=host_exe,
            run_config=parsed_run_config,
            env=env,
            **extra,
        )
        payload = asdict(result)
        if payload.get("snapshot_path") is not None:
            payload["snapshot_path"] = os.fspath(payload["snapshot_path"])
        await self._label_custom_name(payload.get("address"), name)
        return payload

    async def send_aihead_objective(self, text, *, force=False):
        terminal = (await self.workspace_summary())["aihead_terminal"]
        if terminal is None:
            raise CockpitError("AiHead not found", status_code=404, code="not_found")
        return await self.bridge.send_terminal(terminal["address"], text, force=force)

    async def update_aihead_settings(self, *, automode=None, routing_profile=None):
        try:
            profile = (
                validate_routing_profile(routing_profile) if routing_profile is not None else None
            )
        except ValueError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        async with self._config_lock:
            cfg = load_project_config(self.config_path)
            if automode is not None:
                cfg.ai_head.automode = automode
            if profile is not None:
                cfg.ai_head.routing_profile = profile
            save_project_config(cfg, self.config_path)
        return await self.get_aihead_status()

    def list_skills(self):
        cfg = load_effective_project_config(self.project_root)
        bindings = {
            "aihead": getattr(cfg.ai_head, "binding", None),
            "ergo": getattr(cfg.ergo, "coordinator", None)
            or (getattr(cfg.models, "default_squad", None) or {}).get("scout"),
            "council": getattr(cfg.council, "coordinator", None),
            "orchestration": getattr(cfg.orchestration, "default_harness", None)
            or getattr(cfg.orchestration, "harness", None),
        }
        if not bindings["ergo"]:
            scout = default_squad_data()["scout"]
            bindings["ergo"] = HarnessBinding(**scout)
            ergo_source = "catalog"
        else:
            ergo_source = "config"
        skills = []
        for name in _SKILLS:
            binding = bindings[name]
            if isinstance(binding, str) and ":" in binding:
                try:
                    binding = HarnessBinding.from_slug(binding)
                except ValueError:
                    binding = None

            def value(item):
                return getattr(item, "value", item) or None

            harness = value(getattr(binding, "kind", binding if isinstance(binding, str) else None))
            source = "config"
            if name == "ergo":
                source = ergo_source
            elif name in ("aihead", "council"):
                section = cfg.ai_head if name == "aihead" else cfg.council
                field = "binding" if name == "aihead" else "coordinator"
                if field not in getattr(section, "model_fields_set", {field}):
                    source = "catalog"
            elif name == "orchestration" and "orchestration" not in getattr(
                cfg, "model_fields_set", {"orchestration"}
            ):
                source = "catalog"
            default_binding = {
                "harness": harness,
                "model": value(getattr(binding, "model", None)),
                "effort": value(getattr(binding, "effort", None)),
                "source": source if binding else "unset",
            }
            if name == "orchestration":
                default_binding["model"] = value(getattr(cfg.orchestration, "model", None))
                default_binding["effort"] = value(getattr(cfg.orchestration, "effort", None))
            detail = self.get_skill_detail(name)
            source = skill_resources.get_skill_source(name).read_text(encoding="utf-8")
            description = next(
                (
                    line.split(":", 1)[1].strip()
                    for line in source.splitlines()
                    if line.startswith("description:")
                ),
                "",
            )
            skills.append(
                {
                    "name": name,
                    "default_binding": default_binding,
                    "title": name,
                    "description": description,
                    "source": "canonical",
                    "enabled": True,
                    "tags": [],
                    "has_core_overlay": bool(detail["core_overlay"]),
                    "harness_overlays": detail["harness_overlays"],
                    "launchable_workflow": name != "aihead",
                    "line_count": len(detail["body"].splitlines()),
                }
            )
        from herdr_master.cockpit import skills_store

        try:
            third_party = skills_store.list_installed(self.dropbox_dir)
        except skills_store.SkillStoreError:
            third_party = []
        skills.extend(third_party)
        return {"skills": skills}

    def get_skill_detail(self, name, *, harness=None, path=None):
        if path is not None and str(path).strip():
            from herdr_master.cockpit.mcp import SkillDiscovery

            subpath = str(path).strip()
            if name in CANONICAL_SKILLS:
                skill_dir = skill_resources.get_skill_source(name).parent
                root_dir = skill_dir.parent
            else:
                from herdr_master.cockpit import skills_store

                try:
                    skill_dir = skills_store._safe_installed_dir(self.dropbox_dir, name)
                except skills_store.SkillStoreError as exc:
                    raise CockpitError(
                        str(exc), status_code=exc.status_code, code=exc.code
                    ) from exc
                root_dir = skill_dir.parent
            try:
                target = SkillDiscovery._safe_subpath_file(root_dir, skill_dir, subpath)
            except ValueError as exc:
                raise CockpitError(str(exc), status_code=400, code="bad_request") from exc
            except FileNotFoundError as exc:
                raise CockpitError(str(exc), status_code=404, code="not_found") from exc
            rel_path = target.resolve().relative_to(skill_dir.resolve()).as_posix()
            content = target.read_text(encoding="utf-8")
            return {
                "name": name,
                "path": rel_path,
                "content": content,
                "line_count": len(content.splitlines()),
                "source": "canonical" if name in CANONICAL_SKILLS else "third_party",
            }
        if name not in CANONICAL_SKILLS:
            from herdr_master.cockpit import skills_store

            try:
                return skills_store.get_installed(self.dropbox_dir, name)
            except skills_store.SkillStoreError as exc:
                raise CockpitError(
                    str(exc), status_code=exc.status_code, code=exc.code
                ) from exc
        body = skill_resources.load_skill_body(name)
        try:
            core = skill_resources.load_core_backend_overlay(name)
        except skill_resources.SkillResourceError:
            core = ""
        overlays = [
            h.value for h in HarnessKind if skill_resources.get_harness_overlay(name, h.value)
        ]
        if harness is not None and harness not in [h.value for h in HarnessKind]:
            raise CockpitError("Unknown harness", code="bad_request")
        overlay_path = skill_resources.get_harness_overlay(name, harness) if harness else None
        overlay = overlay_path.read_text(encoding="utf-8") if overlay_path else ""
        refs = skill_resources.get_skill_source(name).parent / "references"
        references = (
            sorted(p.name for p in refs.glob("*.md") if p.is_file() and not p.is_symlink())
            if name == "aihead" and not refs.is_symlink()
            else []
        )
        return {
            "name": name,
            "source": "canonical",
            "enabled": True,
            "tags": [],
            "body": body,
            "core_overlay": core,
            "harness_overlay": overlay,
            "rendered": "\n\n".join(part for part in (body, core, overlay) if part),
            "harness_overlays": overlays,
            "references": references,
        }

    def install_skill(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from herdr_master.cockpit import skills_store

        mode = str(payload.get("mode") or "").strip().lower()
        source_path = payload.get("path") or payload.get("source_path")
        git_url = payload.get("url") or payload.get("git_url")
        archive_path = payload.get("archive_path")
        archive_base64 = payload.get("archive_base64")
        tags = payload.get("tags")
        if tags is not None and not isinstance(tags, list):
            raise CockpitError("tags must be a list of strings", code="bad_request")
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise CockpitError("enabled must be a boolean", code="bad_request")
        try:
            if mode == "git" or (not mode and git_url):
                return skills_store.install_git(
                    self.dropbox_dir,
                    url=str(git_url or ""),
                    ref=payload.get("ref"),
                    subdir=payload.get("subdir"),
                    name=payload.get("name"),
                    tags=tags,
                    enabled=enabled,
                )
            if mode == "archive" or (not mode and (archive_path or archive_base64)):
                return skills_store.install_archive(
                    self.dropbox_dir,
                    archive_path=archive_path or (source_path if mode == "archive" else None),
                    archive_base64=archive_base64,
                    filename=payload.get("filename"),
                    name=payload.get("name"),
                    tags=tags,
                    enabled=enabled,
                )
            if mode == "local" or (not mode and source_path):
                return skills_store.install_local(
                    self.dropbox_dir,
                    source_path=str(source_path or ""),
                    name=payload.get("name"),
                    tags=tags,
                    enabled=enabled,
                )
            return skills_store.install_inline(
                self.dropbox_dir,
                name=str(payload.get("name") or ""),
                content=str(payload.get("content") or ""),
                description=str(payload.get("description") or ""),
                tags=tags,
                enabled=enabled,
            )
        except skills_store.SkillStoreError as exc:
            raise CockpitError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc

    def sync_skill(self, name: str) -> dict[str, Any]:
        from herdr_master.cockpit import skills_store

        try:
            return skills_store.sync_skill(self.dropbox_dir, name)
        except skills_store.SkillStoreError as exc:
            raise CockpitError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc

    def update_skill(self, name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        from herdr_master.cockpit import skills_store

        tags = payload.get("tags")
        if tags is not None and not isinstance(tags, list):
            raise CockpitError("tags must be a list of strings", code="bad_request")
        try:
            return skills_store.update_skill(
                self.dropbox_dir,
                name,
                enabled=payload.get("enabled"),
                tags=tags,
                description=payload.get("description"),
                content=payload.get("content"),
            )
        except skills_store.SkillStoreError as exc:
            raise CockpitError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc

    def delete_skill(self, name: str) -> dict[str, Any]:
        from herdr_master.cockpit import skills_store

        try:
            return skills_store.delete_skill(self.dropbox_dir, name)
        except skills_store.SkillStoreError as exc:
            raise CockpitError(
                str(exc), status_code=exc.status_code, code=exc.code
            ) from exc

    async def launch_workflow(
        self,
        *,
        skill,
        intent,
        harness=None,
        model=None,
        effort=None,
        parent=None,
        allow_standalone=True,
        cwd: str | None = None,
        name: str | None = None,
        on: str | None = None,
        env: Mapping[str, str] | None = None,
    ):
        if name is not None and not isinstance(name, str):
            raise ValueError("name must be a string")
        resolved_cwd = await self._resolve_launch_cwd(cwd, on=on)
        effective_config_path = self._effective_config_path_for_launch(resolved_cwd, on=on)
        if harness is None and skill != "orchestration":
            cfg = load_project_config(effective_config_path)
            binding_kind = getattr(getattr(cfg.ai_head, "binding", None), "kind", None)
            effective_harness = getattr(binding_kind, "value", binding_kind)
        else:
            effective_harness = getattr(harness, "value", harness)
        if on is not None:
            host_exe = await self._resolve_host_harness_executable(effective_harness, on=on)
        else:
            host_exe = await self._resolve_host_harness_executable(effective_harness)
        extra: dict[str, Any] = {}
        launch_bridge = self._bridge_for_core_launch()
        if launch_bridge is not None:
            extra["bridge"] = launch_bridge
        if on is not None:
            extra["on"] = on
        if env:
            extra["env"] = dict(env)
        result = await launch_core_workflow(
            skill,
            intent,
            cwd=resolved_cwd,
            verify_cwd=not self._uses_core_host_fs(on=on),
            config_path=effective_config_path,
            harness=harness,
            model=model,
            effort=effort,
            parent=parent,
            allow_standalone=allow_standalone,
            executable=self.executable,
            harness_executable=host_exe,
            **extra,
        )
        payload = {**asdict(result), "skill": skill}
        await self._label_custom_name(payload.get("address"), name)
        return payload

    async def launch_agent(
        self,
        *,
        cwd=None,
        name=None,
        harness=None,
        model=None,
        effort=None,
        on: str | None = None,
        env: Mapping[str, str] | None = None,
    ):
        """Start an interactive harness without a skill, worker parent, or task."""
        fields = {"harness": harness, "model": model, "effort": effort, "cwd": cwd, "name": name}
        for field, value in fields.items():
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{field} must be a string")
        if cwd is not None:
            cwd = cwd.strip() or None
        if not harness:
            harness = load_effective_project_config(self.project_root).ai_head.binding.kind
        spec = get_harness(harness)
        if not spec.supports_core or spec.core is None:
            raise ValueError(f"Harness '{spec.kind}' cannot launch in Core.")
        effort = normalize_effort(effort)
        if effort and not spec.core.effort_flag:
            raise ValueError(f"Harness '{spec.kind}' does not support effort without a skill.")
        if on is not None:
            exe = await self._resolve_host_harness_executable(spec.kind, on=on) or spec.kind
        else:
            exe = await self._resolve_host_harness_executable(spec.kind) or spec.kind
        if model:
            argv = build_core_argv(spec.kind, model, effort, executable=exe)
        else:
            # Without an explicit model, let the harness use its own defaults.
            argv = build_core_argv(spec.kind, None, effort, executable=exe)
        run_kwargs: dict[str, Any] = {"argv": argv, "cwd": cwd, "name": name}
        if on is not None:
            run_kwargs["on"] = on
        if env:
            run_kwargs["env"] = dict(env)
        return await self.bridge.run_terminal(**run_kwargs)

    async def launch_expert(
        self,
        expert: Expert,
        *,
        harness: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        cwd: str | None = None,
        name: str | None = None,
        task: str | None = None,
        on: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Launch an Expert across any of the 8 Core harnesses, locally or remotely."""
        str_fields = {
            "harness": harness,
            "model": model,
            "effort": effort,
            "cwd": cwd,
            "name": name,
            "task": task,
            "on": on,
        }
        for field_name, value in str_fields.items():
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{field_name} must be a string")

        if isinstance(harness, str) and harness.strip():
            raw_harness = harness.strip()
        elif expert.harness:
            raw_harness = expert.harness
        else:
            default_kind = load_effective_project_config(self.project_root).ai_head.binding.kind
            raw_harness = getattr(default_kind, "value", default_kind)
        try:
            spec = get_harness(raw_harness)
        except CatalogError as exc:
            raise CockpitError(str(exc), status_code=400, code="bad_request") from exc
        if not spec.supports_core or spec.core is None:
            raise CockpitError(
                f"Harness '{spec.kind}' cannot launch in Core.",
                status_code=400,
                code="bad_request",
            )

        if model is not None:
            effective_model = model.strip() or None
        else:
            effective_model = expert.model

        try:
            if effort is not None:
                effective_effort = normalize_effort(effort)
            else:
                effective_effort = normalize_effort(expert.effort)
        except CatalogError as exc:
            raise CockpitError(str(exc), status_code=400, code="bad_request") from exc

        cleaned_cwd = cwd.strip() if isinstance(cwd, str) else ""
        if self._uses_core_host_fs(on=on) and not hasattr(self.bridge, "machine_exec"):
            resolved_cwd_str = cleaned_cwd or str(self.project_root)
        else:
            resolved_cwd_str = str(await self._resolve_launch_cwd(cleaned_cwd or None, on=on))

        effective_name = name.strip() if isinstance(name, str) and name.strip() else expert.id

        if on is not None:
            exe = await self._resolve_host_harness_executable(spec.kind, on=on) or spec.kind
        else:
            exe = await self._resolve_host_harness_executable(spec.kind) or spec.kind

        prompt = build_expert_prompt(expert, task=task)
        argv = await _build_core_launch_argv_async(
            kind=spec.kind,
            model=effective_model,
            effort=effective_effort,
            executable=exe,
            prompt=prompt,
            prefix=f"expert-{expert.id}",
            bridge=self.bridge,
            on=on,
            verify_cwd=not self._uses_core_host_fs(on=on),
        )
        labels = {
            "aihead.role": "expert",
            "aihead.expert": expert.id,
            "aihead.harness": spec.kind,
        }
        run_kwargs: dict[str, Any] = {
            "argv": argv,
            "cwd": resolved_cwd_str,
            "name": effective_name,
            "labels": labels,
        }
        if on is not None:
            run_kwargs["on"] = on
        if env:
            run_kwargs["env"] = dict(env)
        term = await self.bridge.run_terminal(**run_kwargs)
        result_dict = dict(term) if isinstance(term, dict) else {}
        address = result_dict.get("address")
        state = result_dict.get("state") or "live"
        return {
            **result_dict,
            "address": address,
            "state": state,
            "expert_id": expert.id,
            "harness": spec.kind,
            "model": effective_model,
            "effort": effective_effort,
            "cwd": resolved_cwd_str,
            "name": effective_name,
        }

    # ------------------------------------------------------------------
    # Host-shared Experts storage (<host_home>/.herdr-master/cockpit/experts)
    # ------------------------------------------------------------------

    async def _remote_experts_dir(self, *, on: str | None = None) -> tuple[str, str]:
        target_os, root = await self._remote_cockpit_root(on=on)
        return target_os, self._join_remote_path(target_os, root, "experts")

    async def _remote_read_expert_raw(
        self, slug: str, *, on: str | None = None
    ) -> str | None:
        validated = validate_slug(slug)
        try:
            loaded = await self._remote_read_drop_file("experts", validated, on=on)
        except CockpitError as exc:
            if exc.code == "path_forbidden":
                raise CockpitError(
                    f"Refusing to access symlinked expert file '{validated}.md'",
                    status_code=400,
                    code="unsafe_path",
                ) from exc
            raise
        if loaded is None:
            return None
        return loaded[2]

    async def _remote_existing_experts(
        self, *, on: str | None = None
    ) -> dict[str, Expert | None]:
        _, entries = await self._remote_iter_drop_files("experts", on=on)
        existing: dict[str, Expert | None] = {}
        for stem, _path, content, _mtime in entries:
            if not _SLUG_RE.match(stem):
                continue
            try:
                existing[stem] = parse_expert_markdown(
                    content, expected_id=stem, require_full_metadata=True
                )
            except CockpitError:
                existing[stem] = None
        return existing

    async def _remote_write_expert(
        self, expert: Expert, *, check_safe: bool = True, on: str | None = None
    ) -> None:
        if check_safe:
            await self._remote_read_expert_raw(expert.id, on=on)
        target_os, experts_dir = await self._remote_experts_dir(on=on)
        file_path = self._join_remote_path(target_os, experts_dir, f"{expert.id}.md")
        await self.bridge.file_write(file_path, render_expert_markdown(expert), on=on)

    async def _remote_get_expert(self, slug: str, *, on: str | None = None) -> Expert:
        raw = await self._remote_read_expert_raw(slug, on=on)
        if raw is None:
            raise CockpitError(
                f"Expert '{slug}' not found",
                status_code=404,
                code="not_found",
            )
        return parse_expert_markdown(raw, expected_id=slug, require_full_metadata=True)

    async def list_experts(
        self, *, q: str | None = None, tag: str | None = None, on: str | None = None
    ) -> list[Expert]:
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.list_experts(q=q, tag=tag)
        # Validate filter arguments up-front (even when remote dir is empty).
        filter_experts([], q=q, tag=tag)
        existing = await self._remote_existing_experts(on=on)
        experts = [item for item in existing.values() if item is not None]
        return filter_experts(experts, q=q, tag=tag)

    async def get_expert(self, expert_id: str, *, on: str | None = None) -> Expert:
        slug = validate_slug(expert_id)
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.get_expert(slug)
        return await self._remote_get_expert(slug, on=on)

    async def create_expert(
        self, data: Mapping[str, Any], *, on: str | None = None
    ) -> Expert:
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.create_expert(data)
        if not isinstance(data, Mapping):
            raise CockpitError(
                "Expert payload must be a JSON object",
                status_code=400,
                code="invalid_expert",
            )
        unknown = sorted(set(data.keys()) - ALLOWED_CREATE_FIELDS)
        if unknown:
            raise CockpitError(
                f"Unsupported expert field(s): {', '.join(unknown)}",
                status_code=400,
                code="invalid_expert",
            )
        now = utc_now_iso()
        expert = Expert.from_dict(data, require_full_metadata=False, default_now=now)
        async with self._experts_lock:
            existing = await self._remote_read_expert_raw(expert.id, on=on)
            if existing is not None:
                raise CockpitError(
                    f"Expert '{expert.id}' already exists",
                    status_code=409,
                    code="conflict",
                )
            await self._remote_write_expert(expert, check_safe=False, on=on)
        return expert

    async def update_expert(
        self, expert_id: str, data: Mapping[str, Any], *, on: str | None = None
    ) -> Expert:
        slug = validate_slug(expert_id)
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.update_expert(slug, data)
        if not isinstance(data, Mapping):
            raise CockpitError(
                "Expert update payload must be a JSON object",
                status_code=400,
                code="invalid_expert",
            )
        unknown = sorted(set(data.keys()) - ALLOWED_UPDATE_FIELDS)
        if unknown:
            raise CockpitError(
                f"Unsupported expert update field(s): {', '.join(unknown)}",
                status_code=400,
                code="invalid_expert",
            )
        async with self._experts_lock:
            existing = await self._remote_get_expert(slug, on=on)
            updated = Expert(
                schema_version=existing.schema_version,
                id=existing.id,
                name=data["name"] if "name" in data else existing.name,
                description=data["description"] if "description" in data else existing.description,
                harness=data["harness"] if "harness" in data else existing.harness,
                model=data["model"] if "model" in data else existing.model,
                effort=data["effort"] if "effort" in data else existing.effort,
                tags=data["tags"] if "tags" in data else existing.tags,
                created_at=existing.created_at,
                updated_at=utc_now_iso(),
                instructions=(
                    data["instructions"] if "instructions" in data else existing.instructions
                ),
            )
            await self._remote_write_expert(updated, check_safe=False, on=on)
        return updated

    async def delete_expert(self, expert_id: str, *, on: str | None = None) -> str:
        slug = validate_slug(expert_id)
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.delete_expert(slug)
        async with self._experts_lock:
            try:
                deleted = await self._unlink_drop_file_async("experts", slug, on=on)
            except CockpitError as exc:
                if exc.code == "path_forbidden":
                    raise CockpitError(
                        f"Refusing to access symlinked expert file '{slug}.md'",
                        status_code=400,
                        code="unsafe_path",
                    ) from exc
                raise
            if not deleted:
                raise CockpitError(
                    f"Expert '{slug}' not found",
                    status_code=404,
                    code="not_found",
                )
        return slug

    async def export_experts(
        self,
        *,
        ids: Sequence[str] | None = None,
        fmt: str = "json",
        on: str | None = None,
    ) -> tuple[str, str, bytes]:
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.export_experts(ids=ids, fmt=fmt)
        requested_ids, normalized_fmt = validate_export_request(ids=ids, fmt=fmt)
        if requested_ids is not None:
            selected = [await self._remote_get_expert(slug, on=on) for slug in requested_ids]
        else:
            selected = await self.list_experts(on=on)
        return build_export_payload(selected, fmt=normalized_fmt)

    async def import_experts(
        self,
        payload: Mapping[str, Any] | str,
        *,
        conflict: str = "skip",
        dry_run: bool = False,
        on: str | None = None,
    ) -> dict[str, Any]:
        if not self._uses_remote_experts_fs(on=on):
            return self._experts_store.import_experts(
                payload, conflict=conflict, dry_run=dry_run
            )
        if dry_run:
            existing = await self._remote_existing_experts(on=on)
            result, _ = plan_expert_imports(
                payload, existing, conflict=conflict, dry_run=True
            )
            return result
        async with self._experts_lock:
            existing = await self._remote_existing_experts(on=on)
            result, to_write = plan_expert_imports(
                payload, existing, conflict=conflict, dry_run=False
            )
            for final_expert in to_write:
                await self._remote_write_expert(final_expert, check_safe=True, on=on)
            return result

    async def launch_worker(
        self,
        *,
        objective,
        harness="pi",
        model=None,
        effort=None,
        name=None,
        parent,
        on: str | None = None,
        keep: bool | None = None,
        labels: dict[str, str] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        standalone: bool = False,
    ):
        if on is not None:
            host_exe = await self._resolve_host_harness_executable(harness, on=on)
        else:
            host_exe = await self._resolve_host_harness_executable(harness)
        extra: dict[str, Any] = {}
        launch_bridge = self._bridge_for_core_launch()
        if launch_bridge is not None:
            extra["bridge"] = launch_bridge
        if on is not None:
            extra["on"] = on
        if self._uses_core_host_fs(on=on):
            extra["verify_cwd"] = False
        result = await delegate_core_task(
            objective,
            cwd=await self._resolve_launch_cwd(cwd, on=on),
            harness=harness,
            model=model,
            effort=effort,
            config_path=self.config_path,
            name=name,
            parent=parent,
            executable=self.executable,
            harness_executable=host_exe,
            keep=keep,
            extra_labels=labels,
            env=env,
            standalone=standalone,
            **extra,
        )
        return asdict(result)

    def get_catalog(self):
        return {"catalog": catalog_document(), "core_capabilities": core_capability_matrix()}

    def get_squad_preview(self, *, mode="core", worker_mode=None):
        mode_key = str(mode or "core").strip().lower()
        if mode_key == "herdr":
            raise CockpitError(
                "Legacy 'herdr' mode is no longer supported; use 'core' or 'native'.",
                status_code=400,
                code="bad_request",
            )
        squad = resolve_squad(self.project_root, mode=mode_key, worker_mode=worker_mode)
        result = squad.to_dict()
        result["worker_pool"] = result["squad"]["worker_pool"]
        result["effective_profile"] = squad.worker_mode
        return result

    def evaluate_proposal(self, payload):
        try:
            req = ProposalRequest.model_validate(payload)
        except ValidationError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        state = load_effective_models_state(self.project_root)
        return build_proposal(
            req,
            project_path=self.project_root,
            available=state.available,
            ratings=state.ratings,
            backend="core",
            disabled_harnesses=state.disabled_harnesses,
        )

    def validate_route_plan(self, payload):
        try:
            plan = RoutingPlan.model_validate(payload)
        except ValidationError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        state = load_effective_models_state(self.project_root)
        result = validate_route(
            plan,
            project_path=self.project_root,
            available=state.available,
            ratings=state.ratings,
            backend="core",
            disabled_harnesses=state.disabled_harnesses,
        )
        return {"valid": result.valid, "errors": result.errors, "advisories": result.advisories}

    def _safe_orchestration_path(self, relative_path):
        root = self.project_root / ".orchestration"
        parts = Path(relative_path).parts
        if (
            not relative_path
            or not parts
            or "\x00" in relative_path
            or Path(relative_path).is_absolute()
            or ".." in parts
            or root.is_symlink()
        ):
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        path = root
        for part in parts:
            path = path / part
            if path.is_symlink():
                raise CockpitError(
                    "Forbidden artifact path", status_code=403, code="path_forbidden"
                )
        if not path.resolve().is_relative_to(root.resolve()):
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        return path

    def list_runs(self):
        root = self.project_root / ".orchestration"
        if root.is_symlink():
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        if not root.is_dir():
            return {"runs": []}
        runs = []
        for path in root.iterdir():
            if path.is_symlink() or not path.is_dir() or path.name in {"inbox", "plans"}:
                continue
            files = sorted(p.name for p in path.iterdir() if p.is_file() and not p.is_symlink())
            runs.append(
                {
                    "run_id": path.name,
                    "modified_ms": int(path.stat().st_mtime * 1000),
                    "files": files,
                    **{
                        f"has_{k}": any(k in f.lower() for f in files)
                        for k in ("plan", "scout", "review", "final_plan", "state")
                    },
                }
            )
        return {"runs": sorted(runs, key=lambda x: x["modified_ms"], reverse=True)}

    def read_artifact(self, relative_path):
        self._safe_orchestration_path(relative_path)
        root = self.project_root / ".orchestration"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fds = []
        try:
            fd = os.open(root, flags | os.O_DIRECTORY)
            fds.append(fd)
            parts = Path(relative_path).parts
            for i, part in enumerate(parts):
                fd = os.open(part, flags | (os.O_DIRECTORY if i < len(parts) - 1 else 0), dir_fd=fd)
                fds.append(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CockpitError("Not a regular file", code="bad_request")
            if info.st_size > MAX_ARTIFACT_BYTES:
                raise CockpitError(
                    f"Artifact too large: size_bytes={info.st_size}, "
                    f"max_bytes={MAX_ARTIFACT_BYTES}",
                    status_code=413,
                    code="artifact_too_large",
                )
            data = os.read(fd, MAX_ARTIFACT_BYTES + 1)
            if len(data) > MAX_ARTIFACT_BYTES:
                raise CockpitError(
                    f"Artifact too large: size_bytes={len(data)}, max_bytes={MAX_ARTIFACT_BYTES}",
                    status_code=413,
                    code="artifact_too_large",
                )
            return {
                "path": relative_path,
                "size_bytes": len(data),
                "modified_ms": int(info.st_mtime * 1000),
                "content": data.decode("utf-8", errors="replace"),
            }
        except FileNotFoundError as exc:
            raise CockpitError("Artifact not found", status_code=404, code="not_found") from exc
        except OSError as exc:
            raise CockpitError(
                "Forbidden artifact path", status_code=403, code="path_forbidden"
            ) from exc
        finally:
            for fd in reversed(fds):
                os.close(fd)

    async def reminder_capability(self, *, on: str | None = None):
        from herdr_master.cockpit.reminder_host import qualify
        from herdr_master.cockpit.reminders import (
            ReminderHostCapability,
            Unqualified,
            Qualified,
        )

        if on is not None or getattr(self.bridge, "is_remote", False) is True:
            return ReminderHostCapability(Unqualified("remote_host"))
        if _in_docker():
            return ReminderHostCapability(Unqualified("remote_host"))
        capability = await asyncio.to_thread(qualify, self.project_root)
        if not isinstance(capability, ReminderHostCapability):
            return ReminderHostCapability(Unqualified("host_unqualified"))
        if not capability.qualified:
            reason = capability.reason or "host_unqualified"
            return ReminderHostCapability(Unqualified(reason))
        qualified = getattr(capability, "result", None)
        scope = getattr(qualified, "scope", None)
        expected_root = str(self.project_root.resolve())
        if (
            not isinstance(scope, (tuple, list))
            or len(scope) != 3
            or str(scope[2]) != expected_root
        ):
            return ReminderHostCapability(Unqualified("scope_mismatch"))
        return capability

    async def _require_reminder_capability(self, *, on: str | None = None):
        from herdr_master.cockpit.reminders import ReminderHostUnsupported

        capability = await self.reminder_capability(on=on)
        if not capability.qualified:
            reason = capability.reason or "host_unqualified"
            raise ReminderHostUnsupported(
                f"Cockpit reminders are host-local in v1; {reason}"
            )
        return capability

    def _reminder_ledgers(self) -> list[dict[str, Any]]:
        root = self.project_root / ".orchestration"
        ledgers: list[dict[str, Any]] = []
        if not root.is_dir() or root.is_symlink():
            return ledgers
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            path = child / "core-run.json"
            if path.is_symlink() or not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeError):
                continue
            if not isinstance(data, dict):
                continue
            lifecycle = data.get("lifecycle") or {}
            schema = lifecycle.get("schema", 0) if isinstance(lifecycle, dict) else 0
            binding = data.get("binding")
            attempts = data.get("attempts")
            if (
                schema != 1
                or not isinstance(binding, dict)
                or not isinstance(attempts, list)
            ):
                continue
            ledgers.append({"binding": binding, "attempts": attempts})
        return ledgers

    async def list_reminders(self, *, on: str | None = None) -> list[dict[str, Any]]:
        from herdr_master.cockpit.reminders import ReminderStore

        capability = await self._require_reminder_capability(on=on)
        store = ReminderStore(self.project_root, capability=capability)
        return await asyncio.to_thread(store.list)

    async def sync_reminders(self, *, on: str | None = None) -> list[dict[str, Any]]:
        from herdr_master.cockpit.activity import normalize_activity
        from herdr_master.cockpit.reminders import (
            ReminderStore,
            _recipient_key,
            _slot_key,
            build_idle_reminder_observation,
            build_task_finished_observation,
        )

        capability = await self._require_reminder_capability(on=on)
        store = ReminderStore(self.project_root, capability=capability)
        ledgers = await asyncio.to_thread(self._reminder_ledgers)
        existing = await asyncio.to_thread(store.list)
        existing_by_slot: dict[str, list[dict[str, Any]]] = {}
        for row in existing:
            existing_by_slot.setdefault(row.get("slot"), []).append(row)
        anchors = getattr(self, "_reminder_idle_anchors", None)
        if anchors is None:
            anchors = {}
            self._reminder_idle_anchors = anchors
        observations: list[dict[str, Any]] = []
        for ledger in ledgers:
            binding = ledger["binding"]
            run_id = str(binding.get("run_id") or "")
            parent = binding.get("parent")
            parent_generation = str(binding.get("parent_generation") or "")
            if not run_id or not isinstance(parent, str) or not parent or not parent_generation:
                continue
            rows = [r for r in ledger["attempts"] if isinstance(r, dict)]
            if not rows:
                continue
            actionable = [r for r in rows if r.get("schema_version") == 1]
            if not actionable:
                continue
            has_non_v1 = any(r.get("schema_version") != 1 for r in rows)
            recipient = {"address": parent, "generation": parent_generation}
            rpc_info = binding.get("rpc") if isinstance(binding.get("rpc"), Mapping) else {}
            core_instance = ""
            if rpc_info.get("core_id") is not None:
                core_instance = f"{rpc_info.get('core_id')}:{rpc_info.get('core_name')}"
            elif rpc_info.get("core_name") is not None:
                core_instance = str(rpc_info.get("core_name"))
            if not core_instance:
                core_instance = str(binding.get("endpoint", {}).get("identity") or "")
            core_host = "local"

            def receipt_verified(row: Mapping[str, Any]) -> bool:
                receipt = row.get("receipt")
                return bool(
                    isinstance(receipt, Mapping)
                    and receipt.get("provenance") == "qualified"
                    and isinstance(row.get("report_digest"), str)
                    and row.get("report_digest")
                    and receipt.get("report_digest") == row.get("report_digest")
                    and receipt.get("child_address") == row.get("address")
                    and str(receipt.get("child_generation") or "")
                    == str(row.get("generation") or "")
                    and receipt.get("parent_address") == parent
                    and str(receipt.get("parent_generation") or "") == parent_generation
                    and str(receipt.get("child_address") or "") not in ("", parent)
                )

            reconciled = (
                not has_non_v1
                and bool(actionable)
                and all(receipt_verified(row) for row in actionable)
            )
            cleanup_remaining = any(
                row.get("state") not in {"cleaned", "abandoned"} for row in actionable
            )
            digest_material = sorted(
                (
                    str(row.get("role") or ""),
                    str(row.get("task_id") or ""),
                    int(row.get("attempt") or 0),
                    str((row.get("receipt") or {}).get("receipt_id") or ""),
                )
                for row in actionable
            )
            completion_digest = hashlib.sha256(
                json.dumps(
                    digest_material,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            row_views: list[tuple[dict[str, Any], dict[str, Any], bool]] = []
            for row in actionable:
                address = row.get("address")
                if not address:
                    continue
                address = str(address)
                assignment = str(row.get("launch_token") or "")
                status = "unknown"
                owned = False
                terminal_missing = False
                telemetry = "authoritative"
                child_generation = 0
                try:
                    child_generation = int(str(row.get("generation") or "0"))
                except ValueError:
                    child_generation = 0
                try:
                    terminal = await self.bridge.get_terminal(address)
                    if isinstance(terminal, Mapping) and isinstance(terminal.get("terminal"), Mapping):
                        terminal = terminal.get("terminal")
                    if terminal is None:
                        terminal_missing = True
                        telemetry = "authoritative"
                    elif not isinstance(terminal, Mapping):
                        telemetry = "unavailable"
                    elif terminal.get("outcome") == "unknown":
                        telemetry = "unavailable"
                    else:
                        created_ms = terminal.get("created_ms")
                        if isinstance(created_ms, bool) or created_ms is None:
                            telemetry = "unavailable"
                        else:
                            child_generation = int(created_ms)
                        labels = terminal.get("labels")
                        labels = labels if isinstance(labels, Mapping) else {}
                        expected_labels = {
                            "ergo.run": run_id,
                            "ergo.role": str(row.get("role") or ""),
                            "ergo.attempt": str(row.get("attempt") or ""),
                            "ergo.token": str(row.get("launch_token") or ""),
                        }
                        labels_match = all(
                            str(labels.get(key) or "") == value
                            for key, value in expected_labels.items()
                        )
                        parent_match = str(terminal.get("parent") or "") == parent
                        address_match = str(terminal.get("address") or address) == address
                        generation_match = (
                            not row.get("generation")
                            or str(terminal.get("created_ms") or "") == str(row.get("generation"))
                        )
                        owned = bool(
                            isinstance(terminal, Mapping)
                            and telemetry == "authoritative"
                            and parent_match
                            and labels_match
                            and address_match
                            and generation_match
                        )
                        status_obj = terminal.get("status")
                        raw_status = None
                        app_name = ""
                        if isinstance(status_obj, Mapping):
                            raw_status = status_obj.get("state")
                            app_name = str(status_obj.get("app") or "")
                        harness = str(
                            labels.get("aihead.binding.harness")
                            or labels.get("aihead.harness")
                            or app_name
                            or ""
                        )
                        status = normalize_activity(harness, raw_status)
                except Exception:
                    telemetry = "unavailable"

                slot_subject = (
                    f"{run_id}/{row.get('role')}-{row.get('task_id')}-{row.get('attempt')}"
                )
                slot = _slot_key(
                    run_id, "idle_child_check", slot_subject, _recipient_key(recipient)
                )
                previous_rows = existing_by_slot.get(slot) or []
                active_rows = [r for r in previous_rows if r.get("state") == "active"]
                if slot in anchors:
                    previous_current = anchors[slot]
                else:
                    previous_current = None
                    if active_rows:
                        latest = max(active_rows, key=lambda r: int(r.get("epoch") or 0))
                        stored = latest.get("observations") or {}
                        anchor = stored.get("previous")
                        if not isinstance(anchor, dict):
                            anchor = stored.get("current")
                        if isinstance(anchor, dict):
                            previous_current = anchor
                receipt = row.get("receipt")
                completion_verified = receipt_verified(row)
                observation = build_idle_reminder_observation(
                    scope=run_id,
                    subject=slot_subject,
                    recipient=recipient,
                    assignment=assignment,
                    child_address=address,
                    parent_address=parent,
                    core_host=core_host,
                    core_instance=core_instance,
                    child_generation=child_generation,
                    parent_generation=int(parent_generation or 0),
                    observed_at=time.time(),
                    status=status,
                    owned=owned,
                    completion_verified=completion_verified,
                    previous=previous_current,
                    telemetry=telemetry,
                    missing=terminal_missing,
                )
                reason = observation.get("reason")
                if reason == "telemetry_unavailable":
                    if slot not in anchors and previous_current is not None:
                        anchors[slot] = previous_current
                elif reason in {"replaced", "identity_changed", "not_idle"}:
                    anchors[slot] = observation["observations"]["current"]
                else:
                    if reason in {
                        "status_unknown",
                        "unowned",
                        "completion_verified",
                        "missing",
                    }:
                        anchors[slot] = None
                    elif reason == "grace_pending":
                        if (
                            previous_current is None
                            or not isinstance(previous_current, Mapping)
                            or previous_current.get("status") != "idle"
                        ):
                            anchors[slot] = observation["observations"]["current"]
                    elif observation.get("eligible"):
                        if previous_current is None:
                            anchors[slot] = observation["observations"]["current"]
                row_views.append((row, observation, owned))
            if row_views:
                observations.append(
                    build_task_finished_observation(
                        scope=run_id,
                        run_id=run_id,
                        recipient=recipient,
                        completion_digest=completion_digest,
                        owned_children=[str(r.get("address")) for r, _o, o in row_views if o],
                        completion_verified=reconciled,
                        cleanup_remaining=cleanup_remaining,
                    )
                )
                observations.extend(observation for _r, observation, _o in row_views)
        return await asyncio.to_thread(store.sync, observations)

    async def dismiss_reminder(
        self, rid: str, epoch: int, *, actor: str, on: str | None = None
    ) -> dict[str, Any]:
        from herdr_master.cockpit.reminders import ReminderStore

        capability = await self._require_reminder_capability(on=on)
        store = ReminderStore(self.project_root, capability=capability)
        return await asyncio.to_thread(store.dismiss, rid, epoch, actor=actor)

    async def deliver_idle_reminder(
        self, rid: str, epoch: int, *, on: str | None = None
    ) -> dict[str, Any]:
        from herdr_master.cockpit.reminders import ReminderStore

        capability = await self._require_reminder_capability(on=on)
        store = ReminderStore(self.project_root, capability=capability)
        row = await asyncio.to_thread(store.get, rid, epoch=epoch)
        if row is None or row.get("state") != "active":
            raise CockpitError("Reminder is not active", status_code=409, code="conflict")
        current = (row.get("observations") or {}).get("current") or {}
        if not isinstance(current, Mapping):
            raise CockpitError("Reminder is malformed", status_code=409, code="conflict")
        parent_address = str(current.get("parent_address") or "")
        child_address = str(current.get("child_address") or "")
        assignment = str(current.get("assignment") or "")
        if not parent_address or not child_address or not assignment:
            raise CockpitError("Reminder is malformed", status_code=409, code="conflict")
        destination = {
            "core_identity": current.get("core_instance"),
            "parent_address": parent_address,
            "parent_generation": current.get("parent_generation"),
            "assignment_epoch": assignment,
        }
        await asyncio.to_thread(
            store.reserve_delivery, rid, epoch, destination=destination
        )

        def _terminal(value):
            if isinstance(value, Mapping) and isinstance(value.get("terminal"), Mapping):
                return value.get("terminal")
            return value if isinstance(value, Mapping) else None

        async def _identity_matches() -> tuple[bool, str | None]:
            fresh = await asyncio.to_thread(store.get, rid, epoch=epoch)
            if (
                fresh is None
                or fresh.get("state") != "active"
                or fresh.get("condition_revision") != row.get("condition_revision")
                or (fresh.get("observations") or {}).get("current") != dict(current)
            ):
                return False, "reminder changed before delivery"
            parent_terminal = _terminal(await self.bridge.get_terminal(parent_address))
            child_terminal = _terminal(await self.bridge.get_terminal(child_address))
            if parent_terminal is None:
                return False, "parent is absent or unverifiable"
            if child_terminal is None:
                return False, "child is absent or unverifiable"
            if (
                parent_terminal.get("state") != "live"
                or str(parent_terminal.get("created_ms") or "")
                != str(current.get("parent_generation") or "")
            ):
                return False, "parent identity changed before delivery"
            if (
                child_terminal.get("state") != "live"
                or str(child_terminal.get("created_ms") or "")
                != str(current.get("child_generation") or "")
                or str(child_terminal.get("parent") or "") != parent_address
            ):
                return False, "child identity changed before delivery"
            labels = child_terminal.get("labels")
            labels = labels if isinstance(labels, Mapping) else {}
            subject = str(row.get("subject") or "")
            expected_labels = {
                "ergo.run": str(row.get("scope") or ""),
                "ergo.token": assignment,
            }
            try:
                tail = subject.split("/", 1)[1]
                role, rest = tail.split("-", 1)
                _task_id, attempt_value = rest.rsplit("-", 1)
                expected_labels.update(
                    {
                        "ergo.role": role,
                        "ergo.attempt": attempt_value,
                    }
                )
            except (IndexError, ValueError):
                return False, "reminder subject is malformed"
            if not all(str(labels.get(k) or "") == v for k, v in expected_labels.items()):
                return False, "child labels changed before delivery"
            return True, None

        payload = (
            f"Cockpit idle observation [reminder={rid} epoch={epoch}]: may be stale. "
            "Review the current Cockpit reminder and assignment before responding. "
            "No action authorized by this notice."
        )
        try:
            matched, mismatch_error = await _identity_matches()
        except Exception as exc:
            matched, mismatch_error = False, str(exc)
        if not matched:
            return await asyncio.to_thread(
                store.finalize_delivery,
                rid,
                epoch,
                outcome="rejected",
                post_check="mismatch" if "changed" in str(mismatch_error or "") else "unverified",
                turn=None,
                error=mismatch_error or "delivery identity check failed",
            )
        try:
            response = await self.bridge.send_terminal(parent_address, payload)
            outcome = "confirmed"
            post_check = "unverified"
            error = None
            turn = None
            if isinstance(response, Mapping) and response.get("turn") is not None:
                turn = str(response.get("turn"))
            parent_after = _terminal(await self.bridge.get_terminal(parent_address))
            if (
                parent_after is not None
                and parent_after.get("state") == "live"
                and str(parent_after.get("created_ms") or "")
                == str(current.get("parent_generation") or "")
            ):
                post_check = "matched"
            else:
                outcome = "unknown"
                post_check = "mismatch" if parent_after is not None else "unverified"
                error = "parent identity could not be confirmed after delivery"
        except Exception as exc:
            outcome = "unknown"
            post_check = "unverified"
            turn = None
            error = str(exc)
        return await asyncio.to_thread(
            store.finalize_delivery,
            rid,
            epoch,
            outcome=outcome,
            post_check=post_check,
            turn=turn,
            error=error,
        )

    def _store(self):
        root = self.project_root / ".orchestration"
        path = root / "cockpit_inbox.json"
        if root.is_symlink() or path.is_symlink():
            raise CockpitError("Forbidden store path", status_code=403, code="path_forbidden")
        try:
            with path.open(encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save_store(self, store):
        root = self.project_root / ".orchestration"
        if root.is_symlink():
            raise CockpitError("Forbidden store path", status_code=403, code="path_forbidden")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix=".cockpit-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(store, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, root / "cockpit_inbox.json")
        finally:
            if os.path.exists(path):
                os.unlink(path)

    @staticmethod
    def _now():
        return int(time.time() * 1000)

    @staticmethod
    def _terminal_parent(term: dict[str, Any]) -> str:
        parent = term.get("parent")
        if isinstance(parent, dict):
            return str(parent.get("address") or "")
        return str(parent or "")

    @staticmethod
    def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
        text = text.lstrip("\ufeff")
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            return {}, text.strip()
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            return {}, text.strip()
        meta: dict[str, str] = {}
        for raw in lines[1:end_idx]:
            line = raw.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                try:
                    parsed = json.loads(val)
                    val = parsed if isinstance(parsed, str) else str(parsed)
                except ValueError:
                    val = val[1:-1]
            elif len(val) >= 2 and val[0] == "'" and val[-1] == "'":
                val = val[1:-1]
            if key:
                meta[key] = val
        body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
        return meta, body

    @staticmethod
    def _read_safe_regular_file(path: Path) -> tuple[str, int] | None:
        if path.is_symlink():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = None
        try:
            fd = os.open(path, flags)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_BYTES:
                return None
            data = os.read(fd, MAX_ARTIFACT_BYTES + 1)
            if len(data) > MAX_ARTIFACT_BYTES:
                return None
            return data.decode("utf-8", errors="replace"), int(info.st_mtime * 1000)
        except OSError:
            return None
        finally:
            if fd is not None:
                os.close(fd)

    def _read_referenced_file(self, raw_path: str | None) -> tuple[str, str | None]:
        if not raw_path or not isinstance(raw_path, str) or "\x00" in raw_path:
            return "", None
        cleaned = raw_path.strip()
        if not cleaned:
            return "", None
        candidate = Path(cleaned).expanduser()
        if not candidate.is_absolute():
            candidate = self.project_root / candidate
        result = self._read_safe_regular_file(candidate)
        if result is None:
            return "", None
        return result[0], str(candidate)

    def _dropbox_dirs(self, subdir: str) -> list[Path]:
        dirs: list[Path] = []
        if not self.dropbox_dir.is_symlink():
            primary = self.dropbox_dir / subdir
            if primary.is_dir() and not primary.is_symlink():
                dirs.append(primary)
        orch = self.project_root / ".orchestration"
        if not orch.is_symlink():
            secondary = orch / subdir
            if secondary.is_dir() and not secondary.is_symlink():
                if not dirs or secondary.resolve() != dirs[0].resolve():
                    dirs.append(secondary)
        return dirs

    @staticmethod
    def _validate_drop_stem(stem: str) -> str:
        if (
            not stem
            or stem in {".", ".."}
            or "/" in stem
            or "\\" in stem
            or "\x00" in stem
            or Path(stem).name != stem
        ):
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        return stem

    def _find_drop_file(self, subdir: str, stem: str) -> Path | None:
        self._validate_drop_stem(stem)
        for directory in self._dropbox_dirs(subdir):
            target = directory / f"{stem}.md"
            if target.is_symlink():
                raise CockpitError(
                    "Forbidden drop-box path", status_code=403, code="path_forbidden"
                )
            if target.is_file() and target.resolve().is_relative_to(directory.resolve()):
                return target
        return None

    def _unlink_drop_file(self, subdir: str, stem: str) -> bool:
        target = self._find_drop_file(subdir, stem)
        if target is None:
            return False
        if target.is_symlink():
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        target.unlink()
        return True

    def _iter_drop_files(self, subdir: str) -> list[tuple[str, Path, str, int]]:
        results: list[tuple[str, Path, str, int]] = []
        seen: set[str] = set()
        for directory in self._dropbox_dirs(subdir):
            resolved_dir = directory.resolve()
            for path in sorted(directory.iterdir()):
                if path.suffix != ".md" or path.is_symlink() or not path.is_file():
                    continue
                if not path.resolve().is_relative_to(resolved_dir):
                    continue
                stem = path.stem
                if not stem or stem in seen:
                    continue
                loaded = self._read_safe_regular_file(path)
                if loaded is None:
                    continue
                seen.add(stem)
                results.append((stem, path, loaded[0], loaded[1]))
        return results

    @staticmethod
    def _parse_created_ms(meta: dict[str, str], fallback_ms: int) -> int:
        raw = meta.get("created_ms")
        if raw:
            try:
                return int(raw)
            except ValueError:
                pass
        return fallback_ms

    async def _remote_cockpit_root(self, *, on: str | None = None) -> tuple[str, str]:
        """Resolve and return ``(os_family, '<home>/.herdr-master/cockpit')`` for remote Core."""
        profile = await self._probe_host_profile(on=on)
        target_os = profile.get("os") or "linux"
        home = profile.get("home") or ""
        if not home:
            raise CockpitError(
                "Failed to resolve remote host home directory",
                status_code=502,
                code="core_rpc_error",
            )
        return target_os, self._join_remote_path(target_os, home, ".herdr-master", "cockpit")

    @staticmethod
    def _join_remote_path(target_os: str, base: str, *parts: str) -> str:
        if target_os == "windows":
            return str(PureWindowsPath(base, *parts))
        return str(PurePosixPath(base, *parts))

    async def _remote_read_text(self, path: str, *, on: str | None = None) -> str | None:
        if not hasattr(self.bridge, "file_read"):
            raise CockpitError(
                "Host file read is unavailable on this bridge",
                status_code=501,
                code="core_unavailable",
            )
        try:
            reply = await self.bridge.file_read(path, on=on)
        except CockpitError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(reply, dict):
            return None
        if isinstance(reply.get("text"), str):
            text = reply["text"]
        elif isinstance(reply.get("data"), str):
            try:
                text = base64.b64decode(reply["data"], validate=True).decode(
                    "utf-8", errors="replace"
                )
            except ValueError:
                return None
        else:
            return None
        if len(text.encode("utf-8")) > MAX_ARTIFACT_BYTES:
            return None
        return text

    async def _load_store(self, *, on: str | None = None) -> dict[str, Any]:
        if not self._uses_core_host_fs(on=on):
            return self._store()
        target_os, root = await self._remote_cockpit_root(on=on)
        store_path = self._join_remote_path(target_os, root, "cockpit_inbox.json")
        text = await self._remote_read_text(store_path, on=on)
        if not text or not text.strip():
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    async def _save_store_async(self, store: dict[str, Any], *, on: str | None = None) -> None:
        if not self._uses_core_host_fs(on=on):
            self._save_store(store)
            return
        if not hasattr(self.bridge, "file_write"):
            raise CockpitError(
                "Host file write is unavailable on this bridge",
                status_code=501,
                code="core_unavailable",
            )
        target_os, root = await self._remote_cockpit_root(on=on)
        store_path = self._join_remote_path(target_os, root, "cockpit_inbox.json")
        await self.bridge.file_write(store_path, json.dumps(store), on=on)

    async def _load_tasks_doc(self, *, on: str | None = None) -> dict[str, Any]:
        from .tasks import TASKS_FILENAME, _empty_document

        target_os, root = await self._remote_cockpit_root(on=on)
        tasks_path = self._join_remote_path(target_os, root, TASKS_FILENAME)
        text = await self._remote_read_text(tasks_path, on=on)
        if not text or not text.strip():
            return _empty_document()
        try:
            data = json.loads(text)
        except ValueError:
            return _empty_document()
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            return _empty_document()
        tasks = [t for t in data["tasks"] if isinstance(t, dict)]
        return {"tasks": tasks, "revision": int(data.get("revision", 0) or 0)}

    async def _save_tasks_doc(self, doc: dict[str, Any], *, on: str | None = None) -> None:
        from .tasks import TASKS_FILENAME

        if not hasattr(self.bridge, "file_write"):
            raise CockpitError(
                "Host file write is unavailable on this bridge",
                status_code=501,
                code="core_unavailable",
            )
        target_os, root = await self._remote_cockpit_root(on=on)
        tasks_path = self._join_remote_path(target_os, root, TASKS_FILENAME)
        payload = json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        await self.bridge.file_write(tasks_path, payload, on=on)

    async def list_tasks_async(
        self, task_store: Any, *, on: str | None = None
    ) -> list[dict[str, Any]]:
        from .tasks import _newest_first

        if not self._uses_core_host_fs(on=on):
            return task_store.list()
        doc = await self._load_tasks_doc(on=on)
        return _newest_first(doc["tasks"])

    async def record_task_async(
        self,
        task_store: Any,
        objective: Any,
        *,
        session_address: str | None = None,
        origin: str = "manual",
        host: str | None = None,
        status: str | None = None,
        info: str | None = None,
        verdict: str | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        import uuid as _uuid

        from .tasks import ORIGINS, RUNNING, STATUSES, _newest_first, _now_ms

        if not self._uses_core_host_fs(on=on):
            return task_store.record(
                objective,
                session_address=session_address,
                origin=origin,
                host=host,
                status=status,
                info=info,
                verdict=verdict,
            )
        if origin not in ORIGINS:
            origin = "user"
        task_status = status if status in STATUSES else RUNNING
        now = _now_ms()
        info_text = str(info).strip()[:2000] if info is not None else ""
        verdict_text = str(verdict).strip()[:1000] if verdict is not None else ""
        task = {
            "id": _uuid.uuid4().hex,
            "objective": str(objective or "")[:500],
            "info": info_text or None,
            "verdict": verdict_text or None,
            "status": task_status,
            "session_address": session_address or None,
            "origin": origin,
            "host": host or (on if on else "local"),
            "created_ms": now,
            "updated_ms": now,
        }
        doc = await self._load_tasks_doc(on=on)
        doc["tasks"].insert(0, task)
        doc["tasks"] = _newest_first(doc["tasks"])[:500]
        doc["revision"] = int(doc.get("revision", 0)) + 1
        await self._save_tasks_doc(doc, on=on)
        return task

    async def delete_task_async(
        self, task_store: Any, task_id: str, *, on: str | None = None
    ) -> bool:
        if not self._uses_core_host_fs(on=on):
            return task_store.delete(task_id)
        doc = await self._load_tasks_doc(on=on)
        before = len(doc["tasks"])
        doc["tasks"] = [t for t in doc["tasks"] if t.get("id") != task_id]
        if len(doc["tasks"]) == before:
            return False
        doc["revision"] = int(doc.get("revision", 0)) + 1
        await self._save_tasks_doc(doc, on=on)
        return True

    async def finish_task_async(
        self,
        task_store: Any,
        task_id: str,
        status: str,
        *,
        verdict: str | None = None,
        on: str | None = None,
    ) -> dict[str, Any] | None:
        from .tasks import FINISHED, _now_ms

        if not self._uses_core_host_fs(on=on):
            return task_store.finish(task_id, status, verdict=verdict)
        if status not in FINISHED:
            raise ValueError(f"status must be one of: {', '.join(FINISHED)}")
        doc = await self._load_tasks_doc(on=on)
        updated: dict[str, Any] | None = None
        for task in doc["tasks"]:
            if task.get("id") == task_id:
                task["status"] = status
                if verdict is not None:
                    task["verdict"] = str(verdict).strip()[:1000] or None
                task["updated_ms"] = _now_ms()
                updated = dict(task)
                break
        if updated is not None:
            doc["revision"] = int(doc.get("revision", 0)) + 1
            await self._save_tasks_doc(doc, on=on)
        return updated

    async def handle_task_event_async(
        self,
        task_store: Any,
        event: dict[str, Any],
        *,
        on: str | None = None,
    ) -> list[dict[str, Any]]:
        from .crons import terminal_status
        from .tasks import RUNNING, _now_ms

        if not self._uses_core_host_fs(on=on):
            return task_store.handle_event(event)
        if not isinstance(event, dict) or event.get("type") != "finished":
            return []
        address = event.get("terminal")
        if not address:
            return []
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        status = terminal_status(data)
        doc = await self._load_tasks_doc(on=on)
        finished: list[dict[str, Any]] = []
        now = _now_ms()
        for task in doc["tasks"]:
            if task.get("status") == RUNNING and task.get("session_address") == address:
                task["status"] = status
                task["updated_ms"] = now
                finished.append(dict(task))
        if finished:
            doc["revision"] = int(doc.get("revision", 0)) + 1
            await self._save_tasks_doc(doc, on=on)
        return finished

    async def _read_referenced_file_async(
        self, raw_path: str | None, *, on: str | None = None
    ) -> tuple[str, str | None]:
        if not self._uses_core_host_fs(on=on):
            return self._read_referenced_file(raw_path)
        if not raw_path or not isinstance(raw_path, str) or "\x00" in raw_path:
            return "", None
        cleaned = raw_path.strip()
        if not cleaned:
            return "", None
        resolved = cleaned
        if cleaned == "~" or cleaned.startswith(("~/", "~\\")):
            profile = await self._probe_host_profile(on=on)
            target_os = profile.get("os") or "linux"
            home = profile.get("home") or None
            expanded = self._remote_path(cleaned, home, target_os=target_os)
            if not expanded:
                return "", None
            resolved = expanded
        try:
            text = await self._remote_read_text(resolved, on=on)
        except CockpitError as exc:
            if exc.code == "core_unavailable" or exc.status_code == 503:
                raise
            return "", None
        if text is None:
            return "", None
        return text, resolved

    async def _remote_iter_drop_files(
        self, subdir: str, *, on: str | None = None
    ) -> tuple[str, list[tuple[str, str, str, int]]]:
        target_os, root = await self._remote_cockpit_root(on=on)
        drop_dir = self._join_remote_path(target_os, root, subdir)
        entries: list[tuple[str, int, int]] = []
        if target_os == "windows":
            code, raw_stdout = await self._host_exec_bytes(
                ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_DROPBOX_LIST_SCRIPT],
                env={"AIHEAD_DROPBOX_DIR": drop_dir},
                on=on,
                timeout=10.0,
            )
            if code == 0 and raw_stdout.strip():
                try:
                    parsed = json.loads(raw_stdout.decode("utf-8", errors="replace"))
                except ValueError:
                    parsed = []
                raw_items = (
                    [parsed]
                    if isinstance(parsed, dict)
                    else (parsed if isinstance(parsed, list) else [])
                )
                for entry in raw_items:
                    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                        continue
                    try:
                        mtime_ms = int(entry.get("mtime_ms") or 0)
                        size = int(entry.get("size") or 0)
                    except (TypeError, ValueError):
                        mtime_ms, size = 0, 0
                    entries.append((entry["name"], mtime_ms, size))
        else:
            code, raw_stdout = await self._host_exec_bytes(
                ["sh", "-c", _UNIX_DROPBOX_LIST_SCRIPT, "sh", drop_dir],
                cwd="/",
                on=on,
                timeout=10.0,
            )
            if code == 0 and raw_stdout:
                for raw_record in raw_stdout.split(b"\0"):
                    if not raw_record:
                        continue
                    record = raw_record.decode("utf-8", errors="replace")
                    if "\t" not in record:
                        continue
                    name, meta = record.split("\t", 1)
                    parts = meta.split()
                    try:
                        mtime_ms = int(parts[0]) * 1000 if parts else 0
                        size = int(parts[1]) if len(parts) > 1 else 0
                    except ValueError:
                        mtime_ms, size = 0, 0
                    entries.append((name, mtime_ms, size))

        entries.sort(key=lambda item: item[0])
        candidates: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        for name, mtime_ms, size in entries:
            if not name.endswith(".md") or size > MAX_ARTIFACT_BYTES:
                continue
            stem = name[:-3]
            if not stem or stem in seen:
                continue
            try:
                self._validate_drop_stem(stem)
            except CockpitError:
                continue
            if target_os == "windows" and ":" in stem:
                continue
            seen.add(stem)
            file_path = self._join_remote_path(target_os, drop_dir, name)
            candidates.append((stem, file_path, mtime_ms))

        if not candidates:
            return target_os, []

        sem = asyncio.Semaphore(8)

        async def _read_candidate(
            stem: str, file_path: str, mtime_ms: int
        ) -> tuple[str, str, str, int] | None:
            async with sem:
                try:
                    content = await self._remote_read_text(file_path, on=on)
                except CockpitError as exc:
                    if exc.code == "core_unavailable" or exc.status_code == 503:
                        raise
                    return None
                if content is None:
                    return None
                return (stem, file_path, content, mtime_ms)

        loaded = await asyncio.gather(
            *(
                _read_candidate(stem, file_path, mtime_ms)
                for stem, file_path, mtime_ms in candidates
            )
        )
        results = [item for item in loaded if item is not None]
        return target_os, results

    async def _remote_read_drop_file(
        self, subdir: str, stem: str, *, on: str | None = None
    ) -> tuple[str, str, str, int, str] | None:
        self._validate_drop_stem(stem)
        target_os, root = await self._remote_cockpit_root(on=on)
        if target_os == "windows" and ":" in stem:
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        drop_dir = self._join_remote_path(target_os, root, subdir)
        filename = f"{stem}.md"
        if target_os == "windows":
            code, raw_stdout = await self._host_exec_bytes(
                ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_DROPBOX_STAT_SCRIPT],
                env={"AIHEAD_DROPBOX_DIR": drop_dir, "AIHEAD_DROPBOX_NAME": filename},
                on=on,
                timeout=10.0,
            )
            scale = 1
        else:
            code, raw_stdout = await self._host_exec_bytes(
                ["sh", "-c", _UNIX_DROPBOX_STAT_SCRIPT, "sh", drop_dir, filename],
                cwd="/",
                on=on,
                timeout=10.0,
            )
            scale = 1000
        if code == 3:
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        if code != 0:
            return None
        parts = raw_stdout.decode("utf-8", errors="replace").strip().split()
        try:
            mtime_ms = int(parts[0]) * scale if parts else 0
            size = int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            mtime_ms, size = 0, 0
        if size > MAX_ARTIFACT_BYTES:
            return None
        file_path = self._join_remote_path(target_os, drop_dir, filename)
        content = await self._remote_read_text(file_path, on=on)
        if content is None:
            return None
        return stem, file_path, content, mtime_ms, target_os

    async def _unlink_drop_file_async(
        self, subdir: str, stem: str, *, on: str | None = None
    ) -> bool:
        if not self._uses_core_host_fs(on=on):
            return self._unlink_drop_file(subdir, stem)
        self._validate_drop_stem(stem)
        target_os, root = await self._remote_cockpit_root(on=on)
        if target_os == "windows" and ":" in stem:
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        drop_dir = self._join_remote_path(target_os, root, subdir)
        filename = f"{stem}.md"
        if target_os == "windows":
            code, _ = await self._host_exec_bytes(
                ["powershell.exe", "-NoProfile", "-Command", _WINDOWS_DROPBOX_DELETE_SCRIPT],
                env={"AIHEAD_DROPBOX_DIR": drop_dir, "AIHEAD_DROPBOX_NAME": filename},
                on=on,
                timeout=10.0,
            )
        else:
            code, _ = await self._host_exec_bytes(
                ["sh", "-c", _UNIX_DROPBOX_DELETE_SCRIPT, "sh", drop_dir, filename],
                cwd="/",
                on=on,
                timeout=10.0,
            )
        if code == 0:
            return True
        if code == 4:
            return False
        if code == 3:
            raise CockpitError("Forbidden drop-box path", status_code=403, code="path_forbidden")
        raise CockpitError(
            f"Failed to delete drop-box file (exit {code})",
            status_code=502,
            code="core_rpc_error",
        )

    def _build_drop_inbox_items(
        self,
        entries: list[tuple[str, Any, str, int]],
        store: dict[str, Any],
    ) -> list[dict[str, Any]]:
        drop_states = store.get("drop_states", {})
        items: list[dict[str, Any]] = []
        for stem, _path, text, mtime_ms in entries:
            meta, body = self._parse_frontmatter(text)
            item_id = f"drop:{stem}"
            state = drop_states.get(item_id, {})
            kind = meta.get("kind", "question")
            if kind not in {"question", "update", "blocker"}:
                kind = "update"
            meta_status = meta.get("status") or "pending"
            options = self._inbox_options(meta.get("options"))
            items.append(
                {
                    "id": item_id,
                    "kind": kind,
                    "status": state.get("status", meta_status),
                    "title": meta.get("title") or stem,
                    "body": body,
                    "options": options,
                    "recommended": self._match_recommended(meta.get("recommended"), options),
                    "source_terminal": meta.get("source_terminal") or None,
                    "source_role": meta.get("source_role") or "aihead",
                    "source_name": meta.get("source_name") or "",
                    "created_ms": self._parse_created_ms(meta, mtime_ms),
                    "reply": state.get("reply"),
                    "replied_ms": state.get("replied_ms"),
                    "delivery_status": state.get("delivery_status"),
                    "delivery_error": state.get("delivery_error"),
                }
            )
        return items

    def _list_drop_inbox(self, store: dict[str, Any]) -> list[dict[str, Any]]:
        return self._build_drop_inbox_items(self._iter_drop_files("inbox"), store)

    async def _list_drop_inbox_async(
        self, store: dict[str, Any], *, on: str | None = None
    ) -> list[dict[str, Any]]:
        if not self._uses_core_host_fs(on=on):
            return self._list_drop_inbox(store)
        _, entries = await self._remote_iter_drop_files("inbox", on=on)
        return self._build_drop_inbox_items(entries, store)

    @staticmethod
    def _clean_plan_meta_value(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        cleaned = value.strip()
        return cleaned or None

    async def _enrich_plans_from_terminals(self, plans: list[dict[str, Any]]) -> None:
        if self.bridge is None or not plans:
            return
        needs_enrichment = [
            p
            for p in plans
            if p.get("source_terminal")
            and not (
                p.get("source_name")
                and p.get("harness")
                and p.get("model")
                and p.get("effort")
                and p.get("persona")
            )
        ]
        if not needs_enrichment:
            return
        try:
            listing = await self.bridge.list_terminals(all_terminals=True)
        except Exception:
            return
        terminals = listing.get("terminals") if isinstance(listing, Mapping) else None
        if not isinstance(terminals, list):
            return
        by_addr: dict[str, Mapping[str, Any]] = {}
        for term in terminals:
            if not isinstance(term, Mapping):
                continue
            addr = str(term.get("address") or "").strip()
            if not addr:
                continue
            by_addr[addr] = term
            if "/" in addr:
                short_addr = addr.rsplit("/", 1)[-1]
                by_addr.setdefault(short_addr, term)
        for plan in needs_enrichment:
            raw_term = str(plan.get("source_terminal") or "").strip()
            term = by_addr.get(raw_term)
            if term is None and "/" in raw_term:
                term = by_addr.get(raw_term.rsplit("/", 1)[-1])
            if term is None:
                continue
            labels = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
            status = term.get("status") if isinstance(term.get("status"), Mapping) else {}
            if not plan.get("source_name"):
                name = (
                    self._clean_plan_meta_value(labels.get("aihead.name"))
                    or self._clean_plan_meta_value(term.get("name"))
                )
                if name:
                    plan["source_name"] = name
            if not plan.get("harness"):
                harness = (
                    self._clean_plan_meta_value(labels.get("aihead.binding.harness"))
                    or self._clean_plan_meta_value(labels.get("aihead.harness"))
                    or self._clean_plan_meta_value(status.get("app"))
                )
                if harness:
                    plan["harness"] = harness
            if not plan.get("model"):
                model = (
                    self._clean_plan_meta_value(labels.get("aihead.binding.model"))
                    or self._clean_plan_meta_value(labels.get("aihead.model"))
                )
                if model:
                    plan["model"] = model
            if not plan.get("effort"):
                effort = (
                    self._clean_plan_meta_value(labels.get("aihead.binding.effort"))
                    or self._clean_plan_meta_value(labels.get("aihead.effort"))
                )
                if effort:
                    plan["effort"] = effort
            if not plan.get("persona"):
                persona = self._clean_plan_meta_value(labels.get("aihead.persona"))
                if persona:
                    plan["persona"] = persona

    async def _build_drop_plan_async(
        self,
        stem: str,
        path: Path | str,
        text: str,
        mtime_ms: int,
        store: dict[str, Any],
        *,
        target_os: str | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        meta, body = self._parse_frontmatter(text)
        plan_id = f"drop:{stem}"
        valid_statuses = {"pending", "approved_by_ai", "approved", "changes_requested", "archived"}
        meta_status = meta.get("status", "pending")
        if meta_status not in valid_statuses:
            meta_status = "pending"
        decision = store.get("plan_decisions", {}).get(plan_id, {})
        (summary_text, sp), (spec_text, xp), (prompt_text, up) = await asyncio.gather(
            self._read_referenced_file_async(meta.get("summary_path"), on=on),
            self._read_referenced_file_async(meta.get("spec_path"), on=on),
            self._read_referenced_file_async(meta.get("prompt_path"), on=on),
        )
        summary_text = summary_text or meta.get("summary") or ""
        spec_text = spec_text or meta.get("spec") or ""
        prompt_text = prompt_text or meta.get("prompt") or meta.get("original_prompt") or ""
        pp = str(path)

        def _basename(p: str) -> str:
            if target_os == "windows":
                return PureWindowsPath(p).name
            if target_os is not None:
                return PurePosixPath(p).name
            return Path(p).name

        return {
            "id": plan_id,
            "title": meta.get("title") or stem,
            "status": decision.get("status", meta_status),
            "source_role": meta.get("source_role") or "aihead",
            "source_terminal": meta.get("source_terminal") or None,
            "source_name": meta.get("source_name") or "",
            "persona": self._clean_plan_meta_value(meta.get("persona")),
            "harness": self._clean_plan_meta_value(meta.get("harness")),
            "model": self._clean_plan_meta_value(meta.get("model")),
            "effort": self._clean_plan_meta_value(meta.get("effort")),
            "created_ms": self._parse_created_ms(meta, mtime_ms),
            "decision_note": decision.get("decision_note"),
            "views": self._views(body, summary_text, spec_text, prompt_text, [pp, sp, xp, up]),
            "artifacts": [
                {"name": _basename(p), "path": p}
                for p in dict.fromkeys(p for p in (pp, sp, xp, up) if p)
            ],
        }

    def _build_drop_plan(
        self, stem: str, path: Path, text: str, mtime_ms: int, store: dict[str, Any]
    ) -> dict[str, Any]:
        meta, body = self._parse_frontmatter(text)
        plan_id = f"drop:{stem}"
        valid_statuses = {"pending", "approved_by_ai", "approved", "changes_requested", "archived"}
        meta_status = meta.get("status", "pending")
        if meta_status not in valid_statuses:
            meta_status = "pending"
        decision = store.get("plan_decisions", {}).get(plan_id, {})
        summary_text, sp = self._read_referenced_file(meta.get("summary_path"))
        spec_text, xp = self._read_referenced_file(meta.get("spec_path"))
        prompt_text, up = self._read_referenced_file(meta.get("prompt_path"))
        summary_text = summary_text or meta.get("summary") or ""
        spec_text = spec_text or meta.get("spec") or ""
        prompt_text = prompt_text or meta.get("prompt") or meta.get("original_prompt") or ""
        pp = str(path)
        return {
            "id": plan_id,
            "title": meta.get("title") or stem,
            "status": decision.get("status", meta_status),
            "source_role": meta.get("source_role") or "aihead",
            "source_terminal": meta.get("source_terminal") or None,
            "source_name": meta.get("source_name") or "",
            "persona": self._clean_plan_meta_value(meta.get("persona")),
            "harness": self._clean_plan_meta_value(meta.get("harness")),
            "model": self._clean_plan_meta_value(meta.get("model")),
            "effort": self._clean_plan_meta_value(meta.get("effort")),
            "created_ms": self._parse_created_ms(meta, mtime_ms),
            "decision_note": decision.get("decision_note"),
            "views": self._views(body, summary_text, spec_text, prompt_text, [pp, sp, xp, up]),
            "artifacts": [
                {"name": Path(p).name, "path": p}
                for p in dict.fromkeys(p for p in (pp, sp, xp, up) if p)
            ],
        }

    def _list_drop_plans(self, store: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._build_drop_plan(stem, path, text, mtime_ms, store)
            for stem, path, text, mtime_ms in self._iter_drop_files("plans")
        ]

    async def _list_drop_plans_async(
        self, store: dict[str, Any], *, on: str | None = None
    ) -> list[dict[str, Any]]:
        if not self._uses_core_host_fs(on=on):
            return self._list_drop_plans(store)
        target_os, entries = await self._remote_iter_drop_files("plans", on=on)
        if not entries:
            return []
        sem = asyncio.Semaphore(8)

        async def _build_entry(
            stem: str, path: str, text: str, mtime_ms: int
        ) -> dict[str, Any]:
            async with sem:
                return await self._build_drop_plan_async(
                    stem, path, text, mtime_ms, store, target_os=target_os, on=on
                )

        return list(
            await asyncio.gather(
                *(
                    _build_entry(stem, path, text, mtime_ms)
                    for stem, path, text, mtime_ms in entries
                )
            )
        )

    def _drop_plan(self, stem: str) -> dict[str, Any] | None:
        target = self._find_drop_file("plans", stem)
        if target is None:
            return None
        loaded = self._read_safe_regular_file(target)
        if loaded is None:
            return None
        return self._build_drop_plan(stem, target, loaded[0], loaded[1], self._store())

    async def _drop_plan_async(
        self, stem: str, *, on: str | None = None
    ) -> dict[str, Any] | None:
        if not self._uses_core_host_fs(on=on):
            return self._drop_plan(stem)
        loaded = await self._remote_read_drop_file("plans", stem, on=on)
        if loaded is None:
            return None
        found_stem, file_path, content, mtime_ms, target_os = loaded
        store = await self._load_store(on=on)
        return await self._build_drop_plan_async(
            found_stem, file_path, content, mtime_ms, store, target_os=target_os, on=on
        )

    async def list_inbox(self, *, internal=False, on: str | None = None):
        store = await self._load_store(on=on)
        items = list(store.get("inbox", []))
        items.extend(await self._list_drop_inbox_async(store, on=on))
        listing = await self.bridge.list_terminals(all_terminals=False)
        live_terminals = [
            t
            for t in listing.get("terminals", [])
            if t.get("state", "live") == "live" and t.get("address")
        ]
        live_addrs = {t["address"] for t in live_terminals}
        has_live_children = {
            parent_addr
            for t in live_terminals
            if (parent_addr := self._terminal_parent(t)) and parent_addr in live_addrs
        }
        for term in live_terminals:
            labels = term.get("labels") or {}
            addr = term["address"]
            parent_addr = self._terminal_parent(term)
            if (
                parent_addr
                and parent_addr in live_addrs
                and labels.get("aihead.role") != "head"
                and addr not in has_live_children
            ):
                continue
            status = term.get("status") or {}
            if not isinstance(status, dict):
                status = {}
            view = labels.get("aihead.view")
            blocked = status.get("state") == "blocked" and status.get("kind") in {
                "question",
                "permission",
                "auth",
            }
            if view == "plan" or not (
                blocked
                or view in {"question", "update", "info"}
                or labels.get("herdr.role") == "inspector"
            ):
                continue
            turn = status.get("turn", term.get("turn"))
            if addr in store.get("dismissed_live", {}):
                if store["dismissed_live"][addr] == turn:
                    continue
            state = store.get("live_states", {}).get(addr, {})
            if state.get("turn") != turn:
                state = {}
            display_name = str(labels.get("aihead.name") or "").strip() or term.get("name") or addr
            items.append(
                {
                    "id": f"live:{addr}",
                    "kind": "question" if blocked or view == "question" else "update",
                    "status": state.get("status", "pending"),
                    "title": display_name,
                    "body": status.get("message") or "",
                    "source_terminal": addr,
                    "source_role": "inspector"
                    if labels.get("herdr.role") == "inspector"
                    else ("aihead" if labels.get("aihead.role") else "worker"),
                    "source_name": display_name,
                    "created_ms": term.get("created_ms") or status.get("updated_ms") or 0,
                    "reply": state.get("reply"),
                    "replied_ms": state.get("replied_ms"),
                    "_turn": turn,
                }
            )
        items.sort(key=lambda i: i.get("created_ms") or 0, reverse=True)
        if not internal:
            for item in items:
                item.pop("_turn", None)
        return {"unread_count": sum(i["status"] == "pending" for i in items), "items": items}

    @staticmethod
    def _inbox_options(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return []
        if not isinstance(value, list):
            return []
        return [v for v in value if (isinstance(v, str) and v.strip()) or
                (isinstance(v, dict) and isinstance(v.get("label"), str) and
                 isinstance(v.get("value"), str) and v["label"].strip() and v["value"].strip())]

    @staticmethod
    def _match_recommended(value, options):
        """Return value only when it matches an option label or value."""
        if not isinstance(value, str) or not value:
            return None
        for option in options:
            if isinstance(option, str):
                if value == option:
                    return value
            elif isinstance(option, dict) and value in (option.get("label"), option.get("value")):
                return value
        return None

    async def create_inbox(self, data, *, on: str | None = None):
        if data.get("kind") not in {"question", "update", "blocker"}:
            raise ValueError("Invalid inbox kind")
        if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("title", "body")):
            raise ValueError("title and body are required")
        if data.get("source_role", "aihead") not in {"aihead", "herdr-master", "worker"}:
            raise ValueError("Invalid source role")
        options = self._inbox_options(data.get("options"))
        recommended = data.get("recommended") if isinstance(data.get("recommended"), str) else None
        if recommended and self._match_recommended(recommended, options) is None:
            raise ValueError("recommended must match an option")
        item = {
            "id": str(uuid.uuid4()),
            "kind": data["kind"],
            "status": "pending",
            "title": data["title"],
            "body": data["body"],
            "options": options,
            "recommended": recommended,
            "source_role": data.get("source_role", "aihead"),
            "source_terminal": data.get("source_terminal"),
            "source_name": data.get("source_name", ""),
            "created_ms": self._now(),
            "reply": None,
            "replied_ms": None,
        }
        store = await self._load_store(on=on)
        store.setdefault("inbox", []).append(item)
        await self._save_store_async(store, on=on)
        return item

    async def _find_inbox(self, item_id, *, on: str | None = None):
        if item_id.startswith(("live:", "drop:")):
            for item in (await self.list_inbox(internal=True, on=on))["items"]:
                if item["id"] == item_id:
                    return item
        else:
            for item in (await self._load_store(on=on)).get("inbox", []):
                if item["id"] == item_id:
                    return item
        raise CockpitError("Inbox item not found", status_code=404, code="not_found")

    async def _update_inbox(self, item, *, on: str | None = None, **updates):
        store = await self._load_store(on=on)
        if item["id"].startswith("live:"):
            store.setdefault("live_states", {})[item["source_terminal"]] = {
                "turn": item.get("_turn"),
                **updates,
            }
        elif item["id"].startswith("drop:"):
            entry = store.setdefault("drop_states", {}).setdefault(item["id"], {})
            entry.update(updates)
        else:
            for saved in store.get("inbox", []):
                if saved["id"] == item["id"]:
                    saved.update(updates)
                    break
        await self._save_store_async(store, on=on)
        item.update(updates)
        item.pop("_turn", None)
        return item

    async def _deliver(self, terminal, text, force=False, *, on: str | None = None):
        if not terminal:
            return {"sent": False, "error": "No source terminal"}
        target = str(terminal).strip()
        if not target:
            return {"sent": False, "error": "No source terminal"}
        if isinstance(on, str) and on.strip() and "/" not in target:
            target = f"{on.strip()}/{target}"
        try:
            result = await self.effect_queue.run(
                target,
                "send",
                lambda: self.bridge.send_terminal(target, text, force=force),
            )
            if isinstance(result, dict):
                if result.get("error"):
                    error = str(result["error"])
                    logger.warning("Delivery to terminal %s failed: %s", target, error)
                    return {"sent": False, "error": error}
                if result.get("started") is False:
                    reason = str(
                        result.get("reason")
                        or result.get("message")
                        or result.get("status")
                        or "Terminal did not start turn"
                    )
                    logger.warning("Delivery to terminal %s not started: %s", target, reason)
                    return {"sent": False, "error": reason}
                if result.get("sent") is False:
                    error = str(result.get("error") or "Delivery failed")
                    logger.warning("Delivery to terminal %s failed: %s", target, error)
                    return {"sent": False, "error": error}
            return {"sent": True}
        except Exception as exc:
            logger.warning("Delivery to terminal %s raised error: %s", target, exc)
            return {"sent": False, "error": str(exc)}

    async def reply_inbox(self, item_id, text, force=False, *, on: str | None = None):
        if not isinstance(text, str) or not text.strip() or not isinstance(force, bool):
            raise ValueError("text must be non-empty and force must be a boolean")
        item = await self._find_inbox(item_id, on=on)
        if item.get("status") != "pending" and not force:
            logger.info(
                "Inbox reply to %s skipped: status=%s (terminal=%s, on=%s)",
                item_id,
                item.get("status"),
                item.get("source_terminal"),
                on,
            )
            return {
                "item": item,
                "delivered": False,
                "delivery": {"sent": False, "skipped": True, "reason": "not_pending"},
            }
        source_terminal = item.get("source_terminal")
        delivery = await self._deliver(
            source_terminal, f"Inbox reply ({item['title']}): {text}", force, on=on
        )
        if item_id.startswith("live:") and not delivery["sent"]:
            raise CockpitError(delivery["error"], status_code=502, code="delivery_failed")
        if source_terminal and not delivery["sent"]:
            err_msg = delivery.get("error") or "Delivery failed"
            logger.warning(
                "Inbox reply delivery failed for %s (terminal=%s, on=%s): %s",
                item_id,
                source_terminal,
                on,
                err_msg,
            )
            item = await self._update_inbox(
                item,
                on=on,
                reply=text,
                replied_ms=self._now(),
                delivery_status="failed",
                delivery_error=err_msg,
            )
            return {"item": item, "delivered": False, "delivery": delivery}
        item = await self._update_inbox(
            item,
            on=on,
            status="answered",
            reply=text,
            replied_ms=self._now(),
            delivery_status="delivered" if delivery["sent"] else None,
            delivery_error=None,
        )
        return {"item": item, "delivered": delivery["sent"], "delivery": delivery}

    async def dismiss_inbox(self, item_id, *, on: str | None = None):
        return {
            "item": await self._update_inbox(
                await self._find_inbox(item_id, on=on), on=on, status="dismissed"
            )
        }

    async def delete_inbox_item(self, item_id, *, on: str | None = None):
        if item_id.startswith("drop:"):
            stem = item_id[5:]
            if not await self._unlink_drop_file_async("inbox", stem, on=on):
                raise CockpitError("Inbox item not found", status_code=404, code="not_found")
            store = await self._load_store(on=on)
            store.get("drop_states", {}).pop(item_id, None)
            await self._save_store_async(store, on=on)
            return {"deleted": item_id}
        item = await self._find_inbox(item_id, on=on)
        store = await self._load_store(on=on)
        if item_id.startswith("live:"):
            addr = item["source_terminal"]
            store.setdefault("dismissed_live", {})[addr] = item.get("_turn")
            store.get("live_states", {}).pop(addr, None)
        else:
            store["inbox"] = [i for i in store.get("inbox", []) if i["id"] != item_id]
        await self._save_store_async(store, on=on)
        return {"deleted": item_id}

    async def clear_non_pending_inbox(self, *, on: str | None = None):
        store = await self._load_store(on=on)
        items = store.get("inbox", [])
        kept = [item for item in items if item["status"] == "pending"]
        deleted_count = len(items) - len(kept)
        store["inbox"] = kept
        for drop_item in await self._list_drop_inbox_async(store, on=on):
            if drop_item["status"] != "pending":
                stem = drop_item["id"][5:]
                if await self._unlink_drop_file_async("inbox", stem, on=on):
                    store.get("drop_states", {}).pop(drop_item["id"], None)
                    deleted_count += 1
        await self._save_store_async(store, on=on)
        listing = await self.list_inbox(on=on)
        return {"deleted_count": deleted_count, "unread_count": listing["unread_count"]}

    @staticmethod
    def _views(plan, summary, spec, prompt, paths=None):
        titles = ("Plan", "AiHead Summary & Decisions", "Spec", "Original Prompt (User Request)")
        return {
            key: {"title": title, "content": content or "", "path": path}
            for key, title, content, path in zip(
                ("plan", "summary", "spec", "prompt"),
                titles,
                (plan, summary, spec, prompt),
                paths or [None] * 4,
                strict=False,
            )
        }

    def _run_plan(self, run_id):
        if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
            return None
        root = self._safe_orchestration_path(run_id)
        if not root.is_dir():
            return None

        def artifact(names):
            for name in names:
                relative = f"{run_id}/{name}"
                try:
                    return self.read_artifact(relative)["content"], relative
                except CockpitError as exc:
                    if exc.status_code not in (403, 404):
                        raise
            return "", None

        plan, pp = artifact(["plan.md", "final_plan.md"])
        summary, sp = artifact(["summary.md", "handoff.md", "review_report.md"])
        spec, xp = artifact(["spec.md"])
        prompt, up = artifact(["prompt.md", "briefs/scout.md", "briefs/architect.md", "brief.md"])
        _, handoff_path = artifact(["handoff.md"])
        if not (pp or xp or handoff_path):
            return None
        if not summary:
            summary, sp = artifact(["scout_report.md"])
            summary = summary or f"# Run summary\n\nOrchestration run: {run_id}"
        decision = self._store().get("plan_decisions", {}).get(f"run:{run_id}", {})
        _, progressed_path = artifact(["handoff.md", "review_report.md", "final_plan.md"])
        briefs = root / "briefs"
        brief_progress = False
        if briefs.is_dir() and not briefs.is_symlink():
            brief_progress = any(
                p.is_file() and not p.is_symlink()
                and (p.name == "integrator.md" or p.match("coder-*.md"))
                for p in briefs.iterdir()
            )
        metadata, _ = artifact(["approval.json"])
        try:
            approval = json.loads(metadata) if metadata else {}
        except (ValueError, TypeError):
            approval = {}
        ai_approved = isinstance(approval, dict) and (
            approval.get("status") == "approved_by_ai"
            or approval.get("approved_by") in ("ai", "aihead")
            or approval.get("auto_approved") is True
        )
        inferred_status = (
            "approved_by_ai" if progressed_path or brief_progress or ai_approved else "pending"
        )
        return {
            "id": f"run:{run_id}",
            "title": run_id,
            "status": decision.get("status", inferred_status),
            "source_role": "aihead",
            "source_terminal": None,
            "source_name": run_id,
            "persona": self._clean_plan_meta_value(approval.get("persona"))
            if isinstance(approval, dict)
            else None,
            "harness": self._clean_plan_meta_value(approval.get("harness"))
            if isinstance(approval, dict)
            else None,
            "model": self._clean_plan_meta_value(approval.get("model"))
            if isinstance(approval, dict)
            else None,
            "effort": self._clean_plan_meta_value(approval.get("effort"))
            if isinstance(approval, dict)
            else None,
            "created_ms": int(root.stat().st_mtime * 1000),
            "decision_note": decision.get("decision_note"),
            "views": self._views(plan, summary, spec, prompt, [pp, sp, xp, up]),
            "artifacts": [
                {"name": Path(p).name, "path": p}
                for p in dict.fromkeys(p for p in (pp, sp, xp, up) if p)
            ],
        }

    async def list_plans(self, *, on: str | None = None):
        store = await self._load_store(on=on)
        plans = [dict(p) for p in store.get("plans", [])]
        plans.extend(await self._list_drop_plans_async(store, on=on))
        if not self._uses_core_host_fs(on=on):
            for run in self.list_runs()["runs"]:
                plan = self._run_plan(run["run_id"])
                if plan:
                    plans.append(plan)
        await self._enrich_plans_from_terminals(plans)
        plans.sort(key=lambda p: p.get("created_ms") or 0, reverse=True)
        rows = []
        for plan in plans:
            row = {k: v for k, v in plan.items() if k not in {"views", "artifacts"}}
            row.update({f"has_{k}": bool(v.get("content")) for k, v in plan["views"].items()})
            rows.append(row)
        return {"pending_count": sum(p["status"] == "pending" for p in plans), "plans": rows}

    async def get_plan(self, plan_id, *, on: str | None = None):
        plan: dict[str, Any] | None = None
        if plan_id.startswith("run:"):
            if not self._uses_core_host_fs(on=on):
                plan = self._run_plan(plan_id[4:])
        elif plan_id.startswith("drop:"):
            plan = await self._drop_plan_async(plan_id[5:], on=on)
        else:
            for saved in (await self._load_store(on=on)).get("plans", []):
                if saved["id"] == plan_id:
                    plan = dict(saved)
                    break
        if plan is not None:
            await self._enrich_plans_from_terminals([plan])
            return plan
        raise CockpitError("Plan not found", status_code=404, code="not_found")

    async def delete_plan(self, plan_id, *, on: str | None = None):
        store = await self._load_store(on=on)
        plans = store.get("plans", [])
        if any(plan["id"] == plan_id for plan in plans):
            store["plans"] = [plan for plan in plans if plan["id"] != plan_id]
            await self._save_store_async(store, on=on)
            return {"deleted": plan_id}
        if plan_id.startswith("drop:"):
            stem = plan_id[5:]
            if await self._unlink_drop_file_async("plans", stem, on=on):
                store.get("plan_decisions", {}).pop(plan_id, None)
                await self._save_store_async(store, on=on)
                return {"deleted": plan_id}
            raise CockpitError("Plan not found", status_code=404, code="not_found")
        if plan_id.startswith("run:") and not self._uses_core_host_fs(on=on):
            run_id = plan_id[4:]
            root = self.project_root / ".orchestration"
            if (not run_id or run_id == "." or "/" in run_id or ".." in run_id or "\x00" in run_id
                    or run_id == "cockpit_inbox.json" or root.is_symlink()):
                raise CockpitError("Forbidden plan path", status_code=403, code="path_forbidden")
            target = root / run_id
            if (target.is_symlink() or target.resolve() == root.resolve()
                    or not target.resolve().is_relative_to(root.resolve())):
                raise CockpitError("Forbidden plan path", status_code=403, code="path_forbidden")
            if target.is_dir() and self._run_plan(run_id):
                shutil.rmtree(target)
                store.get("plan_decisions", {}).pop(plan_id, None)
                await self._save_store_async(store, on=on)
                return {"deleted": plan_id}
        raise CockpitError("Plan not found", status_code=404, code="not_found")

    async def clear_non_pending_plans(self, *, on: str | None = None):
        listing = await self.list_plans(on=on)
        ids = [p["id"] for p in listing["plans"] if p["status"] != "pending"]
        for plan_id in ids:
            await self.delete_plan(plan_id, on=on)
        return {
            "deleted_count": len(ids),
            "pending_count": (await self.list_plans(on=on))["pending_count"],
        }

    async def create_plan(self, data, *, on: str | None = None):
        if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("title", "plan")):
            raise ValueError("title and plan are required")
        if data.get("source_role", "aihead") not in {"aihead", "herdr-master", "ergo", "council"}:
            raise ValueError("Invalid source role")
        if data.get("status", "pending") not in {"pending", "approved_by_ai"}:
            raise ValueError("Invalid initial status")
        if not all(isinstance(data.get(k, ""), str) for k in ("summary", "spec", "prompt")):
            raise ValueError("Plan views must be strings")
        plan = {
            "id": str(uuid.uuid4()),
            "title": data["title"],
            "status": data.get("status", "pending"),
            "source_role": data.get("source_role", "aihead"),
            "source_terminal": data.get("source_terminal"),
            "source_name": data.get("source_name", ""),
            "persona": self._clean_plan_meta_value(data.get("persona")),
            "harness": self._clean_plan_meta_value(data.get("harness")),
            "model": self._clean_plan_meta_value(data.get("model")),
            "effort": self._clean_plan_meta_value(data.get("effort")),
            "created_ms": self._now(),
            "decision_note": None,
            "views": self._views(
                data["plan"], data.get("summary"), data.get("spec"), data.get("prompt")
            ),
            "artifacts": [],
        }
        store = await self._load_store(on=on)
        store.setdefault("plans", []).append(plan)
        await self._save_store_async(store, on=on)
        return plan

    async def decide_plan(self, plan_id, decision, note="", *, on: str | None = None):
        statuses = {
            "approve": "approved",
            "request_changes": "changes_requested",
            "archive": "archived",
        }
        if decision not in statuses or not isinstance(note, str):
            raise ValueError("Invalid decision or note")
        plan = await self.get_plan(plan_id, on=on)
        plan.update(status=statuses[decision], decision_note=note)
        store = await self._load_store(on=on)
        if plan_id.startswith(("run:", "drop:")):
            store.setdefault("plan_decisions", {})[plan_id] = {
                "status": plan["status"],
                "decision_note": note,
            }
        else:
            for index, saved in enumerate(store.get("plans", [])):
                if saved["id"] == plan_id:
                    store["plans"][index] = plan
                    break
        await self._save_store_async(store, on=on)
        delivery = {"sent": False}
        if decision != "archive" and plan.get("source_terminal"):
            prefix = "APPROVED" if decision == "approve" else "REVISE"
            delivery = await self._deliver(
                plan["source_terminal"], f"{prefix}: {note}", on=on
            )
        return {"plan": plan, "delivered": delivery["sent"], "delivery": delivery}
