"""Standalone plain-mode JSON-RPC client for herdr-core.

Each request owns one ``hc connect`` subprocess. The hc executable may start
its core if needed. Framed streams and event subscriptions are not supported.
"""

import asyncio
import json
import os
import re
import socket
import stat
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


class CoreClientError(Exception):
    """A connection, timeout, or protocol failure."""


class CoreRPCError(CoreClientError):
    """An error response returned by herdr-core."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(f"herdr-core RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


async def request(
    method: str, params: dict[str, Any] | list[Any] | None = None, *,
    timeout: float = 5.0, executable: str = "hc",
) -> Any:
    """Send one JSON-RPC request through ``hc connect``.

    Callers must choose safe methods: the core API includes mutating operations.
    """
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {} if params is None else params,
    }, allow_nan=False).encode() + b"\n"
    process = None

    async def exchange() -> Any:
        nonlocal process
        process = await asyncio.create_subprocess_exec(
            executable, "connect", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(payload)
        await process.stdin.drain()
        while True:
            try:
                line = await process.stdout.readline()
            except ValueError as exc:
                raise CoreClientError("hc connect response exceeds size limit") from exc
            if not line:
                raise CoreClientError("hc connect closed before a matching response")
            try:
                response = json.loads(line)
            except (ValueError, UnicodeDecodeError) as exc:
                raise CoreClientError("invalid JSON from hc connect") from exc
            if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                raise CoreClientError("invalid JSON-RPC message from hc connect")
            if "id" not in response:
                continue  # Notifications do not answer the request.
            if type(response["id"]) is not int or response["id"] != 1:
                continue
            if ("result" in response) == ("error" in response):
                raise CoreClientError("invalid JSON-RPC response")
            if "error" in response:
                error = response["error"]
                if (not isinstance(error, dict) or type(error.get("code")) is not int
                        or not isinstance(error.get("message"), str)):
                    raise CoreClientError("invalid JSON-RPC error")
                raise CoreRPCError(error["code"], error["message"], error.get("data"))
            return response["result"]

    try:
        return await asyncio.wait_for(exchange(), timeout)
    except asyncio.TimeoutError as exc:
        raise CoreClientError(f"hc connect request timed out after {timeout}s") from exc
    except OSError as exc:
        raise CoreClientError(f"hc connect failed: {exc}") from exc
    finally:
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


async def terminal_list(*, timeout: float = 5.0, executable: str = "hc") -> Any:
    """Return the complete ``terminal.list`` result from herdr-core."""
    return await request("terminal.list", timeout=timeout, executable=executable)


async def terminal_run(
    argv: list[str],
    *,
    cwd: str | None = None,
    name: str | None = None,
    labels: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    parent: str | None = None,
    no_parent: bool = False,
    wait: bool = False,
    timeout: float = 5.0,
    executable: str = "hc",
    keep: bool | None = None,
) -> Any:
    """Spawn a terminal via ``terminal.run`` on herdr-core."""
    params: dict[str, Any] = {"argv": argv, "no_parent": no_parent, "wait": wait}
    if keep is not None:
        params["keep"] = bool(keep)
    if cwd is not None:
        params["cwd"] = cwd
    if name is not None:
        params["name"] = name
    if labels is not None:
        params["labels"] = labels
    if env is not None:
        params["env"] = env
    if parent is not None:
        params["parent"] = parent
    return await request("terminal.run", params, timeout=timeout, executable=executable)


async def terminal_send(
    target: str,
    text: str,
    *,
    timeout: float = 5.0,
    executable: str = "hc",
) -> Any:
    """Send text to a terminal via ``terminal.send`` on herdr-core."""
    return await request(
        "terminal.send",
        {"terminal": target, "text": text},
        timeout=timeout,
        executable=executable,
    )


async def terminal_kill(
    target: str,
    *,
    timeout: float = 5.0,
    executable: str = "hc",
) -> Any:
    """Kill a terminal via ``terminal.kill`` on herdr-core."""
    return await request(
        "terminal.kill",
        {"terminal": target},
        timeout=timeout,
        executable=executable,
    )


_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_LINE = 16 * 1024 * 1024


@dataclass(frozen=True)
class CoreEndpoint:
    """Absolute canonical socket identity captured before a connection."""

    socket_path: Path
    dev: int
    ino: int


class PinnedCore:
    """One direct JSON-RPC connection to a verified local Core socket.

    This path never starts a server and never reads ``HC_SOCKET`` or ``HC_SESSION``.
    """

    def __init__(
        self,
        socket_path: Path,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        timeout: float,
        dev: int,
        ino: int,
        peer_uid: int,
    ) -> None:
        self.socket_path = socket_path
        self.timeout = timeout
        self.dev = dev
        self.ino = ino
        self.peer_uid = peer_uid
        self._reader = reader
        self._writer = writer
        self._next_id = 1
        self._closed = False

    async def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        """Send one JSON-RPC request and return its matching result."""
        if self._closed:
            raise CoreClientError("pinned core connection is closed")
        request_id = self._next_id
        self._next_id += 1
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": {} if params is None else dict(params),
            },
            allow_nan=False,
        ).encode() + b"\n"

        async def exchange() -> Any:
            self._writer.write(payload)
            await self._writer.drain()
            while True:
                try:
                    line = await self._reader.readline()
                except ValueError as exc:
                    raise CoreClientError("pinned core response exceeds size limit") from exc
                if not line:
                    raise CoreClientError("pinned core closed before a matching response")
                try:
                    response = json.loads(line)
                except (ValueError, UnicodeDecodeError) as exc:
                    raise CoreClientError("invalid JSON from pinned core") from exc
                if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                    raise CoreClientError("invalid JSON-RPC message from pinned core")
                if "id" not in response:
                    continue
                if type(response["id"]) is not int or response["id"] != request_id:
                    continue
                if ("result" in response) == ("error" in response):
                    raise CoreClientError("invalid JSON-RPC response")
                if "error" in response:
                    error = response["error"]
                    if (
                        not isinstance(error, dict)
                        or type(error.get("code")) is not int
                        or not isinstance(error.get("message"), str)
                    ):
                        raise CoreClientError("invalid JSON-RPC error")
                    raise CoreRPCError(error["code"], error["message"], error.get("data"))
                return response["result"]

        try:
            return await asyncio.wait_for(exchange(), self.timeout)
        except asyncio.TimeoutError as exc:
            raise CoreClientError("pinned core request timed out") from exc
        except CoreClientError:
            raise
        except OSError as exc:
            raise CoreClientError("pinned core request failed") from exc
        finally:
            if self._reader.at_eof():
                await self.aclose()

    async def aclose(self) -> None:
        """Close the pinned socket without stopping Core."""
        if self._closed:
            return
        self._closed = True
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except (OSError, ConnectionError):
            return

    async def __aenter__(self) -> "PinnedCore":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


def _validate_socket_path(raw: str | Path, *, label: str) -> Path:
    if isinstance(raw, str):
        if not raw.strip():
            raise CoreClientError(f"{label} must not be empty")
        if raw.endswith("/"):
            raise CoreClientError(f"{label} must be canonical")
        raw_parts = raw.split("/")
        if "." in raw_parts or ".." in raw_parts:
            raise CoreClientError(f"{label} must be canonical")
    path = raw if isinstance(raw, Path) else Path(raw)
    if not path.is_absolute():
        raise CoreClientError(f"{label} must be absolute")
    if "." in path.parts[1:] or ".." in path.parts:
        raise CoreClientError(f"{label} must be canonical")
    return path


def _session_socket_path(chosen: str | None, env: Mapping[str, str]) -> Path:
    if not isinstance(chosen, str) or _SESSION_RE.fullmatch(chosen) is None:
        raise CoreClientError("explicit socket required")
    runtime = env.get("XDG_RUNTIME_DIR")
    if not isinstance(runtime, str) or not os.path.isabs(runtime):
        raise CoreClientError("XDG_RUNTIME_DIR must be absolute to map HC_SESSION")
    root = Path(runtime) / "herdr-core"
    path = root / f"{chosen}.sock"
    if path.parent != root or path.name != f"{chosen}.sock":
        raise CoreClientError("invalid session socket path")
    return path


def resolve_session_socket(
    session: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Map ``HC_SESSION`` to ``$XDG_RUNTIME_DIR/herdr-core/{session}.sock``.

    ``HC_SOCKET`` is never an endpoint. If it is set, or the session is unsafe,
    the caller must pass an explicit socket to :func:`open_pinned_core`.
    """
    env = os.environ if environ is None else environ
    if env.get("HC_SOCKET"):
        raise CoreClientError("ambiguous endpoint; pass an explicit socket")
    chosen = session if session is not None else env.get("HC_SESSION")
    if session is not None and env.get("HC_SESSION") and env.get("HC_SESSION") != session:
        raise CoreClientError("ambiguous endpoint; pass an explicit socket")
    return _session_socket_path(chosen, env)


