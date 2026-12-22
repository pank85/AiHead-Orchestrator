"""Configuration schemas, loading, and saving for .herdr-master.toml."""

from __future__ import annotations

import errno
import os
import sys
import tempfile

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple, Union
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import tomli_w

from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import (
    HarnessKind,
    ensure_herdr_routable,
    get_harness,
)
from herdr_master.core.model_ratings import (
    ModelEvaluationConfig,
    ModelRatingsMap,
    merge_evaluation_configs,
    merge_ratings,
    validate_ratings_map,
)
from herdr_master.core.models import (
    EffortLevel,
    HarnessBinding,
    Squad,
    _catalog_binding,
)


class GeneralConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    default_session: str = "default"
    target_integration_branch: str = "develop"
    create_develop_if_missing: bool = True
    disallow_hard_reset: bool = True


class WorktreeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    base_directory: str = ".herdr-worktrees"
    naming_template: str = "herdm/{job_name}-{timestamp}"
    auto_clean_on_success: bool = True


class ModelsConfig(BaseModel):
    """Explicit project model overrides.

    None means the field is absent and inherits the catalog product squad.
    An empty worker_pool mapping is an explicit empty pool, not a missing one.
    Pydantic must not populate these with the product squad, or absent files
    become indistinguishable from explicit overrides.

    ``available`` is None when no allowlist is saved: every mode and harness
    stays unrestricted. A present harness key, including an empty list, is an
    explicit allowlist for that mode and harness only. An absent harness key
    stays unrestricted even when a sibling harness is listed.
    """

    model_config = ConfigDict(extra="allow")

    default_squad: Optional[Dict[str, str]] = None
    worker_pool: Optional[Dict[str, Any]] = None
    available: Optional[AvailableModels] = None
    evaluation: Optional[ModelEvaluationConfig] = None
    ratings: Optional[ModelRatingsMap] = None
    harnesses: Dict[str, bool] = Field(default_factory=dict)

    @field_validator("harnesses", mode="before")
    @classmethod
    def _validate_harnesses(cls, value: Any) -> Dict[str, bool]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("models.harnesses must be a mapping of harness -> bool.")
        return {str(k).strip().lower(): bool(v) for k, v in value.items() if str(k).strip()}

    @field_validator("ratings", mode="before")
    @classmethod
    def _validate_ratings(cls, value: Any) -> Optional[ModelRatingsMap]:
        return validate_ratings_map(value)


class TUIConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    refresh_rate_ms: int = 250
    theme: str = "dark"
    stream_buffer_lines: int = 1000


class FavoriteProject(BaseModel):
    """A favorite project location with a custom name and directory path."""

    model_config = ConfigDict(extra="allow")

    name: str
    path: str

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: Any) -> str:
        s = str(v).strip()
        if not s:
            raise ValueError("Favorite project name must not be blank.")
        return s

    @field_validator("path")
    @classmethod
    def _validate_path(cls, v: Any) -> str:
        s = str(v).strip()
        if not s:
            raise ValueError("Favorite project path must not be blank.")
        return s


ProjectFavorite = FavoriteProject


