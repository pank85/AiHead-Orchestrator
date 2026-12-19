---
id: config.herdr-master
kind: config
targets:
  - src/herdr_master/core/config.py
model: HerdrMasterConfig
---

# HerdrMasterConfig specification

Root configuration: one section per concern, plus optional coordinator bindings.

## Keys

| key | default | notes |
| --- | --- | --- |
| general | - | `GeneralConfig` section |
| worktree | - | `WorktreeConfig` section |
| models | - | `ModelsConfig` section |
| tui | - | `TUIConfig` section |
| projects | - | `ProjectsConfig` section |
| orchestration | - | `OrchestrationConfig` section |
| council | - | `CouncilConfig` section |
| ai_head | - | `AiHeadConfig` section |
| stt | - | `STTConfig` section |
| master_coordinator | null | binding for the Herdr-Master coordinator |
| ergo | null | optional root-level Ergo section |

## Precedence

For a run: inline CLI overrides > `--run-squad` snapshot > project
`.herdr-master.toml` (found upward from cwd) > user config > catalog defaults.
