---
id: skill.expertcreator
kind: skill
targets:
  - skills/expertcreator/SKILL.md
---

# ExpertCreator (`/expertcreator`) specification

## Purpose

ExpertCreator captures a successful task, review, debugging session, or
repeatable workflow as a reusable Cockpit **Expert** stored in the user's
Cockpit library. It activates explicitly via `/expertcreator` or naturally
when the user asks to preserve a good run (for example, "this job was great,
create an expert for it" or "save this as an expert").

## Roles

| Role | Responsibility |
| --- | --- |
| Current session (`/expertcreator`) | Reflect on the completed procedure, draft portable Markdown instructions, propose default `harness`/`model`/`effort` with rationale, confirm every field with the user, and persist via `aihead cockpit expert-post`. |
| User | Review, adjust, and explicitly confirm the drafted Expert (and any overwrite of an existing slug) before it is saved. |

## Requirements

### EXPERTCREATOR-1 Natural and explicit trigger with task reflection

The skill MUST trigger on `/expertcreator` or user requests to save a
completed job as an Expert (such as "this job was great, create an expert
for it" or "save this as an expert"), and MUST reflect on the completed
procedure to distill its repeatable approach, checks, and constraints.

evidence: "save this as an expert"
evidence: "Reflect on the completed task"

### EXPERTCREATOR-2 Draft complete, portable Expert fields

The skill MUST draft a clear `name`, URL-safe `id` slug, concise
`description`, optional `tags`, and reusable Markdown instructions covering
role, workflow, quality bar, and output expectations.

evidence: "Draft the Expert specification"
evidence: "reusable Markdown instructions"

### EXPERTCREATOR-3 Propose default harness, model, and effort with rationale

The skill MUST proactively propose a default `harness`, `model`, and `effort`
appropriate for the Expert's workload and briefly explain why each was chosen,
using valid catalog harnesses and effort levels (`low`, `medium`, `high`,
`max`).

evidence: "Propose default harness, model, and effort"
evidence: "briefly explain why"

### EXPERTCREATOR-4 Mandatory user confirmation before saving

Before persisting anything, the skill MUST present the full draft (`name`,
`id`, `description`, proposed `harness`, `model`, `effort`, `tags`, and
Markdown instructions) and ask the user to confirm or adjust any field. It
MUST NOT save an Expert silently without user confirmation.

evidence: "Ask the user to confirm or adjust"
evidence: "Never save without explicit user confirmation"

### EXPERTCREATOR-5 Save via `aihead cockpit expert-post`

After user confirmation, the skill MUST persist the Expert using
`aihead cockpit expert-post` (passing instructions via `--body-file` or
`--body`) so remote SSH/WSL harnesses automatically target the Cockpit host's
single library when `AIHEAD_COCKPIT_URL` and `AIHEAD_COCKPIT_TOKEN` are set,
and fall back to the local Cockpit experts directory otherwise.

evidence: "aihead cockpit expert-post"

### EXPERTCREATOR-6 No secrets, credentials, or repo-specific ephemera

The drafted Expert MUST NOT contain API keys, tokens, passwords, private
endpoints, one-off ticket/branch identifiers, or machine-local ephemeral
paths. Any environment- or repo-specific detail MUST be generalized into
placeholders or discovery steps.

evidence: "Never include secrets, credentials, or repo-specific ephemera"

### EXPERTCREATOR-7 Confirm before overwriting an existing slug

Before saving, the skill MUST check existing Experts via
`aihead cockpit expert-list --json` (or `aihead cockpit expert-show <id>`).
If the target slug already exists, the skill MUST inform the user and ask
whether to overwrite (`--overwrite`) or pick a new slug.

evidence: "aihead cockpit expert-list --json"
evidence: "confirm before overwriting an existing expert slug"

### EXPERTCREATOR-8 Harness-agnostic instructions

Saved Markdown instructions MUST remain portable across all 8 Herdr Core
harnesses (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`,
`kilo`): avoid single-harness CLI flags, host-only slash-command internals,
or vendor-specific tool assumptions unless explicitly requested by the user.

evidence: "Harness-agnostic instructions"

## Minimal Discovery Hooks in Existing Skills

To make saved Experts automatically useful during delegation without adding
heavyweight ceremony, Phase C adds a short, fail-open discovery hook to each
existing orchestration skill:

| Skill file | Hook placement | Behavior |
| --- | --- | --- |
| `skills/aihead/SKILL.md` | Request Triage / Delegation | Before dispatching a worker for a specialized task, run `aihead cockpit expert-list --json`; if a saved Expert clearly matches, inspect it with `aihead cockpit expert-show <id> --json` and incorporate its instructions (and proposed defaults when not overridden by user pins/allowlists). |
| `skills/ergo/SKILL.md` | Plan Drafting / Specialist Personas | When assigning specialist Coder roles, query `aihead cockpit expert-list --json`; if a matching Expert exists, reuse its instructions in the specialist Coder brief while preserving disjoint ownership and manifest-driven models. |
| `skills/orchestration/SKILL.md` | Architect / Specialist Allocation | When drafting native specialist Coder briefs, query `aihead cockpit expert-list --json` and optionally embed a matching Expert's instructions in the subagent prompt. |
| `skills/council/SKILL.md` | Council Roster / Domain Perspectives | For domain-specialized planning sessions, optionally query `aihead cockpit expert-list --json` to ground a Council Member's review perspective with a matching Expert's checklist. |

**Fail-open rule**: If `aihead cockpit expert-list --json` returns an empty
list or is unavailable in the environment, delegation MUST proceed normally
without blocking or erroring.

## Packaging Requirements

When implementing `skills/expertcreator/SKILL.md` in Phase C, register the
canonical skill in all three packaging manifests so source checkouts, built
wheels, `aihead skills install`, and the Desktop/Cockpit sidecar bundle
include it:

1. **`src/herdr_master/core/catalog.py`**: Add `"expertcreator"` to
   `CANONICAL_SKILLS`:
   `CANONICAL_SKILLS = ("council", "ergo", "orchestration", "aihead", "expertcreator")`.
2. **`pyproject.toml`**: Add wheel force-include entry under
   `[tool.hatch.build.targets.wheel.force-include]`:
   `"skills/expertcreator/SKILL.md" = "herdr_master/_skills/expertcreator/SKILL.md"`.
3. **`desktop/sidecar/aihead-cockpit.spec`**: Add bundle tuple to
   `_SKILL_FILES`:
   `("skills/expertcreator/SKILL.md", "herdr_master/_skills/expertcreator")`.

## Non-goals

- ExpertCreator does not manage, edit, or replace `persona-human-architect`
  (`src/herdr_master/core/persona.py`).
- ExpertCreator does not launch terminals or execute implementation work
  beyond drafting and saving the confirmed Expert.
- ExpertCreator does not handle bulk import/export (handled by Cockpit
  REST API and Settings -> Experts UI).
