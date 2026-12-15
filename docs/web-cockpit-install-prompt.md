# AI Install Prompt

The Web Cockpit is optional; AiHead-Orchestrator can be used without it. Paste the following into a coding agent on the target Linux host (for example Claude Code, Agy, Pi, Hermes, or Codex). Replace `<DOMAIN>` with the intended HTTPS hostname, or let the agent ask for it. Review commands and approvals before they run.

```text
Help me install the AiHead Web Cockpit on this Linux machine. Work carefully with existing files and services; explain what you find and ask before destructive changes or privileged writes. Do not commit anything.

1. Ask me for the HTTPS domain and checkout location if not supplied. Clone https://github.com/pank85/AiHead-Orchestrator.git if needed, or verify the existing checkout and its remote without overwriting local changes. From the checkout run `uv venv` and `uv pip install -e .`. Ensure ~/.local/bin is on PATH and link ~/.local/bin/aihead to the checkout's .venv/bin/aihead; inspect any existing file or link before replacing it.
2. Verify `hc` is installed and run `hc server status`. Help me resolve any Core issue rather than assuming it is running. Check user lingering and, with my approval if required, run `loginctl enable-linger "$USER"`.
3. Guide me through `aihead cockpit auth setup-totp` in a private interactive terminal, then adding its otpauth:// URI or Base32 secret to Bitwarden Authenticator. I must handle the secret myself. Do not capture, request, print in chat, log, commit, or save the URI, secret, or codes in a transcript. Do not proceed until I confirm setup is complete.
4. Install and start the user service, replacing <DOMAIN> with my exact hostname:
   `aihead cockpit service install --host 127.0.0.1 --port 7420 --public-origin https://<DOMAIN>`
   `systemctl --user daemon-reload && systemctl --user enable --now aihead-cockpit.service`
   `aihead cockpit service status`
   Ensure ~/.config/aihead-cockpit/env is private (chmod 600); do not display its contents.
5. Check whether the host uses Nginx or Docker Nginx Proxy Manager (NPM) before choosing a proxy setup. Generate a host Nginx configuration with `aihead cockpit nginx-config --server-name <DOMAIN> --port 7420` if appropriate; for Docker NPM, follow the Web Cockpit guide's bridge binding and security guidance. Review existing proxy configuration, DNS, and TLS certificates without changing them. Explain the proposed HTTPS, WebSocket upgrade, SSE buffering, Host, and forwarded-protocol settings. Ask my explicit confirmation before writing anything under /etc/nginx/sites-available/ or enabling a site. Once approved, validate with `sudo nginx -t` before requesting approval to reload Nginx. Never overwrite an existing site or obtain certificates without asking.
6. Smoke-test `http://127.0.0.1:7420/` on the host and `https://<DOMAIN>/` through the proxy, reporting status without exposing cookies or credentials. Verify an authenticated WebSocket upgrade using a browser or another safe client, without recording the device cookie; report any inability to perform this test honestly. Confirm SSE events are not buffered where practical. If a WebSocket receives 403, check the exact public origin and forwarded Host/Upgrade headers.

Finish with service status, verification results, any remaining manual steps, and the paths of changed configuration files. Never report secrets.
```

## Docker Install Prompt (`pank85/aihead-cockpit:latest`)

Use this prompt to deploy the Web Cockpit in Docker while keeping `herdr-core` (`hc`) and AI harnesses on the host:

```text
Help me deploy the AiHead Web Cockpit in Docker (`pank85/aihead-cockpit:latest`) on this Linux host. Do not commit or print any secrets.

1. Ask me for the target bind port (default 7420) and exact browser origin (`AIHEAD_COCKPIT_PUBLIC_ORIGIN`, e.g. `https://<DOMAIN>` or `http://<HOST_IP>:7420`).
2. Verify `hc server status` on the host and locate `/run/user/$(id -u)/herdr-core/default.sock` and the `hc` binary (e.g. `~/.local/bin/hc`).
3. Create a compose folder with `docker-compose.yml` (based on AiHead-Orchestrator's `docker-compose.yml`) and a `chmod 600` `.env` containing a generated strong `AIHEAD_COCKPIT_TOKEN` (>=16 chars), `UID`/`GID` matching my host user, and `AIHEAD_COCKPIT_PUBLIC_ORIGIN`. Mount `/run/user/$UID/herdr-core`, the `hc` binary (`:ro` for PTY LIVE), a persistent `/data/home` volume, and `~/.herdr-master.toml:/data/home/.herdr-master.toml` (if present on the host) so the Cockpit shares models, ratings, squad, and settings with the host CLI.
4. Run `docker compose pull && docker compose up -d`. Verify `/api/health` (`ok: true`) and `/api/host/capabilities` (host harnesses detected via `hc`) without echoing the token.
5. Guide me through first login inside the container using either:
   - `docker compose exec aihead-cockpit aihead cockpit auth setup-totp` (permanent Bitwarden/TOTP authenticator — I must handle the secret privately), or
   - `docker compose exec aihead-cockpit aihead cockpit pair` (5-minute one-time pairing code).
6. Remind me that I can click **Skills → Host harnesses & skill sync → Install / Sync Skills to Host** in the UI to install all bundled canonical skills directly onto the host via `hc`.
```

See the [Web Cockpit guide](web-cockpit.md) for authentication, proxy configuration, daily usage, and troubleshooting.
