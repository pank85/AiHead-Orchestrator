# Specs

Normative specifications for AiHead's skills and configuration, checked by
`tests/test_specs.py`.

A spec is the guide for what a thing is supposed to do; the implementation
(`SKILL.md` prose, pydantic config models) is checked against it where the
check is mechanically possible.

## Layout

```
specs/
  skills/<name>.spec.md    # one per skills/<name>/SKILL.md
  config/<section>.spec.md # one per user-facing config model
```

## Skill spec format

```markdown
---
id: skill.ergo
kind: skill
targets:
  - skills/ergo/SKILL.md
---

# Ergo specification

## Purpose

...

## Requirements

### ERGO-1 Plan approval before any coder

The coordinator MUST ...

evidence: "no Coder starts before approval"
```

- `id` is unique across all specs; `kind` is `skill`.
- Every requirement heading is `### <ID> <title>` with an ID matching
  `[A-Z][A-Z0-9]*-[0-9]+`, unique inside its spec.
- Every requirement carries at least one `evidence: "<text>"` line. The text
  must appear verbatim (substring) in at least one target file, so a spec
  cannot claim behavior the skill does not document.
- Anchors should be short phrases that cannot be broken by line wrapping.

## Config spec format

```markdown
---
id: config.ai-head
kind: config
targets:
  - src/herdr_master/core/config.py
model: AiHeadConfig
---

# AiHeadConfig specification

## Keys

| key | default | notes |
| --- | --- | --- |
| automode | false | launch override `--automode`/`--no-automode` |
```

- `model` names a pydantic model in `herdr_master.core.config`.
- Each row's `key` is a dotted path inside that model and must resolve.
- When `default` is not `-`, it is JSON and must equal the model field's default
  (default factories are evaluated). `-` documents the key without pinning a
  default (nested models, required fields, or large text).
- Every user-facing section model must have a spec; the test lists them.

## Running

```bash
.venv/bin/python -m pytest tests/test_specs.py -q
```
