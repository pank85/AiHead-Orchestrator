"""Ephemeral per-run AiHead configuration schema and environment resolver."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional

from pydantic import BaseModel, ConfigDict, field_validator

from herdr_master.core.available_models import AvailableModels, copy_available
from herdr_master.core.catalog import HarnessKind

if TYPE_CHECKING:
    from herdr_master.core.config import EffectiveModelsState

RUN_CONFIG_ENV = "HERDR_AIHEAD_RUN_CONFIG"

RUN_CONFIG_WORKFLOW_SKILLS: tuple[str, ...] = (
    "ergo",
    "orchestration",
    "council",
    "herdr-master",
    "direct",
)

_KNOWN_HARNESSES: frozenset[str] = frozenset(kind.value for kind in HarnessKind)
_KNOWN_SKILLS: frozenset[str] = frozenset(RUN_CONFIG_WORKFLOW_SKILLS)


class AiHeadRunConfig(BaseModel):
    """Ephemeral per-run AiHead scope overrides (never persisted to disk)."""

    model_config = ConfigDict(extra="forbid")

    skills: Optional[List[str]] = None
    harnesses: Optional[Dict[str, bool]] = None
    models: Optional[Dict[str, List[str]]] = None

    @field_validator("skills", mode="before")
    @classmethod
    def _validate_skills(cls, value: Any) -> Optional[List[str]]:
        if value is None:
            return None
        if not isinstance(value, (list, tuple, set)):
            raise ValueError("skills must be a list of workflow skill names")
        cleaned: List[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("each skill must be a string")
            normalized = item.strip().lower()
            if not normalized:
                raise ValueError("skill names must be non-empty strings")
            if normalized not in _KNOWN_SKILLS:
                raise ValueError(
                    f"unsupported workflow skill {item!r}; expected one of: "
                    + ", ".join(RUN_CONFIG_WORKFLOW_SKILLS)
                )
            if normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        if not cleaned:
            raise ValueError("skills must be non-empty when specified")
        return cleaned

    @field_validator("harnesses", mode="before")
    @classmethod
    def _validate_harnesses(cls, value: Any) -> Optional[Dict[str, bool]]:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("harnesses must be a mapping of harness name to boolean")
        cleaned: Dict[str, bool] = {}
        for raw_key, raw_enabled in value.items():
            if not isinstance(raw_key, str):
                raise ValueError("harness keys must be strings")
            key = raw_key.strip().lower()
            if key not in _KNOWN_HARNESSES:
                raise ValueError(f"unknown harness {raw_key!r}")
            if type(raw_enabled) is not bool:
                raise ValueError(f"harness {key!r} enabled flag must be a strict boolean")
            cleaned[key] = raw_enabled
        if cleaned and all(cleaned.get(h, True) is False for h in _KNOWN_HARNESSES):
            raise ValueError("harnesses cannot disable every catalog harness")
        return cleaned

    @field_validator("models", mode="before")
    @classmethod
    def _validate_models(cls, value: Any) -> Optional[Dict[str, List[str]]]:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("models must be a mapping of harness name to model list")
        cleaned: Dict[str, List[str]] = {}
        for raw_key, raw_models in value.items():
            if not isinstance(raw_key, str):
                raise ValueError("harness keys in models must be strings")
            key = raw_key.strip().lower()
            if key not in _KNOWN_HARNESSES:
                raise ValueError(f"unknown harness {raw_key!r} in models")
            if not isinstance(raw_models, (list, tuple)):
                raise ValueError(f"models for harness {key!r} must be a list of strings")
            model_list: List[str] = []
            seen: set[str] = set()
            for item in raw_models:
                if not isinstance(item, str):
                    raise ValueError(f"model entries for harness {key!r} must be strings")
                model_id = item.strip()
                if not model_id:
                    raise ValueError(f"model entries for harness {key!r} must be non-empty")
                if model_id not in seen:
                    seen.add(model_id)
                    model_list.append(model_id)
            cleaned[key] = model_list
        return cleaned

    def is_empty(self) -> bool:
        """Return True when no per-run overrides are configured."""
        return self.skills is None and not self.harnesses and not self.models

    def to_env_json(self) -> str:
        """Serialize this run config into a compact JSON string for environment passing."""
        payload = self.model_dump(exclude_none=True)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)

    def allows_skill(self, skill: str) -> bool:
        """Return True if ``skill`` is permitted by this run config."""
        if self.skills is None:
            return True
        return str(skill).strip().lower() in self.skills

    def disabled_harnesses_set(
        self, base_harnesses: Mapping[str, bool] | None = None
    ) -> frozenset[str]:
        """Return the effective set of disabled harness names."""
        merged: Dict[str, bool] = {}
        if base_harnesses:
            for k, v in base_harnesses.items():
                merged[str(k).strip().lower()] = bool(v)
        if self.harnesses:
            for k, v in self.harnesses.items():
                merged[k] = v
        return frozenset(k for k, enabled in merged.items() if not enabled)


def parse_run_config(raw: Any) -> Optional[AiHeadRunConfig]:
    """Parse and validate a run config from a model, mapping, or JSON string.

    Returns ``None`` when ``raw`` is ``None``, empty string, or represents an empty config.
    Raises ``ValueError`` on malformed JSON or invalid schema/values.
    """
    if raw is None:
        return None
    if isinstance(raw, AiHeadRunConfig):
        return None if raw.is_empty() else raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid {RUN_CONFIG_ENV} JSON: {exc}") from exc
        if not isinstance(decoded, dict):
            raise ValueError("run_config JSON must decode to a JSON object")
        data: Any = decoded
    elif isinstance(raw, Mapping):
        data = dict(raw)
    else:
        raise ValueError(f"unsupported run_config type: {type(raw).__name__}")

    cfg = AiHeadRunConfig.model_validate(data)
    return None if cfg.is_empty() else cfg


def load_active_run_config(
    environ: Mapping[str, str] | None = None,
) -> Optional[AiHeadRunConfig]:
    """Load and validate ``HERDR_AIHEAD_RUN_CONFIG`` from ``environ`` (or ``os.environ``)."""
    env = os.environ if environ is None else environ
    raw = env.get(RUN_CONFIG_ENV)
    if raw is None or not str(raw).strip():
        return None
    return parse_run_config(raw)


def apply_run_config_to_models_state(
    state: EffectiveModelsState,
    run_config: Optional[AiHeadRunConfig],
) -> EffectiveModelsState:
    """Return a new ``EffectiveModelsState`` with ephemeral ``run_config`` overrides applied."""
    if run_config is None or run_config.is_empty():
        return state

    merged_harnesses = dict(state.harnesses)
    if run_config.harnesses:
        merged_harnesses.update(run_config.harnesses)

    merged_available = state.available
    if run_config.models:
        base = copy_available(state.available) if state.available is not None else AvailableModels()
        overrides = {k: list(v) for k, v in run_config.models.items()}

        base_herdr = dict(base.herdr) if base.herdr is not None else {}
        herdr_map = dict(base_herdr)
        herdr_map.update(overrides)

        core_map = dict(base.core) if base.core is not None else dict(base_herdr)
        core_map.update(overrides)

        native_map = dict(base.native) if base.native is not None else dict(base_herdr)
        native_map.update(overrides)

        merged_available = AvailableModels(
            herdr=herdr_map,
            native=native_map,
            core=core_map,
            coders=base.coders,
        )

    return replace(
        state,
        available=merged_available,
        harnesses=merged_harnesses,
    )
