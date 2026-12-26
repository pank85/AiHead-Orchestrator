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
import uuid
import webbrowser
from pathlib import Path
from typing import Optional

import typer

from herdr_master.cockpit.auth import CockpitAuthStore, render_nginx_config, render_systemd_unit
from herdr_master.cockpit.server import CockpitConfig, CockpitServer, validate_bind_config

cockpit_app = typer.Typer(
    invoke_without_command=True, help="Start or manage the AiHead Web Cockpit."
)
auth_app = typer.Typer(help="Manage authenticator settings.")
service_app = typer.Typer(help="Manage the user service.")
cockpit_app.add_typer(auth_app, name="auth")
cockpit_app.add_typer(service_app, name="service")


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
    if role not in {"aihead", "herdr-master", "worker"}:
        typer.echo("Invalid --role (expected aihead, herdr-master, or worker)", err=True)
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
    status: str = typer.Option("pending", "--status"),
    terminal: Optional[str] = typer.Option(None, "--terminal", envvar="HC_TERMINAL_ID"),
    role: str = typer.Option("aihead", "--role"),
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
    if role not in {"aihead", "herdr-master", "ergo", "council"}:
        typer.echo("Invalid --role (expected aihead, herdr-master, ergo, or council)", err=True)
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
            "source_terminal": terminal or "",
            "source_role": role,
            "summary_path": str(summary.expanduser().resolve()) if summary else "",
            "spec_path": str(spec.expanduser().resolve()) if spec else "",
            "prompt_path": str(prompt.expanduser().resolve()) if prompt else "",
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
