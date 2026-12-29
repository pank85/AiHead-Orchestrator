use std::collections::VecDeque;
use std::env;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, Url, WindowEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_updater::UpdaterExt;

const SIDECAR_BASENAME: &str = "aihead-cockpit";
const STARTUP_TIMEOUT: Duration = Duration::from_secs(25);
const SHUTDOWN_GRACE: Duration = Duration::from_secs(2);
const STARTUP_UPDATE_DELAY: Duration = Duration::from_secs(4);
const MAX_STDERR_LINES: usize = 40;
const RELEASES_PAGE_URL: &str = "https://github.com/pank85/AiHead-Orchestrator/releases";

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

struct SidecarProcess {
    child: Child,
    // Keeping stdin open lets the sidecar exit cleanly when stdin reaches EOF.
    stdin: Option<ChildStdin>,
}

impl SidecarProcess {
    fn shutdown(mut self) {
        // Closing stdin signals clean shutdown to aihead_cockpit_sidecar.py.
        drop(self.stdin.take());

        let deadline = Instant::now() + SHUTDOWN_GRACE;
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) => thread::sleep(Duration::from_millis(40)),
                Err(_) => break,
            }
        }

        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct SidecarState {
    process: Mutex<Option<SidecarProcess>>,
    shutting_down: AtomicBool,
}

impl SidecarState {
    fn new() -> Self {
        Self {
            process: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
        }
    }

    fn set_process(&self, proc_handle: SidecarProcess) {
        if let Ok(mut guard) = self.process.lock() {
            if let Some(previous) = guard.replace(proc_handle) {
                previous.shutdown();
            }
        }
    }

    fn is_shutting_down(&self) -> bool {
        self.shutting_down.load(Ordering::SeqCst)
    }

    fn stop(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        let handle = self
            .process
            .lock()
            .ok()
            .and_then(|mut guard| guard.take());
        if let Some(proc_handle) = handle {
            proc_handle.shutdown();
        }
    }
}

fn generate_launch_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes)
        .map_err(|err| format!("Failed to generate per-launch token: {err}"))?;
    let mut token = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(&mut token, "{byte:02x}");
    }
    Ok(token)
}

fn sidecar_candidate_names() -> Vec<String> {
    if cfg!(windows) {
        vec![
            format!("{SIDECAR_BASENAME}.exe"),
            format!("{SIDECAR_BASENAME}-x86_64-pc-windows-msvc.exe"),
            format!("{SIDECAR_BASENAME}-aarch64-pc-windows-msvc.exe"),
        ]
    } else if cfg!(target_os = "macos") {
        vec![
            SIDECAR_BASENAME.to_string(),
            format!("{SIDECAR_BASENAME}-aarch64-apple-darwin"),
            format!("{SIDECAR_BASENAME}-x86_64-apple-darwin"),
        ]
    } else {
        vec![
            SIDECAR_BASENAME.to_string(),
            format!("{SIDECAR_BASENAME}-x86_64-unknown-linux-gnu"),
            format!("{SIDECAR_BASENAME}-aarch64-unknown-linux-gnu"),
        ]
    }
}

fn resolve_sidecar_path() -> Result<PathBuf, String> {
    if let Ok(override_path) = env::var("AIHEAD_COCKPIT_SIDECAR") {
        let trimmed = override_path.trim();
        if !trimmed.is_empty() {
            let candidate = PathBuf::from(trimmed);
            if candidate.is_file() {
                return Ok(candidate);
            }
            return Err(format!(
                "AIHEAD_COCKPIT_SIDECAR points to a missing file: {}",
                candidate.display()
            ));
        }
    }

    let mut search_dirs: Vec<PathBuf> = Vec::new();
    if let Ok(exe_path) = env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            search_dirs.push(exe_dir.to_path_buf());
            search_dirs.push(exe_dir.join("binaries"));
        }
    }
    if let Some(manifest_dir) = option_env!("CARGO_MANIFEST_DIR") {
        search_dirs.push(Path::new(manifest_dir).join("binaries"));
    }

    let names = sidecar_candidate_names();
    let mut checked: Vec<String> = Vec::new();
    for dir in search_dirs {
        for name in &names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Ok(candidate);
            }
            checked.push(candidate.display().to_string());
        }
    }

    Err(format!(
        "Bundled sidecar executable '{SIDECAR_BASENAME}' was not found. Checked:\n{}",
        checked.join("\n")
    ))
}

