"""CLI entry point for the browser cockpit."""

import asyncio
import os
import shutil
import signal
import subprocess
import tempfile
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


@cockpit_app.callback()
def cockpit_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", envvar="AIHEAD_COCKPIT_HOST"),
    port: int = typer.Option(7420, "--port", envvar="AIHEAD_COCKPIT_PORT"),
    project: Path = typer.Option(Path("."), "--project", envvar="AIHEAD_COCKPIT_PROJECT"),
    session: Optional[str] = typer.Option(None, "--session", envvar="AIHEAD_COCKPIT_SESSION"),
    socket: Optional[Path] = typer.Option(None, "--socket", envvar="AIHEAD_COCKPIT_SOCKET"),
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


@service_app.command("install")
def install_service(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(7420, "--port"),
    public_origin: Optional[str] = typer.Option(None, "--public-origin"),
    project: Path = typer.Option(Path("."), "--project"),
):
    import json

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
