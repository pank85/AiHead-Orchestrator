"""CLI entry point for the browser cockpit."""

import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Optional

import typer

from herdr_master.cockpit.auth import CockpitAuthStore, render_nginx_config, render_systemd_unit
from herdr_master.cockpit.core_bridge import CockpitError
from herdr_master.cockpit.experts import (
    ExpertStore,
    slugify_expert_name,
    validate_slug,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer, validate_bind_config
from herdr_master.cockpit.vault import VaultStore

cockpit_app = typer.Typer(
    invoke_without_command=True, help="Start or manage the AiHead Web Cockpit."
)
auth_app = typer.Typer(help="Manage authenticator settings.")
service_app = typer.Typer(help="Manage the user service.")
vault_app = typer.Typer(help="Manage Cockpit secrets vault.")
memory_app = typer.Typer(help="Manage cross-harness Cockpit memory.")
cockpit_app.add_typer(auth_app, name="auth")
cockpit_app.add_typer(service_app, name="service")
cockpit_app.add_typer(vault_app, name="vault")
cockpit_app.add_typer(memory_app, name="memory")


def build_connect_command(
    *,
    via: str | None = None,
    ssh: str | None = None,
    wsl: str | None = None,
    session: str | None = None,
    socket: Path | None = None,
) -> tuple[str, ...] | None:
    """Build the ``hc connect`` command argv for ``--via``, ``--ssh``, or ``--wsl``."""
    selected = [
        name
        for name, val in (("--via", via), ("--ssh", ssh), ("--wsl", wsl))
        if val is not None
    ]
    if len(selected) > 1:
        raise ValueError(
            f"Specify at most one of --via, --ssh, or --wsl (got {', '.join(selected)})."
        )
    if not selected:
        return None
    if socket is not None:
        raise ValueError("--socket cannot be combined with --via, --ssh, or --wsl.")

    cleaned_session = session.strip() if isinstance(session, str) and session.strip() else None
    hc_args = ["hc", "connect", *(["--session", cleaned_session] if cleaned_session else [])]

    if ssh is not None:
        dest = ssh.strip()
        if not dest:
            raise ValueError("--ssh destination must be non-empty.")
        return ("ssh", "-T", "--", dest, *hc_args)

    if wsl is not None:
        distro = wsl.strip()
        if not distro:
            raise ValueError("--wsl distribution must be non-empty.")
        return ("wsl.exe", "-d", distro, "--", *hc_args)

    assert via is not None
    raw_via = via.strip()
    if not raw_via:
        raise ValueError("--via command must be non-empty.")
    try:
        tokens = shlex.split(raw_via)
    except ValueError as exc:
        raise ValueError(f"Invalid --via command: {exc}") from exc
    if not tokens:
        raise ValueError("--via command must be non-empty.")
    if (
        len(tokens) >= 2
        and Path(tokens[-2]).name.lower() in {"hc", "hc.exe"}
        and tokens[-1] == "connect"
    ):
        if cleaned_session and "--session" not in tokens:
            return (*tokens, "--session", cleaned_session)
        return tuple(tokens)
    remote_line = (
        f"hc connect --session {shlex.quote(cleaned_session)}"
        if cleaned_session
        else "hc connect"
    )
    return (*tokens, remote_line)


@cockpit_app.callback()
def cockpit_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", envvar="AIHEAD_COCKPIT_HOST"),
    port: int = typer.Option(7420, "--port", envvar="AIHEAD_COCKPIT_PORT"),
    project: Path = typer.Option(Path("."), "--project", envvar="AIHEAD_COCKPIT_PROJECT"),
    session: Optional[str] = typer.Option(None, "--session", envvar="AIHEAD_COCKPIT_SESSION"),
    socket: Optional[Path] = typer.Option(None, "--socket", envvar="AIHEAD_COCKPIT_SOCKET"),
    via: Optional[str] = typer.Option(
        None,
        "--via",
        envvar="AIHEAD_COCKPIT_VIA",
        help="Connect to Herdr Core via a custom transport command.",
    ),
    ssh: Optional[str] = typer.Option(
        None,
        "--ssh",
        envvar="AIHEAD_COCKPIT_SSH",
        help="Connect to Herdr Core on a remote host via SSH.",
    ),
    wsl: Optional[str] = typer.Option(
        None,
        "--wsl",
        envvar="AIHEAD_COCKPIT_WSL",
        help="Connect to Herdr Core inside a WSL distribution.",
    ),
    token: Optional[str] = typer.Option(None, "--token", envvar="AIHEAD_COCKPIT_TOKEN"),
    allow_remote: bool = typer.Option(
        False, "--allow-remote", envvar="AIHEAD_COCKPIT_ALLOW_REMOTE"
    ),
    no_open: bool = typer.Option(False, "--no-open", envvar="AIHEAD_COCKPIT_NO_OPEN"),
    auth_dir: Optional[Path] = typer.Option(None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"),
    behind_proxy: bool = typer.Option(
        False, "--behind-proxy", envvar="AIHEAD_COCKPIT_BEHIND_PROXY"
    ),
    public_origin: Optional[str] = typer.Option(
        None, "--public-origin", envvar="AIHEAD_COCKPIT_PUBLIC_ORIGIN"
    ),
):
    """Start the authenticated local web cockpit."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        connect_command = build_connect_command(
            via=via,
            ssh=ssh,
            wsl=wsl,
            session=session,
            socket=socket,
        )
        config = validate_bind_config(
            CockpitConfig(
                host=host,
                port=port,
                project_root=project.resolve(),
                socket_path=socket,
                session=session,
                token=token if token is not None else os.environ.get("AIHEAD_COCKPIT_TOKEN", ""),
                allow_remote=allow_remote,
                auth_dir=auth_dir,
                behind_proxy=behind_proxy,
                public_origin=public_origin,
                connect_command=connect_command,
            )
        )
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    async def serve():
        server = CockpitServer(config)
        await server.start()
        shown_host = f"[{host}]" if ":" in host else host
        url = f"http://{shown_host}:{server.port}/?token={config.token}"
        typer.echo(url)
        if not no_open:
            webbrowser.open(url)
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, done.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await done.wait()
        finally:
            await server.stop()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


@auth_app.command("setup-totp")
def setup_totp(
    account: str = typer.Option("AiHead", "--account"),
    auth_dir: Optional[Path] = typer.Option(None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"),
):
    result = CockpitAuthStore(auth_dir).setup_totp(account)
    typer.echo(f"Secret: {result['secret']}\nURI: {result['otpauth_uri']}")


@cockpit_app.command("pair")
def pair(
    label: str = typer.Option("", "--label"),
    auth_dir: Optional[Path] = typer.Option(None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"),
):
    result = CockpitAuthStore(auth_dir).create_pairing_code(label=label)
    typer.echo(f"Pairing code: {result['code']} (expires in 5 minutes)")


@cockpit_app.command("devices")
def devices(
    auth_dir: Optional[Path] = typer.Option(None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"),
):
    for device in CockpitAuthStore(auth_dir).list_devices():
        typer.echo(f"{device['id']}  {device['name']}  expires={device['expires_ms']}")


@cockpit_app.command("revoke")
def revoke(
    device_id: str,
    auth_dir: Optional[Path] = typer.Option(None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"),
):
    if not CockpitAuthStore(auth_dir).revoke_device(device_id):
        typer.echo("Device not found", err=True)
        raise typer.Exit(1)
    typer.echo(f"Revoked {device_id}")


@cockpit_app.command("nginx-config")
def nginx_config(
    server_name: str = typer.Option("cockpit.example.com", "--server-name"),
    port: int = typer.Option(7420, "--port"),
):
    typer.echo(render_nginx_config(server_name=server_name, upstream_port=port))


def _atomic_env(path: Path, content: str):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".env-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _require_linux_systemd(command: str) -> None:
    if not sys.platform.startswith("linux"):
        platform_name = (
            "macOS"
            if sys.platform == "darwin"
            else ("Windows" if sys.platform in {"win32", "cygwin"} else sys.platform)
        )
        typer.echo(
            f"'aihead cockpit service {command}' uses systemd user services and is only "
            f"supported on Linux (detected {platform_name}).",
            err=True,
        )
        raise typer.Exit(1)


@service_app.command("install")
def install_service(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(7420, "--port"),
    public_origin: Optional[str] = typer.Option(None, "--public-origin"),
    project: Path = typer.Option(Path("."), "--project"),
):
    _require_linux_systemd("install")
    env_file = Path.home() / ".config/aihead-cockpit/env"
    unit = Path.home() / ".config/systemd/user/aihead-cockpit.service"
    values = {
        "AIHEAD_COCKPIT_HOST": host,
        "AIHEAD_COCKPIT_PORT": str(port),
        "AIHEAD_COCKPIT_PROJECT": str(project.resolve()),
    }
    if public_origin:
        values["AIHEAD_COCKPIT_PUBLIC_ORIGIN"] = public_origin
    _atomic_env(env_file, "".join(f"{key}={json.dumps(value)}\n" for key, value in values.items()))
    unit.parent.mkdir(parents=True, exist_ok=True)
    executable = shutil.which("aihead") or "aihead"
    unit.write_text(
        render_systemd_unit(executable=executable, env_file=env_file, working_dir=project.resolve())
    )
    typer.echo(f"Installed {unit}")
    typer.echo("Run: systemctl --user daemon-reload")
    typer.echo("Run: systemctl --user enable --now aihead-cockpit.service")


def _systemctl(action: str):
    _require_linux_systemd(action)
    args = (
        ["journalctl", "--user", "-u", "aihead-cockpit.service", "-f"]
        if action == "logs"
        else ["systemctl", "--user", action, "aihead-cockpit.service"]
    )
    try:
        result = subprocess.run(args, check=False)
    except OSError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if result.returncode:
        raise typer.Exit(result.returncode)


@service_app.command("status")
def service_status():
    _systemctl("status")


@service_app.command("start")
def service_start():
    _systemctl("start")


@service_app.command("stop")
def service_stop():
    _systemctl("stop")


@service_app.command("restart")
def service_restart():
    _systemctl("restart")


@service_app.command("logs")
def service_logs():
    _systemctl("logs")


def _default_dropbox_dir(dropbox_dir: Optional[Path]) -> Path:
    return dropbox_dir.expanduser() if dropbox_dir is not None else (
        Path.home() / ".herdr-master" / "cockpit"
    )


def _format_fm_value(value: str) -> str:
    if any(ch in value for ch in (":", "#", "\n", "\r", '"', "'")) or value != value.strip():
        return json.dumps(value)
    return value


def _render_frontmatter(fields: dict[str, object], body: str) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if value is None or value == "":
            continue
        rendered = str(value) if isinstance(value, int) else _format_fm_value(str(value))
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    cleaned_body = body.lstrip("\r\n")
    if cleaned_body and not cleaned_body.endswith("\n"):
        cleaned_body += "\n"
    return "\n".join(lines) + "\n\n" + cleaned_body


def _write_dropbox_markdown(target_dir: Path, content: str, created_ms: int) -> Path:
    if target_dir.parent.is_symlink() or target_dir.is_symlink():
        raise ValueError("Refusing to write to a symlinked drop-box directory")
    target_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(target_dir, 0o700)
    target = target_dir / f"{created_ms}-{uuid.uuid4().hex[:8]}.md"
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".drop-")
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return target


@cockpit_app.command("inbox-post")
def inbox_post(
    kind: str = typer.Option("question", "--kind"),
    title: str = typer.Option(..., "--title"),
    body: Optional[str] = typer.Option(None, "--body"),
    body_file: Optional[Path] = typer.Option(None, "--body-file"),
    terminal: Optional[str] = typer.Option(None, "--terminal", envvar="HC_TERMINAL_ID"),
    name: str = typer.Option("", "--name"),
    role: str = typer.Option("aihead", "--role"),
    dropbox_dir: Optional[Path] = typer.Option(None, "--dropbox-dir"),
    option: Optional[list[str]] = typer.Option(None, "--option", "-o"),
    recommended: Optional[str] = typer.Option(None, "--recommended"),
):
    """Write a file-based Inbox drop-in item without requiring the Cockpit HTTP server."""
    if kind not in {"question", "update", "blocker"}:
        typer.echo("Invalid --kind (expected question, update, or blocker)", err=True)
        raise typer.Exit(1)
    if not title.strip():
        typer.echo("--title must be non-empty", err=True)
        raise typer.Exit(1)
    if role not in {"aihead", "worker"}:
        typer.echo("Invalid --role (expected aihead or worker)", err=True)
        raise typer.Exit(1)
    if (body is None) == (body_file is None):
        typer.echo("Provide exactly one of --body or --body-file", err=True)
        raise typer.Exit(1)
    if body_file is not None:
        if body_file.is_symlink() or not body_file.is_file():
            typer.echo(f"Body file not found: {body_file}", err=True)
            raise typer.Exit(1)
        body_text = body_file.read_text(encoding="utf-8")
    else:
        body_text = body or ""
    if not body_text.strip():
        typer.echo("Body must be non-empty", err=True)
        raise typer.Exit(1)
    if recommended and recommended not in (option or []):
        typer.echo("--recommended must match an --option", err=True)
        raise typer.Exit(1)
    created_ms = int(time.time() * 1000)
    content = _render_frontmatter(
        {
            "options": json.dumps(option) if option else "",
            "recommended": recommended or "",
            "kind": kind,
            "title": title.strip(),
            "status": "pending",
            "source_terminal": terminal or "",
            "source_name": name.strip(),
            "source_role": role,
            "created_ms": created_ms,
        },
        body_text,
    )
    try:
        path = _write_dropbox_markdown(
            _default_dropbox_dir(dropbox_dir) / "inbox", content, created_ms
        )
    except (OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(str(path))


@cockpit_app.command("plan-post")
def plan_post(
    title: str = typer.Option(..., "--title"),
    plan: Path = typer.Option(..., "--plan"),
    summary: Optional[Path] = typer.Option(None, "--summary"),
    spec: Optional[Path] = typer.Option(None, "--spec"),
    prompt: Optional[Path] = typer.Option(None, "--prompt"),
    summary_text: Optional[str] = typer.Option(None, "--summary-text"),
    spec_text: Optional[str] = typer.Option(None, "--spec-text"),
    prompt_text: Optional[str] = typer.Option(None, "--prompt-text"),
    status: str = typer.Option("pending", "--status"),
    terminal: Optional[str] = typer.Option(None, "--terminal", envvar="HC_TERMINAL_ID"),
    name: str = typer.Option("", "--name"),
    role: str = typer.Option("aihead", "--role"),
    persona: Optional[str] = typer.Option(None, "--persona", envvar="AIHEAD_PERSONA"),
    harness: Optional[str] = typer.Option(None, "--harness", envvar="AIHEAD_HARNESS"),
    model: Optional[str] = typer.Option(None, "--model", envvar="AIHEAD_MODEL"),
    effort: Optional[str] = typer.Option(None, "--effort", envvar="AIHEAD_EFFORT"),
    dropbox_dir: Optional[Path] = typer.Option(None, "--dropbox-dir"),
):
    """Write a file-based Plan drop-in item without requiring the Cockpit HTTP server."""
    valid_statuses = {"pending", "approved_by_ai", "approved", "changes_requested", "archived"}
    if status not in valid_statuses:
        choices = ", ".join(sorted(valid_statuses))
        typer.echo(f"Invalid --status (expected one of {choices})", err=True)
        raise typer.Exit(1)
    if not title.strip():
        typer.echo("--title must be non-empty", err=True)
        raise typer.Exit(1)
    if role not in {"aihead", "ergo", "council"}:
        typer.echo("Invalid --role (expected aihead, ergo, or council)", err=True)
        raise typer.Exit(1)
    if plan.is_symlink() or not plan.is_file():
        typer.echo(f"Plan file not found: {plan}", err=True)
        raise typer.Exit(1)
    plan_text = plan.read_text(encoding="utf-8")
    if not plan_text.strip():
        typer.echo("Plan file must be non-empty", err=True)
        raise typer.Exit(1)
    created_ms = int(time.time() * 1000)
    content = _render_frontmatter(
        {
            "title": title.strip(),
            "status": status,
            "source_terminal": (terminal or "").strip(),
            "source_name": name.strip(),
            "source_role": role,
            "persona": (persona or "").strip(),
            "harness": (harness or "").strip(),
            "model": (model or "").strip(),
            "effort": (effort or "").strip(),
            "summary_path": str(summary.expanduser().resolve()) if summary else "",
            "spec_path": str(spec.expanduser().resolve()) if spec else "",
            "prompt_path": str(prompt.expanduser().resolve()) if prompt else "",
            "summary": (summary_text or "").strip(),
            "spec": (spec_text or "").strip(),
            "prompt": (prompt_text or "").strip(),
            "created_ms": created_ms,
        },
        plan_text,
    )
    try:
        path = _write_dropbox_markdown(
            _default_dropbox_dir(dropbox_dir) / "plans", content, created_ms
        )
    except (OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(str(path))


class _CockpitClientError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _sanitize_token(message: str, token: str) -> str:
    if token and token in message:
        return message.replace(token, "[REDACTED]")
    return message


def _resolve_cockpit_http_config(experts_dir: Optional[Path]) -> tuple[str, str] | None:
    if experts_dir is not None:
        return None
    raw_url = os.environ.get("AIHEAD_COCKPIT_URL", "").strip()
    token = os.environ.get("AIHEAD_COCKPIT_TOKEN", "").strip()
    if not raw_url or not token:
        return None
    parsed = urllib.parse.urlsplit(raw_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "AIHEAD_COCKPIT_URL must be a valid http:// or https:// base URL "
            "without credentials or query parameters"
        )
    return raw_url.rstrip("/"), token


def _cockpit_http_json(
    base_url: str,
    token: str,
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    url = f"{base_url}{path}"
    if query:
        filtered = {k: v for k, v in query.items() if v is not None and v != ""}
        if filtered:
            url = f"{url}?{urllib.parse.urlencode(filtered)}"
    headers = {
        "X-Cockpit-Token": token,
        "Accept": "application/json",
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                raise _CockpitClientError(resp.status, "Unexpected non-object Cockpit API response")
            return parsed
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_raw = exc.read().decode("utf-8", errors="replace")
            err_json = json.loads(err_raw) if err_raw else {}
            if isinstance(err_json, dict):
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj["message"])
                elif isinstance(err_obj, str):
                    detail = err_obj
        except Exception:
            detail = ""
        message = detail or f"Cockpit API request failed with HTTP {exc.code}"
        raise _CockpitClientError(exc.code, _sanitize_token(message, token)) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise _CockpitClientError(0, _sanitize_token(str(exc), token)) from exc


def _parse_cli_tags(raw_tags: Optional[list[str]]) -> list[str]:
    if not raw_tags:
        return []
    parsed: list[str] = []
    for entry in raw_tags:
        for part in entry.split(","):
            cleaned = part.strip()
            if cleaned:
                parsed.append(cleaned)
    return parsed


@cockpit_app.command("expert-list")
def expert_list(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    tag: Optional[str] = typer.Option(None, "--tag", help="Filter by exact tag."),
    search: Optional[str] = typer.Option(
        None, "--search", "-q", help="Filter by substring across id, name, description, and tags."
    ),
    experts_dir: Optional[Path] = typer.Option(
        None, "--experts-dir", help="Override local Cockpit experts directory."
    ),
):
    """List saved Cockpit Experts."""
    try:
        http_cfg = _resolve_cockpit_http_config(experts_dir)
        if http_cfg is not None:
            base_url, token = http_cfg
            query: dict[str, str] = {}
            if search:
                query["q"] = search
            if tag:
                query["tag"] = tag
            payload = _cockpit_http_json(base_url, token, "GET", "/api/experts", query=query)
        else:
            experts = ExpertStore(experts_dir).list_experts(q=search, tag=tag)
            payload = {
                "experts": [item.to_dict(include_instructions=False) for item in experts]
            }
    except (_CockpitClientError, CockpitError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return

    items = payload.get("experts", [])
    if not items:
        typer.echo("No experts found.")
        return
    for item in items:
        defaults = [
            part
            for part in (item.get("harness"), item.get("model"), item.get("effort"))
            if part
        ]
        defaults_str = f" [{' / '.join(defaults)}]" if defaults else ""
        desc = f" — {item['description']}" if item.get("description") else ""
        typer.echo(f"{item['id']}  {item['name']}{defaults_str}{desc}")


@cockpit_app.command("cron-list")
def cron_list(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
):
    """List Cockpit crons (requires AIHEAD_COCKPIT_URL + AIHEAD_COCKPIT_TOKEN)."""
    try:
        http_cfg = _resolve_cockpit_http_config(None)
        if http_cfg is None:
            typer.echo("AIHEAD_COCKPIT_URL and AIHEAD_COCKPIT_TOKEN are not set.", err=True)
            raise typer.Exit(1)
        base_url, token = http_cfg
        payload = _cockpit_http_json(base_url, token, "GET", "/api/crons")
    except (_CockpitClientError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return
    if payload.get("volatile"):
        typer.echo("Volatile mode: crons are not persisted across restarts.")
    items = payload.get("crons", [])
    if not items:
        typer.echo("No crons.")
        return
    for item in items:
        state = "enabled" if item.get("enabled", True) else "disabled"
        runs = item.get("run_count") or 0
        last = item.get("last_status") or "not run"
        typer.echo(
            f"{item['id']}  [{state}]  {item['schedule']}  {item.get('kind')}  "
            f"{item['name']}  (on {item.get('on') or 'local'}, {runs} run(s), last: {last})"
        )


@cockpit_app.command("skill-list")
def skill_list(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
):
    """List Cockpit skills (requires AIHEAD_COCKPIT_URL + AIHEAD_COCKPIT_TOKEN)."""
    try:
        http_cfg = _resolve_cockpit_http_config(None)
        if http_cfg is None:
            typer.echo("AIHEAD_COCKPIT_URL and AIHEAD_COCKPIT_TOKEN are not set.", err=True)
            raise typer.Exit(1)
        base_url, token = http_cfg
        payload = _cockpit_http_json(base_url, token, "GET", "/api/skills")
    except (_CockpitClientError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return
    items = payload.get("skills", [])
    if not items:
        typer.echo("No skills found.")
        return
    for item in items:
        source = item.get("source") or "unknown"
        state = "enabled" if item.get("enabled", True) else "disabled"
        desc = f" — {item['description']}" if item.get("description") else ""
        typer.echo(f"{item['name']}  [{source}, {state}]{desc}")


@cockpit_app.command("skill-read")
def skill_read(
    name: str = typer.Argument(..., help="Skill name."),
    path: Optional[str] = typer.Option(
        None, "--path", help="Optional relative subpath inside the skill directory (e.g. references/guide.md)."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
):
    """Read a Cockpit skill or one of its reference files (requires AIHEAD_COCKPIT_URL + AIHEAD_COCKPIT_TOKEN)."""
    try:
        http_cfg = _resolve_cockpit_http_config(None)
        if http_cfg is None:
            typer.echo("AIHEAD_COCKPIT_URL and AIHEAD_COCKPIT_TOKEN are not set.", err=True)
            raise typer.Exit(1)
        base_url, token = http_cfg
        query: dict[str, str] = {}
        if path:
            query["path"] = path
        payload = _cockpit_http_json(
            base_url, token, "GET", f"/api/skills/{urllib.parse.quote(name, safe='')}", query=query or None
        )
    except (_CockpitClientError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return
    content = payload.get("content") if path else (payload.get("rendered") or payload.get("body") or "")
    typer.echo(content)


@cockpit_app.command("mcp-wire")
def mcp_wire(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
):
    """Wire installed harnesses to the Cockpit MCP endpoint (requires AIHEAD_COCKPIT_URL + AIHEAD_COCKPIT_TOKEN)."""
    try:
        http_cfg = _resolve_cockpit_http_config(None)
        if http_cfg is None:
            typer.echo("AIHEAD_COCKPIT_URL and AIHEAD_COCKPIT_TOKEN are not set.", err=True)
            raise typer.Exit(1)
        base_url, token = http_cfg
        payload = _cockpit_http_json(base_url, token, "POST", "/api/mcp/wire", payload={})
    except (_CockpitClientError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return
    wired = payload.get("wired") or []
    skipped = payload.get("skipped") or []
    errors = payload.get("errors") or []
    if payload.get("url"):
        typer.echo(f"MCP URL: {payload['url']}")
    if wired:
        typer.echo(f"Wired: {len(wired)}")
    if skipped:
        typer.echo(f"Skipped: {len(skipped)}")
    if errors:
        typer.echo(f"Errors: {len(errors)}", err=True)
        raise typer.Exit(1)


@cockpit_app.command("expert-show")
def expert_show(
    expert_id: str = typer.Argument(..., help="Expert slug id."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    experts_dir: Optional[Path] = typer.Option(
        None, "--experts-dir", help="Override local Cockpit experts directory."
    ),
):
    """Show full details and Markdown instructions for a Cockpit Expert."""
    try:
        slug = validate_slug(expert_id)
        http_cfg = _resolve_cockpit_http_config(experts_dir)
        if http_cfg is not None:
            base_url, token = http_cfg
            encoded_id = urllib.parse.quote(slug, safe="")
            expert_data = _cockpit_http_json(
                base_url, token, "GET", f"/api/experts/{encoded_id}"
            )
        else:
            expert_data = ExpertStore(experts_dir).get_expert(slug).to_dict(
                include_instructions=True
            )
    except (_CockpitClientError, CockpitError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(expert_data, indent=2))
        return

    typer.echo(f"id: {expert_data['id']}")
    typer.echo(f"name: {expert_data['name']}")
    if expert_data.get("description"):
        typer.echo(f"description: {expert_data['description']}")
    if expert_data.get("harness"):
        typer.echo(f"harness: {expert_data['harness']}")
    if expert_data.get("model"):
        typer.echo(f"model: {expert_data['model']}")
    if expert_data.get("effort"):
        typer.echo(f"effort: {expert_data['effort']}")
    if expert_data.get("tags"):
        typer.echo(f"tags: {', '.join(expert_data['tags'])}")
    typer.echo("")
    typer.echo(expert_data.get("instructions", "").rstrip("\n"))


@cockpit_app.command("expert-post")
def expert_post(
    name: str = typer.Option(..., "--name", help="Expert display name."),
    description: str = typer.Option("", "--description", help="Concise single-line summary."),
    harness: Optional[str] = typer.Option(None, "--harness", help="Proposed default harness."),
    model: Optional[str] = typer.Option(None, "--model", help="Proposed default model."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Proposed default effort."),
    tags: Optional[list[str]] = typer.Option(
        None, "--tag", "--tags", help="Tag(s), repeatable or comma-separated."
    ),
    instructions: Optional[str] = typer.Option(
        None, "--instructions", "--body", help="Markdown instructions text."
    ),
    instructions_file: Optional[Path] = typer.Option(
        None, "--instructions-file", "--body-file", help="Path to Markdown instructions file."
    ),
    expert_id: Optional[str] = typer.Option(None, "--id", help="Optional explicit Expert slug."),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Overwrite an existing Expert with the same slug."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit saved Expert JSON."),
    experts_dir: Optional[Path] = typer.Option(
        None, "--experts-dir", help="Override local Cockpit experts directory."
    ),
):
    """Create (or with --overwrite, update) a Cockpit Expert."""
    if (instructions is None) == (instructions_file is None):
        typer.echo(
            "Provide exactly one of --instructions/--body or --instructions-file/--body-file",
            err=True,
        )
        raise typer.Exit(1)
    if instructions_file is not None:
        if instructions_file.is_symlink() or not instructions_file.is_file():
            typer.echo(f"Instructions file not found: {instructions_file}", err=True)
            raise typer.Exit(1)
        try:
            instructions_text = instructions_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            typer.echo(f"Failed to read instructions file: {exc}", err=True)
            raise typer.Exit(1) from exc
    else:
        instructions_text = instructions or ""

    parsed_tags = _parse_cli_tags(tags)
    payload: dict[str, Any] = {
        "name": name,
        "description": description,
        "harness": harness,
        "model": model,
        "effort": effort,
        "tags": parsed_tags,
        "instructions": instructions_text,
    }
    if expert_id is not None and expert_id.strip():
        payload["id"] = expert_id.strip()

    try:
        http_cfg = _resolve_cockpit_http_config(experts_dir)
        if http_cfg is not None:
            base_url, token = http_cfg
            try:
                saved = _cockpit_http_json(base_url, token, "POST", "/api/experts", payload=payload)
            except _CockpitClientError as exc:
                if exc.status_code == 409 and overwrite:
                    target_id = (
                        validate_slug(payload["id"])
                        if "id" in payload
                        else slugify_expert_name(name)
                    )
                    update_payload = {k: v for k, v in payload.items() if k != "id"}
                    encoded_id = urllib.parse.quote(target_id, safe="")
                    saved = _cockpit_http_json(
                        base_url,
                        token,
                        "PUT",
                        f"/api/experts/{encoded_id}",
                        payload=update_payload,
                    )
                else:
                    raise
        else:
            store = ExpertStore(experts_dir)
            try:
                saved_obj = store.create_expert(payload)
            except CockpitError as exc:
                if exc.status_code == 409 and overwrite:
                    target_id = (
                        validate_slug(payload["id"])
                        if "id" in payload
                        else slugify_expert_name(name)
                    )
                    update_payload = {k: v for k, v in payload.items() if k != "id"}
                    saved_obj = store.update_expert(target_id, update_payload)
                else:
                    raise
            saved = saved_obj.to_dict(include_instructions=True)
    except (_CockpitClientError, CockpitError, ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(saved, indent=2))
        return
    typer.echo(f"Saved expert '{saved['id']}' ({saved['name']})")


@vault_app.command("set")
def vault_set(
    key: str = typer.Argument(..., help="Secret key (slug or environment variable name)."),
    value: str = typer.Option(..., "--value", help="Secret value to store."),
    label: Optional[str] = typer.Option(None, "--label", help="Optional label/description."),
    scope: Optional[str] = typer.Option(
        None, "--scope", help="Optional scope ('global' or 'project')."
    ),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Store or update a secret in the Cockpit vault."""
    try:
        meta = VaultStore(auth_dir).set_secret(key, value, label=label, scope=scope)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Saved secret '{meta['key']}' (scope={meta['scope']})")


@vault_app.command("list")
def vault_list(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    scope: Optional[str] = typer.Option(
        None, "--scope", help="Optional scope filter ('global' or 'project')."
    ),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """List stored vault secret metadata (never prints raw values)."""
    try:
        items = VaultStore(auth_dir).list_secrets(scope=scope)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps({"secrets": items}, indent=2))
        return
    if not items:
        typer.echo("No secrets stored.")
        return
    for item in items:
        label_suffix = f"  — {item['label']}" if item.get("label") else ""
        typer.echo(f"{item['key']}  [{item['scope']}]{label_suffix}")


@vault_app.command("get")
def vault_get(
    key: str = typer.Argument(..., help="Secret key to retrieve."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Retrieve a raw secret value by key."""
    try:
        value = VaultStore(auth_dir).get_secret(key)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if value is None:
        typer.echo(f"Secret not found: {key}", err=True)
        raise typer.Exit(1)
    typer.echo(value)


@vault_app.command("delete")
def vault_delete(
    key: str = typer.Argument(..., help="Secret key to delete."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Delete a secret from the Cockpit vault."""
    try:
        deleted = VaultStore(auth_dir).delete_secret(key)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if not deleted:
        typer.echo(f"Secret not found: {key}", err=True)
        raise typer.Exit(1)
    typer.echo(f"Deleted secret '{key}'")


def _require_memory_http(auth_dir: Optional[Path]) -> tuple[str, str]:
    cfg = _resolve_cockpit_http_config(auth_dir)
    if cfg is None:
        typer.echo(
            "Cockpit HTTP endpoint not configured (set AIHEAD_COCKPIT_URL and AIHEAD_COCKPIT_TOKEN).",
            err=True,
        )
        raise typer.Exit(1)
    return cfg


@memory_app.command("add")
def memory_add(
    content: str = typer.Argument(..., help="Memory content to store."),
    title: str = typer.Option("", "--title", help="Optional drawer title."),
    wing: str = typer.Option("general", "--wing", help="Memory wing."),
    room: str = typer.Option("notes", "--room", help="Memory room."),
    tag: Optional[list[str]] = typer.Option(None, "--tag", help="Optional tag (repeatable)."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Add a drawer to Cockpit cross-harness memory."""
    base_url, token = _require_memory_http(auth_dir)
    payload = {
        "content": content,
        "title": title,
        "wing": wing,
        "room": room,
        "source": "cli",
        "tags": tag or [],
    }
    res = _cockpit_http_json(base_url, token, "POST", "/api/memory", payload)
    if as_json:
        typer.echo(json.dumps(res, indent=2))
        return
    drawer = res.get("drawer", {})
    typer.echo(f"Stored drawer {drawer.get('id')} [{drawer.get('wing')}/{drawer.get('room')}]")


@memory_app.command("search")
def memory_search(
    query: str = typer.Argument("", help="FTS5 search query (empty for recent drawers)."),
    wing: Optional[str] = typer.Option(None, "--wing", help="Optional wing filter."),
    room: Optional[str] = typer.Option(None, "--room", help="Optional room filter."),
    limit: int = typer.Option(20, "--limit", help="Max drawers to return."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Search Cockpit cross-harness memory."""
    base_url, token = _require_memory_http(auth_dir)
    params = {"q": query, "limit": str(limit)}
    if wing:
        params["wing"] = wing
    if room:
        params["room"] = room
    path = f"/api/memory/search?{urllib.parse.urlencode(params)}"
    res = _cockpit_http_json(base_url, token, "GET", path)
    if as_json:
        typer.echo(json.dumps(res, indent=2))
        return
    drawers = res.get("drawers", [])
    if not drawers:
        typer.echo("No memory drawers found.")
        return
    for d in drawers:
        title = d.get("title") or d.get("content", "").splitlines()[0][:60]
        typer.echo(f"{d['id']}  [{d['wing']}/{d['room']}]  {title}")


@memory_app.command("rooms")
def memory_rooms(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """List Cockpit memory wings and rooms."""
    base_url, token = _require_memory_http(auth_dir)
    res = _cockpit_http_json(base_url, token, "GET", "/api/memory")
    if as_json:
        typer.echo(json.dumps(res, indent=2))
        return
    rooms = res.get("rooms", [])
    if not rooms:
        typer.echo("No memory rooms yet.")
        return
    for r in rooms:
        typer.echo(f"{r['wing']}/{r['room']}  ({r['count']})")


@memory_app.command("delete")
def memory_delete(
    drawer_id: str = typer.Argument(..., help="Memory drawer id to delete."),
    auth_dir: Optional[Path] = typer.Option(
        None, "--auth-dir", envvar="AIHEAD_COCKPIT_AUTH_DIR"
    ),
):
    """Delete a drawer from Cockpit cross-harness memory."""
    base_url, token = _require_memory_http(auth_dir)
    res = _cockpit_http_json(
        base_url, token, "DELETE", f"/api/memory/{urllib.parse.quote(drawer_id, safe='')}"
    )
    typer.echo(f"Deleted drawer {res.get('deleted', drawer_id)}")
