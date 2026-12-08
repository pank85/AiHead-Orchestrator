---
id: skill.herdr-master
kind: skill
targets:
  - skills/herdr-master/SKILL.md
---

# Herdr-Master (`/herdr-master`) specification

## Purpose

Herdr-Master coordinates several distinct jobs or parallel workstreams across
isolated worktrees. Unlike AiHead, it asks the user for technical decisions,
plan approvals, and direction when trade-offs are real.

## Roles

| Role | Responsibility |
| --- | --- |
| Master coordinator | routing, job dispatch, final review, serial integration |
| Job workers | one new workspace per job; sub-jobs stay in the job workspace |
| Pipeline coordinators | `/ergo`, `/orchestration`, `/council` children reporting up |

## Requirements

### HM-1 The master never implements

Every job, including small edits and diagnosis, goes to a background job
workspace; the master only routes and coordinates.

evidence: "The master session never implements."

### HM-2 One workspace per job

Each user job gets its own new Herdr workspace; sub-jobs of that job stay in
that workspace and never create another one.

evidence: "one new background Herdr job workspace"

### HM-3 Route from the catalog, not from the parent pane

Before each job the execution path and its harness/model are chosen from the
available routes; the master never inherits the parent pane's model by
convenience.

evidence: "Routing rule:"

### HM-4 Ask the user when the decision is genuinely theirs

Technical trade-offs, plan approvals, and ambiguity are surfaced to the user
instead of being decided silently.

evidence: "Herdr-Master asks the user"

### HM-5 Child completion gate

A child is done only when its terminal report reaches the master and the
master reconciles the outcome and artifacts; a file or pane status is not a
report.

evidence: "Completion gate (Herdr children)."

### HM-6 Children report to the master

Each child reports directly to the master (one level up), using the concrete
parent pane from its first prompt.

evidence: "The child reports directly to the master."

### HM-7 Final review gate and serial integration

Completed job branches pass the Master Final Review Gate, then are integrated
serially into `develop` as squash commits; `git reset --hard` is forbidden.

evidence: "Master Final Review Gate, Serial Integration into `develop` & Cleanup"

### HM-8 Mandatory cleanup

After integration the master closes owned tabs and workspaces, removes
worktrees and temporary branches, and verifies nothing dangles; adopted
workspaces are never closed.

evidence: "Post-integration cleanup is MANDATORY and automatic"
evidence: "Adopted workspaces (`owns_workspace == false`) are NEVER closed."

### HM-9 No silent substitution

If a requested model or route is unavailable, the master reports it through
the direct parent (or asks the user when standalone) instead of switching
silently.

evidence: "Never silently switch"

### HM-10 Single-worker limit

A single worker is only for an atomic mechanical change in one file, bound to
the resolved catalog model.

evidence: "One worker is permitted only for an atomic mechanical change in one file"

### HM-11 Core boundary

In Herdr Core the master uses Core terminals and `hc` directly; legacy
workspace/tab commands are not used as a fallback.

evidence: "Core boundary:"

## Non-goals

- Herdr-Master does not compose a squad itself; it dispatches skill pipelines.
- It does not authenticate its children.