fn parse_ready_url(line: &str) -> Result<Url, String> {
    let raw = line
        .strip_prefix("READY ")
        .ok_or_else(|| format!("Unexpected sidecar line: {line}"))?
        .trim();
    let parsed =
        Url::parse(raw).map_err(|err| format!("Sidecar emitted invalid URL '{raw}': {err}"))?;
    if parsed.scheme() != "http" {
        return Err(format!(
            "Refusing non-http loopback URL from sidecar: '{}'",
            parsed.scheme()
        ));
    }
    let host = parsed.host_str().unwrap_or("");
    if !matches!(host, "127.0.0.1" | "localhost" | "::1" | "[::1]") {
        return Err(format!(
            "Refusing non-loopback host from sidecar: '{host}'"
        ));
    }
    if parsed.port().is_none() {
        return Err("Sidecar READY URL must include an explicit loopback port".to_string());
    }
    Ok(parsed)
}

fn build_authenticated_url(base: &Url, token: &str) -> Result<Url, String> {
    let mut target = base.clone();
    target.set_path("/");
    target.set_fragment(None);
    target.query_pairs_mut().clear().append_pair("token", token);
    Ok(target)
}

fn format_stderr_tail(stderr_buf: &Arc<Mutex<VecDeque<String>>>) -> String {
    stderr_buf
        .lock()
        .ok()
        .map(|lines| lines.iter().cloned().collect::<Vec<_>>().join("\n"))
        .unwrap_or_default()
}

fn show_splash_error(app: &AppHandle, title: &str, detail: &str) {
    eprintln!("[aihead-cockpit] {title}: {detail}");
    if let Some(window) = app.get_webview_window("main") {
        let title_json = serde_json::to_string(title).unwrap_or_else(|_| "\"Startup error\"".into());
        let detail_json = serde_json::to_string(detail).unwrap_or_else(|_| "\"\"".into());
        let script = format!(
            "if (typeof window.__aiheadShowError === 'function') {{ \
                window.__aiheadShowError({title_json}, {detail_json}); \
             }}"
        );
        let _ = window.eval(&script);
    }
}

