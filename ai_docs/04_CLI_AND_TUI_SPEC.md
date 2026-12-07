# CLI & Terminal User Interface (TUI) Specification

## 1. CLI Commands Specification (`aihead` / `herdm`)

The `aihead` command-line utility provides rapid, scriptable control over multi-agent orchestration, worktrees, and Herdr panes. (Legacy `herdm` and `herdr-master` executables remain supported as backwards-compatible entry points.)

Bare `aihead` and root `aihead --tui` find and attach to an existing AiHead, or launch the default AiHead in a new Herdr workspace if none exists. Root `--tui` does not open the cockpit described below; it is distinct from the `tui` subcommand.

```text
Usage: aihead [OPTIONS] COMMAND [ARGS]...

Universal multi-master, multi-worker cross-harness AI orchestrator built on Herdr.

Options:
  --session TEXT      Herdr persistent session name [default: default]
  --workspace TEXT    Target Herdr workspace ID or label
  --json              Output responses in structured JSON format
  -v, --verbose       Enable verbose debug logging
  --help              Show this message and exit

Commands:
  init                Initialize .herdr-master workspace configuration
  catalog             Inspect the model catalog, resolve squads, and validate routes/workers
  master              Manage master orchestrator sessions
  worker              Spawn and coordinate worker agent sessions (Planned / Unimplemented)
  pipeline            Run and monitor multi-role agent pipelines
  worktree            Inspect and manage isolated Git worktrees
  protocol            Inspect inter-harness mailbox messages and events (Planned / Unimplemented)
  status              Display current multi-agent topology and states
  tui                 Launch the interactive terminal management dashboard
```

---

### Command Details

#### `aihead init`
Initializes `.herdr-master/` in the current git repository, creates default `config.toml`, sets up mailbox directories, and verifies `develop` branch existence.

```bash
aihead init [--target-branch develop] [--session default]
```

#### `aihead master start`
Registers or launches a Master Orchestrator session in a designated pane or background process.

```bash
aihead master start \
  --kind agy \
  --model gemini-4-argon \
  --role root-orchestrator \
  [--task "Implement distributed caching"]
```

#### `aihead worker start` (Planned / Unimplemented)
*Note: The `worker` command group is planned/unimplemented in the current CLI release.*
Spawns an isolated worker in a new Herdr tab with an independent Git worktree.

```bash
aihead worker start <worker-name> \
  --kind <agy|pi|claude|opencode|codex> \
  --model <model-slug> \
  --effort <low|medium|high|max> \
  [--worktree-branch <branch-name>] \
  [--task "Task brief"] \
  [--auto-watch]
```

#### `aihead worker prompt` (Planned / Unimplemented)
*Note: The `worker` command group is planned/unimplemented in the current CLI release.*
Submits instructions or follow-ups to an active worker tab using bracketed-paste safe injection.

```bash
aihead worker prompt <worker-name> "Run unit tests and report failure logs" --wait
```

#### `aihead worker diff` (Planned / Unimplemented)
*Note: The `worker` command group is planned/unimplemented in the current CLI release.*
Displays the real-time git diff of the worker's worktree against `develop`.

```bash
aihead worker diff <worker-name> [--stat]
```

#### `aihead pipeline run`
Executes an end-to-end multi-role pipeline (such as Ergo) across heterogeneous harnesses.

```bash
# Placeholders only: resolve real bindings from `aihead catalog squad --json` first.
aihead pipeline run ergo \
  --intent "Migrate auth service to JWT tokens" \
  --scout <harness>:<model> \
  --architect <harness>:<model> \
  --workers <harness>:<model>,<harness>:<model> \
  --reviewer <harness>:<model> \
  --auto-approve=false
```

Do not copy model slugs from documentation into a launch: a documentation slug is illustrative and never pin authority.

#### `aihead catalog validate-route`
Validates a proposed route/plan (role bindings, efforts, tiers, floors, ceilings, pins) without launching anything. A valid route is not an approval and does not skip route preflight.

```bash
aihead catalog validate-route --from-json <PATH|-> [--project PATH] [--backend herdr|core] [--json]
```

