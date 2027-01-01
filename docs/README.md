# Documentation

**Be harness-free.** AiHead Orchestrator runs autonomous multi-agent teams (`/aihead`, `/ergo`, `/council`, `/orchestration`) across 8 harnesses—with centralized **Skills**, **Experts**, **Tasks**, **Crons**, **Inbox**, and **Vault** ready after a one-time MCP wiring (or via REST/CLI fallback).

Start with the core guides below, or jump to a deep-dive reference.

## Core Guides

- **[Architecture](architecture.md)** — How Herdr Core (`hc`), Cockpit, MCP, the durable `EffectQueue`, and the Ergo worktree/squash-merge flow fit together.
- **[Centralized Skills](centralized-skills.md)** — Experts vs. Skills, canonical vs. third-party skills, registry layout, import modes with commit and SHA-256 pinning, progressive disclosure, and MCP/REST/CLI usage.
- **[Cockpit Guide](cockpit-guide.md)** — Day-to-day usage: Fleet, New Terminal Launcher, Browse Folders, Tasks / Diff / Checkpoints, Inbox & Notifications, Crons, Experts, and Vault.
- **[Security](security.md)** — Pairing, bearer, and TOTP auth; workspace allowlist on `/api/git/*`; bounded archive extraction; hookless git clones; symlink/path-traversal guards; and zero cloud relay.

## Setup & Operations

- **[Web Cockpit & Docker Setup](web-cockpit.md)** — Docker Compose, `hc` host discovery, skill sync, TOTP/pairing, and reverse-proxy HTTPS.
- **[AI Install Prompts](web-cockpit-install-prompt.md)** — Ready-to-paste prompts for Docker or native systemd installs.
- **[CLI, Local Install & `.herdr-master.toml` Reference](cli-and-config.md)** — Native `uv` install, TUI setup, full CLI and TOML configuration, and [verification commands](cli-and-config.md#testing--verification).
- **[Desktop App](../desktop/README.md)** — Windows desktop app architecture and build-from-source instructions.

## Agents, Models & Workflows

- **[Supported Harnesses & Herdr Core Matrix](harnesses-and-core.md)** — Harness capabilities, skill destinations, and Core matrix.
- **[Autonomous AiHead & Workflows](autonomous-aihead.md)** — Automode architecture, 2-stage triage, dynamic workers, modes, and invariants.
- **[Cockpit Experts](experts.md)** — Reusable Markdown specialists shared via `hc`, `New → Expert`, Export/Import, and CLI.
- **[Model Evaluation & Controlled Dispatch](model-evaluation.md)** — 6-dimension ratings, benchmarks, and approval-gated dispatch.
- **[Council & AiHead Guide](council-aihead.md)** — Deep dive on multi-model council deliberation and planning.

## Built-in Skill Guides

- **[AiHead](../skills/aihead/README.md)**
- **[Ergo](../skills/ergo/README.md)**
- **[Orchestration](../skills/orchestration/README.md)**
- **[Council](../skills/council/README.md)**
- **[ExpertCreator](skills/expertcreator.md)**