fn focus_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn launch_sidecar_and_navigate(app: AppHandle) {
    let token = match generate_launch_token() {
        Ok(tok) => tok,
        Err(err) => {
            show_splash_error(&app, "Unable to initialize secure session", &err);
            return;
        }
    };

    let sidecar_path = match resolve_sidecar_path() {
        Ok(path) => path,
        Err(err) => {
            show_splash_error(&app, "Cockpit sidecar binary missing", &err);
            return;
        }
    };

    let mut command = Command::new(&sidecar_path);
    command
        .arg("--host")
        .arg("127.0.0.1")
        .arg("--port")
        .arg("0")
        .env("AIHEAD_COCKPIT_TOKEN", &token)
        // Windows app: crons are volatile (kept in memory only, discarded on close) because the
        // app has no stable state directory across launches; the Cockpit UI shows a non-persistent badge.
        .env("AIHEAD_COCKPIT_CRONS_VOLATILE", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(err) => {
            show_splash_error(
                &app,
                "Failed to start AiHead Cockpit sidecar",
                &format!("Executable: {}\nError: {err}", sidecar_path.display()),
            );
            return;
        }
    };

    let stdin = child.stdin.take();
    let stdout = match child.stdout.take() {
        Some(stream) => stream,
        None => {
            let _ = child.kill();
            let _ = child.wait();
            show_splash_error(
                &app,
                "Failed to attach to Cockpit sidecar",
                "Sidecar stdout pipe was not available.",
            );
            return;
        }
    };
    let stderr = child.stderr.take();

    app.state::<SidecarState>()
        .set_process(SidecarProcess { child, stdin });

    let stderr_tail: Arc<Mutex<VecDeque<String>>> = Arc::new(Mutex::new(VecDeque::new()));
    if let Some(stderr_stream) = stderr {
        let tail_clone = Arc::clone(&stderr_tail);
        thread::spawn(move || {
            let reader = BufReader::new(stderr_stream);
            for line in reader.lines().map_while(Result::ok) {
                eprintln!("[aihead-cockpit-sidecar] {line}");
                if let Ok(mut guard) = tail_clone.lock() {
                    if guard.len() >= MAX_STDERR_LINES {
                        guard.pop_front();
                    }
                    guard.push_back(line);
                }
            }
        });
    }

    let (ready_tx, ready_rx) = mpsc::channel::<Result<String, String>>();
    let app_for_stdout = app.clone();
    let tail_for_stdout = Arc::clone(&stderr_tail);
    thread::spawn(move || {
        let reader = BufReader::new(stdout);
        let mut sent_ready = false;
        for line in reader.lines().map_while(Result::ok) {
            if !sent_ready && line.starts_with("READY ") {
                sent_ready = true;
                let _ = ready_tx.send(Ok(line));
            }
        }
        if !sent_ready {
            let _ = ready_tx.send(Err(
                "Cockpit sidecar exited before reporting READY.".to_string(),
            ));
        } else if !app_for_stdout.state::<SidecarState>().is_shutting_down() {
            let detail = format_stderr_tail(&tail_for_stdout);
            eprintln!("[aihead-cockpit] Sidecar process exited unexpectedly.\n{detail}");
        }
    });

    let ready_line = match ready_rx.recv_timeout(STARTUP_TIMEOUT) {
        Ok(Ok(line)) => line,
        Ok(Err(reason)) => {
            app.state::<SidecarState>().stop();
            let tail = format_stderr_tail(&stderr_tail);
            let detail = if tail.is_empty() {
                reason
            } else {
                format!("{reason}\n\nSidecar output:\n{tail}")
            };
            show_splash_error(&app, "Cockpit sidecar exited early", &detail);
            return;
        }
        Err(mpsc::RecvTimeoutError::Timeout) => {
            app.state::<SidecarState>().stop();
            let tail = format_stderr_tail(&stderr_tail);
            let detail = if tail.is_empty() {
                format!(
                    "Timed out after {}s waiting for sidecar READY handshake.",
                    STARTUP_TIMEOUT.as_secs()
                )
            } else {
                format!(
                    "Timed out after {}s waiting for sidecar READY handshake.\n\nSidecar output:\n{tail}",
                    STARTUP_TIMEOUT.as_secs()
                )
            };
            show_splash_error(&app, "Cockpit sidecar timed out", &detail);
            return;
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            app.state::<SidecarState>().stop();
            let tail = format_stderr_tail(&stderr_tail);
            show_splash_error(
                &app,
                "Cockpit sidecar disconnected",
                if tail.is_empty() {
                    "Sidecar closed its output stream unexpectedly."
                } else {
                    &tail
                },
            );
            return;
        }
    };

    let base_url = match parse_ready_url(&ready_line) {
        Ok(url) => url,
        Err(err) => {
            app.state::<SidecarState>().stop();
            show_splash_error(&app, "Invalid sidecar endpoint", &err);
            return;
        }
    };

    let auth_url = match build_authenticated_url(&base_url, &token) {
        Ok(url) => url,
        Err(err) => {
            app.state::<SidecarState>().stop();
            show_splash_error(&app, "Failed to build Cockpit URL", &err);
            return;
        }
    };

    if let Some(window) = app.get_webview_window("main") {
        if let Err(err) = window.navigate(auth_url) {
            show_splash_error(
                &app,
                "Failed to load AiHead Cockpit",
                &format!("WebView navigation failed: {err}"),
            );
        }
    }
}

