# AiHead Orchestrator

Autonomous, multi-harness orchestration for Herdr workspaces, with an optional browser cockpit.

![AiHead Web Cockpit preview](docs/cockpit-preview.svg)

## What's included

- AiHead's routing and orchestration CLI.
- Five skills: `/aihead`, `/ergo`, `/council`, `/orchestration`, and `/herdr-master`.
- The `persona-human-architect` reviewer.
- An optional, zero-extra-dependency Herdr Core Web Cockpit for terminals, inbox, plans, skills, settings, and persona.

## Quick install

1. Clone the repository: `git clone https://github.com/pank85/AiHead-Orchestrator.git && cd AiHead-Orchestrator`.
2. Install the package and skills: `uv venv && uv pip install -e . && aihead install`.
3. Configure your harnesses and models: `aihead --setup`.

## Optional Web Cockpit

With Herdr Core running on the same host, start locally with `aihead cockpit`. For a permanent HTTPS service, run `aihead cockpit auth setup-totp` in a private terminal and add the secret to Bitwarden Authenticator; then follow the service and reverse proxy instructions in the [Web Cockpit guide](docs/web-cockpit.md). Never share the secret or codes.

For assisted setup on a Linux host, see the [AI install prompt](docs/web-cockpit-install-prompt.md).
