"""Sidecar entry point for the AiHead Cockpit desktop shell.

Starts the authenticated local Cockpit HTTP server on loopback (default
``127.0.0.1:0``), prints a single machine-readable ``READY <url>`` line once
listening, never opens an external browser, and shuts down cleanly on
SIGINT, SIGTERM, or piped stdin EOF.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import os
import shutil
import signal
import stat
import sys
import threading
from pathlib import Path

from herdr_master.cockpit.server import CockpitConfig, CockpitServer, validate_bind_config

_WIN_FILE_TYPE_PIPE = 3


def _resolve_hc_executable(configured: str) -> str:
    """Resolve the ``hc`` executable, falling back to a bundled sibling binary."""
    if configured != "hc" or shutil.which(configured):
        return configured
    exe_name = "hc.exe" if sys.platform == "win32" else "hc"
    sibling = Path(sys.executable).resolve().parent / exe_name
    if sibling.is_file():
        return str(sibling)
    return configured


def _stdin_is_pipe() -> bool:
    """Return True when stdin is connected to a pipe (not a TTY or /dev/null)."""
    stream = sys.stdin
    if stream is None or stream.closed:
        return False
    try:
        if stream.isatty():
            return False
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False

    if sys.platform == "win32":
        try:
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            file_type = ctypes.windll.kernel32.GetFileType(handle)
            return file_type == _WIN_FILE_TYPE_PIPE
        except (AttributeError, ImportError, OSError, ValueError):
            return False

    try:
        return stat.S_ISFIFO(os.fstat(fd).st_mode)
    except OSError:
        return False


def _start_stdin_eof_watcher(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> threading.Thread | None:
    """Watch piped stdin in a daemon thread and trigger shutdown on EOF."""
    if not _stdin_is_pipe():
        return None
    raw_stdin = getattr(sys.stdin, "buffer", None)
    if raw_stdin is None:
        return None

    def _watch() -> None:
        try:
            while True:
                chunk = raw_stdin.read(1)
                if not chunk:
                    break
        except (OSError, ValueError):
            pass
        finally:
            if not loop.is_closed():
                loop.call_soon_threadsafe(stop_event.set)

    thread = threading.Thread(target=_watch, name="cockpit-stdin-eof", daemon=True)
    thread.start()
    return thread


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> None:
    """Register SIGINT/SIGTERM (and Windows SIGBREAK) handlers to stop cleanly."""

    def _trigger(*_args: object) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop_event.set)

    signals = [signal.SIGINT]
    if hasattr(signal, "SIGTERM"):
        signals.append(signal.SIGTERM)
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)

    for sig in signals:
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(sig, _trigger)
            except (OSError, RuntimeError, ValueError):
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aihead-cockpit",
        description="Run the AiHead Cockpit local loopback sidecar server.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("AIHEAD_COCKPIT_HOST", "127.0.0.1"),
        help="Loopback bind host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("AIHEAD_COCKPIT_PORT", "0")),
        help="TCP port to bind; 0 selects an ephemeral loopback port (default: 0).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Auth token (prefer AIHEAD_COCKPIT_TOKEN env var over argv).",
    )
    parser.add_argument(
        "--project",
        type=Path,
        default=Path(os.environ.get("AIHEAD_COCKPIT_PROJECT", ".")),
        help="Initial project directory.",
    )
    parser.add_argument(
        "--session",
        default=os.environ.get("AIHEAD_COCKPIT_SESSION") or None,
        help="Optional Herdr Core session name.",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=(
            Path(os.environ["AIHEAD_COCKPIT_SOCKET"])
            if os.environ.get("AIHEAD_COCKPIT_SOCKET")
            else None
        ),
        help="Optional Herdr Core socket path.",
    )
    parser.add_argument(
        "--auth-dir",
        type=Path,
        default=(
            Path(os.environ["AIHEAD_COCKPIT_AUTH_DIR"])
            if os.environ.get("AIHEAD_COCKPIT_AUTH_DIR")
            else None
        ),
        help="Optional directory for Cockpit auth and connection state.",
    )
    parser.add_argument(
        "--executable",
        default=os.environ.get("AIHEAD_COCKPIT_HC_EXECUTABLE", "hc"),
        help="Path or name of the Herdr Core (hc) executable.",
    )
    return parser


def format_ready_url(host: str, port: int) -> str:
    shown_host = f"[{host}]" if ":" in host else host
    return f"http://{shown_host}:{port}"


async def serve_sidecar(config: CockpitConfig) -> None:
    server = CockpitServer(config)
    await server.start()

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    _install_signal_handlers(loop, stop_event)
    _start_stdin_eof_watcher(loop, stop_event)

    try:
        ready_url = format_ready_url(config.host, server.port)
        sys.stdout.write(f"READY {ready_url}\n")
        sys.stdout.flush()
        await stop_event.wait()
    finally:
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    token = args.token if args.token is not None else os.environ.get("AIHEAD_COCKPIT_TOKEN", "")
    executable = _resolve_hc_executable(args.executable)

    try:
        config = validate_bind_config(
            CockpitConfig(
                host=args.host,
                port=args.port,
                project_root=args.project.expanduser().resolve(),
                socket_path=args.socket,
                session=args.session,
                token=token,
                allow_remote=False,
                executable=executable,
                auth_dir=args.auth_dir,
            )
        )
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        sys.stderr.flush()
        return 1

    try:
        asyncio.run(serve_sidecar(config))
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        sys.stderr.write(f"ERROR: Failed to start Cockpit sidecar: {exc}\n")
        sys.stderr.flush()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
