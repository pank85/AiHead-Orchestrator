# Web Cockpit (Herdr Core)

The Web Cockpit is an optional browser interface for supervising AiHead and Herdr Core sessions. Its zero-dependency, pure-asyncio Python server serves vendored `xterm.js`; the `hc` Core bridge uses `PinnedCore`, `events.subscribe`, and PTY `hc attach` for live events and terminals. It also exposes the embedded `/aihead`, `/ergo`, `/council`, and `/orchestration` skills. Keep Herdr Core running on the same host as the cockpit.

> **Breaking change — Core-only backend:** The legacy non-Core Herdr TUI backend (`--backend herdr` / `--backend legacy`, workspace/tab/pane launchers) has been removed. All runtime launches target Herdr Core (`hc`).

## Install

From the repository checkout on Linux:

```bash
uv venv
uv pip install -e .
mkdir -p ~/.local/bin
ln -s "$(pwd)/.venv/bin/aihead" ~/.local/bin/aihead
hc server status
loginctl enable-linger "$USER"
```

Ensure `~/.local/bin` is on `PATH`. If the link already exists, inspect it before replacing it. Install and start Herdr Core separately if `hc server status` fails. Lingering allows your user service to remain running after logout; it may require administrator approval.

## Installing the Cockpit app

After signing in, use your browser's install or add-to-home-screen action. Installation and the service worker require a secure context: HTTPS for a public origin, or localhost/loopback for local development. Use the same configured public origin and reverse-proxy `/sw.js` and `/static/` to the Cockpit; the worker is scoped to `/`. Browser install support varies, including on iOS where Add to Home Screen is provided by Safari.

The fixed manifest and its three generic icon files are public so browsers can fetch installation metadata without credentials; all other Cockpit assets, including the worker and offline page, still require authentication. Host and origin protections remain in effect.

The app is network-dependent. Its worker stores only a generic offline page, never the authenticated app page, terminal output, API or authentication responses. A failed navigation to the root displays that page; requests are not queued or replayed. A reachable server's login or error response is always shown as received. Signing out still requires a network connection. To remove the offline page and worker, clear the site's storage or unregister its service worker in browser settings; uninstalling the app alone may not clear site data. Worker cache versions are isolated under `aihead-cockpit-offline-` and old versions of that cache are removed on activation.

## Authentication and devices

Set up a permanent authenticator before exposing the service:

1. Run `aihead cockpit auth setup-totp` in a private terminal. Treat its output as a password: do not paste it into chat, commit it, or put it in logs.
2. Add the displayed `otpauth://` URI or Base32 secret to an item in Bitwarden Authenticator. Keep a secure backup according to your organization's recovery policy.
3. Open the cockpit in a browser and enter the current six-digit code. Successful authentication gives that browser a 90-day device cookie with `HttpOnly` and `SameSite=Strict` attributes. Repeat on each browser you want to authorize.

Alternatively, run `aihead cockpit pair` on the host and enter the one-time pairing code in the browser. The code expires after five minutes. Review and revoke individual devices under **Settings → Devices**, or use `aihead cockpit devices` and `aihead cockpit revoke <id>`. Revoke lost or shared devices promptly.

The server defaults to loopback and fails closed on remote binds. Authentication includes replay protection and rate limiting; Host and Origin checks defend against CSRF and cross-site WebSocket hijacking. A strict CSP and `O_NOFOLLOW` file containment provide additional safeguards. Use HTTPS for remote access, protect the host account and authenticator secret, and restrict network access to trusted users.

## Quick local launch

Run `aihead cockpit` for a local session, with Herdr Core running on the same host.

## Run in Docker (with Host `hc` Discovery & Skill Sync)

The Web Cockpit can run inside Docker while `herdr-core` (`hc`) and your AI harnesses (`agy`, `pi`, `claude`, `codex`, `gemini`, `opencode`, `hermes`, `kilo`) stay on the host.

1. Set a strong token (>=16 characters) and start the container using the published Docker Hub image (`pank85/aihead-cockpit:latest`) or a local build via `docker-compose.yml`:

```bash
export AIHEAD_COCKPIT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
export UID GID="$(id -g)"
docker compose pull && docker compose up -d
# Or build locally:
# docker compose up -d --build
```

