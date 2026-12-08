---
id: skill.orchestration
kind: skill
targets:
  - skills/orchestration/SKILL.md
---

# Orchestration (`/orchestration`) specification

## Purpose

Orchestration is the self-contained pipeline for one harness: Scout, Architect,
parallel Coders, and a blind Reviewer run through the host's own native
subagent tool. It requires an actual native adapter; catalog or CLI presence is
not proof.

## Roles

| Role | Kind | Read-only | Main output |
| --- | --- | --- | --- |
| Orchestrator | host session | no (lands only) | plan validation, approval, squash commit |
| Scout | native subagent | yes | `RUN_DIR/context.md` |
| Architect | native subagent | yes | `RUN_DIR/plan.md` |
| Coders | native subagents | no | code + summaries |
| Reviewer | native subagent | yes | `RUN_DIR/review.md` |

## Requirements

### ORCH-1 Native host only, fail closed

The pipeline runs only when the host harness exposes a real subagent tool.
Otherwise it stops and says so; it never silently switches to Herdr or
another transport.

evidence: "If the harness has no subagent tool, STOP and say so."

### ORCH-2 Never fake the roles

All roles MUST be real subagents in separate contexts. One context may not
play every role.

evidence: "Do not fake the pipeline by playing all roles in one context"

### ORCH-3 Never invent a model ID

Role bindings come from user `--models` pins or from `aihead catalog squad
--mode native`; nothing is made up.

evidence: "Model policy — never invent a model ID."

### ORCH-4 Worktree and run isolation

The run uses an isolated worktree, branch, and run directory.

evidence: "Isolation: Worktree, Branch, Run Directory"

### ORCH-5 Plan validation before the user sees it

The orchestrator validates the Architect's plan (tasks, personas, models)
before presenting it.

evidence: "Orchestrator Plan Validation (before showing the plan to the user)"

### ORCH-6 Approval gate

The plan is approved before any Coder starts. In Core, approval is relayed
through the direct parent; the gate is never skipped.

evidence: "User Approval Gate (never skip)"

### ORCH-7 Parallel coders, orchestrator never codes

Coders implement in parallel with disjoint files; the orchestrator does not
write code itself.

evidence: "Parallel Specialist Coders (never code in the orchestrator)"

### ORCH-8 Blind review and scoped fixes

The Reviewer sees the diff, plan, and coder summaries, not the coder's
reasoning, and writes a verdict; fixes are scoped and re-verified.

evidence: "Blind Reviewer and Scoped Fix Loop (never skip)"

### ORCH-9 Squash landing

After approval, sync the target branch and land one squash commit. Never
`git reset --hard`.

evidence: "Land: Sync, Then One Squash Commit"

### ORCH-10 Read-only roles are enforced

Scout, Architect, and Reviewer are launched read-only by the host adapter.

evidence: "Read-only enforcement"

### ORCH-11 Parent-child protocol

Children notify their direct parent only; the orchestrator reports up one
level with outcomes and artifacts.

evidence: "Parent-Child Decision and Notification Protocol"
evidence: "Report & Hierarchical Parent Notification"

### ORCH-12 Hard rules block shortcuts

The hard-rules section remains binding: no skipped stages, no invented bindings,
no direct edits outside the pipeline.

evidence: "## Hard Rules"

## Non-goals

- Orchestration does not mix harnesses or fall back to Herdr.
- It does not authenticate its parent.