def resolve_pinned_socket(
    socket_path: str | Path | None = None,
    *,
    session: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an explicit pinned Core socket path, failing closed on ambiguity.

    Precedence and fail-closed conflict rules:
    - An explicit ``socket_path`` (e.g. ``--socket``) is accepted when absolute
      and canonical. If ``HC_TERMINAL_SOCKET`` is set to a different path, or an
      explicit ``session`` maps to a different path, fail closed.
    - Otherwise, ``HC_TERMINAL_SOCKET`` (set by Herdr Core on every terminal) is
      recognized as an explicit pinned socket when ``HC_SOCKET`` and
      ``HC_SESSION`` (or ``session``) are unset or resolve to the same path.
    - Otherwise, ``HC_SOCKET`` alone is never an endpoint; fall back to
      :func:`resolve_session_socket` for ``HC_SESSION`` mapping and fail closed
      when no explicit socket or valid session is present.
    """
    env = os.environ if environ is None else environ
    raw_terminal = env.get("HC_TERMINAL_SOCKET")
    terminal_socket = (
        _validate_socket_path(raw_terminal, label="HC_TERMINAL_SOCKET")
        if raw_terminal
        else None
    )

    if socket_path is not None:
        explicit = _validate_socket_path(socket_path, label="socket path")
        if terminal_socket is not None and explicit != terminal_socket:
            raise CoreClientError(
                "conflicting socket: explicit socket does not match HC_TERMINAL_SOCKET"
            )
        if session is not None:
            mapped = _session_socket_path(session, env)
            if explicit != mapped:
                raise CoreClientError(
                    "conflicting socket: explicit socket does not match session"
                )
        return explicit

    if terminal_socket is not None:
        raw_hc_socket = env.get("HC_SOCKET")
        if raw_hc_socket:
            hc_socket = _validate_socket_path(raw_hc_socket, label="HC_SOCKET")
            if hc_socket != terminal_socket:
                raise CoreClientError(
                    "ambiguous endpoint; conflicting HC_TERMINAL_SOCKET and HC_SOCKET; "
                    "pass an explicit socket"
                )
        env_session = env.get("HC_SESSION")
        if session is not None and env_session and env_session != session:
            raise CoreClientError("ambiguous endpoint; pass an explicit socket")
        chosen_session = session if session is not None else env_session
        if chosen_session:
            try:
                mapped = _session_socket_path(chosen_session, env)
            except CoreClientError as exc:
                raise CoreClientError(
                    "ambiguous endpoint; conflicting HC_TERMINAL_SOCKET and HC_SESSION; "
                    "pass an explicit socket"
                ) from exc
            if mapped != terminal_socket:
                raise CoreClientError(
                    "ambiguous endpoint; conflicting HC_TERMINAL_SOCKET and HC_SESSION; "
                    "pass an explicit socket"
                )
        return terminal_socket

    if session is None and environ is None:
        return resolve_session_socket()
    return resolve_session_socket(session, environ=env)


def pin_endpoint(socket_path: Path) -> CoreEndpoint:
    """Validate a local socket and pin its device and inode. Does not connect."""
    path, info = _canonical_socket(socket_path)
    return CoreEndpoint(path, info.st_dev, info.st_ino)


async def open_pinned_core(socket_path: Path, *, timeout: float) -> PinnedCore:
    """Connect to an exact local Core socket without starting a server.

    The path is the only endpoint. Environment variables are ignored.
    """
    if timeout <= 0:
        raise CoreClientError("timeout must be positive")
    path, info = _canonical_socket(socket_path)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(os.fspath(path), limit=_MAX_LINE),
            timeout,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise CoreClientError("pinned core socket is not reachable") from exc
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise CoreClientError("socket replaced")
        if not stat.S_ISSOCK(current.st_mode) or current.st_uid != os.getuid():
            raise CoreClientError("socket identity changed")
        peer = writer.get_extra_info("socket")
        uid = _peer_uid(peer)
        if uid != os.getuid():
            raise CoreClientError("socket peer identity mismatch")
    except Exception:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, ConnectionError):
            pass
        raise
    return PinnedCore(path, reader, writer, timeout, info.st_dev, info.st_ino, uid)


async def open_pinned_endpoint(endpoint: CoreEndpoint, *, timeout: float) -> PinnedCore:
    """Reconnect only if the pinned device and inode are unchanged."""
    conn = await open_pinned_core(endpoint.socket_path, timeout=timeout)
    if (conn.dev, conn.ino) != (endpoint.dev, endpoint.ino):
        await conn.aclose()
        raise CoreClientError("socket replaced")
    return conn


def _canonical_socket(socket_path: Path) -> tuple[Path, os.stat_result]:
    path = socket_path if isinstance(socket_path, Path) else Path(socket_path)
    if not path.is_absolute():
        raise CoreClientError("socket path must be absolute")
    if "." in path.parts[1:] or ".." in path.parts:
        raise CoreClientError("socket path must be canonical")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            linked = current.is_symlink()
        except OSError as exc:
            raise CoreClientError("socket path is not reachable") from exc
        if linked:
            raise CoreClientError("socket path contains a symlink")
    if not current.exists():
        raise CoreClientError("socket path is missing")
    try:
        info = current.lstat()
    except OSError as exc:
        raise CoreClientError("socket path is not reachable") from exc
    if not stat.S_ISSOCK(info.st_mode):
        raise CoreClientError("socket path is not a socket")
    if info.st_uid != os.getuid():
        raise CoreClientError("socket owner mismatch")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise CoreClientError("socket is group or world writable")
    if Path(os.path.realpath(current)) != current:
        raise CoreClientError("socket path is not canonical")
    return current, info


def _peer_uid(sock: socket.socket | None) -> int:
    if sock is None or not hasattr(socket, "SO_PEERCRED"):
        raise CoreClientError("local peer identity is unavailable")
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError as exc:
        raise CoreClientError("local peer identity is unavailable") from exc
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)
