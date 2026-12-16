---
id: config.ai-head
kind: config
targets:
  - src/herdr_master/core/config.py
model: AiHeadConfig
---

# AiHeadConfig specification

Behavior of the AiHead director. `automode` and `routing_profile` drive automatic
routing; launch flags override them without writing the file.

## Keys

| key | default | notes |
| --- | --- | --- |
| enabled | false | AiHead pane enabled by default |
| binding | - | AiHead's own harness/model binding |
| mode | null | optional mode override |
| split | true | open AiHead in a split |
| cwd | null | working directory override |
| lesson_paths | - | where AiHead lessons are read from |
| brief_before_action | true | show the resolved plan before acting |
| autonomy | "routine" | how far AiHead decides without the user |
| close_foreign_tabs | false | never closes other owners' tabs when false |
| dangerously_skip_permissions | true | permission behavior for the AiHead pane |
| automode | false | enable automatic routing |
| use_merge_requests | true | require MR/PR delivery; false permits a reviewed, authorized direct merge |
| routing_profile | "balanced" | `balanced`, `quality`, `fast`, or `frugal` |
| soul | - | persona text (long default; documented, not pinned) |
