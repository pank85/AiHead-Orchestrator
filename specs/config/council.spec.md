---
id: config.council
kind: config
targets:
  - src/herdr_master/core/config.py
model: CouncilConfig
---

# CouncilConfig specification

Bindings for the `/council` planning pipeline: one coordinator, one scout, and
at least two members.

## Keys

| key | default | notes |
| --- | --- | --- |
| coordinator | - | coordinator binding (harness/model/effort) |
| scout | - | scout binding |
| members | - | list of member bindings (`CouncilMember`); two or more are required by the skill |
