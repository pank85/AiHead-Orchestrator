# Architecture

AiHead Orchestrator is built around a **Core-only** runtime: every terminal, agent session, and remote host is managed through **Herdr Core (`hc`)**. Cockpit sits on top as a thin, self-hosted control plane that serves the Web/PWA UI, Desktop UI, REST API, and MCP endpoint.

```text
+-------------------------------------------------------------------+
|                     Clients (No Cloud Relay)                      |
|   Windows Desktop App (Tauri)  |  Web UI / Mobile PWA  |   CLI    |
+-------------------------------+-----------------------------------+
                                | HTTP / WebSocket (paired / TOTP / bearer)
                                v
+-------------------------------------------------------------------+
|                   AiHead Cockpit (Python server)                  |
|                                                                   |
|  REST API  |  MCP (/mcp, JSON-RPC 2.0)  |  Static UI & PWA        |
|  Skills Store  |  Tasks / Git Checkpoints  |  Crons / Experts     |
|  EffectQueue (per-terminal FIFO + priority bypass, effects.json)  |
+-------------------------------+-----------------------------------+
                                | hc socket / SSH
                                v
+-------------------------------------------------------------------+
|                        Herdr Core (hc)                            |
|   Local host  |  WSL2  |  Remote SSH hosts (signed-in CLIs)       |
|   Claude · Codex · OpenCode · Kilo · Hermes · Agy · Pi · Gemini   |
+-------------------------------------------------------------------+
```

## Components

### Herdr Core (`hc`)

`hc` owns the PTYs, live terminal streams, and host-side coding agent processes. AiHead Orchestrator does **not** run a legacy TUI backend—`--backend` is always `core`. Cockpit connects to the local `hc` socket (or WSL2 / remote SSH hosts configured in **Manage Connections**) and reads/writes state strictly through `hc`.

### Cockpit Server (`src/herdr_master/cockpit/`)

Cockpit provides:

- **UI & REST API (`server.py`)** — serves the web/PWA interface and `/api/*` endpoints for terminals, tasks, git diffs/checkpoints, skills, experts, crons, inbox, and vault.
- **Core Bridge (`core_bridge.py`)** — translates Cockpit actions into `hc` commands.
- **MCP Server (`mcp.py`)** — pure-stdlib Streamable HTTP JSON-RPC 2.0 server (`MCP_PROTOCOL_VERSION = "2025-03-26"`) exposing centralized skills and experts to coding harnesses (`claude`, `codex`, `opencode`, `kilo`, `hermes`, `agy`, `pi`).
- **Centralized Skills Store (`skills_store.py`)** — manages third-party skills under `<state_dir>/skills/` alongside built-in canonical skills.
- **Git Checkpoints (`git_checkpoints.py`)** — creates lightweight snapshot refs under `refs/aihead/checkpoints/` using `git stash create` without altering the active branch.

### Durable Effect Queue (`effect_queue.py`)

Outbound `hc` actions pass through `EffectQueue`:

- **Per-terminal FIFO ordering** — normal actions (`send`, `keys`, `label`, `keep`, `put`, `launch`, `sync`, etc.) run sequentially per terminal so commands never race.
- **Priority bypass lane** — `kill`, `stop`, `interrupt`, and `remove` bypass the per-terminal lock so a hung provider or SSH call never blocks teardown.
- **Timeout guard** — calls are wrapped in `asyncio.wait_for` (default 30s) so stuck calls fail cleanly.
- **Crash recovery** — state is atomically persisted to `<state_dir>/effects.json` with a lockfile (`effects.json.lock`). Any `pending` or `running` entries left behind on restart are retired automatically.

### Ergo Multi-Harness Flow

When `/ergo` runs a complex task, work follows a structured pipeline with isolated git worktrees:

1. **Scout** — fast, low-cost model gathers codebase context.
2. **Architect** — designs the implementation plan and assigns each task slice to the best harness/model.
3. **Approval Gate** — AiHead (or the user in **Plans**) reviews and approves before code is written.
4. **Parallel Coders** — each coder runs in an isolated git worktree/branch so edits do not collide.
5. **Blind Reviewer** — an independent harness/model reviews the combined diff and sends targeted fixes back if needed.
6. **Squash-Merge Landing** — verified work lands back onto the target branch as a clean squash commit.

See [Autonomous AiHead & Workflows](autonomous-aihead.md) and [Ergo](../skills/ergo/README.md) for the full protocol.
