---
id: skill.ergo
kind: skill
targets:
  - skills/ergo/SKILL.md
---

# Ergo (`/ergo`) specification

## Purpose

Ergo is the multi-harness implementation pipeline: Scout discovers, Architect
plans, parallel specialist Coders implement, a Reviewer verifies, and the
coordinator lands one squash commit. It runs in Herdr by default, or natively
with `--native` on hosts that provide a subagent tool.

## Roles

| Role | Kind | Read-only | Main output |
| --- | --- | --- | --- |
| Coordinator | orchestrator | no (lands only) | run dir, plan approval, squash commit |
| Scout | worker | yes | `RUN_DIR/context.md` |
| Architect | worker | yes | `RUN_DIR/plan.md` |
| Coders | workers | no | code + `RUN_DIR/coder_<N>_summary.md` |
| Reviewer | worker | yes | `RUN_DIR/review.md`, `RUN_DIR/fixes_<N>.md` |

## Requirements

### ERGO-1 No skipped stages

Scout, the approval gate, and the Reviewer MUST run on every pipeline; none
may be skipped for small or urgent work.

evidence: "NEVER skip the Scout, the Approval Gate, or the Reviewer."

### ERGO-2 The coordinator never codes

Only dispatched Coders edit code. The coordinator orchestrates, reviews, and
lands.

evidence: "NEVER code directly in the orchestrator"

### ERGO-3 Explicit plan approval before any coder

No Coder starts before an explicit `APPROVED` for the exact run and plan
version. A changed plan requires fresh approval; silence or a recommendation
is not approval.

evidence: "no Coder starts before approval"
evidence: "A changed plan requires fresh approval"

### ERGO-4 Plan validation by the coordinator

Every Architect task MUST carry disjoint file ownership, a dependency marker,
a domain-specific Expert Persona, and a Coder Model from the allowed shortlist;
otherwise the plan is rejected and sent back.

evidence: "reject the plan and send the Architect back to fix it"
evidence: "Mandatory Specialist Persona"

### ERGO-5 Worktree isolation

The run happens in a dedicated worktree on branch `ergo/<run-id>` with its own
absolute `RUN_DIR`; the canonical checkout is never the working area.

evidence: "Isolation (`WORKTREE`), Branch (`ergo/<run-id>`)"

### ERGO-6 Controlled coder dispatch

Coders are started only through `aihead worker dispatch` with a validated
manifest and a recorded approval bound to both digests. Direct starts are
forbidden, including retries and fixes.

evidence: "Tier-gated Coder dispatch (mandatory; no direct starts)"

### ERGO-7 No git operations by coders

Coders touch only their assigned files and never run git; only the
orchestrator lands and commits, avoiding `.git/index.lock` collisions.

evidence: "Git Lock Collision Avoidance (`index.lock`)"

### ERGO-8 Review loop and fix cycles

A fresh Reviewer reviews the combined diff and writes `APPROVED` or
`NEEDS FIXES`; affected Coders are re-run scoped to their fixes files, and the
Reviewer verifies the fixes. After the cycle cap, the run stops and preserves
state.

evidence: "Full Reviewer & Scoped Fix Loop (NEVER skip)"

### ERGO-9 Landing is one squash commit after approval

Only after `APPROVED` does the coordinator sync the target branch and create
exactly one squash commit. `git reset --hard` is forbidden. Never push or open
a PR unless asked.

evidence: "MANDATORY squash-merge; NEVER run `git reset --hard`"
evidence: "Never push and never open a PR"

### ERGO-10 Read-only roles stay read-only

Scout, Architect, and Reviewer never modify repository source.

evidence: "Read-only roles stay read-only"

### ERGO-11 Disjoint ownership

Two parallel Coders never touch the same file; overlapping tasks are
serialized or repartitioned.

evidence: "Disjoint file ownership"

### ERGO-12 Explicit models only

Every spawned role gets an explicit binding from the allowed list resolved by
the catalog; a call without a model, or outside the list, is a pipeline
failure.

evidence: "Explicit Allowed Models Only"
evidence: "Model selection is manifest-driven"

### ERGO-13 Workspace ownership

Only an owned workspace is closed; adopted workspaces are never closed.

evidence: "Adopted workspaces are NEVER closed."

### ERGO-14 Mandatory cleanup after landing

After the squash lands, owned child tabs, worktrees, and temporary branches are
removed and verified empty; nothing is deleted before the work is confirmed
integrated.

evidence: "Post-integration cleanup is MANDATORY and automatic"

### ERGO-15 Delegated runs keep their restrictions

A delegated run commits on its assigned branch and reports to its direct
parent; it never integrates or cleans up outside its assignment.

evidence: "delegated runs never integrate or clean up"

### ERGO-16 Parent reporting

Routine questions and terminal reports go only to the concrete direct parent
pane named in the first prompt; a tagged child uses the assignment's
`parent_contract complete` route.

evidence: "parent_contract complete"

## Non-goals

- Ergo is not the integration owner for delegated runs; the parent is.
- Ergo does not authenticate its parent (shared-session trust, not security).
