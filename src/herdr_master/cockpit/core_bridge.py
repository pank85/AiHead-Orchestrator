"""Pinned Core RPC, event fanout and optional interactive attach."""

from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import os
import pty
import shutil
import signal
import struct
import tempfile
import termios
from collections import deque
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from herdr_master.herdr.core_client import (
    CoreClientError,
    CoreEndpoint,
    CoreRPCError,
    open_pinned_endpoint,
    pin_endpoint,
    resolve_pinned_socket,
    resolve_session_socket,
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
    def __init__(self, fd: int, process: asyncio.subprocess.Process) -> None:
        self.fd = fd
        self.process = process
        self.closed = False
        os.set_blocking(fd, False)

    async def read_chunks(self) -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        while not self.closed:
            ready = loop.create_future()
            loop.add_reader(
                self.fd, lambda future=ready: not future.done() and future.set_result(None)
            )
            try:
                await ready
                try:
                    data = os.read(self.fd, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not data:
                    break
                yield data
            finally:
                loop.remove_reader(self.fd)

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def resize(self, cols: int, rows: int) -> None:
        cols, rows = max(20, min(500, cols)), max(5, min(200, rows))
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        if self.process.returncode is None:
            try:
                os.killpg(self.process.pid, signal.SIGWINCH)
            except ProcessLookupError:
                pass

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        os.close(self.fd)
        if self.process.returncode is None:
            try:
                self.process.send_signal(signal.SIGHUP)
                await asyncio.wait_for(self.process.wait(), 1)
            except asyncio.TimeoutError:
                self.process.terminate()
            except ProcessLookupError:
                pass
        await self.process.wait()


_READ_ONLY_METHODS = frozenset(
    {
        "hello",
        "server.status",
        "terminal.list",
        "terminal.get",
        "terminal.read",
        "templates.list",
        "machine.list",
    }
)


class CoreBridge:
    def __init__(
        self,
        *,
        socket_path: Path | None = None,
        session: str | None = None,
        executable: str = "hc",
        rpc_timeout: float = 10.0,
    ) -> None:
        self.endpoint = resolve_cockpit_socket(socket_path, session)
        self.socket_path = self.endpoint.socket_path
        self.executable = executable
        self.rpc_timeout = rpc_timeout
        self._lock = asyncio.Lock()
        self._conn = None
        self._event_conn = None
        self._task = None
        self._events: deque[dict[str, Any]] = deque(maxlen=100)
        self._subscribers: set[asyncio.Queue] = set()
        self._snapshot = None
        self._host_home: Path | None = None

    async def _open(self):
        return await open_pinned_endpoint(self.endpoint, timeout=self.rpc_timeout)

    async def _rpc(self, method: str, params: dict | None = None) -> dict[str, Any]:
        async with self._lock:
            for attempt in range(2):
                try:
                    if self._conn is not None and (
                        self._conn._closed
                        or self._conn._reader.at_eof()
                        or self._conn._writer.is_closing()
                    ):
                        await self._conn.aclose()
                        self._conn = None
                    if self._conn is None:
                        self._conn = await self._open()
                    return await self._conn.call(method, params)
                except CoreRPCError as exc:
                    message = str(exc)
                    missing = (
                        "not found" in message.lower() or "unknown terminal" in message.lower()
                    )
                    raise CockpitError(
                        message, status_code=404 if missing else 502, code="core_rpc_error"
                    ) from exc
                except (CoreClientError, OSError) as exc:
                    if self._conn is not None:
                        await self._conn.aclose()
                        self._conn = None
                    if method not in _READ_ONLY_METHODS or attempt:
                        raise CockpitError(
                            str(exc), status_code=503, code="core_unavailable"
                        ) from exc
            raise AssertionError("unreachable")

    async def status(self):
        status = await self._rpc("server.status")
        machines = await self.list_machines()
        return {"status": status, "machines": machines, "socket_path": str(self.socket_path)}

    async def list_terminals(self, *, all_terminals=True, labels=None):
        return await self._rpc(
            "terminal.list",
            {"all": all_terminals, **({"labels": labels} if labels is not None else {})},
        )

    async def get_terminal(self, address):
        return await self._rpc("terminal.get", {"terminal": address})

    async def read_terminal(self, address, *, lines=200):
        return await self._rpc("terminal.read", {"terminal": address, "lines": lines})

    async def send_terminal(self, address, text, *, force=False):
        return await self._rpc("terminal.send", {"terminal": address, "text": text, "force": force})

    async def put_file(self, address: str, filename: str, content: bytes) -> dict:
        if len(content) > 10 * 1024 * 1024:
            raise CockpitError("File too large", status_code=413, code="file_too_large")
        safe_name = filename.replace("\\", "/").replace("\0", "").split("/")[-1]
        if safe_name in {"", ".", ".."}:
            safe_name = "paste.png"
        env = os.environ.copy()
        env.pop("HC_SESSION", None)
        env["HC_SOCKET"] = str(self.socket_path)
        try:
            with tempfile.TemporaryDirectory(prefix="cockpit-put-") as directory:
                path = Path(directory) / safe_name
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                process = await asyncio.create_subprocess_exec(
                    _resolve_executable(self.executable),
                    "put",
                    address,
                    str(path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                stdout, stderr = await process.communicate()
                if process.returncode:
                    raise CockpitError(
                        stderr.decode(errors="replace").strip() or "hc put failed", status_code=502
                    )
                raw_output = stdout.decode(errors="replace").strip()
                landed = raw_output
                if raw_output.startswith("{"):
                    try:
                        parsed = json.loads(raw_output)
                        if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
                            landed = parsed["path"].strip()
                    except ValueError:
                        pass
                if not landed:
                    raise CockpitError("hc put returned no path", status_code=502)
                return {"path": landed, "filename": safe_name, "size": len(content)}
        except OSError as exc:
            raise CockpitError(str(exc), status_code=503, code="core_unavailable") from exc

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
        parent=None,
        no_parent=False,
        keep=False,
    ):
        params: dict[str, Any] = {"no_parent": no_parent, "keep": keep}
        if argv is not None:
            params["argv"] = argv
        if line is not None:
            params["line"] = line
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
                if Path("/.dockerenv").is_file():
                    if cleaned_cwd == "~" or cleaned_cwd.startswith("~/"):
                        host_home = await self._resolve_host_home()
                        params["cwd"] = str(host_home.joinpath(*Path(cleaned_cwd).parts[1:]))
                    else:
                        params["cwd"] = cleaned_cwd
                else:
                    params["cwd"] = str(Path(cleaned_cwd).expanduser())
        if effective_labels:
            params["labels"] = effective_labels
        if parent is not None:
            params["parent"] = parent
        return await self._rpc("terminal.run", params)

    async def exec_probe(self, argv: list[str], *, timeout: float = 15.0) -> dict[str, Any]:
        """Run a short-lived one-shot command on the connected Core host and clean it up."""
        created = await self.run_terminal(
            argv=argv,
            no_parent=True,
            keep=True,
            labels={"aihead.probe": "1"},
        )
        address = str(
            created.get("address")
            or created.get("addr")
            or created.get("id")
            or (created.get("terminal") or {}).get("address")
            or ""
        ).strip()
        if not address:
            raise CockpitError("Core did not return a terminal address for host probe", status_code=502)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(1.0, float(timeout))
        exit_code: int | None = None
        finished = False
        try:
            while loop.time() < deadline:
                info = await self.get_terminal(address)
                term = info.get("terminal") if isinstance(info.get("terminal"), dict) else info
                if term.get("state") == "finished" or term.get("exit_code") is not None:
                    exit_code = term.get("exit_code")
                    finished = True
                    break
                await asyncio.sleep(0.15)
            if not finished:
                try:
                    await self.kill_terminal(address)
                except Exception:
                    pass
                raise CockpitError("Host command timed out", status_code=504, code="probe_timeout")
            read = await self.read_terminal(address, lines=500)
            return {
                "exit_code": exit_code if exit_code is not None else 0,
                "text": str(read.get("text") or ""),
            }
        finally:
            try:
                await self.remove_terminal(address)
            except Exception:
                pass

    async def exec_with_stdin(
        self, argv: list[str], payload: bytes, *, timeout: int = 20
    ) -> dict[str, Any]:
        """Run a command on the Core host without putting its input in argv."""
        env = os.environ.copy()
        for key in ("HC_SESSION", "HC_TERMINAL_SOCKET", "HC_TERMINAL_ID", "HC_SCOPE"):
            env.pop(key, None)
        env["HC_SOCKET"] = str(self.socket_path)
        try:
            if pin_endpoint(self.socket_path) != self.endpoint:
                raise CoreClientError("pinned core socket was replaced")
            process = await asyncio.create_subprocess_exec(
                _resolve_executable(self.executable),
                "exec", "--json", "--stdin", "--cwd", "/", "--timeout", str(timeout),
                "--", *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except (CoreClientError, OSError) as exc:
            raise CockpitError(str(exc), status_code=503, code="core_unavailable") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout + 5)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise CockpitError(
                "Host command timed out", status_code=504, code="probe_timeout"
            ) from exc

        try:
            reply = json.loads(stdout)
            if not isinstance(reply, dict):
                raise ValueError("expected a JSON object")
            error = reply.get("error")
            if isinstance(error, dict):
                unavailable = error.get("kind") == "unavailable"
                raise CockpitError(
                    error.get("message") or "hc exec failed",
                    status_code=503 if unavailable else 502,
                    code="core_unavailable" if unavailable else "core_rpc_error",
                )
            if process.returncode or "code" not in reply:
                raise ValueError("hc exec failed")
            if reply.get("timed_out"):
                raise CockpitError("Host command timed out", status_code=504, code="probe_timeout")
            output = b"\n".join(
                base64.b64decode(reply[key], validate=True) for key in ("stdout", "stderr")
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CockpitError(
                stderr.decode(errors="replace").strip() or f"Invalid hc exec response: {exc}",
                status_code=502,
                code="core_rpc_error",
            ) from exc
        return {
            "exit_code": reply["code"] if reply["code"] is not None else -1,
            "text": output.decode(errors="replace"),
        }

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
        queue = asyncio.Queue(maxsize=256)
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
            try:
                self._event_conn = await self._open()
                snapshot = await self._event_conn.call("events.subscribe", {"docs": True})
                self._snapshot = {"type": "snapshot", **snapshot}
                self._publish(self._snapshot)
                while True:
                    line = await self._event_conn._reader.readline()
                    if not line:
                        raise CoreClientError("event stream closed")
                    msg = json.loads(line)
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
            except asyncio.CancelledError:
                raise
            except (CoreClientError, OSError, ValueError, TypeError) as exc:
                self._publish({"type": "resync", "reason": str(exc)})
                await asyncio.sleep(delays[min(failures, len(delays) - 1)])
                failures += 1
            finally:
                if self._event_conn is not None:
                    await self._event_conn.aclose()
                    self._event_conn = None

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        async with self._lock:
            if self._conn is not None:
                await self._conn.aclose()
                self._conn = None

    async def open_pty_attach(
        self, address: str, *, cols: int = 120, rows: int = 36
    ) -> PtyAttachSession:
        master, slave = pty.openpty()
        env = os.environ.copy()
        for key in ("HC_SESSION", "HC_SOCKET", "HC_TERMINAL_ID", "HC_SCOPE"):
            env.pop(key, None)
        env.update(HC_TERMINAL_SOCKET=str(self.socket_path), TERM="xterm-256color")
        try:
            fcntl.ioctl(
                master,
                termios.TIOCSWINSZ,
                struct.pack("HHHH", max(5, min(200, rows)), max(20, min(500, cols)), 0, 0),
            )
            process = await asyncio.create_subprocess_exec(
                _resolve_executable(self.executable),
                "attach",
                address,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                env=env,
            )
        except (OSError, ValueError) as exc:
            os.close(master)
            raise PtyAttachUnavailableError(
                str(exc), status_code=503, code="attach_unavailable"
            ) from exc
        finally:
            os.close(slave)
        session = PtyAttachSession(master, process)
        await asyncio.sleep(0.1)
        if process.returncode is not None:
            await session.aclose()
            raise PtyAttachUnavailableError(
                "hc attach exited immediately", status_code=503, code="attach_unavailable"
            )
        return session