#### `aihead catalog validate-worker`
Per-assignment worker preflight for native/skill launches against the approved frozen run policy. Input JSON requires `mode` (`herdr`|`native`|`core`), `kind`, `model`, `worker_mode`, the four strict difficulty facts, and an existing absolute `worktree`. Managed native preflight (`mode: native`) additionally requires absolute `manifest_path`, `approval_path`, and `task_id`: the approval must digest-bind the manifest and snapshot, the run policy must match the manifest and point at a complete frozen squad, and the live snapshot digest must still match the approval. `native_host` is required. Optional: `effort`, `pool`, `snapshot`, `approved_profile`, `policy_digest`, and `provenance_digest`. Public pin claims (`pin_source`, `workers_pinned`, `workers_override`, `pinned`) are rejected, and a public squad file or `trusted_snapshot` label is not approval.

The producer sequence is `aihead worker manifest validate --manifest <path>` (inspection, not approval) → external approval of the exact manifest and snapshot digests → `aihead worker approval create … --confirm-approved` (records the attestation; it does not authenticate the approver) → this preflight → launch. The approval binds the manifest, which binds the run-policy digest and the canonical frozen-content digest (pool rows with enabled state, policy evidence, separate model and effort provenance, and the selected agy mode); a matching digest is consistency, not proof of operator identity. Native preflight replays only that digest-bound content (`herdr_master.pipeline.squad.replay_trusted_frozen`); it never re-picks from live configuration. For agy the returned `descriptor` is the `invoke_subagent` subagent payload; a frozen `swarm` mode fails closed with `adapter_unverifiable` because the registered adapter cannot express `swarm(action='add')`.

On success it prints schema version 1 with `ok: true`, `approved: false`, `launched: false`, `interception: false`, a `binding`, a `descriptor`, `evidence_digest`, `decision`, `evidence`, and `remediation`; launch only the descriptor using `binding.model` and `binding.applied_effort`. `evidence_digest` is not an approval substitute. On failure it exits 1 with `code: message` on stderr. Codes include `approval_required` (missing artifact), `approval_mismatch`, `unverified_context` (incomplete or legacy squad), `pin_untrusted`, `policy_drift`, `not_in_worker_pool`, `not_allowed`, `effort_rejected`, `adapter_unverifiable`, `permission_bypass_refused`, `invalid_input`, and `invalid_path`; a mismatch means regenerate and reapprove, never substitute a model or relax a hard bound.

```bash
aihead catalog validate-worker --from-json - --json <<'JSON'
{"mode": "native", "native_host": "pi", "kind": "pi", "model": "<exact-id>", "effort": "<exact-effort>", "worker_mode": "balanced", "difficulty": {"long_horizon": false, "cross_module": false, "very_hard": false, "high_risk": false}, "worktree": "/absolute/existing/worktree", "manifest_path": "/absolute/manifest.json", "approval_path": "/absolute/approval.json", "task_id": "<approved-task-id>"}
JSON
```

A caller-supplied `pool` is accepted only when it equals the approved policy pool; omitting it does not authorize a caller pool. A model-list pin comes from a digest-bound `workers_override` on the CLI, or from `model_pins` only after approval. An effort pin is preserved only when the digest-bound override slug for that exact `kind:model` contains the effort and the task effort equals it; frozen worker bindings do not contain effort. Native scope uses the frozen native host and `agy_mode` with the native base allowlist and coder scope; a missing frozen `agy_mode` for agy fails closed. Provenance is the canonical payload of the verified label (never remapped to `authorized_run`), and a caller digest that does not match it is `policy_drift`. Herdr/Core preflight may accept a caller pool when no squad path exists, but that grants no pin.

#### `aihead status`
Outputs a clean visual or JSON snapshot of all active masters, workers, panes, worktrees, and watcher states.

---

## 2. Terminal UI (TUI) Design Specification