struct UpdaterState {
    configured: bool,
    checking: AtomicBool,
}

impl UpdaterState {
    fn new(configured: bool) -> Self {
        Self {
            configured,
            checking: AtomicBool::new(false),
        }
    }
}

struct CheckingGuard {
    app: AppHandle,
}

impl Drop for CheckingGuard {
    fn drop(&mut self) {
        self.app
            .state::<UpdaterState>()
            .checking
            .store(false, Ordering::SeqCst);
    }
}

fn is_valid_updater_pubkey(raw: &str) -> bool {
    let trimmed = raw.trim();
    if trimmed.len() < 32 {
        return false;
    }
    let upper = trimmed.to_ascii_uppercase();
    if trimmed.starts_with('<')
        || upper.starts_with("YOUR_")
        || upper.starts_with("REPLACE_")
        || upper.starts_with("PLACEHOLDER")
        || upper.starts_with("TODO")
    {
        return false;
    }
    true
}

fn configured_updater_pubkey(config: &tauri::Config) -> Option<String> {
    let pubkey = config
        .plugins
        .0
        .get("updater")?
        .get("pubkey")?
        .as_str()?
        .trim();
    if is_valid_updater_pubkey(pubkey) {
        Some(pubkey.to_string())
    } else {
        None
    }
}

async fn confirm_update_dialog(app: &AppHandle, version: &str) -> bool {
    let app_clone = app.clone();
    let prompt = format!("Version {version} is available. Update now?");
    tauri::async_runtime::spawn_blocking(move || {
        app_clone
            .dialog()
            .message(prompt)
            .title("AiHead Cockpit — Update Available")
            .kind(MessageDialogKind::Info)
            .buttons(MessageDialogButtons::OkCancelCustom(
                "Update now".to_string(),
                "Later".to_string(),
            ))
            .blocking_show()
    })
    .await
    .unwrap_or(false)
}

async fn check_and_apply_update(app: &AppHandle, interactive: bool) -> Result<(), String> {
    let updater = app
        .updater()
        .map_err(|err| format!("Updater initialization failed: {err}"))?;
    let maybe_update = updater
        .check()
        .await
        .map_err(|err| format!("Unable to reach update server: {err}"))?;

    let Some(update) = maybe_update else {
        if interactive {
            let current_version = app.package_info().version.to_string();
            app.dialog()
                .message(format!(
                    "You are running the latest version (v{current_version})."
                ))
                .title("AiHead Cockpit — Up to Date")
                .kind(MessageDialogKind::Info)
                .show(|_| {});
        }
        return Ok(());
    };

    let version = update.version.clone();
    if !confirm_update_dialog(app, &version).await {
        return Ok(());
    }

    // Download, verify the signature, and install the update package.
    let app_for_finish = app.clone();
    update
        .download_and_install(
            |_, _| {},
            move || {
                // Stop the bundled sidecar cleanly once download finishes so
                // the Windows installer can replace binaries/aihead-cockpit.exe
                // without file lock conflicts.
                app_for_finish.state::<SidecarState>().stop();
            },
        )
        .await
        .map_err(|err| format!("Failed to download or install v{version}: {err}"))?;

    app.state::<SidecarState>().stop();
    app.restart()
}

