## Orchestration Core Backend Notes

Use these notes only when `HC_TERMINAL_ID` is set or `--backend core` is selected.

- `/orchestration` runs purely on host-native subagents (`invoke_subagent`, `subagent`, `Agent`) and is applicable in Core whenever the host harness exposes a native subagent tool (`supports_native=True`).
- Before each worker launch, run `aihead catalog validate-worker --from-json - --json` against the approved frozen run context (exact task model/effort, `worker_mode`, four strict difficulty facts, existing absolute worktree, `native_host`; for managed native, absolute manifest and approval paths plus a task id). Launch only the returned descriptor's `binding.model` and `binding.applied_effort`. A public squad file, pin label, caller pool, or self-reported digest is not approval; missing or legacy context (`approval_required`, `unverified_context`) or a failed preflight means regenerate and reapprove the plan, never hand-pick a substitute. The validator is a preflight, not an approval.
- If the host harness does not support native subagents, fail closed and report the capability gap.
- When `/orchestration` is delegated from a Core parent (`HC_TERMINAL_ID` is set), route parent decisions, blockers, and completion via `hc send <direct-parent-terminal-id>` rather than `herdr agent prompt`.
