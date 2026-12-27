# AiHead Orchestrator

**AiHead coordinates coding agents autonomously. The Web Cockpit gives you a browser UI for [Herdr Core](https://herdr.dev).**

[![GitHub Repo](https://img.shields.io/badge/GitHub-pank85%2FAiHead--Orchestrator-181717?style=flat&logo=github)](https://github.com/pank85/AiHead-Orchestrator)
[![Docker Hub](https://img.shields.io/badge/Docker%20Hub-pank85%2Faihead--cockpit-2496ED?style=flat&logo=docker&logoColor=white)](https://hub.docker.com/r/pank85/aihead-cockpit)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/python-3.10+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)

[![Herdr: v0.9.5+](https://img.shields.io/badge/herdr-v0.9.5+-8A2BE2.svg)](https://herdr.dev)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)

Give AiHead an engineering goal. In **Automode**, it inspects the project in two read-only stages, selects a workflow and rated models, validates the choices, and delegates the work in the background. Your main chat stays available for decisions and new requests.

Use the **Web Cockpit** to follow parent and worker sessions in Fleet, compare live terminals in Split View, answer questions in Inbox, and review plans in Plans. You can also use the [standalone CLI](docs/cli-and-config.md).

[Windows Desktop App](#windows-desktop-app-easy-install--single-pc) · [Install with Docker](#install-with-docker) · [Run your first task](#run-your-first-task) · [Documentation index](#documentation-index)

## Windows Desktop App (Easy Install — Single PC)

The easiest way to run AiHead Cockpit on a single Windows PC — no Docker required.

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

## Documentation index

| Topic | Document |
| :--- | :--- |
| **Web Cockpit & Docker Setup** (Docker Compose, `hc` host discovery, skill sync, TOTP/pairing, Nginx/NPM HTTPS) | [docs/web-cockpit.md](docs/web-cockpit.md) |
| **AI Install Prompts** (ready-to-paste prompts for Docker or native systemd install) | [docs/web-cockpit-install-prompt.md](docs/web-cockpit-install-prompt.md) |
| **Autonomous AiHead & Workflows** (automode architecture, 2-stage triage, dynamic workers, modes, invariants) | [docs/autonomous-aihead.md](docs/autonomous-aihead.md) |
| **Model Evaluation & Controlled Dispatch** (6-dimension ratings, zero-auth benchmarks, manifest/approval dispatch) | [docs/model-evaluation.md](docs/model-evaluation.md) |
| **CLI, Local Install & `.herdr-master.toml` Reference** (native `uv` install, TUI setup, full CLI & TOML reference) | [docs/cli-and-config.md](docs/cli-and-config.md) |
| **Supported Harnesses & Herdr Core Matrix** (8 harnesses, skill destinations, Core capability matrix) | [docs/harnesses-and-core.md](docs/harnesses-and-core.md) |
| **Council & AiHead Guide** | [docs/council-aihead.md](docs/council-aihead.md) |
| **Tests and lint** | [Verification commands](docs/cli-and-config.md#testing--verification) |
| **Skill guides** | [AiHead](skills/aihead/README.md) · [Orchestration](skills/orchestration/README.md) · [Ergo](skills/ergo/README.md) · [Council](skills/council/README.md) |

The Core backend supports Antigravity, Pi, Claude Code, OpenCode, Hermes, Codex, Gemini and Kilo in simulations. Live interactive verification remains pending (`route_verified=false`).

## License

Distributed under the **MIT License**. See [`LICENSE`](LICENSE) for details.
