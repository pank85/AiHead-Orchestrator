"""Live catalog and available-model discovery for the unified setup TUI."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from herdr_master.core.catalog import (
    _AGY_TIERS,
    _EFFORT_BY_FLASH,
    _FLASH_BASE,
    HarnessKind,
    _allowed_efforts,
    compatibility_presets,
    default_squad_data,
    effort_phrase,
    get_harness,
    supported_harnesses,
)
from herdr_master.core.config import DEFAULT_ORCHESTRATION_MODELS, HerdrMasterConfig
from herdr_master.core.models import Squad

_PROBE_TIMEOUT_SEC = 8.0

_CLAUDE_FALLBACK_MODELS: tuple[str, ...] = (
    "claude-sonnet-4-6",
    "claude-opus-4-6",
    "claude-haiku-4-5",
    "sonnet",
    "opus",
    "haiku",
)

_HERMES_FALLBACK_MODELS: tuple[str, ...] = (
    "nousresearch/hermes-4-70b",
    "anthropic/claude-sonnet-4-6",
    "openai/gpt-5.4",
)

_CODEX_FALLBACK_MODELS: tuple[str, ...] = (
    "gpt-5.4",
    "gpt-5.3-codex",
    "o3",
)

_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-2.5-pro",
    "gemini-2.5-flash",
)

_KILO_FALLBACK_MODELS: tuple[str, ...] = (
    "kilo/~anthropic/claude-sonnet-latest",
    "kilo/~openai/gpt-sol-latest",
    "kilo/~deepseek/deepseek-v4-flash-latest",
)

_HARNESS_KIND_VALUES: frozenset[str] = frozenset(kind.value for kind in HarnessKind)
_AGY_EFFORT_SUFFIXES: tuple[str, ...] = ("-low", "-medium", "-high", "-max", "-xhigh")
_NON_PI_BARE_MODELS: frozenset[str] = frozenset(
    (
        *_AGY_TIERS,
        _FLASH_BASE,
        *_CLAUDE_FALLBACK_MODELS,
        *_CODEX_FALLBACK_MODELS,
        *_GEMINI_FALLBACK_MODELS,
        "general",
    )
)


def is_compatible_harness_model(
    kind: Union[HarnessKind, str],
    model: str,
    *,
    mode: str = "herdr",
) -> bool:
    """Return False when ``model`` clearly belongs to a different harness or mode."""
    kind_key = (kind.value if hasattr(kind, "value") else str(kind)).strip().lower()
    mode_key = str(mode).strip().lower()
    cleaned = model.strip() if isinstance(model, str) else ""
    if not kind_key or not cleaned:
        return False
    if ":" in cleaned:
        prefix = cleaned.split(":", 1)[0].strip().lower()
        if prefix in _HARNESS_KIND_VALUES:
            return False
    if kind_key == "agy":
        if mode_key == "native":
            return cleaned in _AGY_TIERS
        return cleaned not in _AGY_TIERS and "/" not in cleaned
    if cleaned in _AGY_TIERS:
        return False
    if kind_key == "kilo":
        return "/" in cleaned
    if kind_key == "opencode":
        return "/" in cleaned or cleaned == "general"
    if kind_key == "pi":
        if "/" in cleaned:
            return True
        low = cleaned.lower()
        if low in _NON_PI_BARE_MODELS or low.endswith(_AGY_EFFORT_SUFFIXES):
            return False
        return True
    if kind_key in ("claude", "codex", "gemini"):
        return "/" not in cleaned
    return True


@dataclass(frozen=True)
class ChoiceOption:
    """One selectable item in a harness, model, effort, or option picker."""

    value: Any
    label: str
    detail: str = ""


def _parse_line_models(stdout: str, detail: str) -> List[ChoiceOption]:
    options: List[ChoiceOption] = []
    for raw in stdout.splitlines():
        slug = raw.strip()
        if not slug:
            continue
        options.append(ChoiceOption(value=slug, label=slug, detail=detail))
    return options


def _parse_opencode_models(stdout: str) -> List[ChoiceOption]:
    return _parse_line_models(stdout, "opencode live")


def _parse_kilo_models(stdout: str) -> List[ChoiceOption]:
    return [
        option
        for option in _parse_line_models(stdout, "kilo live")
        if "/" in option.value and not any(c.isspace() for c in option.value)
    ]


def _parse_pi_models(stdout: str) -> List[ChoiceOption]:
    options: List[ChoiceOption] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if parts[0].lower() == "provider":
            continue
        if len(parts) < 6 or parts[4].lower() not in ("yes", "no"):
            continue
        provider, model = parts[0], parts[1]
        slug = f"{provider}/{model}"
        meta: List[str] = ["pi live"]
        if len(parts) >= 3:
            meta.append(f"ctx {parts[2]}")
        if len(parts) >= 5:
            meta.append(f"thinking {parts[4]}")
        options.append(ChoiceOption(value=slug, label=slug, detail=" | ".join(meta)))
    return options


def _parse_agy_models(stdout: str) -> List[ChoiceOption]:
    options: List[ChoiceOption] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("fetching "):
            continue
        if "\t" in line:
            slug, display = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            slug, display = parts[0], parts[1]
        slug = slug.strip()
        display = display.strip()
        if not slug:
            continue
        options.append(ChoiceOption(value=slug, label=slug, detail=display))
    return options


def _run_probe(cmd: Sequence[str], timeout: float = _PROBE_TIMEOUT_SEC) -> Optional[str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _probe_codex_models(timeout: float = _PROBE_TIMEOUT_SEC) -> List[ChoiceOption]:
    """Query the Codex app server, bounded by one deadline across all pages."""
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            ["codex", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        return []

    lines: queue.Queue[Optional[str]] = queue.Queue()

    def read_lines() -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
        except (OSError, UnicodeError, ValueError):
            pass
        finally:
            lines.put(None)

    threading.Thread(target=read_lines, daemon=True).start()
    try:
        assert proc.stdin is not None

        def send(message: dict) -> None:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()

        def response(request_id: int) -> dict:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                line = lines.get(timeout=remaining)
                if line is None:
                    raise ValueError("Codex app server exited")
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("Invalid Codex response")
                if message.get("id") == request_id:
                    result = message.get("result")
                    if "error" in message or not isinstance(result, dict):
                        raise ValueError("Codex request failed")
                    return result

        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "herdr-master", "version": "1.0"}},
            }
        )
        response(1)
        send({"method": "initialized"})
        options: List[ChoiceOption] = []
        cursors: set[str] = set()
        cursor: Optional[str] = None
        request_id = 2
        while True:
            params = {"cursor": cursor} if cursor is not None else {}
            send({"id": request_id, "method": "model/list", "params": params})
            result = response(request_id)
            data = result.get("data")
            if not isinstance(data, list):
                raise ValueError("Invalid Codex model list")
            for model in data:
                if isinstance(model, dict) and isinstance(model.get("model"), str):
                    slug = model["model"].strip()
                    if slug:
                        options.append(ChoiceOption(value=slug, label=slug, detail="codex live"))
            cursor = result.get("nextCursor")
            if cursor is None:
                return _dedupe_options(options)
            if not isinstance(cursor, str) or not cursor or len(cursor) > 1024 or cursor in cursors:
                raise ValueError("Invalid Codex pagination cursor")
            cursors.add(cursor)
            request_id += 1
    except (OSError, ValueError, TypeError, queue.Empty, TimeoutError):
        return []
    finally:
        proc.kill()
        proc.wait()
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()


def _probe_hermes_config_models() -> List[ChoiceOption]:
    cfg_path = Path(os.path.expanduser("~/.hermes/config.yaml"))
    if not cfg_path.is_file():
        return []
    try:
        from ruamel.yaml import YAML

        yaml = YAML(typ="safe")
        data = yaml.load(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    options: List[ChoiceOption] = []
    model_section = data.get("model")
    if isinstance(model_section, dict):
        default = model_section.get("default")
        provider = model_section.get("provider")
        if isinstance(default, str) and default.strip():
            val = default.strip()
            if isinstance(provider, str) and provider.strip() and "/" not in val:
                val = f"{provider.strip()}/{val}"
            options.append(ChoiceOption(value=val, label=val, detail="hermes config"))
    elif isinstance(model_section, str) and model_section.strip():
        val = model_section.strip()
        options.append(ChoiceOption(value=val, label=val, detail="hermes config"))
    return options


def _dedupe_options(items: Sequence[ChoiceOption]) -> List[ChoiceOption]:
    seen: set[Any] = set()
    result: List[ChoiceOption] = []
    for item in items:
        if item.value in seen:
            continue
        seen.add(item.value)
        result.append(item)
    return result


def _catalog_herdr_models() -> Dict[str, List[ChoiceOption]]:
    by_kind: Dict[str, List[ChoiceOption]] = {}

    def add(kind: str, model: str, detail: str) -> None:
        by_kind.setdefault(kind, []).append(ChoiceOption(value=model, label=model, detail=detail))

    squad = default_squad_data()
    for role in ("scout", "architect", "reviewer"):
        rec = squad[role]
        add(str(rec["kind"]), str(rec["model"]), f"catalog {role} default")
    for worker in squad["worker_pool"]:
        add(str(worker["kind"]), str(worker["model"]), f"catalog {worker['label']}")

    add("agy", _FLASH_BASE, "agy Flash worker family (effort per task)")
    for slug, eff in _EFFORT_BY_FLASH.items():
        add("agy", slug, f"catalog agy flash ({eff})")

    for preset in compatibility_presets():
        kind = str(preset.get("kind", ""))
        model = preset.get("model")
        if kind and isinstance(model, str) and model:
            add(kind, model, str(preset.get("note") or "catalog preset"))

    # Include known opencode defaults verified for setup.
    add("opencode", "opencode/beam-free", "setup default scout")
    add("opencode", "openai/gpt-6.1-sol", "setup default architect/reviewer")
    add("opencode", "opencode/deepseek-v4.1-flash-free", "setup default coder")

    for model in _CLAUDE_FALLBACK_MODELS:
        add("claude", model, "claude catalog/alias")
    for model in _HERMES_FALLBACK_MODELS:
        add("hermes", model, "hermes catalog fallback")
    for model in _CODEX_FALLBACK_MODELS:
        add("codex", model, "codex catalog fallback")
    for model in _GEMINI_FALLBACK_MODELS:
        add("gemini", model, "gemini catalog fallback")
    for model in _KILO_FALLBACK_MODELS:
        add("kilo", model, "kilo catalog fallback")

    return by_kind


def _catalog_native_models() -> Dict[str, List[ChoiceOption]]:
    by_kind: Dict[str, List[ChoiceOption]] = {
        "agy": [
            ChoiceOption(value=tier, label=tier, detail="native agy tier ID") for tier in _AGY_TIERS
        ]
    }
    for kind, roles in DEFAULT_ORCHESTRATION_MODELS.items():
        if kind == "agy":
            continue
        items = by_kind.setdefault(kind, [])
        for role, model in roles.items():
            items.append(ChoiceOption(value=model, label=model, detail=f"native {role} default"))
    for model in _CLAUDE_FALLBACK_MODELS:
        by_kind.setdefault("claude", []).append(
            ChoiceOption(value=model, label=model, detail="claude alias")
        )
    return by_kind


def _configured_models(
    cfg: Optional[HerdrMasterConfig], squad: Optional[Squad]
) -> tuple[Dict[str, List[ChoiceOption]], Dict[str, List[ChoiceOption]]]:
    herdr: Dict[str, List[ChoiceOption]] = {}
    native: Dict[str, List[ChoiceOption]] = {}

    def add_herdr(kind: str, model: Optional[str], detail: str = "configured") -> None:
        if model and model.strip():
            m = model.strip()
            if is_compatible_harness_model(kind, m, mode="herdr"):
                herdr.setdefault(kind, []).append(ChoiceOption(value=m, label=m, detail=detail))

    def add_native(kind: str, model: Optional[str], detail: str = "configured") -> None:
        if model and model.strip():
            m = model.strip()
            if is_compatible_harness_model(kind, m, mode="native"):
                native.setdefault(kind, []).append(ChoiceOption(value=m, label=m, detail=detail))

    if squad is not None:
        for binding in (squad.scout, squad.architect, squad.reviewer, *squad.worker_pool):
            add_herdr(binding.kind.value, binding.model)

    if cfg is not None:
        if cfg.models.available is not None:
            for kind, models in (cfg.models.available.herdr or {}).items():
                for model in models:
                    add_herdr(kind, model, detail="configured allowlist")
            for kind, models in (cfg.models.available.native or {}).items():
                for model in models:
                    add_native(kind, model, detail="configured allowlist")
        add_herdr(cfg.ai_head.binding.kind.value, cfg.ai_head.binding.model)
        if cfg.ergo and cfg.ergo.coordinator:
            add_herdr(cfg.ergo.coordinator.kind.value, cfg.ergo.coordinator.model)
        if cfg.master_coordinator:
            add_herdr(cfg.master_coordinator.kind.value, cfg.master_coordinator.model)
        for binding in (cfg.council.coordinator, cfg.council.scout, *cfg.council.members):
            add_herdr(binding.kind.value, binding.model)

        orch = cfg.orchestration
        active_kind = orch.harness.value
        if active_kind not in orch.harnesses:
            for model in (
                orch.scout_model,
                orch.architect_model,
                orch.reviewer_model,
                *orch.worker_models,
            ):
                add_native(active_kind, model)
        for h_kind, settings in orch.harnesses.items():
            for model in (
                settings.scout_model,
                settings.architect_model,
                settings.reviewer_model,
                *settings.worker_models,
            ):
                add_native(h_kind, model)

    return herdr, native


@dataclass
class ModelCatalog:
    """Selectable harnesses, models, and efforts built from live catalog + CLI probes."""

    herdr_harnesses: List[ChoiceOption]
    native_harnesses: List[ChoiceOption]
    herdr_models: Dict[str, List[ChoiceOption]] = field(default_factory=dict)
    native_models: Dict[str, List[ChoiceOption]] = field(default_factory=dict)
    live_counts: Dict[str, int] = field(default_factory=dict)

    def harnesses(self, mode: str = "herdr") -> List[ChoiceOption]:
        return list(self.native_harnesses if mode == "native" else self.herdr_harnesses)

    def models(
        self,
        kind: Union[HarnessKind, str],
        *,
        mode: str = "herdr",
        current: Optional[str] = None,
    ) -> List[ChoiceOption]:
        kind_key = (kind.value if hasattr(kind, "value") else str(kind)).strip().lower()
        mode_key = str(mode).strip().lower()
        pool = self.native_models if mode_key == "native" else self.herdr_models
        items = list(pool.get(kind_key, ()))
        if current and current.strip():
            curr = current.strip()
            # Native agy only permits tier IDs; avoid injecting invalid exact slugs into agy native.
            if not (mode_key == "native" and kind_key == "agy" and curr not in _AGY_TIERS):
                if not (mode_key == "herdr" and kind_key == "agy" and curr in _AGY_TIERS):
                    if all(opt.value != curr for opt in items):
                        items.insert(0, ChoiceOption(value=curr, label=curr, detail="current"))
        return items

    def add_custom_model(
        self,
        kind: Union[HarnessKind, str],
        model_id: str,
        *,
        mode: str = "herdr",
    ) -> None:
        """Add a custom model option to the specified harness and launch mode."""
        if not isinstance(model_id, str):
            raise ValueError(f"Model id must be a non-empty string, got {type(model_id).__name__}.")
        cleaned = model_id.strip()
        if not cleaned:
            raise ValueError("Custom model ID must not be blank.")
        mode_key = str(mode).strip().lower()
        if mode_key not in ("herdr", "native"):
            raise ValueError(f"Unknown mode {mode!r}. Expected 'herdr' or 'native'.")
        kind_key = (kind.value if hasattr(kind, "value") else str(kind)).strip().lower()
        pool = self.native_models if mode_key == "native" else self.herdr_models
        items = pool.setdefault(kind_key, [])
        if any(opt.value == cleaned for opt in items):
            return
        items.append(ChoiceOption(value=cleaned, label=cleaned, detail="custom"))

    def merge_live_models(
        self,
        kind: Union[HarnessKind, str],
        live_options: Sequence[ChoiceOption],
    ) -> None:
        """Merge live-discovered models for one harness into herdr and native pools."""
        kind_key = (kind.value if hasattr(kind, "value") else str(kind)).strip().lower()
        if not kind_key or not live_options:
            return
        if kind_key in supported_harnesses(mode="herdr"):
            combined = list(self.herdr_models.get(kind_key, ()))
            combined.extend(live_options)
            if kind_key == "agy":
                combined = [opt for opt in combined if opt.value not in _AGY_TIERS]
            self.herdr_models[kind_key] = _dedupe_options(combined)
        if kind_key in supported_harnesses(mode="native") and kind_key != "agy":
            combined = list(self.native_models.get(kind_key, ()))
            combined.extend(live_options)
            self.native_models[kind_key] = _dedupe_options(combined)
        self.live_counts[kind_key] = len(live_options)

    def efforts(
        self,
        kind: str,
        model: str,
        *,
        mode: str = "herdr",
        allow_none: bool = True,
    ) -> List[ChoiceOption]:
        allowed = _allowed_efforts(kind, model, mode=mode)
        options: List[ChoiceOption] = []
        if allow_none or not allowed:
            options.append(ChoiceOption(value=None, label="none", detail="unset / default"))
        for eff in allowed:
            phrase = effort_phrase(eff)
            options.append(ChoiceOption(value=eff, label=eff, detail=phrase or ""))
        return options


def _build_harness_options(mode: str) -> List[ChoiceOption]:
    options: List[ChoiceOption] = []
    for kind in supported_harnesses(mode=mode):
        spec = get_harness(kind)
        options.append(ChoiceOption(value=spec.kind, label=spec.kind, detail=spec.label))
    return options


def discover_harness_models(kind: Union[HarnessKind, str]) -> List[ChoiceOption]:
    """Run live CLI model discovery for a single harness."""
    kind_key = (kind.value if hasattr(kind, "value") else str(kind)).strip().lower()
    if kind_key == "opencode":
        out = _run_probe(["opencode", "models"])
        return _parse_opencode_models(out) if out else []
    if kind_key == "pi":
        out = _run_probe(["pi", "--list-models"])
        return _parse_pi_models(out) if out else []
    if kind_key == "agy":
        out = _run_probe(["agy", "models"])
        return _parse_agy_models(out) if out else []
    if kind_key == "kilo":
        out = _run_probe(["kilo", "models"], 20.0)
        return _parse_kilo_models(out) if out else []
    if kind_key == "codex":
        return _probe_codex_models()
    if kind_key == "hermes":
        return _probe_hermes_config_models()
    return []


def discover_model_catalog(
    cfg: Optional[HerdrMasterConfig] = None,
    squad: Optional[Squad] = None,
    *,
    probe_live: bool = True,
) -> ModelCatalog:
    """Build a ModelCatalog from `core.catalog` plus live CLI model discovery."""
    herdr_base = _catalog_herdr_models()
    native_base = _catalog_native_models()
    cfg_herdr, cfg_native = _configured_models(cfg, squad)

    live_results: Dict[str, List[ChoiceOption]] = {}
    if probe_live:
        with ThreadPoolExecutor(max_workers=5) as pool:
            fut_oc = pool.submit(_run_probe, ["opencode", "models"])
            fut_pi = pool.submit(_run_probe, ["pi", "--list-models"])
            fut_agy = pool.submit(_run_probe, ["agy", "models"])
            fut_kilo = pool.submit(_run_probe, ["kilo", "models"], 20.0)
            fut_codex = pool.submit(_probe_codex_models)

            oc_out = fut_oc.result()
            pi_out = fut_pi.result()
            agy_out = fut_agy.result()
            kilo_out = fut_kilo.result()
            codex_models = fut_codex.result()

        if oc_out:
            live_results["opencode"] = _parse_opencode_models(oc_out)
        if pi_out:
            live_results["pi"] = _parse_pi_models(pi_out)
        if agy_out:
            live_results["agy"] = _parse_agy_models(agy_out)
        if kilo_out:
            live_results["kilo"] = _parse_kilo_models(kilo_out)
        if codex_models:
            live_results["codex"] = codex_models
        hermes_cfg = _probe_hermes_config_models()
        if hermes_cfg:
            live_results["hermes"] = hermes_cfg

    herdr_models: Dict[str, List[ChoiceOption]] = {}
    for kind in supported_harnesses(mode="herdr"):
        combined: List[ChoiceOption] = []
        combined.extend(cfg_herdr.get(kind, ()))
        combined.extend(herdr_base.get(kind, ()))
        combined.extend(live_results.get(kind, ()))
        # Exclude native-only tier IDs from Herdr agy selection.
        if kind == "agy":
            combined = [opt for opt in combined if opt.value not in _AGY_TIERS]
        herdr_models[kind] = _dedupe_options(combined)

    native_models: Dict[str, List[ChoiceOption]] = {}
    for kind in supported_harnesses(mode="native"):
        if kind == "agy":
            native_models[kind] = list(native_base["agy"])
            continue
        combined = []
        combined.extend(cfg_native.get(kind, ()))
        combined.extend(native_base.get(kind, ()))
        combined.extend(live_results.get(kind, ()))
        native_models[kind] = _dedupe_options(combined)

    live_counts = {kind: len(items) for kind, items in live_results.items()}
    return ModelCatalog(
        herdr_harnesses=_build_harness_options("herdr"),
        native_harnesses=_build_harness_options("native"),
        herdr_models=herdr_models,
        native_models=native_models,
        live_counts=live_counts,
    )
