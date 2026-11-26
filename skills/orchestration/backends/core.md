## Orchestration Core Backend Notes

Use these notes only when `HC_TERMINAL_ID` is set or `--backend core` is selected.

- `/orchestration` runs purely on host-native subagents (`invoke_subagent`, `subagent`, `Agent`) and is applicable in Core whenever the host harness exposes a native subagent tool (`supports_native=True`).
- If the host harness does not support native subagents, fail closed and report the capability gap.
- When `/orchestration` is delegated from a Core parent (`HC_TERMINAL_ID` is set), route parent decisions, blockers, and completion via `hc send <direct-parent-terminal-id>` rather than `herdr agent prompt`.
