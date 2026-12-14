# AiHead Orchestrator

Autonomous, multi-harness orchestration for Herdr workspaces, with a native Herdr App mod (`aihead-cockpit`) and an optional browser cockpit.

![AiHead Web Cockpit preview](docs/cockpit-preview.svg)

## What's included

- AiHead's routing and orchestration CLI.
- Five skills: `/aihead`, `/ergo`, `/council`, `/orchestration`, and `/herdr-master`.
- The `persona-human-architect` reviewer.
- A native Herdr App mod (`herdr-app/mods/aihead-cockpit/`) docking a live right-side panel (`AiHead Cockpit`, 320px) for active space tabs, reported agents, labeled AiHead terminals, and live child terminals.
- An optional, zero-extra-dependency Herdr Core Web Cockpit for terminals, inbox, plans, skills, settings, and persona.

## Install as a Herdr App Mod (herdr-mod)

To install the native `aihead-cockpit` panel mod in `herdr-app`:

1. Clone the repository (or use an existing checkout):
   ```bash
   git clone https://github.com/pank85/AiHead-Orchestrator.git && cd AiHead-Orchestrator
   ```
2. Copy `herdr-app/mods/aihead-cockpit/` (`mod.json` and `main.js`) into your Herdr App mods directory:
   ```bash
   mkdir -p ~/.config/herdr-app/mods/aihead-cockpit
   cp herdr-app/mods/aihead-cockpit/mod.json herdr-app/mods/aihead-cockpit/main.js ~/.config/herdr-app/mods/aihead-cockpit/
   ```
3. Verify the mod with Herdr App:
   ```bash
   herdr-app check
   ```

The full AiHead-Orchestrator CLI (`aihead`) and optional Herdr Core Web Cockpit (`aihead cockpit`) can be installed alongside this mod using the sections below.

## Quick install

1. Clone the repository: `git clone https://github.com/pank85/AiHead-Orchestrator.git && cd AiHead-Orchestrator`.
2. Install the package and skills: `uv venv && uv pip install -e . && aihead install`.
3. Configure your harnesses and models: `aihead --setup`.

## Optional Web Cockpit

With Herdr Core running on the same host, start locally with `aihead cockpit`. For a permanent HTTPS service, run `aihead cockpit auth setup-totp` in a private terminal and add the secret to Bitwarden Authenticator; then follow the service and reverse proxy instructions in the [Web Cockpit guide](docs/web-cockpit.md). Never share the secret or codes.

For assisted setup on a Linux host, see the [AI install prompt](docs/web-cockpit-install-prompt.md).
