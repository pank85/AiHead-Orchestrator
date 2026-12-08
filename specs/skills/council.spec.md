---
id: skill.council
kind: skill
targets:
  - skills/council/SKILL.md
---

# Council (`/council`) specification

## Purpose

Council is the planning-only deliberation protocol: a coordinator, a Scout, and
at least two independent members draft plans, cross-review, iterate, and agree
on a final plan. It produces `RUN_DIR/final_plan.md` and implements nothing.

## Roles

| Role | Level | Read-only | Main output |
| --- | --- | --- | --- |
| Coordinator | 2 | no | state transitions, final plan |
| Scout | 3 | yes | discovery context |
| Members (≥2) | 3 | yes | drafts, reviews, votes |

## Requirements

### COUNCIL-1 Minimum roster

A run has exactly one Coordinator, one Scout, and at least two Council Members,
each with a resolved binding.

evidence: "1 Coordinator"
evidence: "1 Scout"

### COUNCIL-2 State-gate coordination

Rounds advance only through `aihead council-state` transitions, so a run can
be inspected and resumed deterministically.

evidence: "State-Gate Coordination Commands (`council-state`)"

### COUNCIL-3 Independent drafting

Members draft independently in round 0, without seeing each other's plans.

evidence: "Independent Plan Drafting (Round 0)"

### COUNCIL-4 Bounded synthesis loop

Cross-review and synthesis repeat for at most five cycles, and the cycle count
is recorded.

evidence: "Cross-Review & Iterative Synthesis Feedback Loop (Max 5 Cycles: Rounds 1 to 5)"

### COUNCIL-5 Fallback vote

After five cycles without consensus, exactly one fallback vote round decides.

evidence: "Fallback 1-Round Vote (After 5 Cycles Without Consensus)"

### COUNCIL-6 Final artifact

The run ends by writing the agreed plan to `RUN_DIR/final_plan.md`; a plan-only
Council makes no implementation commit.

evidence: "Finalization & Plan Artifact"

### COUNCIL-7 Strict one-level-up reporting

Members and Scout report only to the Coordinator; the Coordinator reports only
to its direct parent. Level-3 workers never contact AiHead, Herdr-Master, or
the user directly.

evidence: "Strict One-Level-Up Hierarchy (NEVER Skip Levels!)"
evidence: "NEVER notify AiHead, Herdr-Master, or the user directly"

### COUNCIL-8 Non-blocking parents

After spawning or prompting children the coordinator returns immediately and
never polls.

evidence: "Non-Blocking Parent Rule"

### COUNCIL-9 AiHead availability

Routine decisions are made autonomously; consequential or ambiguous ones are
relayed to the direct parent (or the user when standalone).

evidence: "AiHead Availability and Autonomous Decisions"

### COUNCIL-10 Least privilege

Launch argv is resolved from the catalog with normal trust configuration; legacy
permission-bypass flags are dropped unless the user explicitly authorizes them.

evidence: "never use them without exact user authorization"

### COUNCIL-11 Hard protocol rules are binding

The hard-rules section cannot be overridden by convenience or by a member's
preference.

evidence: "Hard Protocol Rules"

## Non-goals

- Council writes no source code and lands no branch.
- It is not a substitute for the plan approval gate of an implementation run.
