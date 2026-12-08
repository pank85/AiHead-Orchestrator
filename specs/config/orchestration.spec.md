---
id: config.orchestration
kind: config
targets:
  - src/herdr_master/core/config.py
model: OrchestrationConfig
---

# OrchestrationConfig specification

Defaults for the single-harness `/orchestration` pipeline. Role models here are
nullable: null means "resolve from the catalog squad" instead of pinning.

## Keys

| key | default | notes |
| --- | --- | --- |
| harness | "agy" | host harness when no explicit `--harness` is given |
| default_harness | null | optional override of `harness` |
| agy_mode | "subagents" | Antigravity adapter mode (`subagents` or `swarm`) |
| worker_mode | "inherit" | worker pool mode handed to the Architect |
| scout_model | null | pinned Scout model |
| architect_model | null | pinned Architect model |
| worker_models | - | pinned worker shortlist (list) |
| reviewer_model | null | pinned Reviewer model |
| scout_effort | null | pinned Scout effort |
| architect_effort | null | pinned Architect effort |
| reviewer_effort | null | pinned Reviewer effort |
| harnesses | - | per-harness role bindings (`[orchestration.harnesses.*]`) |
