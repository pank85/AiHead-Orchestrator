"""User-owned Experts library: validation, YAML+Markdown storage, export, and import."""

from __future__ import annotations

import errno
import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from herdr_master.core.catalog import (
    CORE_BYPASS_FLAGS,
    CatalogError,
    HarnessKind,
    normalize_effort,
)

from .connections import default_connections_dir
from .core_bridge import CockpitError
from .fs_lock import file_lock

EXPERT_SCHEMA_VERSION = 1
EXPERT_BUNDLE_SCHEMA_VERSION = 1

MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 500
MAX_TAGS = 20
MAX_INSTRUCTIONS_BYTES = 256 * 1024

VALID_HARNESS_KINDS = frozenset(kind.value for kind in HarnessKind)
VALID_CONFLICT_MODES = frozenset({"skip", "rename", "overwrite"})
VALID_EXPORT_FORMATS = frozenset({"json", "md"})

ALLOWED_CREATE_FIELDS = frozenset(
    {"id", "name", "description", "harness", "model", "effort", "tags", "instructions"}
)
ALLOWED_UPDATE_FIELDS = frozenset(
    {"name", "description", "harness", "model", "effort", "tags", "instructions"}
)
ALLOWED_FRONTMATTER_FIELDS = frozenset(
    {
        "schema_version",
        "id",
        "name",
        "description",
        "harness",
        "model",
        "effort",
        "tags",
        "created_at",
        "updated_at",
    }
)
ALLOWED_IMPORT_ENVELOPE_FIELDS = frozenset(
    {
        "schema_version",
        "exported_at",
        "format",
        "content",
        "experts",
        "expert",
        "conflict",
        "dry_run",
    }
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def legacy_experts_dir(
    *, os_name: str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """Return the legacy per-client Experts directory (~/.config/aihead-cockpit/experts)."""
    env = os.environ if environ is None else environ
    return default_connections_dir(os_name=os_name, environ=env) / "experts"


def default_experts_dir(
    *, os_name: str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """Return the shared Cockpit Experts directory (~/.herdr-master/cockpit/experts)."""
    del os_name  # Unified host path across Unix and Windows (matching Inbox & Plans).
    env = os.environ if environ is None else environ
    override = env.get("AIHEAD_COCKPIT_EXPERTS_DIR")
    if isinstance(override, str) and override.strip():
        return Path(override.strip()).expanduser()
    return Path.home() / ".herdr-master" / "cockpit" / "experts"


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_slug(raw: Any, *, field_name: str = "id") -> str:
    """Validate an Expert slug, rejecting path traversal and unsafe characters."""
    if not isinstance(raw, str):
        raise CockpitError(
            f"{field_name} must be a string",
            status_code=400,
            code="invalid_expert",
        )
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or ".." in raw
        or _has_control_chars(raw)
        or not _SLUG_RE.match(raw)
    ):
        raise CockpitError(
            f"{field_name} must match ^[a-z0-9][a-z0-9_-]{{0,63}}$",
            status_code=400,
            code="invalid_expert",
        )
    return raw


def slugify_expert_name(name: str) -> str:
    """Derive a valid Expert slug from a display name."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
    if not slug:
        return f"expert-{uuid.uuid4().hex[:6]}"
    if not slug[0].isalnum():
        slug = f"e-{slug}"
    return slug[:64].rstrip("-_") or f"expert-{uuid.uuid4().hex[:6]}"


def _validate_schema_version(value: Any) -> int:
    if type(value) is not int or value != EXPERT_SCHEMA_VERSION:
        raise CockpitError(
            f"schema_version must be integer {EXPERT_SCHEMA_VERSION}",
            status_code=400,
            code="invalid_expert",
        )
    return value


def _validate_name(value: Any) -> str:
    if not isinstance(value, str):
        raise CockpitError("name must be a string", status_code=400, code="invalid_expert")
    if _has_control_chars(value):
        raise CockpitError(
            "name contains invalid control characters",
            status_code=400,
            code="invalid_expert",
        )
    cleaned = value.strip()
    if not cleaned:
        raise CockpitError("name must be non-empty", status_code=400, code="invalid_expert")
    if len(cleaned) > MAX_NAME_LENGTH:
        raise CockpitError(
            f"name must be at most {MAX_NAME_LENGTH} characters",
            status_code=400,
            code="invalid_expert",
        )
    return cleaned


def _validate_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CockpitError("description must be a string", status_code=400, code="invalid_expert")
    if _has_control_chars(value):
        raise CockpitError(
            "description must be a single line without control characters",
            status_code=400,
            code="invalid_expert",
        )
    cleaned = value.strip()
    if len(cleaned) > MAX_DESCRIPTION_LENGTH:
        raise CockpitError(
            f"description must be at most {MAX_DESCRIPTION_LENGTH} characters",
            status_code=400,
            code="invalid_expert",
        )
    return cleaned


def _validate_harness(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CockpitError(
            "harness must be a string or null", status_code=400, code="invalid_expert"
        )
    if _has_control_chars(value):
        raise CockpitError(
            "harness contains invalid control characters",
            status_code=400,
            code="invalid_expert",
        )
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned not in VALID_HARNESS_KINDS:
        allowed = ", ".join(sorted(VALID_HARNESS_KINDS))
        raise CockpitError(
            f"Unsupported harness '{cleaned}'. Expected one of: {allowed}",
            status_code=400,
            code="invalid_expert",
        )
    return cleaned


def _validate_model(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CockpitError("model must be a string or null", status_code=400, code="invalid_expert")
    if _has_control_chars(value):
        raise CockpitError(
            "model contains invalid control characters",
            status_code=400,
            code="invalid_expert",
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned in CORE_BYPASS_FLAGS or any(tok in CORE_BYPASS_FLAGS for tok in cleaned.split()):
        raise CockpitError(
            "model must not contain permission-bypass flags",
            status_code=400,
            code="invalid_expert",
        )
    return cleaned


def _validate_effort(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CockpitError(
            "effort must be a string or null", status_code=400, code="invalid_expert"
        )
    if _has_control_chars(value):
        raise CockpitError(
            "effort contains invalid control characters",
            status_code=400,
            code="invalid_expert",
        )
    try:
        return normalize_effort(value)
    except CatalogError as exc:
        raise CockpitError(str(exc), status_code=400, code="invalid_expert") from exc


def _validate_tags(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise CockpitError("tags must be a list of strings", status_code=400, code="invalid_expert")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise CockpitError(
                "tags entries must be strings",
                status_code=400,
                code="invalid_expert",
            )
        if _has_control_chars(item):
            raise CockpitError(
                "tags entries contain invalid control characters",
                status_code=400,
                code="invalid_expert",
            )
        cleaned = item.strip().lower()
        if not _TAG_RE.match(cleaned):
            raise CockpitError(
                f"Invalid tag '{item}'. Tags must match ^[a-z0-9][a-z0-9_-]{{0,31}}$",
                status_code=400,
                code="invalid_expert",
            )
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    if len(normalized) > MAX_TAGS:
        raise CockpitError(
            f"At most {MAX_TAGS} tags are allowed",
            status_code=400,
            code="invalid_expert",
        )
    return tuple(normalized)


def _validate_timestamp(value: Any, *, field_name: str) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise CockpitError(
                f"{field_name} must be an ISO-8601 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)",
                status_code=400,
                code="invalid_expert",
            )
        value = value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not isinstance(value, str) or not _ISO_UTC_RE.match(value):
        raise CockpitError(
            f"{field_name} must be an ISO-8601 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)",
            status_code=400,
            code="invalid_expert",
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise CockpitError(
            f"{field_name} is not a valid calendar timestamp",
            status_code=400,
            code="invalid_expert",
        ) from exc
    return value


def _validate_instructions(value: Any) -> str:
    if not isinstance(value, str):
        raise CockpitError("instructions must be a string", status_code=400, code="invalid_expert")
    if "\x00" in value:
        raise CockpitError(
            "instructions must not contain NUL bytes",
            status_code=400,
            code="invalid_expert",
        )
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        raise CockpitError("instructions must be non-empty", status_code=400, code="invalid_expert")
    if not normalized.endswith("\n"):
        normalized += "\n"
    encoded = normalized.encode("utf-8")
    if len(encoded) > MAX_INSTRUCTIONS_BYTES:
        raise CockpitError(
            f"instructions exceed maximum size of {MAX_INSTRUCTIONS_BYTES} bytes",
            status_code=400,
            code="invalid_expert",
        )
    return normalized


@dataclass(frozen=True)
class Expert:
    """Reusable Markdown specialist with optional proposed launch defaults."""

    id: str
    name: str
    instructions: str
    description: str = ""
    harness: str | None = None
    model: str | None = None
    effort: str | None = None
    tags: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    schema_version: int = EXPERT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema_version", _validate_schema_version(self.schema_version))
        object.__setattr__(self, "id", validate_slug(self.id))
        object.__setattr__(self, "name", _validate_name(self.name))
        object.__setattr__(self, "description", _validate_description(self.description))
        object.__setattr__(self, "harness", _validate_harness(self.harness))
        object.__setattr__(self, "model", _validate_model(self.model))
        object.__setattr__(self, "effort", _validate_effort(self.effort))
        object.__setattr__(self, "tags", _validate_tags(self.tags))
        object.__setattr__(
            self, "created_at", _validate_timestamp(self.created_at, field_name="created_at")
        )
        object.__setattr__(
            self, "updated_at", _validate_timestamp(self.updated_at, field_name="updated_at")
        )
        object.__setattr__(self, "instructions", _validate_instructions(self.instructions))

    def to_frontmatter_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "harness": self.harness,
            "model": self.model,
            "effort": self.effort,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_dict(self, *, include_instructions: bool = True) -> dict[str, Any]:
        payload = self.to_frontmatter_dict()
        if include_instructions:
            payload["instructions"] = self.instructions
        return payload

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        require_full_metadata: bool = False,
        default_now: str | None = None,
    ) -> Expert:
        if not isinstance(raw, Mapping):
            raise CockpitError(
                "Expert payload must be a JSON object",
                status_code=400,
                code="invalid_expert",
            )
        allowed = ALLOWED_FRONTMATTER_FIELDS | {"instructions"}
        unknown = sorted(set(raw.keys()) - allowed)
        if unknown:
            raise CockpitError(
                f"Unsupported expert field(s): {', '.join(unknown)}",
                status_code=400,
                code="invalid_expert",
            )
        now = default_now or utc_now_iso()
        if "schema_version" in raw:
            schema_version = raw["schema_version"]
        elif require_full_metadata:
            raise CockpitError(
                "schema_version is required",
                status_code=400,
                code="invalid_expert",
            )
        else:
            schema_version = EXPERT_SCHEMA_VERSION

        name = _validate_name(raw.get("name"))
        raw_id = raw.get("id")
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            if require_full_metadata:
                raise CockpitError("id is required", status_code=400, code="invalid_expert")
            expert_id = slugify_expert_name(name)
        else:
            expert_id = raw_id

        if "created_at" in raw and raw["created_at"] is not None:
            created_at = raw["created_at"]
        elif require_full_metadata:
            raise CockpitError("created_at is required", status_code=400, code="invalid_expert")
        else:
            created_at = now

        if "updated_at" in raw and raw["updated_at"] is not None:
            updated_at = raw["updated_at"]
        elif require_full_metadata:
            raise CockpitError("updated_at is required", status_code=400, code="invalid_expert")
        else:
            updated_at = now

        return cls(
            schema_version=schema_version,
            id=expert_id,
            name=name,
            description=raw.get("description", ""),
            harness=raw.get("harness"),
            model=raw.get("model"),
            effort=raw.get("effort"),
            tags=raw.get("tags", ()),
            created_at=created_at,
            updated_at=updated_at,
            instructions=raw.get("instructions"),  # type: ignore[arg-type]
        )


def _new_yaml() -> YAML:
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    yaml.sort_base_mapping_type_on_output = False
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def render_expert_markdown(expert: Expert) -> str:
    """Serialize an Expert as deterministic UTF-8 YAML frontmatter + Markdown."""
    yaml = _new_yaml()
    buf = StringIO()
    yaml.dump(expert.to_frontmatter_dict(), buf)
    frontmatter = buf.getvalue().rstrip("\n")
    body = expert.instructions.lstrip("\n")
    if body and not body.endswith("\n"):
        body += "\n"
    return f"---\n{frontmatter}\n---\n\n{body}"


def build_expert_prompt(expert: Expert, *, task: str | None = None) -> str:
    """Assemble the initial session prompt injecting Expert instructions and optional task."""
    body = expert.instructions.strip()
    cleaned_task = task.strip() if isinstance(task, str) else ""
    if cleaned_task:
        footer = f"---\nTask:\n{cleaned_task}"
    else:
        footer = (
            "---\n"
            "Confirm you have loaded these Expert instructions in 1-2 short sentences "
            "and ask the user what they would like to work on."
        )
    return (
        f"# Expert: {expert.name} ({expert.id})\n\n"
        "Follow the Expert instructions below for this session.\n\n"
        f"{body}\n\n"
        f"{footer}"
    )


def _split_markdown_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    if not isinstance(content, str):
        raise CockpitError(
            "Markdown content must be a string",
            status_code=400,
            code="invalid_expert",
        )
    if "\x00" in content:
        raise CockpitError(
            "Markdown content must not contain NUL bytes",
            status_code=400,
            code="invalid_expert",
        )
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0] != "---":
        raise CockpitError(
            "Expert Markdown must start with a YAML frontmatter '---' delimiter",
            status_code=400,
            code="invalid_expert",
        )
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise CockpitError(
            "Expert Markdown frontmatter is missing a closing '---' delimiter",
            status_code=400,
            code="invalid_expert",
        )
    fm_text = "\n".join(lines[1:end_idx])
    body_text = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    yaml = _new_yaml()
    try:
        parsed = yaml.load(fm_text)
    except YAMLError as exc:
        raise CockpitError(
            f"Invalid YAML frontmatter: {exc}",
            status_code=400,
            code="invalid_expert",
        ) from exc
    if not isinstance(parsed, dict):
        raise CockpitError(
            "Expert YAML frontmatter must be a mapping",
            status_code=400,
            code="invalid_expert",
        )
    unknown = sorted(set(parsed.keys()) - ALLOWED_FRONTMATTER_FIELDS)
    if unknown:
        raise CockpitError(
            f"Unsupported frontmatter field(s): {', '.join(unknown)}",
            status_code=400,
            code="invalid_expert",
        )
    return parsed, body_text


def parse_expert_markdown(
    content: str,
    *,
    expected_id: str | None = None,
    require_full_metadata: bool = True,
    default_now: str | None = None,
) -> Expert:
    """Parse an Expert from YAML-frontmatter + Markdown text."""
    frontmatter, body = _split_markdown_frontmatter(content)
    combined = dict(frontmatter)
    combined["instructions"] = body
    expert = Expert.from_dict(
        combined,
        require_full_metadata=require_full_metadata,
        default_now=default_now,
    )
    if expected_id is not None and expert.id != expected_id:
        raise CockpitError(
            f"Expert id '{expert.id}' does not match filename '{expected_id}.md'",
            status_code=400,
            code="invalid_expert",
        )
    return expert


def _allocate_rename_slug(base_id: str, occupied: set[str]) -> str:
    suffix = 2
    while True:
        tail = f"-{suffix}"
        prefix = base_id[: 64 - len(tail)].rstrip("-_")
        if not prefix or not prefix[0].isalnum():
            prefix = "expert"
        candidate = f"{prefix}{tail}"
        if candidate not in occupied:
            return candidate
        suffix += 1


def filter_experts(
    experts: Sequence[Expert], *, q: str | None = None, tag: str | None = None
) -> list[Expert]:
    """Sort and filter Experts by optional tag and substring query."""
    query_text = q.strip().lower() if isinstance(q, str) and q.strip() else None
    tag_filter = tag.strip().lower() if isinstance(tag, str) and tag.strip() else None
    if tag_filter is not None and not _TAG_RE.match(tag_filter):
        raise CockpitError(
            f"Invalid tag filter '{tag}'",
            status_code=400,
            code="invalid_expert",
        )
    items = sorted(experts, key=lambda item: (item.name.lower(), item.id))
    if tag_filter is not None:
        items = [item for item in items if tag_filter in item.tags]
    if query_text is not None:
        items = [
            item
            for item in items
            if query_text in item.id.lower()
            or query_text in item.name.lower()
            or query_text in item.description.lower()
            or any(query_text in t for t in item.tags)
        ]
    return items


def validate_export_request(
    *, ids: Sequence[str] | None = None, fmt: str = "json"
) -> tuple[list[str] | None, str]:
    """Validate export format and optional id list."""
    normalized_fmt = fmt.strip().lower() if isinstance(fmt, str) else ""
    if normalized_fmt not in VALID_EXPORT_FORMATS:
        raise CockpitError(
            "format must be 'json' or 'md'",
            status_code=400,
            code="invalid_expert",
        )
    requested_ids: list[str] | None = None
    if ids is not None:
        requested_ids = []
        seen: set[str] = set()
        for raw_id in ids:
            slug = validate_slug(raw_id)
            if slug not in seen:
                seen.add(slug)
                requested_ids.append(slug)
    return requested_ids, normalized_fmt


def build_export_payload(
    selected: Sequence[Expert], *, fmt: str = "json"
) -> tuple[str, str, bytes]:
    """Format selected experts as a single .md file or a JSON bundle."""
    _, normalized_fmt = validate_export_request(fmt=fmt)
    if normalized_fmt == "md":
        if not selected:
            raise CockpitError(
                "No matching expert found for Markdown export",
                status_code=404,
                code="not_found",
            )
        if len(selected) != 1:
            raise CockpitError(
                "Markdown export requires exactly one expert; pass ids=<slug>",
                status_code=400,
                code="invalid_expert",
            )
        expert = selected[0]
        return (
            f"{expert.id}.md",
            "text/markdown; charset=utf-8",
            render_expert_markdown(expert).encode("utf-8"),
        )

    bundle = {
        "schema_version": EXPERT_BUNDLE_SCHEMA_VERSION,
        "exported_at": utc_now_iso(),
        "experts": [expert.to_dict(include_instructions=True) for expert in selected],
    }
    return (
        "aihead-experts.json",
        "application/json",
        (json.dumps(bundle, indent=2) + "\n").encode("utf-8"),
    )


def plan_expert_imports(
    payload: Mapping[str, Any] | str,
    existing_map: Mapping[str, Expert | None],
    *,
    conflict: str = "skip",
    dry_run: bool = False,
) -> tuple[dict[str, Any], list[Expert]]:
    """Validate and plan Expert imports against an existing slug map."""
    if not isinstance(conflict, str) or conflict.strip().lower() not in VALID_CONFLICT_MODES:
        allowed = ", ".join(sorted(VALID_CONFLICT_MODES))
        raise CockpitError(
            f"Invalid conflict mode '{conflict}'. Expected one of: {allowed}",
            status_code=400,
            code="invalid_expert",
        )
    mode = conflict.strip().lower()
    if not isinstance(dry_run, bool):
        raise CockpitError(
            "dry_run must be a boolean",
            status_code=400,
            code="invalid_expert",
        )
    candidates = ExpertStore._extract_import_candidates(payload)
    occupied = dict(existing_map)
    summary = {"create": 0, "overwrite": 0, "rename": 0, "skip": 0, "error": 0}
    items: list[dict[str, Any]] = []
    to_write: list[Expert] = []
    now = utc_now_iso()

    for raw_item in candidates:
        raw_id = raw_item.get("id") if isinstance(raw_item, Mapping) else None
        raw_name = raw_item.get("name") if isinstance(raw_item, Mapping) else None
        try:
            candidate = Expert.from_dict(
                raw_item,
                require_full_metadata=False,
                default_now=now,
            )
        except CockpitError as exc:
            summary["error"] += 1
            items.append(
                {
                    "id": raw_id if isinstance(raw_id, str) else None,
                    "resolved_id": None,
                    "name": raw_name if isinstance(raw_name, str) else None,
                    "action": "error",
                    "error": str(exc),
                }
            )
            continue

        orig_id = candidate.id
        final_expert: Expert | None = None
        if orig_id not in occupied:
            action = "create"
            resolved_id = orig_id
            final_expert = replace(candidate, id=resolved_id, updated_at=now)
            occupied[resolved_id] = final_expert
        elif mode == "skip":
            action = "skip"
            resolved_id = orig_id
        elif mode == "rename":
            action = "rename"
            resolved_id = _allocate_rename_slug(orig_id, set(occupied.keys()))
            final_expert = replace(
                candidate,
                id=resolved_id,
                created_at=now,
                updated_at=now,
            )
            occupied[resolved_id] = final_expert
        else:
            action = "overwrite"
            resolved_id = orig_id
            prior = occupied[orig_id]
            preserved_created = prior.created_at if prior is not None else now
            final_expert = replace(
                candidate,
                id=resolved_id,
                created_at=preserved_created,
                updated_at=now,
            )
            occupied[resolved_id] = final_expert

        if not dry_run and final_expert is not None:
            to_write.append(final_expert)

        summary[action] += 1
        items.append(
            {
                "id": orig_id,
                "resolved_id": resolved_id,
                "name": candidate.name,
                "action": action,
                "error": None,
            }
        )

    return (
        {
            "dry_run": dry_run,
            "conflict": mode,
            "summary": summary,
            "items": items,
        },
        to_write,
    )


class ExpertStore:
    """Process-safe YAML+Markdown store rooted in Cockpit's shared host directory."""

    def __init__(
        self, experts_dir: Path | None = None, *, legacy_dir: Path | None = None
    ) -> None:
        if experts_dir is not None:
            self.experts_dir = Path(experts_dir).expanduser()
            self._legacy_dir = Path(legacy_dir).expanduser() if legacy_dir is not None else None
        else:
            self.experts_dir = default_experts_dir()
            env_override = os.environ.get("AIHEAD_COCKPIT_EXPERTS_DIR", "").strip()
            self._legacy_dir = (
                Path(legacy_dir).expanduser()
                if legacy_dir is not None
                else (None if env_override else legacy_experts_dir())
            )
        self.lock_path = self.experts_dir / ".lock"
        self._legacy_checked = False

    def _read_legacy_experts(self) -> list[Expert]:
        legacy = self._legacy_dir
        if legacy is None:
            return []
        if legacy.parent.is_symlink() or legacy.is_symlink() or not legacy.is_dir():
            return []
        try:
            if self.experts_dir.exists() and legacy.resolve() == self.experts_dir.resolve():
                return []
        except OSError:
            return []
        found: list[Expert] = []
        for path in sorted(legacy.glob("*.md")):
            if path.is_symlink() or not path.is_file():
                continue
            stem = path.stem
            if not _SLUG_RE.match(stem):
                continue
            try:
                text = path.read_text(encoding="utf-8")
                expert = parse_expert_markdown(text, expected_id=stem, require_full_metadata=True)
            except (OSError, UnicodeDecodeError, CockpitError):
                continue
            found.append(expert)
        return found

    def _maybe_migrate_legacy(self) -> None:
        """Non-destructively copy legacy experts on first access when the new dir is empty."""
        if self._legacy_checked or self._legacy_dir is None:
            return
        self._legacy_checked = True
        self._check_dir_safe()
        if self.experts_dir.exists():
            if not self.experts_dir.is_dir():
                return
            try:
                if any(self.experts_dir.iterdir()):
                    return
            except OSError:
                return
        legacy_experts = self._read_legacy_experts()
        if not legacy_experts:
            return
        self._ensure_dir()
        with file_lock(self.lock_path):
            for expert in legacy_experts:
                target = self._expert_path(expert.id)
                if not target.exists():
                    self._write_expert_unlocked(expert)

    def _check_dir_safe(self) -> None:
        if self.experts_dir.parent.is_symlink() or self.experts_dir.is_symlink():
            raise CockpitError(
                "Refusing to access symlinked experts directory",
                status_code=400,
                code="unsafe_path",
            )
        if self.lock_path.is_symlink():
            raise CockpitError(
                "Refusing to access symlinked experts lock file",
                status_code=400,
                code="unsafe_path",
            )

    def _ensure_dir(self) -> None:
        self._check_dir_safe()
        self.experts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.experts_dir, 0o700)
            except OSError as exc:
                if exc.errno not in {errno.EPERM, errno.EROFS}:
                    raise
        self._check_dir_safe()

    def _expert_path(self, expert_id: str) -> Path:
        slug = validate_slug(expert_id)
        self._check_dir_safe()
        target = self.experts_dir / f"{slug}.md"
        if target.is_symlink():
            raise CockpitError(
                f"Refusing to access symlinked expert file '{slug}.md'",
                status_code=400,
                code="unsafe_path",
            )
        if self.experts_dir.exists() and target.parent.resolve() != self.experts_dir.resolve():
            raise CockpitError(
                "Invalid expert path outside experts directory",
                status_code=400,
                code="unsafe_path",
            )
        return target

    def _write_expert_unlocked(self, expert: Expert) -> Path:
        self._ensure_dir()
        target = self._expert_path(expert.id)
        content = render_expert_markdown(expert)
        fd_tmp, tmp_name = tempfile.mkstemp(dir=self.experts_dir, prefix=".expert-")
        try:
            if os.name != "nt":
                if hasattr(os, "fchmod"):
                    os.fchmod(fd_tmp, 0o600)
                else:
                    os.chmod(tmp_name, 0o600)
            with os.fdopen(fd_tmp, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return target

    def _read_expert_unlocked(self, expert_id: str) -> Expert:
        slug = validate_slug(expert_id)
        target = self._expert_path(slug)
        if not target.is_file():
            raise CockpitError(
                f"Expert '{slug}' not found",
                status_code=404,
                code="not_found",
            )
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CockpitError(
                f"Failed to read expert '{slug}': {exc}",
                status_code=400,
                code="invalid_expert",
            ) from exc
        return parse_expert_markdown(text, expected_id=slug, require_full_metadata=True)

    def _list_experts_unlocked(self) -> list[Expert]:
        if not self.experts_dir.is_dir():
            return []
        experts: list[Expert] = []
        for path in sorted(self.experts_dir.glob("*.md")):
            if path.is_symlink() or not path.is_file():
                continue
            stem = path.stem
            if not _SLUG_RE.match(stem):
                continue
            try:
                text = path.read_text(encoding="utf-8")
                expert = parse_expert_markdown(text, expected_id=stem, require_full_metadata=True)
            except (OSError, UnicodeDecodeError, CockpitError):
                continue
            experts.append(expert)
        experts.sort(key=lambda item: (item.name.lower(), item.id))
        return experts

    def _existing_slugs_unlocked(self) -> dict[str, Expert | None]:
        if not self.experts_dir.is_dir():
            return {}
        existing: dict[str, Expert | None] = {}
        for path in sorted(self.experts_dir.glob("*.md")):
            if path.is_symlink() or not path.is_file():
                continue
            stem = path.stem
            if not _SLUG_RE.match(stem):
                continue
            try:
                text = path.read_text(encoding="utf-8")
                existing[stem] = parse_expert_markdown(
                    text, expected_id=stem, require_full_metadata=True
                )
            except (OSError, UnicodeDecodeError, CockpitError):
                existing[stem] = None
        return existing

    def list_experts(
        self, *, q: str | None = None, tag: str | None = None
    ) -> list[Expert]:
        """List saved experts sorted by name (case-insensitive) then id."""
        self._check_dir_safe()
        self._maybe_migrate_legacy()
        if not self.experts_dir.exists():
            return filter_experts([], q=q, tag=tag)
        with file_lock(self.lock_path, shared=True):
            experts = self._list_experts_unlocked()
        return filter_experts(experts, q=q, tag=tag)

    def get_expert(self, expert_id: str) -> Expert:
        """Read a single expert by slug."""
        slug = validate_slug(expert_id)
        self._check_dir_safe()
        self._maybe_migrate_legacy()
        if not self.experts_dir.exists():
            raise CockpitError(
                f"Expert '{slug}' not found",
                status_code=404,
                code="not_found",
            )
        with file_lock(self.lock_path, shared=True):
            return self._read_expert_unlocked(slug)

    def create_expert(self, data: Mapping[str, Any]) -> Expert:
        """Create a new expert and persist it atomically."""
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
        self._maybe_migrate_legacy()
        self._ensure_dir()
        with file_lock(self.lock_path):
            target = self._expert_path(expert.id)
            if target.exists():
                raise CockpitError(
                    f"Expert '{expert.id}' already exists",
                    status_code=409,
                    code="conflict",
                )
            self._write_expert_unlocked(expert)
        return expert

    def update_expert(self, expert_id: str, data: Mapping[str, Any]) -> Expert:
        """Update an existing expert while preserving id and created_at."""
        slug = validate_slug(expert_id)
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
        self._check_dir_safe()
        self._maybe_migrate_legacy()
        if not self.experts_dir.exists():
            raise CockpitError(
                f"Expert '{slug}' not found",
                status_code=404,
                code="not_found",
            )
        with file_lock(self.lock_path):
            existing = self._read_expert_unlocked(slug)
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
            self._write_expert_unlocked(updated)
        return updated

    def delete_expert(self, expert_id: str) -> str:
        """Delete an existing expert file by slug."""
        slug = validate_slug(expert_id)
        self._check_dir_safe()
        self._maybe_migrate_legacy()
        if not self.experts_dir.exists():
            raise CockpitError(
                f"Expert '{slug}' not found",
                status_code=404,
                code="not_found",
            )
        with file_lock(self.lock_path):
            target = self._expert_path(slug)
            if not target.is_file():
                raise CockpitError(
                    f"Expert '{slug}' not found",
                    status_code=404,
                    code="not_found",
                )
            target.unlink()
        return slug

    def export_experts(
        self, *, ids: Sequence[str] | None = None, fmt: str = "json"
    ) -> tuple[str, str, bytes]:
        """Export one expert as Markdown or selected/all experts as a JSON bundle."""
        requested_ids, normalized_fmt = validate_export_request(ids=ids, fmt=fmt)
        self._check_dir_safe()
        self._maybe_migrate_legacy()
        if not self.experts_dir.exists():
            if requested_ids:
                raise CockpitError(
                    f"Expert '{requested_ids[0]}' not found",
                    status_code=404,
                    code="not_found",
                )
            selected: list[Expert] = []
        else:
            with file_lock(self.lock_path, shared=True):
                if requested_ids is not None:
                    selected = [self._read_expert_unlocked(slug) for slug in requested_ids]
                else:
                    selected = self._list_experts_unlocked()
        return build_export_payload(selected, fmt=normalized_fmt)

    @staticmethod
    def _extract_import_candidates(payload: Mapping[str, Any] | str) -> list[dict[str, Any]]:
        if isinstance(payload, str):
            frontmatter, body = _split_markdown_frontmatter(payload)
            return [{**frontmatter, "instructions": body}]
        if not isinstance(payload, Mapping):
            raise CockpitError(
                "Import payload must be a JSON object or Markdown text",
                status_code=400,
                code="invalid_expert",
            )
        unknown = sorted(set(payload.keys()) - ALLOWED_IMPORT_ENVELOPE_FIELDS)
        if unknown:
            raise CockpitError(
                f"Unsupported import field(s): {', '.join(unknown)}",
                status_code=400,
                code="invalid_expert",
            )
        fmt = payload.get("format")
        if fmt is not None:
            if not isinstance(fmt, str) or fmt.strip().lower() not in VALID_EXPORT_FORMATS:
                raise CockpitError(
                    "format must be 'json' or 'md'",
                    status_code=400,
                    code="invalid_expert",
                )
            fmt = fmt.strip().lower()

        if fmt == "md" or (
            fmt is None
            and "content" in payload
            and "experts" not in payload
            and "expert" not in payload
        ):
            content = payload.get("content")
            if not isinstance(content, str):
                raise CockpitError(
                    "Markdown import requires a string 'content' field",
                    status_code=400,
                    code="invalid_expert",
                )
            if fmt is None and content.lstrip().startswith("{"):
                try:
                    decoded = json.loads(content)
                except ValueError as exc:
                    raise CockpitError(
                        f"Invalid JSON content: {exc}",
                        status_code=400,
                        code="invalid_expert",
                    ) from exc
                return ExpertStore._extract_import_candidates(decoded)
            frontmatter, body = _split_markdown_frontmatter(content)
            return [{**frontmatter, "instructions": body}]

        # JSON bundle or single-expert object
        if "content" in payload and "experts" not in payload and "expert" not in payload:
            content = payload.get("content")
            if not isinstance(content, str):
                raise CockpitError(
                    "JSON import 'content' must be a string",
                    status_code=400,
                    code="invalid_expert",
                )
            try:
                decoded = json.loads(content)
            except ValueError as exc:
                raise CockpitError(
                    f"Invalid JSON content: {exc}",
                    status_code=400,
                    code="invalid_expert",
                ) from exc
            return ExpertStore._extract_import_candidates(decoded)

        if "schema_version" in payload:
            sv = payload["schema_version"]
            if type(sv) is not int or sv != EXPERT_BUNDLE_SCHEMA_VERSION:
                raise CockpitError(
                    f"Unsupported bundle schema_version; expected {EXPERT_BUNDLE_SCHEMA_VERSION}",
                    status_code=400,
                    code="invalid_expert",
                )

        if "experts" in payload:
            raw_list = payload["experts"]
            if not isinstance(raw_list, list):
                raise CockpitError(
                    "experts must be a JSON array",
                    status_code=400,
                    code="invalid_expert",
                )
            return list(raw_list)

        if "expert" in payload:
            raw_item = payload["expert"]
            if not isinstance(raw_item, Mapping):
                raise CockpitError(
                    "expert must be a JSON object",
                    status_code=400,
                    code="invalid_expert",
                )
            return [dict(raw_item)]

        raise CockpitError(
            "Import payload must provide 'experts', 'expert', or 'content'",
            status_code=400,
            code="invalid_expert",
        )

    def import_experts(
        self,
        payload: Mapping[str, Any] | str,
        *,
        conflict: str = "skip",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Import one Markdown expert or a JSON bundle with conflict handling and dry-run."""
        self._check_dir_safe()
        if dry_run:
            if not self.experts_dir.exists():
                existing: dict[str, Expert | None] = {
                    exp.id: exp for exp in self._read_legacy_experts()
                }
                result, _ = plan_expert_imports(
                    payload, existing, conflict=conflict, dry_run=True
                )
                return result
            with file_lock(self.lock_path, shared=True):
                existing = self._existing_slugs_unlocked()
            result, _ = plan_expert_imports(
                payload, existing, conflict=conflict, dry_run=True
            )
            return result

        self._maybe_migrate_legacy()
        self._ensure_dir()
        with file_lock(self.lock_path):
            existing = self._existing_slugs_unlocked()
            result, to_write = plan_expert_imports(
                payload, existing, conflict=conflict, dry_run=False
            )
            for final_expert in to_write:
                self._write_expert_unlocked(final_expert)
            return result