fn trigger_update_check(app: AppHandle, interactive: bool) {
    {
        let state = app.state::<UpdaterState>();
        if !state.configured {
            if interactive {
                app.dialog()
                    .message(format!(
                        "Automatic updates are not configured in this build.\n\n\
                         Download releases from:\n{RELEASES_PAGE_URL}"
                    ))
                    .title("AiHead Cockpit — Updates")
                    .kind(MessageDialogKind::Info)
                    .show(|_| {});
            }
            return;
        }

        if state
            .checking
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return;
        }
    }

    let guard_app = app.clone();
    tauri::async_runtime::spawn(async move {
        let _guard = CheckingGuard { app: guard_app };
        if let Err(err) = check_and_apply_update(&app, interactive).await {
            eprintln!("[aihead-cockpit] Update check failed: {err}");
            if interactive {
                app.dialog()
                    .message(format!("Could not check for updates:\n{err}"))
                    .title("AiHead Cockpit — Update Check Failed")
                    .kind(MessageDialogKind::Error)
                    .show(|_| {});
            }
        }
    });
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let open_item = MenuItem::with_id(app, "open", "Open AiHead Cockpit", true, None::<&str>)?;
    let update_item =
        MenuItem::with_id(app, "check_updates", "Check for Updates", true, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open_item, &update_item, &quit_item])?;

    let mut builder = TrayIconBuilder::new()
        .tooltip("AiHead Cockpit")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app_handle, event| match event.id.as_ref() {
            "open" => focus_main_window(app_handle),
            "check_updates" => trigger_update_check(app_handle.clone(), true),
            "quit" => {
                app_handle.state::<SidecarState>().stop();
                app_handle.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                focus_main_window(tray.app_handle());
            }
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }

    builder.build(app)?;
    Ok(())
}

#[derive(serde::Serialize)]
struct InstallHcResult {
    ok: bool,
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
}

fn hc_binary_names() -> &'static [&'static str] {
    if cfg!(windows) { &["hc.exe", "hc.cmd", "hc"] } else { &["hc"] }
}

fn find_local_hc() -> Option<PathBuf> {
    let mut dirs: Vec<PathBuf> = env::var_os("PATH")
        .map(|p| env::split_paths(&p).collect())
        .unwrap_or_default();
    if cfg!(windows) {
        for var in ["LOCALAPPDATA", "APPDATA", "USERPROFILE", "ProgramFiles", "ProgramData"] {
            if let Some(base) = env::var_os(var).map(PathBuf::from) {
                for sub in ["Herdr", "Herdr\\bin", "Programs\\Herdr", "Programs\\Herdr\\bin", "herdr", "herdr\\bin", "bin", ".herdr\\bin", ".local\\bin"] {
                    dirs.push(base.join(sub));
                }
            }
        }
    }
    dirs.iter()
        .flat_map(|d| hc_binary_names().iter().map(move |n| d.join(n)))
        .find(|c| c.is_file())
}

/// Returns the path to a local `hc` executable, or `None` when it is missing.
#[tauri::command]
fn check_local_hc() -> Option<String> {
    find_local_hc().map(|p| p.display().to_string())
}

