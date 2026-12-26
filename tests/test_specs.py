"""Specifications as executable documentation.

Every file under ``specs/`` is parsed and checked against the thing it describes:
skill specs must anchor their requirements in the real ``SKILL.md`` text, and
config specs must resolve their documented keys in the pydantic models with the
documented defaults. This keeps the specs honest instead of letting them drift
into fiction.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Union, get_args, get_origin

import pytest
from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from herdr_master.core import config as config_module

ROOT = Path(__file__).resolve().parents[1]
SPECS_DIR = ROOT / "specs"
SKILLS_DIR = ROOT / "skills"

REQUIREMENT_RE = re.compile(r"^###\s+((?:[A-Z][A-Z0-9]*)-\d+)\s+\S")
EVIDENCE_RE = re.compile(r'^evidence:\s+"(.*)"\s*$')
TABLE_ROW_RE = re.compile(r"^\|\s*([a-z_][a-z0-9_.]*)\s*\|(.*)\|(.*)\|\s*$")
MISSING = object()

# Every user-facing section model must be documented by a config spec.
SECTION_MODELS = [
    "GeneralConfig",
    "WorktreeConfig",
    "TUIConfig",
    "ProjectsConfig",
    "ModelsConfig",
    "OrchestrationConfig",
    "CouncilConfig",
    "ErgoConfig",
    "AiHeadConfig",
    "STTConfig",
    "HerdrMasterConfig",
]


def all_specs() -> list[Path]:
    return sorted(SPECS_DIR.rglob("*.spec.md"))


def parse_frontmatter(text: str) -> dict:
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "spec must start with frontmatter"
    data: dict = {}
    key = None
    for line in lines[1:]:
        if line.strip() == "---":
            return data
        if line.startswith("  - ") and key:
            data.setdefault(key, []).append(line[4:].strip())
        elif ":" in line:
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            data[key] = value if value else []
        elif line.strip():
            raise AssertionError(f"unparseable frontmatter line: {line!r}")
    raise AssertionError("unterminated frontmatter")


def load_spec(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    return parse_frontmatter(text), text


def requirement_blocks(text: str) -> list[tuple[str, list[str]]]:
    """Return (requirement id, evidence lines) per requirement section."""
    blocks: list[tuple[str, list[str]]] = []
    current: tuple[str, list[str]] | None = None
    for line in text.splitlines():
        match = REQUIREMENT_RE.match(line)
        if match:
            current = (match.group(1), [])
            blocks.append(current)
            continue
        if line.startswith("## ") or line.startswith("---"):
            current = None
            continue
        if current is not None:
            evidence = EVIDENCE_RE.match(line)
            if evidence:
                current[1].append(evidence.group(1))
    return blocks


def config_rows(text: str) -> list[tuple[str, str]]:
    rows = []
    for line in text.splitlines():
        match = TABLE_ROW_RE.match(line)
        if not match:
            continue
        key, default = match.group(1), match.group(2).strip()
        if key == "key":
            continue
        rows.append((key, default))
    return rows


def resolve_field(model: type[BaseModel], dotted: str):
    current = model
    parts = dotted.split(".")
    for index, part in enumerate(parts):
        assert part in current.model_fields, (
            f"{model.__name__} has no field {part!r} (in {dotted!r})"
        )
        field = current.model_fields[part]
        if index == len(parts) - 1:
            return field
        annotation = field.annotation
        if get_origin(annotation) is Union:
            options = [
                a
                for a in get_args(annotation)
                if isinstance(a, type) and issubclass(a, BaseModel)
            ]
            assert options, f"{dotted!r}: {part!r} is not a nested model"
            annotation = options[0]
        assert isinstance(annotation, type) and issubclass(annotation, BaseModel), (
            f"{dotted!r}: {part!r} is not a nested model"
        )
        current = annotation
    raise AssertionError("unreachable")


def field_default(field):
    if field.default is not PydanticUndefined:
        return field.default
    if field.default_factory is not None:
        return field.default_factory()
    return MISSING


# ---------------------------------------------------------------------------
# structure
# ---------------------------------------------------------------------------


def test_every_spec_has_frontmatter_identity():
    seen: dict[str, Path] = {}
    for path in all_specs():
        front, _ = load_spec(path)
        for required in ("id", "kind", "targets"):
            assert front.get(required), f"{path}: missing {required}"
        assert front["kind"] in {"skill", "config", "feature"}, f"{path}: bad kind"
        assert isinstance(front["targets"], list) and front["targets"], f"{path}: empty targets"
        for target in front["targets"]:
            assert (ROOT / target).exists(), f"{path}: missing target {target}"
        spec_id = front["id"]
        assert spec_id not in seen, f"duplicate spec id {spec_id!r} in {path} and {seen[spec_id]}"
        seen[spec_id] = path


def test_skill_specs_cover_every_skill_exactly_once():
    covered: dict[str, int] = {}
    for path in all_specs():
        front, _ = load_spec(path)
        if front["kind"] != "skill":
            continue
        for target in front["targets"]:
            covered[target] = covered.get(target, 0) + 1
    expected = {
        str(p.relative_to(ROOT)) for p in SKILLS_DIR.glob("*/SKILL.md")
    }
    assert set(covered) == expected
    assert all(count == 1 for count in covered.values()), covered


def test_config_specs_cover_every_section_model():
    documented = set()
    for path in all_specs():
        front, _ = load_spec(path)
        if front["kind"] == "config":
            documented.add(front.get("model"))
    missing = [name for name in SECTION_MODELS if name not in documented]
    assert not missing, f"config models without a spec: {missing}"


def test_requirement_ids_are_unique_within_each_spec():
    for path in all_specs():
        _, text = load_spec(path)
        ids = [req_id for req_id, _ in requirement_blocks(text)]
        assert len(ids) == len(set(ids)), f"{path}: duplicate requirement ids {ids}"


# ---------------------------------------------------------------------------
# skill specs
# ---------------------------------------------------------------------------


def test_skill_requirements_have_evidence():
    for path in all_specs():
        front, text = load_spec(path)
        if front["kind"] != "skill":
            continue
        blocks = requirement_blocks(text)
        assert blocks, f"{path}: no requirements"
        for req_id, evidence in blocks:
            assert evidence, f"{path}: {req_id} has no evidence anchor"


def test_skill_evidence_exists_in_target():
    for path in all_specs():
        front, text = load_spec(path)
        if front["kind"] != "skill":
            continue
        targets = [(ROOT / target).read_text(encoding="utf-8") for target in front["targets"]]
        for req_id, evidence in requirement_blocks(text):
            for anchor in evidence:
                assert any(anchor in target for target in targets), (
                    f"{path}: {req_id} evidence not found in {front['targets']}: {anchor!r}"
                )


# ---------------------------------------------------------------------------
# config specs
# ---------------------------------------------------------------------------


def test_config_specs_have_keys():
    for path in all_specs():
        front, text = load_spec(path)
        if front["kind"] != "config":
            continue
        assert front.get("model"), f"{path}: missing model"
        assert config_rows(text), f"{path}: no key rows"


def test_config_keys_resolve_and_defaults_match():
    for path in all_specs():
        front, text = load_spec(path)
        if front["kind"] != "config":
            continue
        model = getattr(config_module, front["model"])
        for key, documented_default in config_rows(text):
            field = resolve_field(model, key)
            if documented_default == "-":
                continue
            expected = json.loads(documented_default)
            actual = field_default(field)
            assert actual is not MISSING, f"{path}: {key} has no default"
            assert not isinstance(actual, BaseModel), (
                f"{path}: {key} is a nested model; document its default as '-'"
            )
            assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True), (
                f"{path}: {key} default is {actual!r}, documented as {expected!r}"
            )


def test_config_default_cells_are_json_or_dash():
    for path in all_specs():
        front, text = load_spec(path)
        if front["kind"] != "config":
            continue
        for key, documented_default in config_rows(text):
            if documented_default == "-":
                continue
            try:
                json.loads(documented_default)
            except json.JSONDecodeError:
                pytest.fail(f"{path}: {key} default {documented_default!r} is not JSON")
