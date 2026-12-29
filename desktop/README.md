# AiHead Cockpit Windows Desktop App

A thin Tauri v2 (WebView2) Windows desktop shell that bundles the Python AiHead Cockpit server as a local loopback sidecar (`aihead-cockpit.exe`). No Docker or browser tab management is required.

## Install or Update (Windows)

Run the one-liner in PowerShell (downloads the latest x64 NSIS installer, verifies its SHA-256 checksum against `SHA256SUMS.txt`, installs silently, and launches the app):

```powershell
irm https://raw.githubusercontent.com/pank85/AiHead-Orchestrator/main/desktop/install.ps1 | iex
```

Or download **`AiHead.Cockpit_*_x64-setup.exe`** (or `.msi`) manually from [GitHub Releases](https://github.com/pank85/AiHead-Orchestrator/releases/latest).

## Architecture: Sidecar + Loopback Token Handshake

1. On startup, the Tauri Rust host (`desktop/src-tauri/src/lib.rs`) generates a fresh 256-bit CSPRNG token (`getrandom`) per launch.
2. The host displays a minimal splash screen (`desktop/frontend/index.html`) while spawning the bundled `aihead-cockpit.exe` sidecar with:
   - `--host 127.0.0.1 --port 0` (ephemeral loopback port)
   - `AIHEAD_COCKPIT_TOKEN=<token>` passed via environment variable (not CLI arguments)
   - Piped `stdin` and `stdout` (`CREATE_NO_WINDOW` on Windows)
3. Once `CockpitServer` is listening, `desktop/sidecar/aihead_cockpit_sidecar.py` flushes a single line to `stdout`:
   ```text
   READY http://127.0.0.1:<port>
   ```
4. The Tauri host validates that the URL is HTTP on loopback, then navigates the WebView2 window directly to `http://127.0.0.1:<port>/?token=<token>`. `CockpitServer` validates the token, sets the `HttpOnly; SameSite=Strict` `aihead_cockpit_session` cookie, and redirects (`302`) to `/`.
5. Selecting **Quit** from the system tray drops the sidecar's `stdin` pipe (triggering clean EOF shutdown) and terminates the process if it does not exit within the grace period. Closing the window does **not** exit: see [Close to tray](#close-to-tray) below.

## Connecting to Local & Remote `hc` Instances (No Docker Required)

The desktop app runs the Cockpit UI and server locally on Windows and connects to Herdr Core (`hc`) across any mix of hosts using the built-in **Connections** and **Machine Switcher** UI:

- **Local Windows `hc`**: Automatically detected on `PATH`, or placed beside `aihead-cockpit.exe` if bundled.
- **WSL2**: Add a **WSL** connection profile targeting your distribution (e.g. `Ubuntu`), which streams over `wsl.exe -d <distro> -- hc connect`.
- **Remote Linux / macOS / Windows via SSH**: Add an **SSH** connection profile (`user@host`), which streams over `ssh -T -- <host> hc connect` using your local OpenSSH keys/agent.
- **Custom transport**: Add a **Command** profile for Tailscale SSH, jump hosts, or custom wrappers.

No Docker daemon, port forwarding, or manual reverse proxy is needed.

## Building Locally on Windows

### Prerequisites

- **Python 3.10+** and **[uv](https://docs.astral.sh/uv/)**
- **Rust (stable MSVC toolchain)** and Visual Studio C++ Build Tools
- **WebView2 Runtime** (preinstalled on Windows 11 and modern Windows 10)
- **Tauri v2 CLI**: `cargo install tauri-cli --version "^2" --locked`

### 1. Build the Python sidecar

From the repository root (PowerShell):

```powershell
uv sync --extra dev
uv run --with pyinstaller pyinstaller --noconfirm --clean `
  --distpath desktop/sidecar/dist `
  --workpath desktop/sidecar/build `
  desktop/sidecar/aihead-cockpit.spec

Copy-Item -Force `
  desktop/sidecar/dist/aihead-cockpit.exe `
  desktop/src-tauri/binaries/aihead-cockpit-x86_64-pc-windows-msvc.exe
```

### 2. Required: bundle `hc.exe`

The Windows CI build (`.github/workflows/desktop-windows.yml`) **always bundles a local `hc.exe`** next to the sidecar and **fails if it cannot**. The binary URL comes from either:

- the `hc_binary_url` workflow-dispatch input, or
- the `HC_WINDOWS_BINARY_URL` repository variable (Settings → Secrets and variables → Actions → Variables).

If neither is set, the download fails, the payload is not a real Windows executable or zip archive, or no executable is found, the build stops with an error instead of silently shipping an installer without `hc.exe`. The URL may be either a **bare Windows x86_64 `hc.exe` / `herdr-core.exe` executable** (used as-is when the URL *path* ends with `.exe`; any `?query` or `#fragment` is ignored for this check) or a **zip containing `herdr-core.exe`** (URL path ends with `.zip`), which the workflow extracts automatically. Every download is validated before it is staged: the file must be non-empty, a zip must start with the `PK` archive header, and a bare executable must start with the `MZ` PE header — so an HTML error page or a truncated download is rejected rather than bundled as `hc.exe`. The recommended value is the pinned upstream Core release zip:

```text
https://releases.herdr.dev/core/0.1.23/herdr-core-windows-x86_64.zip
```

In both cases the executable is staged at:

```text
desktop/src-tauri/binaries/hc-x86_64-pc-windows-msvc.exe
```

For local builds, place the same file there manually and pass an inline config overlay:

```powershell
cargo tauri build --bundles nsis,msi --config '{"bundle":{"externalBin":["binaries/aihead-cockpit","binaries/hc"]}}'
```

At runtime, `aihead_cockpit_sidecar.py` automatically uses a sibling `hc.exe` next to `aihead-cockpit.exe` when `hc` is not on `PATH`. Upstream Herdr Core releases ship `herdr-core.exe` inside a zip (see `https://releases.herdr.dev/core/latest.json` → `targets.windows-x86_64.url`); extract `herdr-core.exe` and host or point the variable at the raw `.exe`.

### 3. Run or build the Windows installers

```powershell
cd desktop/src-tauri

# Local dev run (uses desktop/src-tauri/binaries/aihead-cockpit-x86_64-pc-windows-msvc.exe
# or set $env:AIHEAD_COCKPIT_SIDECAR to override the sidecar path)
cargo tauri dev

# Release NSIS (.exe) and MSI (.msi) installers
cargo tauri build --bundles nsis,msi
```

Installers are written to:

- `desktop/src-tauri/target/release/bundle/nsis/`
- `desktop/src-tauri/target/release/bundle/msi/`

## Close to tray

Closing the Cockpit window (**X**, Alt+F4) hides the window instead of exiting. The Tauri host and the bundled sidecar keep running, so live terminals, crons, and the scheduler are not interrupted; the app stays in the system tray. Double-click the tray icon or choose **Open AiHead Cockpit** to bring the window back. **Quit** in the tray menu is the only real exit: it stops the sidecar (stdin EOF, then a forced kill after the grace period) and terminates the process. The auto-updater is unaffected — `download_and_install` stops the sidecar explicitly and then calls `app.restart()`, which does not go through the window close path.

### Crons in the Windows app are non-persistent

The sidecar is spawned with `AIHEAD_COCKPIT_CRONS_VOLATILE=1`, so scheduled crons (the **Crons** pane) live only in memory and are discarded when the app quits. The Crons pane shows a **Non-persistent (Windows app)** badge while this mode is active. Running crons that you want to keep across restarts belong in a Docker or user-service Cockpit, where crons persist in the `cockpit-home` state directory.

## Signed Auto-Updater Setup (One-Time 2-Step Configuration)

The desktop shell ships with `tauri-plugin-updater` and a **Check for Updates** system tray menu item, plus a silent background check on startup. Until a signing keypair is configured, `plugins.updater.pubkey` is empty, `bundle.createUpdaterArtifacts` is `false`, the updater stays inactive at runtime, and CI continues to build and publish standard `.exe`/`.msi` installers cleanly.

To enable cryptographically signed auto-updates via GitHub Releases (`latest.json`):

### Step 1: Generate an Ed25519 signing keypair and commit the public key

Run either command locally (store the private key outside the repository — **never commit the private key**):

```bash
# With Tauri CLI installed via cargo:
cargo tauri signer generate -w ~/.tauri/aihead-cockpit.key

# Or via Node/npx:
npx @tauri-apps/cli signer generate -w ~/.tauri/aihead-cockpit.key
```

Copy the generated **public key** string (from `~/.tauri/aihead-cockpit.key.pub`) and paste it into `desktop/src-tauri/tauri.conf.json` under `plugins.updater.pubkey`:

```json
"plugins": {
  "updater": {
    "endpoints": [
      "https://github.com/pank85/AiHead-Orchestrator/releases/latest/download/latest.json"
    ],
    "pubkey": "<PASTE_CONTENTS_OF_aihead-cockpit.key.pub>",
    "windows": {
      "installMode": "passive"
    }
  }
}
```

### Step 2: Add the private key secret in GitHub repository settings

In GitHub (**Settings → Secrets and variables → Actions → New repository secret**):

1. Create `TAURI_SIGNING_PRIVATE_KEY` containing the full contents of `~/.tauri/aihead-cockpit.key`.
2. *(Optional)* If you set a passphrase when generating the key, create `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` with that passphrase (leave unset if the key has no passphrase).

On the next `v*` tag push (e.g. `v0.5.2`), `.github/workflows/desktop-windows.yml` will automatically enable `bundle.createUpdaterArtifacts: true`, sign the NSIS/MSI installers, generate `latest.json`, and upload `.sig` + `latest.json` alongside the installers and `SHA256SUMS.txt`.
