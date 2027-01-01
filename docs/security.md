# Security

AiHead Orchestrator is designed to be **self-hosted with zero cloud relay**: your code, prompts, terminal output, and credentials stay between your own devices and your `hc` hosts.

## Authentication & Access

- **Loopback by default** — Docker and local runs bind to `127.0.0.1:7420` unless you explicitly place them behind a reverse proxy or Tailscale.
- **Pairing codes** — first-time browser/device access uses a short-lived (5-minute) pairing code generated via `aihead cockpit pair`.
- **Bearer tokens** — API and MCP clients authenticate with explicit tokens (`AIHEAD_COCKPIT_TOKEN`, `AIHEAD_COCKPIT_MCP_TOKEN`).
- **Optional TOTP** — enable Bitwarden/authenticator TOTP for an extra layer when exposing Cockpit over HTTPS. See [Web Cockpit & Docker Setup](web-cockpit.md).

## Workspace Allowlist on `/api/git/*`

All `/api/git/*` endpoints (status, diff, checkpoint creation, listing, rollback) validate the target directory against the configured workspace allowlist and verify that it resolves to a real git repository root (`git rev-parse --show-toplevel`). Arbitrary paths outside allowed workspaces are rejected.

Checkpoint refs are strictly constrained to the `refs/aihead/checkpoints/` namespace and reject shell/ref metacharacters (`..`, `~`, `^`, `:`, `?`, `*`, `[`, `\`, whitespace, control characters). Base refs reject leading dashes and control characters.

## Centralized Skills Store Guards

Third-party skill imports in `skills_store.py` enforce several hard limits:

- **Skill name validation** — validated against strict safe-name rules (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`) with no traversal or control characters.
- **Canonical protection** — built-in canonical skills cannot be modified or deleted via the third-party store (`403 canonical_protected`).
- **Bounded archive extraction** — `.zip` and `.tar*` archives are capped at:
  - **5 MiB** per individual file
  - **20 MiB** total extracted size
  - **200** files maximum per skill
- **Allowlisted subdirectories only** — only `references`, `assets`, `templates`, `scripts`, `backends`, and `harnesses` are accepted.
- **Hookless git clones** — Git imports only allow `https://`, `http://`, `ssh://`, `git://`, and `git@` URLs, run with a 60-second timeout, and record the pinned commit SHA.
- **SHA-256 pinning** — archive and file imports record integrity hashes in `registry.json`.

## Symlink & Path-Traversal Guards

- MCP skill and expert reads validate names and relative paths so callers cannot escape the skill root via `..`, absolute paths, or symlinks.
- Windows directory junctions are detected and handled safely during skill uninstall so uninstalling never follows a junction into unrelated directories.
- Only AiHead-owned skill names (bundled canonical skills and legacy aliases like `herdr-master`) are eligible for automatic uninstall—third-party/user skills in local harness folders are left untouched.

## Zero Cloud Relay

- No telemetry or session data is sent to a vendor relay server.
- Remote host connections go directly from your Desktop app or Cockpit server to your own WSL2 or SSH `hc` instances.
- When you expose Cockpit to other devices, use a private network (LAN / Tailscale) or your own HTTPS reverse proxy.
