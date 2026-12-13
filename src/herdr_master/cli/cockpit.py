"""CLI entry point for the browser cockpit."""

import asyncio
import os
import signal
import webbrowser
from pathlib import Path
from typing import Optional

import typer

from herdr_master.cockpit.server import CockpitConfig, CockpitServer, validate_bind_config


def cockpit_command(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(7420, "--port"),
    project: Path = typer.Option(Path("."), "--project"),
    session: Optional[str] = typer.Option(None, "--session"),
    socket: Optional[Path] = typer.Option(None, "--socket"),
    token: Optional[str] = typer.Option(None, "--token"),
    allow_remote: bool = typer.Option(False, "--allow-remote"),
    no_open: bool = typer.Option(False, "--no-open"),
):
    """Start the authenticated local web cockpit."""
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
