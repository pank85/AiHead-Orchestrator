## Ergo Core Backend Notes

Ergo runs on **Herdr Core** (`HC_TERMINAL_ID` / `--backend core`) or explicit `--native` subagents. The legacy non-Core Herdr TUI backend has been removed as a breaking change.

- Core supports all 8 catalog harnesses (`agy`, `pi`, `claude`, `opencode`, `hermes`, `codex`, `gemini`, `kilo`) using terminal identities and its pinned session transport. Do not create or inspect legacy Herdr workspaces, tabs, or panes, and do not fall back to a legacy `aihead ergo` launch or native subagents.
- The supported interactive Core launch is `aihead --backend core ergo "<intent>"`; role pins (`--models`, `--scout`, `--architect`, `--workers`, `--coder`, `--reviewer`) and `--worker-mode` are supported on the `ergo` subcommand and are passed to Core squad validation. Explicit CLI pins are applied before Core `frugal` validation. Root-level `--ergo` only starts the Core coordinator and does not accept those role options.
- Keep capability claims honest: catalog, adapter, and simulated verification do not imply live-agent verification (`route_verified` stays `False` until live-verified).
- Read the installed Core instructions with `aihead core ergo instructions`. Use only Core-specific commands and capabilities exposed by the installed CLI (`aihead core ergo preflight`, `init`, `spawn`, `status`, `reconcile`, `cleanup`, and `aihead worker dispatch` v2); do not infer that a documented workflow is launchable just because its instructions are available.
- Core/Herdr dispatch binds the approved run policy and calls the same exact-task worker preflight as the native skill path. Launch only the approved assignment's descriptor binding model and applied effort; a worker preflight failure or policy drift requires regenerate and reapprove, never a substitute model or a relaxed hard bound.
- Run `aihead core ergo preflight --project <project> --squad <snapshot>` before any Core run. A failed preflight is a hard stop: do not start workers, dispatch through another backend, or bypass the Core policy checks.
- `aihead core ergo status --run-dir <run-dir>` is read-only inspection. It verifies the recorded parent terminal before showing attempts; status output is not approval, worker completion, or a Reviewer verdict.
- Keep Core run state and artifacts in the assigned run directory. Route decisions, blockers, and completion through the verified direct parent channel (`$HC_TERMINAL_ID`); never guess a terminal identity, retry an ambiguous spawn/send blindly, or report completion from an artifact alone.
- Clean up only terminals owned by the current run (`aihead core ergo cleanup`); never sweep unrelated Core terminals or persist config/permission-bypass flags.

Core support is capability-gated. If the installed CLI lacks a required Core operation or preflight says the coordinator controls are incomplete, stop and report the exact blocker to the direct parent. Never substitute legacy Herdr or native execution to keep the pipeline moving.
