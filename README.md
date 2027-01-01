# AiHead Orchestrator

**Tired of reinstalling skills and MCPs on every harness? Be harness-free.**
Switch harnesses—and all your **skills**, **experts**, and **MCPs** are already there.

**A Web & Desktop Cockpit for [Herdr Core (`hc`)](https://herdr.dev) that runs autonomous, multi-agent coding teams across 8 harnesses.**

[![GitHub Repo](https://img.shields.io/badge/GitHub-pank85%2FAiHead--Orchestrator-181717?style=flat&logo=github)](https://github.com/pank85/AiHead-Orchestrator)
[![Docker Hub](https://img.shields.io/badge/Docker%20Hub-pank85%2Faihead--cockpit-2496ED?style=flat&logo=docker&logoColor=white)](https://hub.docker.com/r/pank85/aihead-cockpit)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/python-3.10+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)

[![Herdr: v0.9.5+](https://img.shields.io/badge/herdr-v0.9.5+-8A2BE2.svg)](https://herdr.dev)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)

AiHead Orchestrator brings together one harness-agnostic hub and autonomous multi-agent workflows:

1. **Be Harness-Free with One Cockpit** — connect your coding harnesses (Antigravity, Pi, Claude Code, OpenCode, Hermes, Codex, Gemini, and Kilo) to [Herdr Core (`hc`)](https://herdr.dev) and supervise them from a Windows desktop app, Docker web server, or mobile PWA. Wire each harness once to Cockpit's MCP server (or use the REST/CLI fallback) and your centralized **Skills**, **Experts**, **Tasks**, **Crons**, **Inbox**, and **Vault** travel with you across every harness and device—local, WSL2, or remote over SSH. (A [standalone CLI](docs/cli-and-config.md) is also included.)
2. **Autonomous Multi-Agent Teams** — don't stay locked to one AI CLI or one model. Run structured workflows that pick the best harness and model for each job:
   - **`/aihead`** — your autonomous AI tech lead. Give it a task and it handles the rest: picks the best skill for the job (`/ergo`, `/council`, `/orchestration`, or direct delegation), consults your **Persona** for architectural decisions, brings in saved **Experts**, delegates execution to background workers, reviews the result, and merges and pushes when approved—keeping your main chat free.
   - **`/ergo`** — multi-harness orchestration for completing complex tasks: pick the strongest harness and model for each role (Scout, Architect, parallel Coders, blind Reviewer) rather than staying inside one tool.
   - **`/council`** — ask a multi-model council to debate and design a solution for hard or ambiguous problems before anyone writes code.
   - **`/orchestration`** — the same structured Scout → Architect → Coders → Reviewer pipeline as `/ergo`, running inside a single harness with smart per-role model picks via its own subagents.
   - **`/expertcreator`** — save any successful workflow or specialist role as a reusable [Cockpit Expert](docs/experts.md).

[What's New](#whats-new-v0722v0725) · [How It Works](#how-it-works--real-example) · [Windows Desktop App](#windows-desktop-app-easy-install--single-pc) · [Install with Docker](#install-with-docker) · [Run your first task](#run-your-first-task) · [Documentation](#documentation)

## What's New (v0.7.22–v0.7.25)

- **Centralized Multi-Agent & Third-Party Skills** — keep one central skill library in Cockpit served to every connected harness via MCP (`skills_list` / `skills_read`) with `references/` progressive disclosure and REST/CLI fallback. Import skills inline, from local folders, Git repositories, or zip/tar archives with commit and SHA-256 pinning, sync across devices, and optionally push to host harnesses. See [Centralized Skills](docs/centralized-skills.md).
- **Redesigned New Terminal Launcher** — cleaner spawn dialog with an **Advanced** `<details>` section, **Refresh models** straight from each harness, and a **Show all** toggle to switch between all discovered models and your TOML allowlist.
- **2-Pane Browse Folders Modal** — faster project selection with a roots / favorites / recent rail, clickable breadcrumbs, and live directory filtering.
- **Redesigned Tasks / Jobs View** — scannable card list with expandable details, filter bar, inline git diff viewer, and optional lightweight checkpoint/rollback snapshots (`refs/aihead/checkpoints/*`).
- **Browser / PWA Notifications for Inbox** — get alerted when an agent is waiting on an approval or question in Inbox without keeping the tab focused.
- **Durable Per-Terminal Effect Queue** — outbound `hc` actions run FIFO per terminal and persist in `effects.json`, while **Kill / Stop / Interrupt / Remove** bypass the queue immediately so a stuck call never blocks teardown.

## How It Works — Real Example

You tell **AiHead**: *"Do this super difficult task."* AiHead delegates through **Ergo**:

1. **Scout *(fast & cheap)*** — e.g. **DeepSeek** on the **Pi** harness scans the codebase and gathers what's needed.
2. **Architect** — e.g. **Claude Code** with **Opus** reads that context, writes the plan, and picks the best harness & model for each task (simple DTO changes → **Haiku** / **Luna**, fast easy tasks → **Grok**, complex tasks → **Agy** with **Neon**).
3. **Review Gate** — The plan returns to **AiHead**, which reviews it with the help of the **Architect Persona**, requests corrections or approves, and kicks off parallel work.
4. **Reviewer** — e.g. **Codex** with **Sol** reviews the finished changes and sends targeted fixes back to the coders until everything passes.

## Windows Desktop App (Easy Install — Single PC)

The easiest way to run AiHead Cockpit on a single Windows PC — no Docker required.

**Quick install or update (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/pank85/AiHead-Orchestrator/main/desktop/install.ps1 | iex
```

Or install manually:

1. Download **`AiHead.Cockpit_*_x64-setup.exe`** (or `.msi`) from [GitHub Releases](https://github.com/pank85/AiHead-Orchestrator/releases/latest) and run the installer.
   - *SmartScreen note:* While the installer is unsigned, click **More info → Run anyway** if Windows Defender SmartScreen prompts you.
2. Launch **AiHead Cockpit**. Future releases arrive via signed in-app auto-updates (system tray → **Check for Updates**).
3. Use **Manage Connections** to connect to local Windows `hc`, **WSL2**, or remote Linux/macOS/Windows `hc` instances over **SSH**.

For architecture details or building from source, see [`desktop/README.md`](desktop/README.md).

## Install with Docker

Use Docker when you want to run a shared Web UI / Cockpit server accessible from many PCs and devices (for example, laptops, phones/PWA, or other machines on your local network or Tailscale) — it is not required for a single PC.

Docker runs one container, [pank85/aihead-cockpit](https://hub.docker.com/r/pank85/aihead-cockpit). Herdr Core and your signed-in coding agents run on the Linux host. The cockpit can control host sessions through the Core socket. Keep the default loopback binding for local use.

Run these commands in Bash with Git, Python 3 and Docker Compose installed. Check that `hc server status` reports a running server before continuing.

```bash
hc server status
```

```bash
git clone https://github.com/pank85/AiHead-Orchestrator.git
cd AiHead-Orchestrator

export AIHEAD_COCKPIT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
export AIHEAD_COCKPIT_PUBLIC_ORIGIN="http://127.0.0.1:7420"   # or https://cockpit.example.com
export UID GID="$(id -g)"
export HC_BIN="$(command -v hc)"
export HERDR_MASTER_TOML="$HOME/.herdr-master.toml"
# Ensure Docker mounts a file on first use.
test -e "$HERDR_MASTER_TOML" || touch "$HERDR_MASTER_TOML"

docker compose pull && docker compose up -d
docker compose exec aihead-cockpit aihead cockpit pair
```

Open **[http://127.0.0.1:7420](http://127.0.0.1:7420)** and enter the five-minute pairing code. Keep the same shell open for Compose commands. For persistent settings, Bitwarden TOTP or HTTPS, see the [Docker and authentication guide](docs/web-cockpit.md). To delegate setup, use the [install prompt](docs/web-cockpit-install-prompt.md).

## Run your first task

1. If **Terminals** warns about missing host skills, select **Go to skill installation**. You can also open **Skills → Host harnesses & skill sync** directly. Check the detected harnesses and select **Install / Sync Skills to Host** to install the five bundled skills.
2. In **Settings**, choose the models AiHead may use and enable **Automode**. Compose shares `~/.herdr-master.toml` with the host CLI.
3. Select **+ New**, choose your project, start an AiHead session and give it a goal. For example, “Find why the CSV importer drops the last row, fix it, and add a regression test.”
4. Follow the workers in **Fleet**. AiHead handles routine reversible work. Review requests that need your approval in **Plans**.

With the [CLI installed on the host](docs/cli-and-config.md), you can also start from your project directory.

```bash
aihead --automode --task "Find why the CSV importer drops the last row, fix it, and add a regression test."
```

## Documentation

Start at the **[Documentation Index](docs/README.md)**, or jump straight to a topic:

| Topic | Document |
| :--- | :--- |
| **Architecture** (Herdr Core, Cockpit, MCP, `EffectQueue`, Ergo flow) | [docs/architecture.md](docs/architecture.md) |
| **Centralized Skills** (canonical vs third-party, registry, import modes, MCP/CLI) | [docs/centralized-skills.md](docs/centralized-skills.md) |
| **Cockpit Guide** (Fleet, Launcher, Browse Folders, Tasks/Diff/Checkpoints, Inbox, Crons, Experts, Vault) | [docs/cockpit-guide.md](docs/cockpit-guide.md) |
| **Security Model** (auth, workspace allowlist, archive limits, hookless git clone, zero cloud relay) | [docs/security.md](docs/security.md) |
| **Web Cockpit & Docker Setup** (Docker Compose, `hc` host discovery, skill sync, TOTP/pairing, HTTPS) | [docs/web-cockpit.md](docs/web-cockpit.md) |
| **Cockpit Experts** (reusable Markdown specialists shared via `hc`, Export/Import, CLI) | [docs/experts.md](docs/experts.md) |
| **CLI, Local Install & `.herdr-master.toml` Reference** | [docs/cli-and-config.md](docs/cli-and-config.md) |
| **Supported Harnesses & Herdr Core Matrix** | [docs/harnesses-and-core.md](docs/harnesses-and-core.md) |
| **Autonomous AiHead & Workflows** | [docs/autonomous-aihead.md](docs/autonomous-aihead.md) |
| **Model Evaluation & Controlled Dispatch** | [docs/model-evaluation.md](docs/model-evaluation.md) |
| **Council & AiHead Guide** | [docs/council-aihead.md](docs/council-aihead.md) |
| **AI Install Prompts** (Docker or native systemd) | [docs/web-cockpit-install-prompt.md](docs/web-cockpit-install-prompt.md) |
| **Skill Guides** | [AiHead](skills/aihead/README.md) · [Orchestration](skills/orchestration/README.md) · [Ergo](skills/ergo/README.md) · [Council](skills/council/README.md) · [ExpertCreator](docs/skills/expertcreator.md) |

The Core backend supports Antigravity, Pi, Claude Code, OpenCode, Hermes, Codex, Gemini and Kilo in simulations. Live interactive verification remains pending (`route_verified=false`).

## License

Distributed under the **MIT License**. See [`LICENSE`](LICENSE) for details.
