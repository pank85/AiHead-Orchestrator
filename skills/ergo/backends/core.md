## Ergo Core Backend Notes

Use these notes only when `HC_TERMINAL_ID` is set or the selected runtime backend is `core`.

- Core uses terminal identities and its pinned session transport. Do not create or inspect legacy Herdr workspaces, tabs, or panes, and do not fall back to a legacy `aihead ergo` launch or native subagents.
- Read the installed Core instructions with `aihead core ergo instructions`. Use only Core-specific commands and capabilities exposed by the installed CLI; do not infer that a documented workflow is launchable just because its instructions are available.
- Run `aihead core ergo preflight --project <project> --squad <snapshot>` before any Core run. A failed preflight is a hard stop: do not start workers, dispatch through another backend, or bypass the Core policy checks.
- `aihead core ergo status --run-dir <run-dir>` is read-only inspection. It verifies the recorded parent terminal before showing attempts; status output is not approval, worker completion, or a Reviewer verdict.
- Keep Core run state and artifacts in the assigned run directory. Route decisions, blockers, and completion through the verified direct parent channel; never guess a terminal identity or report completion from an artifact alone.

Core support is capability-gated. If the installed CLI lacks a required Core operation or preflight says the coordinator controls are incomplete, stop and report the exact blocker to the direct parent. Never substitute legacy Herdr or native execution to keep the pipeline moving.
