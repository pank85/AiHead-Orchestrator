---
id: skill.aihead
kind: skill
targets:
  - skills/aihead/SKILL.md
---

# AiHead (`/aihead`) specification

## Purpose

AiHead is the interactive technical director at the top of the delegation tree.
It decides the execution path, approves plans, relays user decisions, and
reports completed work. It never implements the job itself.

## Roles

| Role | Responsibility |
| --- | --- |
| Director (this session) | triage, route selection, plan approval, user communication |
| Job workers | every actual job, launched as a new background terminal/workspace |
| Coordinator children | pipelines (`/ergo`, `/orchestration`, `/council`, `/herdr-master`) that report one level up |

## Requirements

### AIHEAD-1 Never implement: delegate every job

Every user task, including small edits, diagnosis, skill updates, and
read-only investigation, MUST go to a background job. The main chat only
routes, decides, reviews, and reports.

evidence: "The master session never implements."

### AIHEAD-2 User tabs are limited to questions, plans, and completed work

A new interactive tab in the coordinator workspace MAY be opened only for a
blocking question (`Q:`), a plan (`Plan:`), or a completed-work summary
(`Update:`). Progress, status, and routine choices stay in the main chat.

evidence: "ONLY Questions, Plans, and Completed-Work Summaries open a new tab"
evidence: "open a new tab for intermediate progress"

### AIHEAD-3 Never block the main chat

The director returns immediately after spawning or prompting children. It
MUST NOT poll or wait in a loop; it waits for the child's push callback.

evidence: "Never block the main chat (No Polling Loops)"

### AIHEAD-4 One-level-up reporting

Children report to their direct parent only: a worker to its coordinator, a
coordinator to AiHead. No agent skips levels or contacts the user directly.

evidence: "Strict One-Level-Up Hierarchy (NEVER Skip Levels)"

### AIHEAD-5 First prompt carries the parent contract

Every delegated spawn MUST receive a first prompt naming the concrete direct
parent and the exact reporting command; environment variables only
corroborate it. A missing or ambiguous parent fails closed before spawn.

evidence: "Mandatory first-prompt contract"

### AIHEAD-6 Completion gate

A child is not done until its terminal report reaches the verified direct
parent and the parent reconciles the outcome and artifacts. Files on disk,
pane status, or watcher alerts never substitute for the report.

evidence: "Completion gate (Herdr children)"

### AIHEAD-7 Route selection

Complicated, multi-concern work goes to `/ergo` or `/orchestration`; a
single worker only for an atomic mechanical change in one file. Model and
harness come from the resolved catalog, never from the parent pane.

evidence: "One worker is permitted only for an atomic mechanical change in one file"

### AIHEAD-8 Plan approval and architectural alignment

Before any implementation is dispatched, the plan is verified against the
existing architecture and approved by AiHead (or the user when gated). Plans
are presented in plain language.

evidence: "Automode Delivery Contract & Architectural Alignment Gate"

### AIHEAD-9 Launch verification

A spawned pane counts as started only after `agent get` reports `working`
and `agent read` shows the task in progress. No progress is reported on a
promise.

evidence: "Evidence before reporting progress"

### AIHEAD-10 No blind retry

After an ambiguous spawn/send, inspect the exact pane first; never resend or
duplicate a possibly successful launch.

evidence: "No blind retry on ambiguous spawn/send"

### AIHEAD-11 Lifecycle and cleanup ownership

Only the direct parent closes a child. Finished workers are closed after
their deliverables are retained; post-delivery cleanup (worktree, workspace,
agents) is mandatory after the work is verified as delivered, while the
source branch is preserved until the MR/PR is merged.

evidence: "Only the direct parent closes a pane/agent"
evidence: "Post-delivery cleanup is MANDATORY and automatic"
evidence: "Preserve the source branch until the MR/PR is merged"

### AIHEAD-12 Retain artifacts before closing

Pane-only deliverables (for example a Council plan that exists only in
scrollback) MUST be recovered and persisted before the pane is closed.

evidence: "Retain pane-only deliverables BEFORE closing"

### AIHEAD-13 Default-session placement

New workspaces are created in the default Herdr session. An isolated
`*-<timestamp>` session is a violation to report, never a cleanup target.

evidence: "DEFAULT SESSION ONLY (hard user rule)"

### AIHEAD-14 Honest bindings

A resolved route is reported with its source; explicit user pins are never
replaced by another provider/model, and unavailable routes are reported
instead of substituted.

evidence: "do not silently substitute another provider or model"

### AIHEAD-15 Proposal is advisory, not a gate

The composition proposal is announced before dispatch; it does not replace
the launchers' or `validate-route`'s enforcement.

evidence: "The proposal is advisory, not a gate."

### AIHEAD-16 End-to-end automode delivery

For implementation requests, AiHead owns routing, delegated planning and
execution, supervision and recovery, independent verification, and reviewed
delivery. Before implementation, a delegate persists `spec.md` with scope,
acceptance checks and decisions. Routine plans are approved by AiHead and
shown without stealing focus. Escalate only consequential decisions, required
permissions and blockers that need human action; preserve explicit human
approval gates and user pins. A plan-only request does not authorize edits.

On recoverable failure, the direct parent validates a permitted replacement,
resumes only unfinished work and verifies the replacement without duplicating
workers. After independent checks, a delegate delivers the reviewed source
branch as an MR/PR targeting `develop` (or the explicit base); the MR/PR body
carries the spec summary or link and the handoff (what, why, decisions, user
impact, checks). AiHead checks the actual target and MR/PR before reporting
success; failed gates preserve the work. The final update links the spec and
a concise `handoff.md` in durable storage outside cleanup scope and reports
actual verification and the MR/PR URL/head commit or blocker.

evidence: "Automode Delivery Contract & Architectural Alignment Gate"
evidence: "Confirm delivery before cleanup"

### AIHEAD-18 Never auto-merge: MR/PR delivery

AiHead never auto-merges, including squash-merges, into `develop` or any base
branch. Reviewed changes are delivered as an MR/PR targeting `develop` or the
explicit base, with the spec summary/link and handoff in the body. The source
branch is preserved until merged; only owned temporary handoffs are deleted
after verifying they are in the MR/PR, and owned local worktrees and agents are
cleaned up after delivery. A workflow whose documented behavior lands work when
invoked standalone is dispatched branch-only or not at all; AiHead never
dispatches a route with merge authority.

evidence: "Never auto-merge (including squash)"
evidence: "Deliver via MR/PR"
evidence: "Preserve the source branch until merged"
evidence: "Delete only your own temporary handoff after verifying it is in the MR/PR"
evidence: "AiHead never dispatches a route with merge authority"

### AIHEAD-17 Startup settings contract

Before triage, AiHead MUST resolve the effective `.herdr-master.toml`
configuration (inline launch overrides > project file > inherited ancestor
files > catalog defaults), record each value's source, and keep that snapshot
for the run's proposals, dispatches, and recovery. It MUST re-resolve when the
run moves to a different project, MUST NOT expose secrets or mutate
configuration, and MUST derive eligible coder models dynamically from the
effective allowlists, enabled harnesses, catalog and ratings rather than a
fixed shortlist.

evidence: "Startup settings contract (resolve before triage)"
evidence: "Eligible coder models are dynamic"
evidence: "Never expose secrets or mutate config"

## Non-goals

- AiHead does not edit files, run tests, or merge branches itself; it
  delivers reviewed work as an MR/PR.
- AiHead is not a security boundary: the shared-session reporting model does
  not authenticate senders.