2. The container mounts:
   - `/run/user/$UID/herdr-core` — the host `herdr-core` Unix socket (works both on the same host and over an SSH-forwarded remote socket).
   - `~/.local/bin/hc:/usr/local/bin/hc:ro` *(optional)* — enables live `PTY LIVE` terminal attach via `hc attach` (without it, terminals still work in `SNAPSHOT FALLBACK` mode).
   - `cockpit-home:/data/home` — persists auth, paired devices, persona, inbox, and plans.
   - `~/.herdr-master.toml:/data/home/.herdr-master.toml` *(recommended)* — shares your host models, ratings, squad, and settings so the Cockpit UI and host `aihead` CLI stay in sync.
3. **Automatic host harness discovery via `hc`:** Because the Cockpit connects to the host's `hc`, it does not need harnesses installed inside the container. When launching AiHead, workflows, or workers (or via `GET /api/host/capabilities` and **Skills → Host harnesses & skill sync → Detect host harnesses**), it probes the connected `hc` host to discover installed harnesses and their host executable paths.
4. **Sync/install skills to the host via `hc`:** All canonical skills (`/aihead`, `/ergo`, `/council`, `/orchestration`) and their per-harness overlays are bundled inside the Docker image. Open **Skills → Host harnesses & skill sync** and click **Install / Sync Skills to Host** (or `POST /api/host/skills/install`) to extract and install the rendered skills directly into `$HOME` on the connected `hc` host—no SSH keys or extra host daemon required.

### Authentication & login inside Docker

A fresh Docker deployment starts with its own auth/state directory (`/data/home/.herdr-master/cockpit`), separate from any native host install:

- **One-time pairing code** (valid for 5 minutes):
  ```bash
  docker compose exec aihead-cockpit aihead cockpit pair
  ```
- **Permanent Bitwarden / TOTP authenticator:**
  ```bash
  docker compose exec aihead-cockpit aihead cockpit auth setup-totp
  ```
- **Token login:** Sign in using the `AIHEAD_COCKPIT_TOKEN` configured in your `.env` (never print or commit `.env`).
- **Migrate from an existing native install:** Copy `~/.herdr-master/cockpit` into the container's mounted `/data/home/.herdr-master/cockpit` directory to keep your existing TOTP secret and paired devices.
- **Host / Origin check:** Set `AIHEAD_COCKPIT_PUBLIC_ORIGIN` in `.env` to the exact URL you open in the browser (for example `http://172.16.0.50:7421` for direct LAN testing, or `https://cockpit.example.com` behind a reverse proxy). Requests with a mismatched `Host` header are rejected with `403 Forbidden`.

## Run as a user service

Replace the origin with your actual HTTPS origin (scheme and hostname, and port if non-default):

```bash
aihead cockpit service install --host 127.0.0.1 --port 7420 --public-origin https://cockpit.example.com
aihead cockpit service start
aihead cockpit service status
aihead cockpit service logs
# Also available:
aihead cockpit service stop
aihead cockpit service restart
```

The user unit is `~/.config/systemd/user/aihead-cockpit.service`; its environment file is `~/.config/aihead-cockpit/env`. Restrict the latter with `chmod 600 ~/.config/aihead-cockpit/env` and never commit or share it. The public origin must match the browser's external origin, even though the service listens on loopback.

## HTTPS reverse proxy

Generate a starting configuration and review it for your host:

```bash
aihead cockpit nginx-config --server-name cockpit.example.com --port 7420
```

For example, the following assumes valid certificates already exist. Put the `map` in Nginx's `http` context and the `server` block in an enabled site; replace the hostname and certificate paths. Do not copy it over an existing site without reviewing it.