#[tauri::command]
async fn install_local_hc() -> Result<InstallHcResult, String> {
    if !cfg!(windows) {
        return Err("Installing hc from the desktop app is only supported on Windows.".into());
    }
    tauri::async_runtime::spawn_blocking(|| {
        let mut cmd = Command::new("powershell");
        cmd.args(["-NoProfile", "-Command", "irm https://releases.herdr.dev/app/install.ps1 | iex"]);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        let out = cmd.output().map_err(|e| format!("Failed to run powershell: {e}"))?;
        Ok(InstallHcResult {
            ok: out.status.success(),
            exit_code: out.status.code(),
            stdout: String::from_utf8_lossy(&out.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&out.stderr).into_owned(),
        })
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn pick_local_folder() -> Result<Option<String>, String> {
    if !cfg!(windows) {
        return Err("Native folder picker is only supported on Windows".into());
    }
    tauri::async_runtime::spawn_blocking(|| {
        let script = r#"Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = 'Select a project folder'
$dlg.ShowNewFolderButton = $true
if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    [Console]::Out.Write($dlg.SelectedPath)
}"#;
        let mut cmd = Command::new("powershell");
        cmd.args(["-NoProfile", "-STA", "-Command", script]);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        let out = cmd
            .output()
            .map_err(|e| format!("Failed to open folder picker: {e}"))?;
        if !out.status.success() {
            let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
            return Err(if stderr.is_empty() {
                format!("Folder picker exited with status {}", out.status)
            } else {
                stderr
            });
        }
        let selected = String::from_utf8_lossy(&out.stdout).trim().to_string();
        if selected.is_empty() {
            Ok(None)
        } else {
            Ok(Some(selected))
        }
    })
    .await
    .map_err(|e| e.to_string())?
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(SidecarState::new())
        .invoke_handler(tauri::generate_handler![
            check_local_hc,
            install_local_hc,
            pick_local_folder
        ])
        .setup(|app| {
            let updater_configured = configured_updater_pubkey(app.config()).is_some();
            if updater_configured {
                app.handle()
                    .plugin(tauri_plugin_updater::Builder::new().build())?;
            }
            app.manage(UpdaterState::new(updater_configured));
            setup_tray(app)?;

            let sidecar_handle = app.handle().clone();
            thread::spawn(move || launch_sidecar_and_navigate(sidecar_handle));

            if updater_configured {
                let update_handle = app.handle().clone();
                thread::spawn(move || {
                    thread::sleep(STARTUP_UPDATE_DELAY);
                    if !update_handle.state::<SidecarState>().is_shutting_down() {
                        trigger_update_check(update_handle, false);
                    }
                });
            }
            Ok(())
        })
        .on_window_event(|window, event| match event {
            // Close (X button, Alt+F4) hides to the tray instead of exiting; the sidecar keeps running.
            // Tray Quit remains the only real exit path (it stops the sidecar and calls app.exit).
            WindowEvent::CloseRequested { api, .. } => {
                api.prevent_close();
                let _ = window.hide();
            }
            WindowEvent::Destroyed => {
                window.app_handle().state::<SidecarState>().stop();
            }
            _ => {}
        })
        .build(tauri::generate_context!())
        .expect("error while building AiHead Cockpit desktop shell");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            app_handle.state::<SidecarState>().stop();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generates_64_hex_char_launch_token() {
        let tok1 = generate_launch_token().expect("token 1");
        let tok2 = generate_launch_token().expect("token 2");
        assert_eq!(tok1.len(), 64);
        assert!(tok1.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(tok1, tok2);
    }

    #[test]
    fn parses_valid_loopback_ready_url() {
        let url = parse_ready_url("READY http://127.0.0.1:49152").expect("valid ready url");
        assert_eq!(url.scheme(), "http");
        assert_eq!(url.host_str(), Some("127.0.0.1"));
        assert_eq!(url.port(), Some(49152));
    }

    #[test]
    fn rejects_non_loopback_or_malformed_ready_url() {
        assert!(parse_ready_url("READY http://0.0.0.0:7420").is_err());
        assert!(parse_ready_url("READY http://example.com:7420").is_err());
        assert!(parse_ready_url("READY https://127.0.0.1:7420").is_err());
        assert!(parse_ready_url("READY http://127.0.0.1").is_err());
        assert!(parse_ready_url("NOTREADY http://127.0.0.1:7420").is_err());
    }

    #[test]
    fn builds_authenticated_query_url() {
        let base = parse_ready_url("READY http://127.0.0.1:54321").unwrap();
        let authed = build_authenticated_url(&base, "abc123").unwrap();
        assert_eq!(authed.as_str(), "http://127.0.0.1:54321/?token=abc123");
    }

    #[test]
    fn validates_updater_pubkey_configuration() {
        assert!(!is_valid_updater_pubkey(""));
        assert!(!is_valid_updater_pubkey("   "));
        assert!(!is_valid_updater_pubkey("short"));
        assert!(!is_valid_updater_pubkey("<PASTE_PUBLIC_KEY_HERE_LONG_STRING>"));
        assert!(!is_valid_updater_pubkey("YOUR_TAURI_SIGNING_PUBLIC_KEY_PLACEHOLDER"));
        assert!(!is_valid_updater_pubkey("REPLACE_WITH_TAURI_MINISIGN_PUBKEY"));
        assert!(is_valid_updater_pubkey(
            "dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWduIHB1YmxpYyBrZXk6IDEyMzQ1Njc4OTBBQkNERUY="
        ));
    }
}
