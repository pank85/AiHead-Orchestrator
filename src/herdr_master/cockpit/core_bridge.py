"""Cross-OS Core RPC, event fanout, file/exec helpers and framed terminal attach."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from herdr_master.herdr.core_client import (
    CoreClientError,
    CoreEndpoint,
    CoreRPCError,
    pin_endpoint,
    resolve_pinned_socket,
    resolve_session_socket,
)
from herdr_master.herdr.framed_client import (
    FramedAttachStream,
    FramedCoreClient,
    FramedEventStream,
)


def _resolve_executable(executable: str) -> str:
    resolved = shutil.which(executable)
    if resolved:
        return resolved
    if executable == "hc":
        fallback = Path.home() / ".local" / "bin" / "hc"
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    return executable


class CockpitError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "cockpit_error",
        field_errors: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.field_errors = dict(field_errors) if field_errors else None


class PtyAttachUnavailableError(CockpitError):
    pass


def _rpc_error_to_cockpit(exc: CoreRPCError) -> CockpitError:
    message = str(exc)
    kind = exc.data.get("kind") if isinstance(exc.data, dict) else None
    if kind == "unavailable":
        return CockpitError(message, status_code=503, code="core_unavailable")
    missing = (
        kind in {"not_found", "machine_unknown"}
        or "not found" in message.lower()
        or "unknown terminal" in message.lower()
    )
    return CockpitError(message, status_code=404 if missing else 502, code="core_rpc_error")


def resolve_cockpit_socket(
    socket_path: str | Path | None = None,
    session: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> CoreEndpoint:
    env = dict(os.environ if environ is None else environ)
    if socket_path is not None:
        return pin_endpoint(Path(socket_path))
    if session is None and env.get("HC_TERMINAL_SOCKET"):
        return pin_endpoint(resolve_pinned_socket(environ=env))
    if session is None and env.get("HC_SOCKET"):
        raise CoreClientError("ambiguous endpoint; pass --socket explicitly")
    env.pop("HC_SOCKET", None)
    return pin_endpoint(
        resolve_session_socket(session or env.get("HC_SESSION") or "default", environ=env)
    )


class PtyAttachSession:
    """Interactive terminal attach session backed by a framed ``terminal.attach`` channel."""

    def __init__(self, stream: FramedAttachStream) -> None:
        self._stream = stream

    @property
    def closed(self) -> bool:
        return self._stream.closed

    @property
    def channel(self) -> int:
        return self._stream.channel

    async def read_chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream.read_chunks():
            yield chunk

    def write(self, data: bytes) -> None:
        self._stream.write(data)

    def resize(self, cols: int, rows: int) -> None:
        clamped_cols = max(20, min(500, cols))
        clamped_rows = max(5, min(200, rows))
        self._stream.resize(clamped_cols, clamped_rows)

    async def aclose(self) -> None:
        await self._stream.aclose()


_READ_ONLY_METHODS = frozenset(
    {
        "hello",
        "server.status",
        "terminal.list",
        "terminal.get",
        "terminal.read",
        "templates.list",
        "machine.list",
        "file.read",
    }
)

_POSIX_OS_PROBE_ARGV = ("sh", "-c", 'uname -sm; printf "%s\\n" "$HOME"')
_WINDOWS_OS_PROBE_ARGV = (
    "cmd.exe",
    "/d",
    "/c",
    "echo %OS%&echo %USERPROFILE%&echo %PROCESSOR_ARCHITECTURE%",
)


def _normalize_arch(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned in {"amd64", "x86_64", "x64"}:
        return "x86_64"
    if cleaned in {"arm64", "aarch64"}:
        return "arm64"
    if cleaned in {"i386", "i686", "x86"}:
        return "x86"
    return cleaned


def _decode_exec_stdout(reply: Any) -> tuple[int, str] | None:
    if not isinstance(reply, dict) or reply.get("timed_out"):
        return None
    raw_stdout = reply.get("stdout")
    if not isinstance(raw_stdout, str):
        return None
    try:
        decoded = base64.b64decode(raw_stdout, validate=True).decode(errors="replace")
    except ValueError:
        return None
    code = reply.get("code")
    return (code if isinstance(code, int) else -1), decoded


def _parse_posix_os_probe(stdout: str) -> dict[str, str] | None:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    parts = lines[0].split()
    if not parts:
        return None
    sysname = parts[0].lower()
    if sysname == "linux":
        os_name = "linux"
    elif sysname == "darwin":
        os_name = "darwin"
    else:
        return None
    arch = _normalize_arch(parts[1]) if len(parts) > 1 else ""
    home = lines[-1]
    if not home.startswith("/"):
        return None
    return {"os": os_name, "arch": arch, "home": home, "shell": "sh"}


def _parse_windows_os_probe(stdout: str) -> dict[str, str] | None:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    os_line = lines[0]
    home_line = lines[1]
    arch_line = lines[2] if len(lines) > 2 else ""
    if "windows" not in os_line.lower() or os_line.upper() == "%OS%":
        return None
    if not home_line or home_line.upper() == "%USERPROFILE%":
        return None
    if not PureWindowsPath(home_line).is_absolute():
        return None
    arch = "" if arch_line.upper() == "%PROCESSOR_ARCHITECTURE%" else _normalize_arch(arch_line)
    return {"os": "windows", "arch": arch, "home": home_line, "shell": "powershell"}


async def probe_host_profile_via_exec(
    machine_exec: Callable[..., Awaitable[dict[str, Any]]],
    *,
    on: str | None = None,
    timeout: float = 5.0,
) -> dict[str, str]:
    """Probe target machine OS, arch, home, and shell via ``machine.exec``.

    Probes Windows (``cmd.exe``) before POSIX ``sh`` so Windows hosts with WSL
    or Git Bash ``sh`` on PATH are not misidentified as Linux.
    """
    try:
        win_reply = await machine_exec(
            argv=list(_WINDOWS_OS_PROBE_ARGV),
            on=on,
            timeout=timeout,
        )
    except CockpitError as exc:
        if exc.code == "core_unavailable" or exc.status_code == 503:
            raise
        win_reply = None
    decoded_win = _decode_exec_stdout(win_reply)
    if decoded_win is not None and decoded_win[0] == 0:
        parsed = _parse_windows_os_probe(decoded_win[1])
        if parsed is not None:
            return parsed

    try:
        posix_reply = await machine_exec(
            argv=list(_POSIX_OS_PROBE_ARGV),
            on=on,
            timeout=timeout,
        )
    except CockpitError as exc:
        if exc.code == "core_unavailable" or exc.status_code == 503:
            raise
        posix_reply = None
    decoded_posix = _decode_exec_stdout(posix_reply)
    if decoded_posix is not None and decoded_posix[0] == 0:
        parsed = _parse_posix_os_probe(decoded_posix[1])
        if parsed is not None:
            return parsed

    raise CockpitError(
        "Failed to probe target host OS profile",
        status_code=502,
        code="core_rpc_error",
    )


class CoreBridge:
    def __init__(
        self,
        *,
        socket_path: Path | None = None,
        session: str | None = None,
        executable: str = "hc",
        rpc_timeout: float = 10.0,
        connect_command: Sequence[str] | None = None,
    ) -> None:
        self.endpoint: CoreEndpoint | None
        self.socket_path: Path | None
        self.session: str | None
        self.connect_command: tuple[str, ...] | None
        if connect_command is not None:
            cmd = tuple(connect_command)
            if not cmd:
                raise ValueError("connect_command must not be empty")
            self.connect_command = cmd
            self.endpoint = None
            self.socket_path = None
            self.session = session
        elif os.name == "nt":
            self.connect_command = None
            self.endpoint = None
            self.socket_path = Path(socket_path) if socket_path is not None else None
            self.session = session or os.environ.get("HC_SESSION") or "default"
        else:
            self.connect_command = None
            try:
                self.endpoint = resolve_cockpit_socket(socket_path, session)
            except CoreClientError as exc:
                # When no explicit socket or terminal socket is pinned, allow framed
                # ``hc connect`` to resolve or start Core on demand (e.g. when
                # XDG_RUNTIME_DIR is unset or local Core is not yet running).
                if (
                    socket_path is None
                    and not (session is None and os.environ.get("HC_TERMINAL_SOCKET"))
                    and not (session is None and os.environ.get("HC_SOCKET"))
                    and str(exc)
                    in {
                        "XDG_RUNTIME_DIR must be absolute to map HC_SESSION",
                        "socket path is missing",
                    }
                ):
                    self.endpoint = None
                    self.socket_path = None
                    self.session = session or os.environ.get("HC_SESSION") or "default"
                else:
                    raise
            else:
                self.socket_path = self.endpoint.socket_path
                self.session = session
        self.executable = executable
        self.rpc_timeout = rpc_timeout
        self._lock = asyncio.Lock()
        self._conn: FramedCoreClient | None = None
        self._event_stream: FramedEventStream | None = None
        self._task: asyncio.Task[None] | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=100)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._snapshot: dict[str, Any] | None = None
        self._host_home: Path | None = None
        self._host_profiles: dict[str, dict[str, str]] = {}

    @property
    def is_remote(self) -> bool:
        return getattr(self, "connect_command", None) is not None

    async def _open(self) -> FramedCoreClient:
        if self.connect_command is not None:
            client = FramedCoreClient(
                command=self.connect_command,
                rpc_timeout=self.rpc_timeout,
            )
            await client.connect()
            return client
        if self.endpoint is not None and self.socket_path is not None:
            if pin_endpoint(self.socket_path) != self.endpoint:
                raise CoreClientError("pinned core socket was replaced")
        client = FramedCoreClient(
            executable=_resolve_executable(self.executable),
            socket_path=self.socket_path,
            session=self.session if self.socket_path is None else None,
            rpc_timeout=self.rpc_timeout,
        )
        await client.connect()
        return client

    async def _ensure_client(self) -> FramedCoreClient:
        async with self._lock:
            if self._conn is not None and not self._conn.connected:
                stale = self._conn
                self._conn = None
                await stale.aclose()
            if self._conn is None:
                self._conn = await self._open()
            return self._conn

    async def _reset_client(self, failed: FramedCoreClient) -> None:
        to_close: FramedCoreClient | None = None
        async with self._lock:
            if self._conn is failed:
                self._conn = None
                to_close = failed
        if to_close is not None:
            await to_close.aclose()

    async def _call_client(
        self,
        op: Callable[[FramedCoreClient], Awaitable[Any]],
        *,
        retry_on_disconnect: bool = False,
    ) -> Any:
        for attempt in range(2):
            client: FramedCoreClient | None = None
            try:
                client = await self._ensure_client()
                return await op(client)
            except CoreRPCError as exc:
                raise _rpc_error_to_cockpit(exc) from exc
            except (CoreClientError, OSError) as exc:
                if client is not None:
                    await self._reset_client(client)
                if not retry_on_disconnect or attempt:
                    raise CockpitError(str(exc), status_code=503, code="core_unavailable") from exc
        raise AssertionError("unreachable")

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self._call_client(
            lambda client: client.call(method, params, timeout=timeout),
            retry_on_disconnect=method in _READ_ONLY_METHODS,
        )

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Invoke a Herdr Core JSON-RPC method through this bridge."""
        return await self._rpc(method, params, timeout=timeout)

    async def status(self):
        status = await self._rpc("server.status")
        machines = await self.list_machines()
        return {
            "status": status,
            "machines": machines,
            "socket_path": str(self.socket_path) if self.socket_path is not None else "",
        }

    async def list_terminals(self, *, all_terminals=True, labels=None):
        return await self._rpc(
            "terminal.list",
            {"all": all_terminals, **({"labels": labels} if labels is not None else {})},
        )

    async def get_terminal(self, address):
        return await self._rpc("terminal.get", {"terminal": address})

    async def read_terminal(self, address, *, lines=200):
        return await self._rpc("terminal.read", {"terminal": address, "lines": lines})

    async def send_terminal(
        self, address, text, *, force=False, timeout: float | None = None
    ):
        effective_timeout = max(self.rpc_timeout, 75.0) if timeout is None else timeout
        return await self._rpc(
            "terminal.send",
            {"terminal": address, "text": text, "force": force},
            timeout=effective_timeout,
        )

    async def terminal_put(self, address: str, name: str, data: bytes) -> dict[str, Any]:
        return await self._call_client(
            lambda client: client.terminal_put(address, name, data),
            retry_on_disconnect=False,
        )

    async def put_file(self, address: str, filename: str, content: bytes) -> dict:
        if len(content) > 10 * 1024 * 1024:
            raise CockpitError("File too large", status_code=413, code="file_too_large")
        safe_name = filename.replace("\\", "/").replace("\0", "").split("/")[-1]
        if safe_name in {"", ".", ".."}:
            safe_name = "paste.png"
        result = await self.terminal_put(address, safe_name, content)
        landed = str(result.get("path") or "").strip() if isinstance(result, dict) else ""
        if not landed:
            raise CockpitError("terminal.put returned no path", status_code=502)
        return {"path": landed, "filename": safe_name, "size": len(content)}

    async def send_keys(self, address, keys):
        return await self._rpc("terminal.keys", {"terminal": address, "keys": keys})

    async def interrupt_terminal(self, address):
        return await self._rpc("terminal.interrupt", {"terminal": address})

    async def kill_terminal(self, address):
        return await self._rpc("terminal.kill", {"terminal": address})

    async def remove_terminal(self, address):
        return await self._rpc("terminal.rm", {"terminal": address})

    async def keep_terminal(self, address, keep):
        return await self._rpc("terminal.keep", {"terminal": address, "keep": keep})

    async def label_terminal(self, address, labels):
        return await self._rpc("terminal.label", {"terminal": address, "labels": labels})

    async def list_templates(self):
        return await self._rpc("templates.list")

    async def list_machines(self):
        return await self._rpc("machine.list")

    async def machine_exec(
        self,
        argv: list[str] | None = None,
        *,
        line: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        input: bytes | None = None,
        on: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self._call_client(
            lambda client: client.machine_exec(
                argv=argv,
                line=line,
                cwd=cwd,
                env=env,
                input=input,
                on=on,
                timeout=timeout,
            ),
            retry_on_disconnect=False,
        )

    async def file_read(
        self,
        path: str,
        *,
        cwd: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        return await self._call_client(
            lambda client: client.file_read(
                path,
                cwd=cwd,
                offset=offset,
                limit=limit,
                on=on,
            ),
            retry_on_disconnect=True,
        )

    async def file_write(
        self,
        path: str,
        data: bytes | str,
        *,
        cwd: str | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        return await self._call_client(
            lambda client: client.file_write(path, data, cwd=cwd, on=on),
            retry_on_disconnect=False,
        )

    async def probe_host_profile(
        self, *, on: str | None = None, refresh: bool = False
    ) -> dict[str, str]:
        """Probe and cache target machine OS/arch/home/shell profile."""
        profiles = getattr(self, "_host_profiles", None)
        if profiles is None:
            profiles = {}
            self._host_profiles = profiles
        key = on or ""
        if not refresh and key in profiles:
            return dict(profiles[key])
        profile = await probe_host_profile_via_exec(self.machine_exec, on=on)
        profiles[key] = dict(profile)
        return dict(profile)

    async def _resolve_host_home(self) -> Path:
        cached = getattr(self, "_host_home", None)
        if cached is not None:
            return cached
        result = await self.exec_probe(["sh", "-c", 'printf "%s\\n" "$HOME"'], timeout=5.0)
        text = str(result.get("text") or "").strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        raw_home = lines[-1] if lines else ""
        if (
            result.get("exit_code") not in (0, None)
            or not raw_home
            or not Path(raw_home).is_absolute()
        ):
            raise CockpitError(
                "Failed to resolve host home directory",
                status_code=502,
                code="core_rpc_error",
            )
        home = Path(raw_home)
        self._host_home = home
        return home

    async def run_terminal(
        self,
        argv=None,
        *,
        line=None,
        cwd=None,
        name=None,
        labels=None,
        env: Mapping[str, str] | None = None,
        parent=None,
        no_parent=False,
        keep=False,
        on: str | None = None,
    ):
        params: dict[str, Any] = {"no_parent": no_parent, "keep": keep}
        if argv is not None:
            params["argv"] = argv
        if line is not None:
            params["line"] = line
        if on is not None:
            params["on"] = on
        effective_labels = dict(labels) if isinstance(labels, dict) else {}
        if isinstance(name, str) and name.strip():
            # Keep user-facing display names in aihead.name so herdr-core's strict
            # unique lowercase terminal name rules never reject mixed-case or repeated names.
            effective_labels.setdefault("aihead.name", name.strip())
        if cwd is not None:
            if not isinstance(cwd, str):
                raise CockpitError("cwd must be a string", status_code=400, code="bad_request")
            cleaned_cwd = cwd.strip()
            if "\0" in cleaned_cwd:
                raise CockpitError(
                    "Invalid working directory", status_code=400, code="bad_request"
                )
            if cleaned_cwd:
                if on is not None or self.is_remote:
                    if cleaned_cwd == "~" or cleaned_cwd.startswith(("~/", "~\\")):
                        profile = await self.probe_host_profile(on=on)
                        tail_parts = [
                            part
                            for part in cleaned_cwd[2:].replace("\\", "/").split("/")
                            if part
                        ]
                        if profile["os"] == "windows":
                            params["cwd"] = str(PureWindowsPath(profile["home"], *tail_parts))
                        else:
                            params["cwd"] = str(PurePosixPath(profile["home"], *tail_parts))
                    else:
                        params["cwd"] = cleaned_cwd
                elif Path("/.dockerenv").is_file():
                    if cleaned_cwd == "~" or cleaned_cwd.startswith("~/"):
                        host_home = await self._resolve_host_home()
                        params["cwd"] = str(host_home.joinpath(*Path(cleaned_cwd).parts[1:]))
                    else:
                        params["cwd"] = cleaned_cwd
                else:
                    params["cwd"] = str(Path(cleaned_cwd).expanduser())
        if effective_labels:
            params["labels"] = effective_labels
        if env is not None:
            if not isinstance(env, Mapping) or not all(
                isinstance(k, str) and k and isinstance(v, str) for k, v in env.items()
            ):
                raise CockpitError(
                    "env must be a mapping of non-empty string keys to string values",
                    status_code=400,
                    code="bad_request",
                )
            if env:
                params["env"] = dict(env)
        if parent is not None:
            params["parent"] = parent
        return await self._rpc("terminal.run", params)

    @staticmethod
    def _decode_exec_reply(reply: Any, *, separate_stderr: bool = False) -> dict[str, Any]:
        if not isinstance(reply, dict):
            raise CockpitError(
                "Invalid machine.exec response: expected a JSON object",
                status_code=502,
                code="core_rpc_error",
            )
        if reply.get("timed_out"):
            raise CockpitError("Host command timed out", status_code=504, code="probe_timeout")
        try:
            stdout_raw = base64.b64decode(reply["stdout"], validate=True)
            stderr_raw = base64.b64decode(reply["stderr"], validate=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise CockpitError(
                f"Invalid machine.exec response: {exc}",
                status_code=502,
                code="core_rpc_error",
            ) from exc
        code = reply.get("code")
        exit_code = code if code is not None else -1
        if separate_stderr:
            return {
                "exit_code": exit_code,
                "text": stdout_raw.decode(errors="replace"),
                "stderr": stderr_raw.decode(errors="replace"),
            }
        if stdout_raw and stderr_raw:
            output = stdout_raw + b"\n" + stderr_raw
        else:
            output = stdout_raw or stderr_raw
        return {
            "exit_code": exit_code,
            "text": output.decode(errors="replace"),
        }

    async def exec_probe(
        self, argv: list[str], *, timeout: float = 15.0, on: str | None = None
    ) -> dict[str, Any]:
        """Run a short-lived one-shot command on the connected Core host."""
        reply = await self.machine_exec(argv=argv, on=on, timeout=max(1.0, float(timeout)))
        return self._decode_exec_reply(reply, separate_stderr=False)

    async def exec_with_stdin(
        self,
        argv: list[str],
        payload: bytes,
        *,
        timeout: int = 20,
        on: str | None = None,
    ) -> dict[str, Any]:
        """Run a command on the Core host or a peer machine without putting its input in argv."""
        reply = await self.machine_exec(
            argv=argv,
            cwd=None if (os.name == "nt" or self.is_remote or on is not None) else "/",
            input=payload,
            on=on,
            timeout=float(timeout),
        )
        return self._decode_exec_reply(reply, separate_stderr=True)

    def _publish(self, event):
        self._events.append(event)
        for queue in tuple(self._subscribers):
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "resync", "reason": "slow_consumer"})
            else:
                queue.put_nowait(event)

    def recent_events(self):
        return list(self._events)

    async def subscribe_events(self):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        snapshot = self._snapshot
        history = list(self._events)
        try:
            if snapshot is not None:
                yield snapshot
            for event in history:
                if event is not snapshot:
                    yield event
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)

    async def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._events_loop())

    async def start_event_stream(self):
        await self.start()

    async def _events_loop(self):
        delays = (0.25, 1, 2, 5)
        failures = 0
        while True:
            client: FramedCoreClient | None = None
            stream: FramedEventStream | None = None
            try:
                client = await self._ensure_client()
                stream = await client.subscribe_events()
                self._event_stream = stream
                failures = 0
                self._snapshot = {"type": "snapshot", **stream.snapshot}
                self._publish(self._snapshot)
                async for msg in stream:
                    method = msg.get("method", "")
                    params = msg.get("params", {})
                    event = (
                        {"type": method, **params}
                        if isinstance(params, dict)
                        else {"type": method, "data": params}
                    )
                    if method == "missed" or method.endswith(".missed"):
                        raise CoreClientError("missed events")
                    self._publish(event)
                raise CoreClientError("event stream closed")
            except asyncio.CancelledError:
                raise
            except (CoreClientError, OSError, ValueError, TypeError) as exc:
                self._publish({"type": "resync", "reason": str(exc)})
                if client is not None and not client.connected:
                    await self._reset_client(client)
                await asyncio.sleep(delays[min(failures, len(delays) - 1)])
                failures += 1
            finally:
                if stream is not None:
                    await stream.aclose()
                    if self._event_stream is stream:
                        self._event_stream = None

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._event_stream is not None:
            await self._event_stream.aclose()
            self._event_stream = None
        async with self._lock:
            if self._conn is not None:
                await self._conn.aclose()
                self._conn = None

    async def open_pty_attach(
        self, address: str, *, cols: int = 120, rows: int = 36
    ) -> PtyAttachSession:
        clamped_cols = max(20, min(500, cols))
        clamped_rows = max(5, min(200, rows))
        client: FramedCoreClient | None = None
        try:
            client = await self._ensure_client()
            stream = await client.attach(address, cols=clamped_cols, rows=clamped_rows)
        except CoreRPCError as exc:
            raise PtyAttachUnavailableError(
                str(exc), status_code=503, code="attach_unavailable"
            ) from exc
        except (CoreClientError, OSError) as exc:
            if client is not None and not client.connected:
                await self._reset_client(client)
            raise PtyAttachUnavailableError(
                str(exc), status_code=503, code="attach_unavailable"
            ) from exc
        return PtyAttachSession(stream)