```nginx
map $http_upgrade $cockpit_connection {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl;
    server_name cockpit.example.com;
    ssl_certificate /etc/letsencrypt/live/cockpit.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/cockpit.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:7420;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $cockpit_connection;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

`Upgrade` and `Connection` support terminal WebSockets; disabling buffering allows server-sent events (SSE) to arrive promptly. Check with `sudo nginx -t` before reloading Nginx. NetBird or Tailscale can limit access to a private network; use a DNS name and certificate trusted by clients, and set `--public-origin` to the exact URL they use. A VPN does not replace authentication.

For **Docker Nginx Proxy Manager (NPM)**, bind the cockpit to the Docker proxy bridge gateway IP, for example `172.19.0.1:7420`, and set `AIHEAD_COCKPIT_ALLOW_REMOTE=1` and a strong `AIHEAD_COCKPIT_TOKEN` in `~/.config/aihead-cockpit/env`. Restrict access to the listener and protect that environment file. In NPM, enable Websockets Support and SSL, and add `proxy_buffering off;` and `proxy_read_timeout 3600s;` to the advanced configuration. Set the public origin to the exact HTTPS URL used by browsers.

## Daily use

- **Terminals:** Fleet groups AiHead Sessions, parent → children, and standalone sessions. Resize or collapse the left sidebar; use **+** (**New terminal**) to open a shell or agent. Switch between Focus and Split views and use Quick Controls for common actions. Paste images with `Ctrl+V`; drag and drop files or images, or use **Attach**, to upload via `hc put` (the herdr-core limit is approximately 8 MB). Use `Ctrl+Shift+C` and `Ctrl+Shift+V` to copy and paste terminal text.
- **Inbox:** Review questions, blockers, and updates from AiHeads and workers. Reply inline, delete individual entries, or clear non-pending entries.
- **AgentChat:** Read completed responses from recognized local agent transcripts in chronological order, with the newest replies at the bottom. Filter by active session or use All for all active sessions. Each session shows its current Fleet status. The composer routes to the selected live session or to the unique AiHead (or standalone root) in All. Use the microphone or Alt+M to dictate a reply with the configured speech-to-text provider and auto-send preference. The unread count clears when the panel opens. Cockpit polls the connected Core host every 15 seconds, keeps the most recent 150 responses locally, and displays the full retained history for the selected filter in a scrollable feed. The reply composer stays visible while you scroll through messages. The feed follows new replies when you are at the bottom and preserves your position when reading older messages. Closed sessions disappear from the feed. Transcript matching uses session identifiers, titles, and unambiguous work directory and start time information. Sessions without a reliable transcript match can still receive replies while live. Tool calls, internal messages, and short acknowledgements are filtered heuristically.
- **Plans:** Switch among Plan, AiHead Summary & Decisions, Spec, and Original Prompt. Filter by Pending, Approved by AI, or Approved; approve, request revision, delete, or clear non-pending plans.
- **Crons:** Scheduled jobs (5-field cron schedules) that the Cockpit runs as new terminals on a host. **Prompt** crons launch an AiHead worker with the prompt; **Command** crons run a shell command line. Each row shows the schedule, kind, host, source (**AI** = created by an AiHead session through the crons skill, **User** = created in the pane), the last run status and relative time, and the run count. Toggle the switch to enable or disable a cron, **Run now** to fire it immediately (the notice names the opened session), **Edit** to change it, or **×** to delete it after confirmation. **New Cron** takes the same fields: name, schedule, kind, host, working folder, harness, model, effort, timeout, prompt or command line, and enabled. The scheduler ticks every 30 seconds; a fire missed while the Cockpit was closed is skipped and logged, not replayed. In the Windows desktop app crons are **non-persistent**: a **Non-persistent (Windows app)** badge marks the pane and crons are discarded when the app quits. In Docker or a user service, crons persist in the Cockpit state directory. AiHead sessions can create crons through the `crons` skill (`GET/POST /api/crons`, `GET/PATCH/DELETE /api/crons/{id}`, `POST /api/crons/{id}/run`).
- **Tasks:** Every job the Cockpit starts — sessions launched by AiHead, crons, Experts, or you — is listed newest first with a color-coded status (**Running** blue, **Done** green, **Failed** red, **Cancelled** gray), the objective (hover for the full text), origin, host, and relative created/updated times. While the task's session is still in the Fleet, **Open session** jumps to its terminal; otherwise the session shows as closed. Finished entries are pruned after seven days. The Crons and Tasks panes refresh every 15 seconds while open, together with the rest of the Cockpit.
- **Skills:** Open the embedded workflows and launch work using their defaults.

**New terminal** starts with no type selected. Choose **Shell** to open a plain shell; its only setting is **Working folder**. Choose **Agent** to optionally select a skill, harness, model, and effort. With **No skill**, the cockpit starts the harness interactively in the chosen folder. The default harness is the configured AiHead harness, but the launch does not start AiHead; the default model comes from the harness itself. Effort is available for skill-free launches when the harness supports a direct effort flag. Selecting a skill fills in its defaults and reveals its task and launch options. Only **AiHead** shows **Automode** and **Use Merge Requests**. The latter starts at the configured value (on by default); turning it off for a launch permits direct merging after review and authorization. The **Skills** page can still open the same dialog with a skill preselected. Use **Run a command** (`>_` beside **+**) for raw commands, templates, or **Keep after exit**.

In the terminal or skill launcher, choose **Browse** next to **Working folder**. Open a subfolder, go **Up to parent**, or switch to **Browse roots**. **Use this folder** fills the working-folder field without launching anything. You can still type a path or use the favorite and recent suggestions.

A native Cockpit browses its local filesystem within the configured default folder, favorites, and the Cockpit project root (`--project` / `AIHEAD_COCKPIT_PROJECT`). Recent folders do not grant native browse access. The picker lists only folders, skips symlinks in listings, hides dot-prefixed directories and sensitive system trees (`/dev`, `/etc`, `/proc`, `/run`, `/sys`), and shows at most 200 entries per listing. Typed paths are resolved before checking the browse boundary.

In Docker, **Browse roots** opens the Herdr Core host user's home directory (for example, `/home/pank`). The mounted `hc` binary reads `$HOME` and resolves and lists directories on the **Core host** via the connected socket; neither project directory mounts nor live terminals are required. You can browse visible subfolders even if they are not configured or recent. **Up to parent** stops at the host home directory. The picker rejects `..`, paths outside that home (including symlinks that resolve outside it), hidden/system paths, and container-only paths such as `/data/home` and `/app`. Listings omit symlink entries and show at most 200 directories. The API returns `403 folder_forbidden` for disallowed paths and `404 folder_unavailable` for missing or unreadable folders or an unavailable host connection.

Set `[projects].default_folder` and `[[projects.favorites]]` to absolute host paths or `~/` paths (expanded against the Core host home). These settings and recent terminal folders remain launcher shortcuts, not browse roots. The launcher leaves its working folder blank unless a host default is configured.
- **Settings:** Configure Automode, Routing Profile, Models & Ratings, Squad Preview, and eight-harness capabilities; inspect connected devices.
- **Persona:** Edit the `persona-human-architect` prompt and `decisions.md`. The shared CLI reads launch settings with `aihead persona config human-architect --json`; replace them with `aihead persona config human-architect --mode oneshot --model-source explicit --harness pi --model PROVIDER/ID --effort medium`, or clear launch settings with `--reset`. Run a review with `aihead persona run human-architect --task-file PATH --json` (use `--task TEXT` or `--task-file -` for stdin). For native routing, use `--prepare-native --parent-harness KIND --parent-model ID` with the actual parent context; the returned descriptor and composed task must be invoked by the calling harness. It does not launch an agent.

  To share persona settings between Docker and the host, bind the whole host `~/.herdr-master/persona` directory to the container's `$HOME/.herdr-master/persona`, not individual files: atomic replacement of launch metadata requires a directory mount. Both sides must have appropriate permissions. Routes are subject to model policy, installed binaries, harness capabilities, and actual parent context. Gemini one-shot is unavailable; routes are not live-verified merely because configuration resolves. Persona advice is not approval.

Use `Alt+1` through `Alt+6` to change sections, `/` for search, and `Escape` to dismiss the active overlay.

## Troubleshooting

- Check Core with `hc server status`, and the service with `aihead cockpit service status` or `journalctl --user -u aihead-cockpit`.
- If terminals open in SNAPSHOT FALLBACK instead of PTY LIVE under systemd, verify that `~/.local/bin` is in `PATH` in `~/.config/aihead-cockpit/env` so the service can find `hc`.
- If the service stops after logout, check `loginctl show-user "$USER" -p Linger` and enable lingering as above.
- For a WebSocket 403 behind a proxy, check that `--public-origin` exactly matches the browser origin and that Nginx forwards the expected `Host` and `Upgrade` headers. Validate the proxy config and reload it after changes.
- If login fails, check the host and authenticator clocks, use a fresh code, and allow time for any rate limit to expire. Do not share codes or secrets while seeking help.