The TUI provides a visual command center inspired by Herdr's lean, high-density terminal layout, built with Python's [Textual](https://textual.textualize.io/) and [Rich](https://rich.readthedocs.io/).

### TUI Screen Layout Wireframe

```
+----------------------------------------------------------------------------------------------------+
| HERDR-MASTER v0.1.0  | Session: default | WS: ws-main | Target: develop [CLEAN] | Agents: 4 Active | 14:30 |
+----------------------------------------------------------------------------------------------------+
| [ New Master ]               [ New Ergo ]               [ Squad Settings ]                         |
| [ Open in Herdr [o] ]  Workspace: project-a (default) · 2 panes                                    |
| Open switches to Herdr; another-session/outside-Herdr attach replaces this cockpit. Run `aihead tui` |
| 2/2 sessions online · 3 workspaces · 4 agents · Click row to select; [o] to open                   |
| ▼ ● running [Master] project-a · default · 2 panes                                                 |
|   ├── ● running  Builder · Implement · w1:p1 · /projects/project-a                                 |
|   └── ○ idle     Reviewer · Review · w1:p2 · /projects/project-a                                  |
| ▶ ○ idle  project-b · default · 1 pane                                                             |
| ▶ ● running [Ergo] backend · ergo-backend · 1 pane                                                 |
|                                                                                                    |
+----------------------------------------------------------------------------------------------------+
| [n] New Master  [e] New Ergo  [s/c] Settings  [o] Open in Herdr  [q] Quit                          |
+----------------------------------------------------------------------------------------------------+
```

---

## 3. Visual Components & Styling

### 1. Header Bar (`HeaderBar`)
- Product branding (`HERDR-MASTER`) with accent color (cyan/magenta).
- Connected Herdr session name (`default`, etc.).
- Active workspace ID and label.
- Git integration target branch status (`develop [CLEAN]`).
- Active agent count and live system clock.

### 2. Quick Launch Bar (`QuickLaunchBar`)
- Single-row toolbar with keyboard/mouse launchers:
  - `[ New Master ]`: Opens the Launch Herdr Master dialog (`n`).
  - `[ New Ergo ]`: Opens the Squad Settings & Ergo Pipeline Launcher dialog (`e`).
  - `[ Squad Settings ]`: Configures project squad defaults (`s` or `c`).

### 3. Open in Herdr Strip & Boundary Help
- Visible button `#btn-open-herdr` labeled **Open in Herdr [o]**.
- Live selection summary showing the currently highlighted workspace or pane.
- Explicit handoff guidance: *Open switches to Herdr; another-session/outside-Herdr attach replaces this cockpit. Run `aihead tui` to return.*

### 4. Workspace Tree (`WorkspaceBrowser`)
Interactive full-width tree displaying live Herdr sessions, workspaces, and panes:
- Polled every 3 seconds across discovered UNIX sockets without blocking UI interaction.
- Status icons:
  - `● [green]` `running`: Active execution in progress.
  - `○ [dim]` `idle`: Turn settled / waiting for prompt.
  - `! [amber]` `blocked`: Waiting on external condition.
  - `✓ [blue]` `done`: Execution complete.
  - `? [dim]` `unknown`: Unrecognized status.
- Socket-scoped identity badges:
  - `[Master]`: Master coordinator detected in workspace.
  - `[Ergo]`: Ergo orchestrator detected in workspace.
  - Badges are identity indicators derived from snapshot evidence and live launch records, not an authoritative Protocol 22 role registry. Custom-named Masters launched elsewhere or surviving a cockpit restart may be unidentifiable, and absence of a badge does not prove absence.
- Selection behavior:
  - Clicking, arrowing, and Enter expand/collapse or select rows.
  - Selection alone never executes focus RPCs or leaves the cockpit.
  - Pressing `o` or clicking **Open in Herdr** focuses the exact workspace (preserving its active terminal) or exact leaf pane. Same-socket focus stays open; other-socket attach hands off cleanly.

### 5. Action Footer (`ActionFooter`)
- Main cockpit action hints:
  - `[n]`: New Master launcher modal.
  - `[e]`: New Ergo launcher modal.
  - `[s/c]`: Squad settings modal.
  - `[o]`: Open selected workspace/pane in Herdr.
  - `[q]`: Quit cockpit.
- Resize adaptation: automatically computes shorter hints at narrower widths (preserving Open and Quit visibility down to 40 columns).