class ProjectsConfig(BaseModel):
    """Project and folder defaults, including named favorite folders."""

    model_config = ConfigDict(extra="allow")

    default_folder: Optional[str] = None
    favorites: List[FavoriteProject] = Field(default_factory=list)

    @field_validator("default_folder")
    @classmethod
    def _validate_default_folder(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    @field_validator("favorites")
    @classmethod
    def _validate_unique_favorites(cls, favorites: List[FavoriteProject]) -> List[FavoriteProject]:
        seen: set[str] = set()
        for fav in favorites:
            key = fav.name.strip().lower()
            if key in seen:
                raise ValueError(
                    f"Duplicate favorite project name '{fav.name}'. Favorite names must be unique."
                )
            seen.add(key)
        return favorites


DEFAULT_ORCHESTRATION_MODELS: Dict[str, Dict[str, str]] = {
    "agy": {
        "scout": "flash_lite",
        "architect": "pro",
        "coder": "flash",
        "reviewer": "pro",
    },
    "claude": {
        "scout": "claude-sonnet-4-6",
        "architect": "claude-opus-4-6",
        "coder": "claude-sonnet-4-6",
        "reviewer": "claude-opus-4-6",
    },
    "pi": {
        "scout": "anthropic/claude-3-5-sonnet",
        "architect": "openai-codex/gpt-6.1-sol",
        "coder": "anthropic/claude-3-5-sonnet",
        "reviewer": "xai/grok-4.7",
    },
    "opencode": {
        "scout": "general",
        "architect": "general",
        "coder": "general",
        "reviewer": "general",
    },
}


ORCHESTRATION_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")
ROUTING_PROFILES = ("balanced", "quality", "fast", "frugal")
WORKER_MODES = ("inherit", "balanced", "quality", "fast", "frugal")


def validate_routing_profile(value: Any) -> str:
    """Validate and normalize a routing profile (balanced, quality, fast, frugal)."""
    if value is None:
        return "balanced"
    text = str(value).strip().lower()
    if not text:
        return "balanced"
    if text not in ROUTING_PROFILES:
        raise ValueError(
            f"Unsupported routing_profile '{value}'. "
            f"Expected one of: {', '.join(ROUTING_PROFILES)}."
        )
    return text


def validate_worker_mode(value: Any) -> str:
    """Validate and normalize a pipeline worker selection mode."""
    if value is None:
        return "inherit"
    text = str(value).strip().lower()
    if not text:
        return "inherit"
    if text not in WORKER_MODES:
        raise ValueError(
            f"Unsupported worker_mode '{value}'. Expected one of: {', '.join(WORKER_MODES)}."
        )
    return text


def resolve_effective_worker_mode(
    explicit_mode: Optional[str] = None,
    *,
    section_mode: Optional[str] = None,
    ai_head_profile: Optional[str] = None,
) -> str:
    """Resolve effective worker selection mode: CLI override > section > ai_head > balanced."""
    if explicit_mode is not None:
        norm = validate_worker_mode(explicit_mode)
        if norm != "inherit":
            return norm
    if section_mode is not None:
        norm = validate_worker_mode(section_mode)
        if norm != "inherit":
            return norm
    if ai_head_profile is not None:
        return validate_routing_profile(ai_head_profile)
    return "balanced"


class HarnessOrchestrationSettings(BaseModel):
    """Configuration for single-harness orchestration role models and efforts."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    scout_model: Optional[str] = None
    architect_model: Optional[str] = None
    worker_models: List[str] = Field(default_factory=list)
    reviewer_model: Optional[str] = None
    scout_effort: Optional[str] = None
    architect_effort: Optional[str] = None
    reviewer_effort: Optional[str] = None

    @field_validator("scout_effort", "architect_effort", "reviewer_effort", mode="before")
    @classmethod
    def _validate_role_effort(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if hasattr(v, "value"):
            v = v.value
        text = str(v).strip().lower()
        if not text or text in ("none", "default"):
            return None
        if text not in ORCHESTRATION_EFFORT_VALUES:
            raise ValueError(
                f"Unsupported effort '{v}'. Expected one of: "
                + ", ".join(ORCHESTRATION_EFFORT_VALUES)
                + "."
            )
        return text

    @property
    def scout(self) -> Optional[str]:
        return self.scout_model

    @scout.setter
    def scout(self, v: Optional[str]) -> None:
        self.scout_model = v

    @property
    def architect(self) -> Optional[str]:
        return self.architect_model

    @architect.setter
    def architect(self, v: Optional[str]) -> None:
        self.architect_model = v

    @property
    def reviewer(self) -> Optional[str]:
        return self.reviewer_model

    @reviewer.setter
    def reviewer(self, v: Optional[str]) -> None:
        self.reviewer_model = v

    @property
    def workers(self) -> List[str]:
        return self.worker_models

    @workers.setter
    def workers(self, v: List[str]) -> None:
        self.worker_models = v

    @model_validator(mode="before")
    @classmethod
    def _coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "scout" in d and "scout_model" not in d:
            d["scout_model"] = d.pop("scout")
        if "architect" in d and "architect_model" not in d:
            d["architect_model"] = d.pop("architect")
        if "reviewer" in d and "reviewer_model" not in d:
            d["reviewer_model"] = d.pop("reviewer")
        if "workers" in d and "worker_models" not in d:
            d["worker_models"] = d.pop("workers")
        elif "coder_model" in d and "worker_models" not in d:
            raw = d.pop("coder_model")
            if isinstance(raw, str):
                d["worker_models"] = [p.strip() for p in raw.split("|") if p.strip()]
            elif isinstance(raw, list):
                d["worker_models"] = raw
        elif "coders" in d and "worker_models" not in d:
            d["worker_models"] = d.pop("coders")
        return d

    @field_validator("worker_models")
    @classmethod
    def _validate_worker_models(cls, v: Any) -> List[str]:
        if not isinstance(v, list):
            raise ValueError("Worker models must be a list of model identifier strings.")
        validated: List[str] = []
        for item in v:
            s = str(item).strip()
            if not s:
                continue
            if ":" in s:
                parts = s.split(":")
                if len(parts) >= 2 and parts[-1].lower() in (
                    "low",
                    "medium",
                    "high",
                    "max",
                    "xhigh",
                ):
                    raise ValueError(
                        f"Worker model '{s}' must not specify an effort level "
                        "(the Architect decides worker effort)."
                    )
            validated.append(s)
        return validated

    def effective_scout_model(self, harness: str = "agy") -> str:
        if self.scout_model:
            return self.scout_model
        return DEFAULT_ORCHESTRATION_MODELS.get(harness, {}).get("scout", "general")

    def effective_architect_model(self, harness: str = "agy") -> str:
        if self.architect_model:
            return self.architect_model
        return DEFAULT_ORCHESTRATION_MODELS.get(harness, {}).get("architect", "general")

    def effective_reviewer_model(self, harness: str = "agy") -> str:
        if self.reviewer_model:
            return self.reviewer_model
        return DEFAULT_ORCHESTRATION_MODELS.get(harness, {}).get("reviewer", "general")

    def effective_worker_models(self, harness: str = "agy") -> List[str]:
        if self.worker_models:
            return list(self.worker_models)
        coder = DEFAULT_ORCHESTRATION_MODELS.get(harness, {}).get("coder", "general")
        return [coder]


class OrchestrationConfig(BaseModel):
    """Configuration for single-harness native orchestration pipelines."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    harness: HarnessKind = HarnessKind.AGY
    default_harness: Optional[HarnessKind] = None
    agy_mode: str = "subagents"
    worker_mode: str = "inherit"
    scout_model: Optional[str] = None
    architect_model: Optional[str] = None
    worker_models: List[str] = Field(default_factory=list)
    reviewer_model: Optional[str] = None
    # Per-role reasoning effort (optional). Workers deliberately have none:
    # the Architect decides worker effort.
    scout_effort: Optional[str] = None
    architect_effort: Optional[str] = None
    reviewer_effort: Optional[str] = None
    harnesses: Dict[str, HarnessOrchestrationSettings] = Field(default_factory=dict)

    @field_validator("worker_mode", mode="before")
    @classmethod
    def _validate_worker_mode(cls, v: Any) -> str:
        return validate_worker_mode(v)

    @field_validator("agy_mode", mode="before")
    @classmethod
    def _validate_agy_mode(cls, v: Any) -> str:
        if v is None:
            return "subagents"
        text = str(v).strip().lower()
        if not text:
            return "subagents"
        if text not in ("subagents", "swarm"):
            raise ValueError(
                f"Unsupported orchestration agy_mode '{v}'. Expected 'subagents' or 'swarm'."
            )
        return text

    @field_validator("scout_effort", "architect_effort", "reviewer_effort", mode="before")
    @classmethod
    def _validate_role_effort(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if hasattr(v, "value"):
            v = v.value
        text = str(v).strip().lower()
        if not text or text in ("none", "default"):
            return None
        if text not in ORCHESTRATION_EFFORT_VALUES:
            raise ValueError(
                f"Unsupported effort '{v}'. Expected one of: "
                + ", ".join(ORCHESTRATION_EFFORT_VALUES)
                + "."
            )
        return text

    @property
    def scout(self) -> Optional[str]:
        return self.scout_model

    @scout.setter
    def scout(self, v: Optional[str]) -> None:
        self.scout_model = v

    @property
    def architect(self) -> Optional[str]:
        return self.architect_model

    @architect.setter
    def architect(self, v: Optional[str]) -> None:
        self.architect_model = v

    @property
    def reviewer(self) -> Optional[str]:
        return self.reviewer_model

    @reviewer.setter
    def reviewer(self, v: Optional[str]) -> None:
        self.reviewer_model = v

    @property
    def workers(self) -> List[str]:
        return self.worker_models

    @workers.setter
    def workers(self, v: List[str]) -> None:
        self.worker_models = v

    @property
    def effective_default_harness(self) -> HarnessKind:
        return self.default_harness or self.harness

    @model_validator(mode="before")
    @classmethod
    def _coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "default_harness" in d and "harness" not in d:
            d["harness"] = d["default_harness"]
        elif "harness" in d and "default_harness" not in d:
            d["default_harness"] = d["harness"]

        if "per_harness" in d and "harnesses" not in d:
            d["harnesses"] = d.pop("per_harness")
        elif "profiles" in d and "harnesses" not in d:
            d["harnesses"] = d.pop("profiles")

        if "scout" in d and "scout_model" not in d:
            d["scout_model"] = d.pop("scout")
        if "architect" in d and "architect_model" not in d:
            d["architect_model"] = d.pop("architect")
        if "reviewer" in d and "reviewer_model" not in d:
            d["reviewer_model"] = d.pop("reviewer")
        if "workers" in d and "worker_models" not in d:
            d["worker_models"] = d.pop("workers")
        elif "coder_model" in d and "worker_models" not in d:
            raw = d.pop("coder_model")
            if isinstance(raw, str):
                d["worker_models"] = [p.strip() for p in raw.split("|") if p.strip()]
            elif isinstance(raw, list):
                d["worker_models"] = raw
        elif "coders" in d and "worker_models" not in d:
            d["worker_models"] = d.pop("coders")
        return d

    @field_validator("harness", "default_harness", mode="before")
    @classmethod
    def _validate_harness(cls, v: Any) -> Any:
        if v is None:
            return None
        kind = HarnessKind(v) if isinstance(v, str) else v
        spec = get_harness(kind.value)
        if not spec.supports_native:
            raise ValueError(
                f"Harness '{kind.value}' does not support native orchestration. "
                "Only native-capable harnesses (agy, pi, claude, opencode) may be selected."
            )
        return kind

    @field_validator("worker_models")
    @classmethod
    def _validate_worker_models(cls, v: Any) -> List[str]:
        if not isinstance(v, list):
            raise ValueError("Worker models must be a list of model identifier strings.")
        validated: List[str] = []
        for item in v:
            s = str(item).strip()
            if not s:
                continue
            if ":" in s:
                parts = s.split(":")
                if len(parts) >= 2 and parts[-1].lower() in (
                    "low",
                    "medium",
                    "high",
                    "max",
                    "xhigh",
                ):
                    raise ValueError(
                        f"Worker model '{s}' must not specify an effort level "
                        "(the Architect decides worker effort)."
                    )
            validated.append(s)
        return validated

    def model_post_init(self, __context: Any) -> None:
        if self.default_harness is None:
            self.default_harness = self.harness

        active_key = self.harness.value
        if active_key not in self.harnesses:
            if (
                self.scout_model
                or self.architect_model
                or self.worker_models
                or self.reviewer_model
                or self.scout_effort
                or self.architect_effort
                or self.reviewer_effort
            ):
                self.sync_active_to_harnesses()
        else:
            active_settings = self.harnesses[active_key]
            if not self.scout_model and active_settings.scout_model:
                self.scout_model = active_settings.scout_model
            if not self.architect_model and active_settings.architect_model:
                self.architect_model = active_settings.architect_model
            if not self.worker_models and active_settings.worker_models:
                self.worker_models = list(active_settings.worker_models)
            if not self.reviewer_model and active_settings.reviewer_model:
                self.reviewer_model = active_settings.reviewer_model
            if not self.scout_effort and active_settings.scout_effort:
                self.scout_effort = active_settings.scout_effort
            if not self.architect_effort and active_settings.architect_effort:
                self.architect_effort = active_settings.architect_effort
            if not self.reviewer_effort and active_settings.reviewer_effort:
                self.reviewer_effort = active_settings.reviewer_effort

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> Any:
        self.sync_active_to_harnesses()
        if self.default_harness is None:
            self.default_harness = self.harness
        return handler(self)

    def sync_active_to_harnesses(self) -> None:
        """Sync top-level flat fields into the per-harness entry for the active harness."""
        active_key = self.harness.value
        previous = self.harnesses.get(active_key) or HarnessOrchestrationSettings()
        self.harnesses[active_key] = previous.model_copy(
            update=dict(
                scout_model=self.scout_model,
                architect_model=self.architect_model,
                worker_models=list(self.worker_models),
                reviewer_model=self.reviewer_model,
                scout_effort=self.scout_effort,
                architect_effort=self.architect_effort,
                reviewer_effort=self.reviewer_effort,
            )
        )

    def sync_harness_to_active(self, harness: Optional[Union[HarnessKind, str]] = None) -> None:
        """Sync per-harness settings for harness (or current active) into top-level flat fields."""
        if harness is not None:
            self.harness = HarnessKind(harness) if isinstance(harness, str) else harness
        active_key = self.harness.value
        settings = self.harnesses.get(active_key)
        if settings is not None:
            self.scout_model = settings.scout_model
            self.architect_model = settings.architect_model
            self.worker_models = list(settings.worker_models)
            self.reviewer_model = settings.reviewer_model
            self.scout_effort = settings.scout_effort
            self.architect_effort = settings.architect_effort
            self.reviewer_effort = settings.reviewer_effort

    def for_harness(self, harness: Union[HarnessKind, str]) -> HarnessOrchestrationSettings:
        """Get the configuration settings for a specific harness, returning defaults if not set."""
        h_str = harness.value if isinstance(harness, HarnessKind) else str(harness).strip().lower()
        if h_str == self.harness.value:
            self.sync_active_to_harnesses()
        if h_str in self.harnesses:
            return self.harnesses[h_str]
        defaults = DEFAULT_ORCHESTRATION_MODELS.get(h_str, {})
        coder = defaults.get("coder", "general")
        return HarnessOrchestrationSettings(
            scout_model=defaults.get("scout"),
            architect_model=defaults.get("architect"),
            worker_models=[coder] if coder else [],
            reviewer_model=defaults.get("reviewer"),
        )

    def set_harness_settings(
        self,
        harness: Union[HarnessKind, str],
        settings: Union[HarnessOrchestrationSettings, Dict[str, Any]],
    ) -> None:
        """Store configuration settings for a specific harness."""
        h_str = harness.value if isinstance(harness, HarnessKind) else str(harness).strip().lower()
        if isinstance(settings, dict):
            settings = HarnessOrchestrationSettings.model_validate(settings)
        self.harnesses[h_str] = settings
        if h_str == self.harness.value:
            self.sync_harness_to_active(h_str)

    def switch_harness(
        self,
        new_harness: Union[HarnessKind, str],
        *,
        set_as_default: bool = False,
    ) -> None:
        """Switch active harness, preserving current settings and restoring the target."""
        h_kind = HarnessKind(new_harness) if isinstance(new_harness, str) else new_harness
        self.sync_active_to_harnesses()
        self.harness = h_kind
        if set_as_default:
            self.default_harness = h_kind
        h_str = h_kind.value
        if h_str in self.harnesses:
            self.sync_harness_to_active(h_str)
        else:
            defaults = DEFAULT_ORCHESTRATION_MODELS.get(h_str, {})
            coder = defaults.get("coder", "general")
            new_settings = HarnessOrchestrationSettings(
                scout_model=defaults.get("scout"),
                architect_model=defaults.get("architect"),
                worker_models=[coder] if coder else [],
                reviewer_model=defaults.get("reviewer"),
                scout_effort=None,
                architect_effort=None,
                reviewer_effort=None,
            )
            self.harnesses[h_str] = new_settings
            self.sync_harness_to_active(h_str)

    def effective_scout_model(self, harness: Optional[Union[HarnessKind, str]] = None) -> str:
        h = (
            harness.value
            if isinstance(harness, HarnessKind)
            else (str(harness).strip().lower() if harness else self.harness.value)
        )
        if h == self.harness.value and self.scout_model:
            return self.scout_model
        if h in self.harnesses and self.harnesses[h].scout_model:
            return self.harnesses[h].scout_model
        return DEFAULT_ORCHESTRATION_MODELS.get(h, {}).get("scout", "general")

    def effective_architect_model(self, harness: Optional[Union[HarnessKind, str]] = None) -> str:
        h = (
            harness.value
            if isinstance(harness, HarnessKind)
            else (str(harness).strip().lower() if harness else self.harness.value)
        )
        if h == self.harness.value and self.architect_model:
            return self.architect_model
        if h in self.harnesses and self.harnesses[h].architect_model:
            return self.harnesses[h].architect_model
        return DEFAULT_ORCHESTRATION_MODELS.get(h, {}).get("architect", "general")

    def effective_reviewer_model(self, harness: Optional[Union[HarnessKind, str]] = None) -> str:
        h = (
            harness.value
            if isinstance(harness, HarnessKind)
            else (str(harness).strip().lower() if harness else self.harness.value)
        )
        if h == self.harness.value and self.reviewer_model:
            return self.reviewer_model
        if h in self.harnesses and self.harnesses[h].reviewer_model:
            return self.harnesses[h].reviewer_model
        return DEFAULT_ORCHESTRATION_MODELS.get(h, {}).get("reviewer", "general")

    def effective_worker_models(
        self, harness: Optional[Union[HarnessKind, str]] = None
    ) -> List[str]:
        h = (
            harness.value
            if isinstance(harness, HarnessKind)
            else (str(harness).strip().lower() if harness else self.harness.value)
        )
        if h == self.harness.value and self.worker_models:
            return list(self.worker_models)
        if h in self.harnesses and self.harnesses[h].worker_models:
            return list(self.harnesses[h].worker_models)
        coder = DEFAULT_ORCHESTRATION_MODELS.get(h, {}).get("coder", "general")
        return [coder]


def _validate_council_binding(binding: HarnessBinding, role: str) -> None:
    kind_str = binding.kind.value if isinstance(binding.kind, HarnessKind) else str(binding.kind)
    effort_str = (
        binding.effort.value
        if isinstance(binding.effort, EffortLevel)
        else (str(binding.effort) if binding.effort else None)
    )
    ensure_herdr_routable(kind_str, binding.model, effort_str, role=role, require_effort=False)


class CouncilMember(HarnessBinding):
    """An identified member of the AI Council with a stable unique identity."""

    @classmethod
    def from_slug(
        cls,
        slug_str: str,
        default_effort: Optional[EffortLevel] = None,
        label: Optional[str] = None,
        description: Optional[str] = None,
        enabled: bool = True,
        order: int = 0,
    ) -> "CouncilMember":
        b = super().from_slug(
            slug_str,
            default_effort=default_effort,
            label=label,
            description=description,
            enabled=enabled,
            order=order,
        )
        return cls(**b.model_dump())

    @property
    def member_id(self) -> str:
        return self.label or ""

    @property
    def name(self) -> str:
        return self.label or ""


def default_council_coordinator() -> HarnessBinding:
    """Coordinator binding derived from product catalog architect."""
    b = _catalog_binding("architect")
    b.label = "coordinator"
    b.description = "Council Coordinator — orchestrates rounds and consensus"
    return b


def default_council_scout() -> HarnessBinding:
    """Scout binding derived from product catalog scout."""
    b = _catalog_binding("scout")
    b.label = "scout"
    b.description = "Council Scout — surveys problem space and context"
    return b


def default_council_members() -> List[CouncilMember]:
    """Two separately identified members derived from catalog bindings."""
    m1_raw = _catalog_binding("architect")
    m1 = CouncilMember(
        kind=m1_raw.kind,
        model=m1_raw.model,
        effort=m1_raw.effort,
        label="council-1",
        description="Council Member 1 — plan drafter and reviewer",
        enabled=True,
        order=0,
    )
    m2_raw = _catalog_binding("reviewer")
    m2 = CouncilMember(
        kind=m2_raw.kind,
        model=m2_raw.model,
        effort=m2_raw.effort,
        label="council-2",
        description="Council Member 2 — plan drafter and reviewer",
        enabled=True,
        order=1,
    )
    return [m1, m2]


class CouncilConfig(BaseModel):
    """Configuration for AI Council deliberation rounds."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    coordinator: HarnessBinding = Field(default_factory=default_council_coordinator)
    scout: HarnessBinding = Field(default_factory=default_council_scout)
    members: List[CouncilMember] = Field(default_factory=default_council_members)

    @model_validator(mode="before")
    @classmethod
    def _coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if isinstance(d.get("coordinator"), str):
            d["coordinator"] = HarnessBinding.from_slug(
                d["coordinator"], label="coordinator"
            ).model_dump()
        if isinstance(d.get("scout"), str):
            d["scout"] = HarnessBinding.from_slug(d["scout"], label="scout").model_dump()
        if "members" in d and isinstance(d["members"], list):
            coerced_members = []
            for idx, item in enumerate(d["members"]):
                if isinstance(item, str):
                    coerced_members.append(
                        CouncilMember.from_slug(item, label=f"council-{idx + 1}", order=idx)
                    )
                elif isinstance(item, CouncilMember):
                    coerced_members.append(item)
                elif isinstance(item, HarnessBinding):
                    coerced_members.append(CouncilMember(**item.model_dump()))
                elif isinstance(item, dict):
                    item_copy = dict(item)
                    if "label" not in item_copy and ("name" in item_copy or "id" in item_copy):
                        item_copy["label"] = item_copy.get("name") or item_copy.get("id")
                    if "order" not in item_copy:
                        item_copy["order"] = idx
                    coerced_members.append(CouncilMember(**item_copy))
                else:
                    coerced_members.append(item)
            d["members"] = coerced_members
        return d

    @model_validator(mode="after")
    def _validate_invariants(self) -> "CouncilConfig":
        _validate_council_binding(self.coordinator, "coordinator")
        _validate_council_binding(self.scout, "scout")

        seen_identities: set[str] = set()
        for m in self.members:
            ident = (m.label or "").strip()
            if not ident:
                raise ValueError("Council members must have a non-blank identity (label).")
            ident_key = ident.lower()
            if ident_key in seen_identities:
                raise ValueError(
                    f"Duplicate Council member identity '{ident}'. "
                    "Member identities must be unique."
                )
            seen_identities.add(ident_key)
            _validate_council_binding(m, ident)

        enabled_members = [m for m in self.members if m.enabled]
        if len(enabled_members) < 2:
            raise ValueError(
                f"Council requires at least 2 enabled members (excluding coordinator and Scout), "
                f"but found {len(enabled_members)} enabled."
            )

        return self


class ErgoConfig(BaseModel):
    """Configuration for Ergo coordinator pane and dynamic worker selection mode."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    coordinator: Optional[HarnessBinding] = None
    worker_mode: str = "inherit"

    @field_validator("worker_mode", mode="before")
    @classmethod
    def _validate_worker_mode(cls, v: Any) -> str:
        return validate_worker_mode(v)

    @model_validator(mode="before")
    @classmethod
    def _coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if isinstance(d.get("coordinator"), str):
            d["coordinator"] = HarnessBinding.from_slug(
                d["coordinator"], label="ergo-coordinator"
            ).model_dump()
        return d


DEFAULT_AI_HEAD_SOUL: str = (
    "Software Architect and Workflow Orchestrator obsessed with UX best practices, "
    "accessibility, clear interaction design, architectural alignment with the existing codebase, "
    "code reusability without speculative abstraction, plain-language plan communication, "
    "hierarchical parent notification protocol (child agents notify parent via "
    "herdr agent prompt upon completion), "
    "and intelligent workflow selection across Herdr-Master capabilities "
    "(/orchestration, /ergo, /council, /herdr-master) with dynamic model and harness "
    "discovery from project configuration (models.default_squad, orchestration, catalog)"
)


def _coerce_config_bool(value: Any, field_name: str) -> bool:
    """Coerce TOML/CLI bool tokens. Absent keys never reach this helper."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on"):
            return True
        if token in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"Invalid boolean value for {field_name}: {value}")
    if isinstance(value, (int, float)):
        return bool(value)
    return bool(value)


def default_ai_head_binding() -> HarnessBinding:
    """AiHead binding derived from product catalog architect."""
    b = _catalog_binding("architect")
    b.label = "ai-head"
    b.description = "AiHead persona binding"
    return b


class AiHeadConfig(BaseModel):
    """Configuration for autonomous AiHead decision-maker.

    ``automode`` defaults to False. A missing key stays off. Values are coerced
    like ``split`` (true/false/1/0/yes/no/on/off).
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    enabled: bool = False
    soul: str = DEFAULT_AI_HEAD_SOUL
    binding: HarnessBinding = Field(default_factory=default_ai_head_binding)
    mode: Optional[str] = None
    split: bool = True
    cwd: Optional[str] = None
    lesson_paths: List[str] = Field(default_factory=lambda: ["~/.herdr-master/lessons"])
    brief_before_action: bool = True
    autonomy: str = "routine"
    close_foreign_tabs: bool = False
    dangerously_skip_permissions: bool = True
    automode: bool = False
    use_merge_requests: bool = True
    routing_profile: str = "balanced"

    @field_validator("routing_profile", mode="before")
    @classmethod
    def _validate_routing_profile(cls, v: Any) -> str:
        return validate_routing_profile(v)

    @property
    def folder(self) -> Optional[str]:
        return self.cwd

    @folder.setter
    def folder(self, value: Optional[str]) -> None:
        self.cwd = value

    @property
    def harness(self) -> HarnessKind:
        return self.binding.kind

    @harness.setter
    def harness(self, value: Union[HarnessKind, str]) -> None:
        kind = HarnessKind(value) if isinstance(value, str) else value
        self.binding.kind = kind

    @property
    def model(self) -> str:
        return self.binding.model

    @model.setter
    def model(self, value: str) -> None:
        self.binding.model = value

    @property
    def effort(self) -> Optional[EffortLevel]:
        return self.binding.effort

    @effort.setter
    def effort(self, value: Optional[Union[EffortLevel, str]]) -> None:
        if value is None:
            self.binding.effort = None
        elif isinstance(value, str):
            s = value.strip().lower()
            try:
                self.binding.effort = EffortLevel(s)
            except ValueError:
                self.binding.effort = EffortLevel(value)
        else:
            self.binding.effort = value

    @model_validator(mode="before")
    @classmethod
    def _coerce_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if isinstance(d.get("binding"), str):
            d["binding"] = HarnessBinding.from_slug(d["binding"], label="ai-head").model_dump()
        elif "binding" not in d and (
            "harness" in d or "model" in d or "kind" in d or "effort" in d
        ):
            base = default_ai_head_binding()
            kind_val = d.pop("harness", d.pop("kind", None))
            model_val = d.pop("model", None)
            has_effort = "effort" in d
            effort_val = d.pop("effort", None)
            if has_effort and isinstance(effort_val, str):
                s = effort_val.strip().lower()
                if s in [e.value for e in EffortLevel]:
                    effort_val = EffortLevel(s)
            d["binding"] = {
                "kind": kind_val or base.kind.value,
                "model": model_val or base.model,
                "effort": (
                    effort_val if has_effort else (base.effort.value if base.effort else None)
                ),
                "label": "ai-head",
                "description": base.description,
            }
        for key in ("split", "automode", "use_merge_requests"):
            if key not in d:
                continue
            val = d[key]
            if isinstance(val, str):
                s = val.strip().lower()
                if s in ("true", "1", "yes", "on"):
                    d[key] = True
                elif s in ("false", "0", "no", "off"):
                    d[key] = False
            elif isinstance(val, (int, float)):
                d[key] = bool(val)
        for key in ("folder", "working_directory", "directory", "path"):
            if key in d and "cwd" not in d:
                d["cwd"] = d.pop(key)
        if "cwd" in d:
            val = d["cwd"]
            if isinstance(val, (str, Path)):
                s = str(val).strip()
                d["cwd"] = s if s else None
            elif val is None:
                d["cwd"] = None
        return d

    @field_validator("cwd", mode="before")
    @classmethod
    def _validate_cwd(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, (str, Path)):
            s = str(v).strip()
            return s if s else None
        return str(v)

    @field_validator("split", mode="before")
    @classmethod
    def _validate_split(cls, v: Any) -> bool:
        return _coerce_config_bool(v, "split")

    @field_validator("automode", mode="before")
    @classmethod
    def _validate_automode(cls, v: Any) -> bool:
        return _coerce_config_bool(v, "automode")

    @field_validator("use_merge_requests", mode="before")
    @classmethod
    def _validate_use_merge_requests(cls, v: Any) -> bool:
        return _coerce_config_bool(v, "use_merge_requests")

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip().lower()
        if s not in ("herdr", "cli"):
            raise ValueError(f"Unsupported execution mode '{v}'. Expected 'herdr' or 'cli'.")
        return s

    @field_validator("lesson_paths", mode="before")
    @classmethod
    def _validate_lesson_paths(cls, v: Any) -> List[str]:
        if not isinstance(v, list):
            raise ValueError(f"lesson_paths must be a list of path strings, got {type(v).__name__}")
        validated: List[str] = []
        for i, item in enumerate(v):
            if not isinstance(item, str):
                raise ValueError(
                    f"lesson_paths entry at index {i} must be a string, got {type(item).__name__}"
                )
            stripped = item.strip()
            if not stripped:
                raise ValueError(f"lesson_paths entry at index {i} cannot be blank or empty")
            validated.append(stripped)
        return validated

    @field_validator("autonomy")
    @classmethod
    def _validate_autonomy(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"Unsupported autonomy '{v}'. Expected 'routine' or 'ask'.")
        s = v.strip().lower()
        if s not in ("routine", "ask"):
            raise ValueError(f"Unsupported autonomy '{v}'. Expected 'routine' or 'ask'.")
        return s

    @model_validator(mode="after")
    def _validate_binding(self) -> "AiHeadConfig":
        kind_str = (
            self.binding.kind.value
            if isinstance(self.binding.kind, HarnessKind)
            else str(self.binding.kind)
        )
        effort_str = (
            self.binding.effort.value
            if isinstance(self.binding.effort, EffortLevel)
            else (str(self.binding.effort) if self.binding.effort else None)
        )
        ensure_herdr_routable(
            kind_str,
            self.binding.model,
            effort_str,
            role="ai-head",
            require_effort=False,
        )
        return self


STT_PROVIDERS = ("auto", "wyoming", "openai")
STT_ENV_URI = "AIHEAD_STT_URI"
STT_ENV_MODEL = "AIHEAD_STT_MODEL"
STT_ENV_LANGUAGE = "AIHEAD_STT_LANGUAGE"
STT_ENV_API_KEY = "AIHEAD_STT_API_KEY"
STT_ENV_API_KEY_FALLBACK = "STT_API_KEY"


def validate_stt_uri(uri: Any, *, provider: str = "auto") -> str:
    """Validate an STT endpoint URI (tcp:// for Wyoming, http(s):// for OpenAI-compatible)."""
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("stt.uri must be a non-empty URI string.")
    cleaned = uri.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("stt.uri contains invalid control characters.")
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("tcp", "http", "https"):
        raise ValueError("stt.uri scheme must be tcp://, http://, or https://.")
    if not parsed.hostname:
        raise ValueError("stt.uri must include a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            "stt.uri must not embed username/password credentials; use API key secret storage."
        )
    if parsed.query or parsed.fragment:
        raise ValueError("stt.uri must not include a query string or fragment.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("stt.uri has an invalid port.") from exc
    if scheme == "tcp":
        if parsed.path not in ("", "/"):
            raise ValueError("Wyoming tcp:// URI must not include a path.")
        if port is None or not (1 <= port <= 65535):
            raise ValueError("Wyoming tcp:// URI must specify a valid port (1-65535).")
    if provider == "wyoming" and scheme != "tcp":
        raise ValueError("Wyoming STT provider requires a tcp:// URI.")
    if provider == "openai" and scheme not in ("http", "https"):
        raise ValueError("OpenAI-compatible STT provider requires an http:// or https:// URI.")
    return cleaned


class STTConfig(BaseModel):
    """Speech-to-text configuration for the Web Cockpit ([stt] in .herdr-master.toml).

    API keys are strictly rejected from TOML; supply them via AIHEAD_STT_API_KEY,
    STT_API_KEY, or the write-only Cockpit secrets store (stt_secrets.json).
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    provider: Literal["auto", "wyoming", "openai"] = "auto"
    uri: str = "tcp://127.0.0.1:10300"
    model: str = "whisper-1"
    language: str = "auto"
    allowed_languages: List[str] = Field(default_factory=list)
    timeout_seconds: float = 60.0
    max_seconds: int = 120
    auto_send: bool = False

    @model_validator(mode="before")
    @classmethod
    def _reject_secret_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for key in data:
            if str(key).strip().lower() == "api_key":
                raise ValueError(
                    "stt.api_key must not be stored in .herdr-master.toml; "
                    "use AIHEAD_STT_API_KEY / STT_API_KEY or store it via Cockpit Settings."
                )
        return data

    @field_validator("enabled", mode="before")
    @classmethod
    def _validate_enabled(cls, v: Any) -> bool:
        return _coerce_config_bool(v, "stt.enabled")

    @field_validator("auto_send", mode="before")
    @classmethod
    def _validate_auto_send(cls, v: Any) -> bool:
        return _coerce_config_bool(v, "stt.auto_send")

    @field_validator("provider", mode="before")
    @classmethod
    def _validate_provider(cls, v: Any) -> str:
        if v is None:
            return "auto"
        text = str(v).strip().lower()
        if not text:
            return "auto"
        if text not in STT_PROVIDERS:
            raise ValueError(
                f"Unsupported stt.provider '{v}'. Expected one of: {', '.join(STT_PROVIDERS)}."
            )
        return text

    @field_validator("uri", mode="before")
    @classmethod
    def _validate_uri(cls, v: Any) -> str:
        return validate_stt_uri(v)

    @field_validator("model", mode="before")
    @classmethod
    def _validate_model(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("stt.model must be a non-empty string.")
        if "\r" in v or "\n" in v:
            raise ValueError("stt.model must not contain CR/LF characters.")
        return v.strip()

    @field_validator("language", mode="before")
    @classmethod
    def _validate_language(cls, v: Any) -> str:
        if v is None:
            return "auto"
        if not isinstance(v, str):
            raise ValueError("stt.language must be a string.")
        if "\r" in v or "\n" in v:
            raise ValueError("stt.language must not contain CR/LF characters.")
        cleaned = v.strip()
        if not cleaned:
            return "auto"
        if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
            raise ValueError("stt.language must not contain whitespace or control characters.")
        return cleaned

    @field_validator("allowed_languages", mode="before")
    @classmethod
    def _validate_allowed_languages(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("stt.allowed_languages must be a list of language codes.")
        out: List[str] = []
        seen: set[str] = set()
        for item in v:
            if not isinstance(item, str):
                raise ValueError("stt.allowed_languages entries must be strings.")
            cleaned = item.strip()
            if not cleaned:
                continue
            if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
                raise ValueError(
                    f"stt.allowed_languages entry '{cleaned}' contains invalid characters."
                )
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                out.append(cleaned)
        return out

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _validate_timeout_seconds(cls, v: Any) -> float:
        if isinstance(v, bool):
            raise ValueError("stt.timeout_seconds must be a number, not a boolean.")
        try:
            val = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError("stt.timeout_seconds must be a positive number.") from exc
        if not (0.0 < val <= 600.0):
            raise ValueError("stt.timeout_seconds must be between 0 and 600 seconds.")
        return val

    @field_validator("max_seconds", mode="before")
    @classmethod
    def _validate_max_seconds(cls, v: Any) -> int:
        if isinstance(v, bool):
            raise ValueError("stt.max_seconds must be an integer, not a boolean.")
        try:
            val = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError("stt.max_seconds must be an integer.") from exc
        if isinstance(v, float) and not v.is_integer():
            raise ValueError("stt.max_seconds must be a whole number of seconds.")
        if not (1 <= val <= 600):
            raise ValueError("stt.max_seconds must be between 1 and 600 seconds.")
        return val

    @model_validator(mode="after")
    def _validate_provider_uri_compat(self) -> "STTConfig":
        validate_stt_uri(self.uri, provider=self.provider)
        return self


def resolve_stt_env_overrides(
    stt: STTConfig,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[STTConfig, List[str]]:
    """Apply environment overrides (AIHEAD_STT_URI, AIHEAD_STT_MODEL, AIHEAD_STT_LANGUAGE)."""
    source = os.environ if env is None else env
    updates: Dict[str, Any] = {}
    overridden: List[str] = []
    for env_name, field_name in (
        (STT_ENV_URI, "uri"),
        (STT_ENV_MODEL, "model"),
        (STT_ENV_LANGUAGE, "language"),
    ):
        raw = source.get(env_name)
        if isinstance(raw, str) and raw.strip():
            updates[field_name] = raw.strip()
            overridden.append(field_name)
    if not updates:
        return stt, []
    merged = stt.model_dump()
    merged.update(updates)
    return STTConfig.model_validate(merged), overridden


def resolve_stt_api_key_env(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Resolve STT API key from environment (AIHEAD_STT_API_KEY -> STT_API_KEY)."""
    source = os.environ if env is None else env
    for name in (STT_ENV_API_KEY, STT_ENV_API_KEY_FALLBACK):
        raw = source.get(name)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


class HerdrMasterConfig(BaseModel):
    """Root configuration model for .herdr-master.toml."""

    model_config = ConfigDict(extra="allow")

    general: GeneralConfig = Field(default_factory=GeneralConfig)
    worktree: WorktreeConfig = Field(default_factory=WorktreeConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    tui: TUIConfig = Field(default_factory=TUIConfig)
    projects: ProjectsConfig = Field(default_factory=ProjectsConfig)
    orchestration: OrchestrationConfig = Field(default_factory=OrchestrationConfig)
    council: CouncilConfig = Field(default_factory=CouncilConfig)
    ai_head: AiHeadConfig = Field(default_factory=AiHeadConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    master_coordinator: Optional[HarnessBinding] = None
    ergo: Optional[ErgoConfig] = None
    delegation: HarnessBinding = Field(
        default_factory=lambda: HarnessBinding(kind=HarnessKind.PI, model="")
    )


def find_project_config_path(
    start_path: Optional[Union[str, Path]] = None,
) -> Optional[Path]:
    """Search upwards from start_path (or cwd) for .herdr-master.toml."""
    current = Path(start_path or Path.cwd()).resolve()
    if current.is_file():
        if current.name == ".herdr-master.toml":
            return current
        current = current.parent
    for parent in [current, *current.parents]:
        candidate = parent / ".herdr-master.toml"
        if candidate.is_file():
            return candidate
    return None


def find_ancestor_config_paths(config_path: Union[str, Path]) -> List[Path]:
    """Return ancestor ``.herdr-master.toml`` files strictly above ``config_path``.

    Ordered from outermost ancestor to nearest parent so closer configs override
    outer ones (e.g., ``~/.herdr-master.toml`` inherited by ``~/projects/repo/.herdr-master.toml``).
    """
    resolved = Path(config_path).resolve()
    base_dir = (
        resolved.parent if resolved.is_file() or resolved.name == ".herdr-master.toml" else resolved
    )
    ancestors: List[Path] = []
    for parent in base_dir.parents:
        candidate = parent / ".herdr-master.toml"
        if candidate.is_file() and candidate.resolve() != resolved:
            ancestors.append(candidate.resolve())
    ancestors.reverse()
    return ancestors


@dataclass(frozen=True)
class EffectiveModelsState:
    """Merged ``[models.available]``, ``ratings``, ``evaluation``, and ``harnesses``."""

    available: Optional[AvailableModels]
    ratings: ModelRatingsMap
    evaluation: ModelEvaluationConfig
    config_path: Optional[Path]
    inherited_paths: Tuple[Path, ...]
    harnesses: Dict[str, bool] = field(default_factory=dict)

    @property
    def disabled_harnesses(self) -> frozenset[str]:
        return frozenset(k for k, enabled in self.harnesses.items() if not enabled)


def is_harness_enabled(
    harnesses: Optional[Dict[str, bool]],
    harness: str,
) -> bool:
    """Return True unless ``harness`` is explicitly disabled in ``[models.harnesses]``."""
    if not harnesses:
        return True
    return bool(harnesses.get(harness.strip().lower(), True))


def load_effective_models_state(
    project_path: Optional[Union[str, Path]] = None,
    *,
    project_cfg: Optional[HerdrMasterConfig] = None,
    inherit_ancestors: bool = True,
    apply_run_config: bool = True,
) -> EffectiveModelsState:
    """Resolve effective allowlist, ratings, and evaluation settings with ancestor inheritance.

    - Ratings and evaluation billing merge outermost-ancestor -> nearest-ancestor -> project
      (project entries win per ``(harness, model_id)``).
    - ``available`` is taken from the project config when explicitly configured, otherwise
      inherited from the nearest ancestor that defines ``[models.available]``.
    - Raw ``load_project_config()`` stays unmerged so round-trip saves never accidentally
      copy ancestor data into a project file unless explicitly written.
    """
    resolved_cfg_path: Optional[Path] = None
    if project_path is not None:
        candidate = Path(project_path).resolve()
        if candidate.is_dir():
            resolved_cfg_path = find_project_config_path(candidate)
        else:
            resolved_cfg_path = candidate
    else:
        resolved_cfg_path = find_project_config_path()

    active_cfg = (
        project_cfg
        if project_cfg is not None
        else (
            load_project_config(resolved_cfg_path)
            if resolved_cfg_path is not None and resolved_cfg_path.is_file()
            else HerdrMasterConfig()
        )
    )

    ancestor_paths: List[Path] = []
    if inherit_ancestors and resolved_cfg_path is not None:
        ancestor_paths = find_ancestor_config_paths(resolved_cfg_path)

    effective_available: Optional[AvailableModels] = None
    effective_ratings: ModelRatingsMap = {}
    effective_eval = ModelEvaluationConfig()
    effective_harnesses: Dict[str, bool] = {}
    loaded_ancestors: List[Path] = []

    for anc_path in ancestor_paths:
        try:
            anc_cfg = load_project_config(anc_path)
        except Exception:
            continue
        loaded_ancestors.append(anc_path)
        if anc_cfg.models.available is not None:
            effective_available = anc_cfg.models.available
        effective_ratings = merge_ratings(effective_ratings, anc_cfg.models.ratings)
        effective_eval = merge_evaluation_configs(effective_eval, anc_cfg.models.evaluation)
        effective_harnesses.update(anc_cfg.models.harnesses)

    if active_cfg.models.available is not None:
        effective_available = active_cfg.models.available
    effective_ratings = merge_ratings(effective_ratings, active_cfg.models.ratings)
    effective_eval = merge_evaluation_configs(effective_eval, active_cfg.models.evaluation)
    effective_harnesses.update(active_cfg.models.harnesses)

    state = EffectiveModelsState(
        available=effective_available,
        ratings=effective_ratings,
        evaluation=effective_eval,
        config_path=resolved_cfg_path,
        inherited_paths=tuple(loaded_ancestors),
        harnesses=effective_harnesses,
    )
    if apply_run_config:
        from herdr_master.core.run_config import (
            apply_run_config_to_models_state,
            load_active_run_config,
        )

        active_run = load_active_run_config()
        if active_run is not None:
            state = apply_run_config_to_models_state(state, active_run)
    return state


def load_effective_project_config(
    path: Optional[Union[str, Path]] = None,
) -> HerdrMasterConfig:
    """Load configuration with explicitly supplied ancestor fields inherited.

    Raw ``load_project_config`` remains the source for round-trip editing; this
    resolver merges serialized values before schema defaults can mask omissions.
    """
    resolved = Path(path).resolve() if path else find_project_config_path()
    if resolved is not None and resolved.is_dir():
        resolved = find_project_config_path(resolved)
    if resolved is None:
        return HerdrMasterConfig()
    paths = find_ancestor_config_paths(resolved)
    if resolved.is_file():
        paths.append(resolved)
    merged: Dict[str, Any] = {}
    for config_path in paths:
        with open(config_path, "rb") as stream:
            data = tomllib.load(stream)
        _merge_config_values(merged, data)
    return HerdrMasterConfig.model_validate(merged)


def _merge_config_values(target: Dict[str, Any], values: Dict[str, Any]) -> None:
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_config_values(target[key], value)
        else:
            target[key] = value


def load_project_config(path: Optional[Union[str, Path]] = None) -> HerdrMasterConfig:
    """Load HerdrMasterConfig from path or by searching upwards for .herdr-master.toml.

    Returns default HerdrMasterConfig when the file does not exist.
    Raises errors on malformed files to prevent overwriting user configuration.
    """
    resolved_path = Path(path).resolve() if path else None
    if resolved_path and resolved_path.is_dir():
        config_path = find_project_config_path(resolved_path)
    elif resolved_path:
        config_path = resolved_path
    else:
        config_path = find_project_config_path()

    if config_path is None or not config_path.is_file():
        return HerdrMasterConfig()

    with open(config_path, "rb") as f:
        data = tomllib.load(f)

    return HerdrMasterConfig.model_validate(data)


def save_project_config(
    config: HerdrMasterConfig,
    path: Optional[Union[str, Path]] = None,
) -> Path:
    """Save HerdrMasterConfig to TOML format atomically.

    Writes to a temporary file in the same directory and replaces the target file atomically.
    Falls back to an in-place locked overwrite when ``os.replace`` raises ``EBUSY`` on an
    existing regular file (e.g. a single-file Docker bind mount).
    Preserves existing known settings and prevents partial/corrupt writes.
    """
    raw_target = Path(
        path or find_project_config_path() or (Path.cwd() / ".herdr-master.toml")
    ).expanduser()
    target_path = (
        raw_target.parent.resolve() / raw_target.name
        if raw_target.name
        else raw_target.resolve()
    )
    target_path.parent.mkdir(parents=True, exist_ok=True)

    dumped = config.model_dump(exclude_none=True)
    stt_explicit = set(config.stt.model_fields_set) | set((config.stt.model_extra or {}).keys())
    if stt_explicit:
        dumped["stt"] = {k: v for k, v in dumped.get("stt", {}).items() if k in stt_explicit}
    else:
        dumped.pop("stt", None)
    toml_str = tomli_w.dumps(dumped)

    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = Path(f.name)
            f.write(toml_str)
            f.flush()
            os.fsync(f.fileno())

        try:
            os.replace(temp_path, target_path)
            temp_path = None
        except OSError as exc:
            if (
                exc.errno == errno.EBUSY
                and target_path.exists()
                and not target_path.is_symlink()
                and target_path.is_file()
            ):
                with open(target_path, "r+", encoding="utf-8") as target_file:
                    if fcntl is not None:
                        fcntl.flock(target_file.fileno(), fcntl.LOCK_EX)
                    try:
                        target_file.seek(0)
                        target_file.write(toml_str)
                        target_file.truncate()
                        target_file.flush()
                        os.fsync(target_file.fileno())
                    finally:
                        if fcntl is not None:
                            fcntl.flock(target_file.fileno(), fcntl.LOCK_UN)
            else:
                raise
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return target_path


def resolve_folder_path(
    folder: Union[str, Path],
    base_dir: Optional[Union[str, Path]] = None,
) -> Path:
    """Resolve a folder path, expanding ~ and resolving relative paths."""
    p = Path(folder).expanduser()
    if not p.is_absolute():
        base = Path(base_dir or Path.cwd()).resolve()
        if base.is_file():
            base = base.parent
        p = (base / p).resolve()
    else:
        p = p.resolve()
    return p


def is_folder_available(
    folder: Union[str, Path],
    base_dir: Optional[Union[str, Path]] = None,
) -> bool:
    """Return whether a folder exists and is a directory.

    Missing or unreadable paths return False instead of raising.
    """
    try:
        resolved = resolve_folder_path(folder, base_dir)
        return resolved.is_dir()
    except (OSError, ValueError):
        return False


def resolve_effective_folder(
    explicit_folder: Optional[Union[str, Path]] = None,
    config: Optional[HerdrMasterConfig] = None,
    anchor_dir: Optional[Union[str, Path]] = None,
) -> Path:
    """Determine effective folder using strict precedence:
    explicit launch folder > configured default > cwd.

    Resolution is performed against the anchor directory before selecting a default folder.
    """
    anchor = Path(anchor_dir or Path.cwd()).resolve()
    if anchor.is_file():
        anchor = anchor.parent

    if explicit_folder is not None:
        s = str(explicit_folder).strip()
        if s:
            return resolve_folder_path(s, anchor)

    if config is not None and config.projects.default_folder:
        s = config.projects.default_folder.strip()
        if s:
            return resolve_folder_path(s, anchor)

    return anchor


def bindings_from_worker_mapping(worker_pool: Dict[str, Any]) -> List[HarnessBinding]:
    """Parse an explicit project worker table. Effort is cleared."""
    pool: List[HarnessBinding] = []
    for order, (label, val) in enumerate(worker_pool.items()):
        if isinstance(val, dict):
            slug_str = val.get("binding") or val.get("slug") or ""
            binding = HarnessBinding.from_slug(
                slug_str,
                label=label,
                description=val.get("description"),
                enabled=bool(val.get("enabled", True)),
                order=int(val.get("order", order)),
            )
        else:
            binding = HarnessBinding.from_slug(str(val), label=label, order=order)
        binding.effort = None
        pool.append(binding)
    return pool


def project_model_overrides(config: HerdrMasterConfig) -> Dict[str, Any]:
    """Return only fields present in the project file.

    ``worker_pool`` is None when the project did not set one. An empty list means
    the project explicitly configured an empty pool.
    """
    roles: Dict[str, str] = {}
    raw_roles = config.models.default_squad or {}
    for key in ("scout", "architect", "reviewer"):
        value = raw_roles.get(key)
        if value:
            roles[key] = value
    workers: Optional[List[HarnessBinding]] = None
    if config.models.worker_pool is not None:
        workers = bindings_from_worker_mapping(config.models.worker_pool)
    return {"roles": roles, "worker_pool": workers}


def configured_pin_inputs(
    config: HerdrMasterConfig,
    harness: Optional[str] = None,
) -> Dict[str, Any]:
    """Raw saved role and worker pins.

    Does not call ``effective_*``, ``for_harness``, or
    ``DEFAULT_ORCHESTRATION_MODELS``. An absent harness key is ``None``, not a
    default-filled settings object. Empty ``worker_models`` is no model pin.
    ``worker_pool`` follows :func:`project_model_overrides`: ``None`` means the
    project did not set one. CLI and authorized-run pins are not in this file.
    """
    orch = config.orchestration
    active = orch.harness.value
    requested = (harness or active).strip().lower()
    stored = orch.harnesses.get(requested)
    overrides = project_model_overrides(config)

    def _role(model: Optional[str], effort: Optional[str], source: str) -> Dict[str, Any]:
        present = bool(model) or bool(effort)
        return {
            "model": model or None,
            "effort": effort or None,
            "source": source if present else "absent",
        }

    def _from_settings(settings: HarnessOrchestrationSettings, source: str) -> Dict[str, Any]:
        workers = list(settings.worker_models or [])
        return {
            "scout": _role(settings.scout_model, settings.scout_effort, source),
            "architect": _role(settings.architect_model, settings.architect_effort, source),
            "reviewer": _role(settings.reviewer_model, settings.reviewer_effort, source),
            "coder": {
                "model": workers[0] if workers else None,
                "models": workers,
                "effort": None,
                "source": source if workers else "absent",
            },
        }

    project_harness = _from_settings(stored, "project_harness") if stored is not None else None
    global_workers = list(orch.worker_models or [])
    project_global = {
        "scout": _role(orch.scout_model, orch.scout_effort, "project_global"),
        "architect": _role(orch.architect_model, orch.architect_effort, "project_global"),
        "reviewer": _role(orch.reviewer_model, orch.reviewer_effort, "project_global"),
        "coder": {
            "model": global_workers[0] if global_workers else None,
            "models": global_workers,
            "effort": None,
            "source": "project_global" if global_workers else "absent",
        },
    }
    return {
        "harness": requested,
        "active_harness": active,
        "project_harness": project_harness,
        "project_global": project_global,
        "worker_pool": overrides["worker_pool"],
        "squad_roles": overrides["roles"],
    }


def squad_from_project_config(config: HerdrMasterConfig) -> Squad:
    """Build a Squad from explicit project fields, inheriting the catalog otherwise."""
    product = Squad()
    explicit = project_model_overrides(config)
    scout = product.scout
    architect = product.architect
    reviewer = product.reviewer
    if "scout" in explicit["roles"]:
        scout = HarnessBinding.from_slug(explicit["roles"]["scout"], label="scout")
    if "architect" in explicit["roles"]:
        architect = HarnessBinding.from_slug(explicit["roles"]["architect"], label="architect")
    if "reviewer" in explicit["roles"]:
        reviewer = HarnessBinding.from_slug(explicit["roles"]["reviewer"], label="reviewer")
    pool = product.worker_pool if explicit["worker_pool"] is None else explicit["worker_pool"]
    return Squad(
        scout=scout,
        architect=architect,
        reviewer=reviewer,
        worker_pool=pool,
    )


def squad_to_project_config(
    squad: Squad,
    existing_config: Optional[HerdrMasterConfig] = None,
    *,
    include_worker_pool: bool = True,
) -> HerdrMasterConfig:
    """Export a Squad into HerdrMasterConfig models.

    Mutates ``existing_config.models`` in place. Do not replace ``cfg.models``;
    sibling fields such as ``available`` and ``ratings`` must survive a squad save.
    """
    cfg = existing_config or HerdrMasterConfig()
    if cfg.models.default_squad is None:
        cfg.models.default_squad = {}
    cfg.models.default_squad["scout"] = squad.scout.to_slug()
    cfg.models.default_squad["architect"] = squad.architect.to_slug()
    cfg.models.default_squad["reviewer"] = squad.reviewer.to_slug()

    if include_worker_pool:
        pool_dict: Dict[str, Any] = {}
        for idx, worker in enumerate(squad.worker_pool):
            key = worker.label or f"worker-{idx + 1}"
            entry: Dict[str, Any] = {
                "binding": worker.to_slug(include_effort=False),
                "enabled": bool(worker.enabled),
            }
            if worker.description:
                entry["description"] = worker.description
            pool_dict[key] = entry
        cfg.models.worker_pool = pool_dict
    else:
        cfg.models.worker_pool = None
    return cfg
