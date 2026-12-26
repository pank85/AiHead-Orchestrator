"""Async binary framed client for ``hc connect`` (protocol generation 1)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
from collections.abc import AsyncIterator, Mapping, Sequence
from enum import IntEnum
from pathlib import Path
from typing import Any

from .core_client import CoreClientError, CoreRPCError

FRAME_HEADER = struct.Struct("<IBI")
CREDIT_PAYLOAD = struct.Struct("<I")
RESIZE_PAYLOAD = struct.Struct("<HH")
MAX_FRAME_PAYLOAD = 16 * 1024 * 1024
PROTOCOL_GENERATION = 1
_CHANNEL_QUEUE_MAX = 256
_CREDIT_HIGH_WATER = 128
_STDERR_TAIL_LIMIT = 4096


class FrameKind(IntEnum):
    """Wire frame kinds for the herdr-core framed protocol."""

    DATA = 0
    CREDIT = 1
    CLOSE = 2
    RESIZE = 3
    FOCUS = 4
    FACTS = 5
    AUTOMATIC_INPUT = 6


def encode_frame(channel: int, kind: int | FrameKind, payload: bytes = b"") -> bytes:
    """Encode a framed message: ``[channel u32 LE][kind u8][len u32 LE][payload]``."""
    if not isinstance(channel, int) or isinstance(channel, bool) or not 0 <= channel <= 0xFFFFFFFF:
        raise ValueError(f"invalid frame channel: {channel!r}")
    kind_val = int(kind)
    if isinstance(kind, bool) or not 0 <= kind_val <= 0xFF:
        raise ValueError(f"invalid frame kind: {kind!r}")
    if len(payload) > MAX_FRAME_PAYLOAD:
        raise ValueError(f"frame payload exceeds {MAX_FRAME_PAYLOAD} bytes")
    return FRAME_HEADER.pack(channel, kind_val, len(payload)) + payload


def decode_frame_header(data: bytes) -> tuple[int, FrameKind | int, int]:
    """Decode a 9-byte frame header into ``(channel, kind, length)``."""
    if len(data) != FRAME_HEADER.size:
        raise CoreClientError(f"invalid frame header length: {len(data)}")
    channel, raw_kind, length = FRAME_HEADER.unpack(data)
    if length > MAX_FRAME_PAYLOAD:
        raise CoreClientError(f"frame payload length {length} exceeds {MAX_FRAME_PAYLOAD} bytes")
    try:
        kind: FrameKind | int = FrameKind(raw_kind)
    except ValueError:
        kind = raw_kind
    return channel, kind, length


def encode_credit(num_bytes: int) -> bytes:
    """Encode a CREDIT frame payload (``<I`` bytes credited)."""
    if (
        not isinstance(num_bytes, int)
        or isinstance(num_bytes, bool)
        or not 0 <= num_bytes <= 0xFFFFFFFF
    ):
        raise ValueError(f"invalid credit byte count: {num_bytes!r}")
    return CREDIT_PAYLOAD.pack(num_bytes)


def encode_resize(cols: int, rows: int) -> bytes:
    """Encode a RESIZE frame payload (``<HH`` cols, rows)."""
    if (
        not isinstance(cols, int)
        or isinstance(cols, bool)
        or not isinstance(rows, int)
        or isinstance(rows, bool)
        or not 0 <= cols <= 0xFFFF
        or not 0 <= rows <= 0xFFFF
    ):
        raise ValueError(f"invalid resize dimensions: cols={cols!r}, rows={rows!r}")
    return RESIZE_PAYLOAD.pack(cols, rows)


class _ChannelInbox:
    """Per-channel frame buffer with credit-based backpressure tracking."""

    def __init__(self, channel: int) -> None:
        self.channel = channel
        self.queue: asyncio.Queue[tuple[FrameKind | int, bytes] | None] = asyncio.Queue(
            maxsize=_CHANNEL_QUEUE_MAX
        )
        self.deferred_credit: int = 0
        self.closed: bool = False


class FramedEventStream:
    """Async iterator of JSON-RPC notification dicts on an ``events.subscribe`` channel."""

    def __init__(
        self,
        client: FramedCoreClient,
        channel: int,
        inbox: _ChannelInbox,
        snapshot: dict[str, Any],
    ) -> None:
        self._client = client
        self.channel = channel
        self._inbox = inbox
        self.snapshot = snapshot
        self._closed = False
        self._buffer = bytearray()

    @property
    def closed(self) -> bool:
        return self._closed

    def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[dict[str, Any]]:
        try:
            while not self._closed:
                item = await self._inbox.queue.get()
                if item is None:
                    break
                kind, payload = item
                if kind == FrameKind.CLOSE:
                    break
                if kind != FrameKind.DATA:
                    continue
                self._client._flush_deferred_credit(self._inbox)
                self._buffer.extend(payload)
                while True:
                    nl = self._buffer.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(self._buffer[:nl]).strip()
                    del self._buffer[: nl + 1]
                    if not raw_line:
                        continue
                    try:
                        parsed = json.loads(raw_line)
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise CoreClientError("invalid JSON on event channel") from exc
                    if not isinstance(parsed, dict):
                        raise CoreClientError("invalid event notification payload")
                    yield parsed
            if self._buffer.strip():
                try:
                    parsed = json.loads(bytes(self._buffer))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise CoreClientError("invalid trailing JSON on event channel") from exc
                self._buffer.clear()
                if isinstance(parsed, dict):
                    yield parsed
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._client._close_channel(self.channel, send_close=not self._inbox.closed)


class FramedAttachStream:
    """Interactive raw PTY byte stream over a framed ``terminal.attach`` channel."""

    def __init__(
        self,
        client: FramedCoreClient,
        channel: int,
        inbox: _ChannelInbox,
        attach_result: dict[str, Any],
    ) -> None:
        self._client = client
        self.channel = channel
        self._inbox = inbox
        self.attach_result = attach_result
        self.closed = False

    async def read_chunks(self) -> AsyncIterator[bytes]:
        while not self.closed:
            item = await self._inbox.queue.get()
            if item is None:
                break
            kind, payload = item
            if kind == FrameKind.CLOSE:
                break
            if kind == FrameKind.DATA:
                self._client._flush_deferred_credit(self._inbox)
                if payload:
                    yield payload

    def write(self, data: bytes) -> None:
        """Send raw terminal input bytes on the attach channel."""
        if self.closed or not data:
            return
        for offset in range(0, len(data), MAX_FRAME_PAYLOAD):
            chunk = data[offset : offset + MAX_FRAME_PAYLOAD]
            self._client.send_frame_nowait(self.channel, FrameKind.DATA, chunk)

    def resize(self, cols: int, rows: int) -> None:
        """Send a ``RESIZE(<HH cols, rows)`` control frame on the attach channel."""
        if self.closed:
            return
        self._client.send_frame_nowait(self.channel, FrameKind.RESIZE, encode_resize(cols, rows))

    def send_focus(self, focused: bool) -> None:
        """Send a ``FOCUS`` control frame on the attach channel."""
        if self.closed:
            return
        self._client.send_frame_nowait(
            self.channel, FrameKind.FOCUS, b"\x01" if focused else b"\x00"
        )

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self._client._close_channel(self.channel, send_close=not self._inbox.closed)


class FramedCoreClient:
    """Multiplexed async binary framed client speaking to ``hc connect``.

    After a plain-mode ``hello(framed=True, generation=1)`` handshake, all
    subsequent traffic uses 9-byte ``<IBI`` binary frames:
    - Channel 0: concurrent JSON-RPC 2.0 requests and responses.
    - Event channels: ``events.subscribe`` JSON-line streams with ``CREDIT`` flow control.
    - Attach channels: ``terminal.attach`` raw PTY streams (DATA/RESIZE/CREDIT/CLOSE).
    """

    def __init__(
        self,
        *,
        executable: str = "hc",
        socket_path: str | Path | None = None,
        session: str | None = None,
        env: Mapping[str, str] | None = None,
        rpc_timeout: float = 10.0,
        command: Sequence[str] | None = None,
    ) -> None:
        if rpc_timeout <= 0:
            raise ValueError("rpc_timeout must be positive")
        self.executable = executable
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.session = session
        self._custom_env = dict(env) if env is not None else None
        self.rpc_timeout = rpc_timeout
        self._command = list(command) if command is not None else None

        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._drain_lock = asyncio.Lock()

        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._channels: dict[int, _ChannelInbox] = {}
        self._closed_channels: set[int] = set()
        self._ch0_buffer = bytearray()

        self.hello_result: dict[str, Any] | None = None
        self.features: frozenset[str] = frozenset()
        self.methods: frozenset[str] = frozenset()
        self._connected = False
        self._closed = False
        self._disconnect_reason: str | None = None

    @property
    def connected(self) -> bool:
        return self._connected and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    def _build_argv_and_env(self) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy() if self._custom_env is None else dict(self._custom_env)
        if self._command is not None:
            return list(self._command), env
        argv = [self.executable, "connect"]
        if self.socket_path is not None:
            for key in ("HC_SESSION", "HC_TERMINAL_SOCKET", "HC_TERMINAL_ID", "HC_SCOPE"):
                env.pop(key, None)
            env["HC_SOCKET"] = os.fspath(self.socket_path)
        elif self.session is not None:
            for key in (
                "HC_SOCKET",
                "HC_SESSION",
                "HC_TERMINAL_SOCKET",
                "HC_TERMINAL_ID",
                "HC_SCOPE",
            ):
                env.pop(key, None)
            argv.extend(["--session", self.session])
        else:
            for key in ("HC_TERMINAL_ID", "HC_SCOPE"):
                env.pop(key, None)
        return argv, env

    async def connect(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Spawn ``hc connect`` and complete the ``hello(framed=True, generation=1)`` handshake."""
        if self._connected and not self._closed and self.hello_result is not None:
            return self.hello_result
        if self._closed:
            raise CoreClientError("framed core client is closed")

        handshake_timeout = self.rpc_timeout if timeout is None else timeout
        if handshake_timeout <= 0:
            raise ValueError("timeout must be positive")

        argv, env = self._build_argv_and_env()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_FRAME_PAYLOAD,
                env=env,
            )
        except OSError as exc:
            raise CoreClientError(f"failed to start hc connect: {exc}") from exc

        assert process.stdin is not None and process.stdout is not None
        self._process = process
        if process.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(process.stderr))

        try:
            hello_id = self._next_id
            self._next_id += 1
            hello_line = (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": hello_id,
                        "method": "hello",
                        "params": {"framed": True, "generation": PROTOCOL_GENERATION},
                    },
                    allow_nan=False,
                ).encode("utf-8")
                + b"\n"
            )
            process.stdin.write(hello_line)
            await asyncio.wait_for(process.stdin.drain(), handshake_timeout)

            result = await asyncio.wait_for(
                self._read_hello_reply(process.stdout, hello_id), handshake_timeout
            )
            if not isinstance(result, dict) or result.get("framed") is not True:
                raise CoreClientError("herdr-core did not enter framed mode")
            self.hello_result = result
            self.features = frozenset(
                item for item in (result.get("features") or ()) if isinstance(item, str)
            )
            self.methods = frozenset(
                item for item in (result.get("methods") or ()) if isinstance(item, str)
            )
            self._connected = True
            self._reader_task = asyncio.create_task(self._read_loop())
            return result
        except asyncio.TimeoutError as exc:
            await self.aclose()
            raise CoreClientError(
                f"hc connect hello timed out after {handshake_timeout}s"
            ) from exc
        except CoreClientError:
            await self.aclose()
            raise
        except OSError as exc:
            await self.aclose()
            raise CoreClientError(f"hc connect handshake failed: {exc}") from exc

    async def _read_hello_reply(
        self, stdout: asyncio.StreamReader, expected_id: int
    ) -> dict[str, Any]:
        while True:
            try:
                line = await stdout.readline()
            except ValueError as exc:
                raise CoreClientError("hc connect hello response exceeds size limit") from exc
            if not line:
                detail = self._stderr_text()
                msg = "hc connect closed before hello reply"
                if detail:
                    msg = f"{msg}: {detail}"
                raise CoreClientError(msg)
            msg = self._parse_rpc_message(line)
            if "id" not in msg:
                continue
            if type(msg["id"]) is not int or msg["id"] != expected_id:
                continue
            return self._extract_rpc_result(msg)

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        try:
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > _STDERR_TAIL_LIMIT:
                    del self._stderr_tail[: len(self._stderr_tail) - _STDERR_TAIL_LIMIT]
        except (asyncio.CancelledError, OSError):
            return

    def _stderr_text(self) -> str:
        return bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()

    @staticmethod
    def _parse_rpc_message(raw: bytes) -> dict[str, Any]:
        try:
            msg = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CoreClientError("invalid JSON from hc connect") from exc
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise CoreClientError("invalid JSON-RPC message from hc connect")
        return msg

    @staticmethod
    def _extract_rpc_result(msg: dict[str, Any]) -> Any:
        if ("result" in msg) == ("error" in msg):
            raise CoreClientError("invalid JSON-RPC response")
        if "error" in msg:
            error = msg["error"]
            if (
                not isinstance(error, dict)
                or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise CoreClientError("invalid JSON-RPC error")
            raise CoreRPCError(error["code"], error["message"], error.get("data"))
        return msg["result"]

    def send_frame_nowait(
        self, channel: int, kind: int | FrameKind, payload: bytes = b""
    ) -> None:
        """Write one complete frame to stdin without awaiting drain."""
        if self._closed or not self._connected or self._process is None:
            raise CoreClientError(self._disconnect_reason or "framed core client is closed")
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            raise CoreClientError(self._disconnect_reason or "framed core stdin is closed")
        frame = encode_frame(channel, kind, payload)
        try:
            stdin.write(frame)
        except (OSError, ConnectionError) as exc:
            raise CoreClientError(f"failed writing frame: {exc}") from exc

    async def send_frame(
        self, channel: int, kind: int | FrameKind, payload: bytes = b""
    ) -> None:
        """Write one complete frame to stdin and flush backpressure."""
        self.send_frame_nowait(channel, kind, payload)
        assert self._process is not None and self._process.stdin is not None
        async with self._drain_lock:
            if self._closed or self._process.stdin.is_closing():
                return
            try:
                await self._process.stdin.drain()
            except (OSError, ConnectionError) as exc:
                raise CoreClientError(f"failed flushing frame: {exc}") from exc

    async def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Send a JSON-RPC 2.0 request on channel 0 and await its matching response."""
        if not self.connected:
            raise CoreClientError(self._disconnect_reason or "framed core client is not connected")
        call_timeout = self.rpc_timeout if timeout is None else timeout
        if call_timeout <= 0:
            raise ValueError("timeout must be positive")

        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": {} if params is None else dict(params),
            },
            allow_nan=False,
        ).encode("utf-8")

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future
        try:
            await self.send_frame(0, FrameKind.DATA, payload)
            return await asyncio.wait_for(future, call_timeout)
        except asyncio.TimeoutError as exc:
            raise CoreClientError(f"framed RPC {method!r} timed out after {call_timeout}s") from exc
        finally:
            self._pending.pop(req_id, None)

    def _get_or_create_inbox(self, channel: int) -> _ChannelInbox:
        inbox = self._channels.get(channel)
        if inbox is None:
            inbox = _ChannelInbox(channel)
            self._channels[channel] = inbox
        return inbox

    def _flush_deferred_credit(self, inbox: _ChannelInbox) -> None:
        if (
            inbox.deferred_credit > 0
            and not inbox.closed
            and inbox.queue.qsize() < _CREDIT_HIGH_WATER
            and self.connected
        ):
            amount = inbox.deferred_credit
            inbox.deferred_credit = 0
            try:
                self.send_frame_nowait(inbox.channel, FrameKind.CREDIT, encode_credit(amount))
            except CoreClientError:
                pass

    def _dispatch_channel0_data(self, payload: bytes) -> None:
        if not self._ch0_buffer:
            stripped = payload.strip()
            if not stripped:
                return
            if b"\n" not in stripped:
                self._handle_channel0_message(self._parse_rpc_message(stripped))
                return
        self._ch0_buffer.extend(payload)
        while True:
            nl = self._ch0_buffer.find(b"\n")
            if nl >= 0:
                line = bytes(self._ch0_buffer[:nl]).strip()
                del self._ch0_buffer[: nl + 1]
                if line:
                    self._handle_channel0_message(self._parse_rpc_message(line))
                continue
            trailing = bytes(self._ch0_buffer).strip()
            if not trailing:
                self._ch0_buffer.clear()
                break
            try:
                msg = self._parse_rpc_message(trailing)
            except CoreClientError:
                break
            self._ch0_buffer.clear()
            self._handle_channel0_message(msg)
            break

    def _handle_channel0_message(self, msg: dict[str, Any]) -> None:
        if "id" not in msg:
            return
        req_id = msg["id"]
        if type(req_id) is not int:
            return
        future = self._pending.get(req_id)
        if future is None or future.done():
            return
        try:
            result = self._extract_rpc_result(msg)
        except CoreClientError as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)

    def _dispatch_stream_frame(
        self, channel: int, kind: FrameKind | int, payload: bytes
    ) -> None:
        if channel in self._closed_channels:
            if kind == FrameKind.CLOSE:
                self._closed_channels.discard(channel)
            return
        inbox = self._get_or_create_inbox(channel)
        if inbox.closed:
            return
        if kind == FrameKind.CLOSE:
            inbox.closed = True
            self._enqueue_sentinel(inbox, (FrameKind.CLOSE, payload))
            return
        if kind == FrameKind.DATA and payload:
            try:
                inbox.queue.put_nowait((kind, payload))
            except asyncio.QueueFull:
                # Defer credit until the consumer drains; dropping would corrupt PTY/JSON.
                inbox.deferred_credit += len(payload)
                return
            if inbox.queue.qsize() < _CREDIT_HIGH_WATER:
                try:
                    self.send_frame_nowait(channel, FrameKind.CREDIT, encode_credit(len(payload)))
                except CoreClientError:
                    pass
            else:
                inbox.deferred_credit += len(payload)

    @staticmethod
    def _enqueue_sentinel(
        inbox: _ChannelInbox, item: tuple[FrameKind | int, bytes] | None
    ) -> None:
        try:
            inbox.queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                inbox.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                inbox.queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        stdout = self._process.stdout
        reason = "framed connection closed"
        try:
            while not self._closed:
                try:
                    raw_header = await stdout.readexactly(FRAME_HEADER.size)
                except asyncio.IncompleteReadError as exc:
                    if exc.partial:
                        reason = "framed connection truncated mid-header"
                    else:
                        detail = self._stderr_text()
                        reason = (
                            f"framed connection closed: {detail}"
                            if detail
                            else "framed connection closed"
                        )
                    break
                channel, kind, length = decode_frame_header(raw_header)
                try:
                    payload = await stdout.readexactly(length) if length else b""
                except asyncio.IncompleteReadError:
                    reason = "framed connection truncated mid-payload"
                    break
                if channel == 0:
                    if kind == FrameKind.DATA:
                        self._dispatch_channel0_data(payload)
                    elif kind == FrameKind.CLOSE:
                        reason = "channel 0 closed by peer"
                        break
                else:
                    self._dispatch_stream_frame(channel, kind, payload)
        except asyncio.CancelledError:
            raise
        except (CoreClientError, OSError) as exc:
            reason = str(exc)
        finally:
            self._fail_all(reason)

    def _fail_all(self, reason: str) -> None:
        if self._disconnect_reason is None:
            self._disconnect_reason = reason
        self._connected = False
        err = CoreClientError(reason)
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(err)
        self._pending.clear()
        for inbox in list(self._channels.values()):
            inbox.closed = True
            self._enqueue_sentinel(inbox, None)

    async def _close_channel(self, channel: int, *, send_close: bool) -> None:
        inbox = self._channels.pop(channel, None)
        if inbox is not None:
            inbox.closed = True
            self._enqueue_sentinel(inbox, None)
        if send_close and self.connected:
            self._closed_channels.add(channel)
            try:
                await self.send_frame(channel, FrameKind.CLOSE, b"")
            except CoreClientError:
                self._closed_channels.discard(channel)

    async def subscribe_events(
        self,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> FramedEventStream:
        """Call ``events.subscribe`` and return a credit-managed event stream."""
        result = await self.call("events.subscribe", params or {}, timeout=timeout)
        if not isinstance(result, dict):
            raise CoreClientError("events.subscribe returned non-object result")
        channel = result.get("channel")
        if type(channel) is not int or channel <= 0:
            raise CoreClientError("events.subscribe did not return a framed channel")
        self._closed_channels.discard(channel)
        inbox = self._get_or_create_inbox(channel)
        return FramedEventStream(self, channel, inbox, result)

    async def attach(
        self,
        terminal: str,
        *,
        cols: int = 120,
        rows: int = 36,
        history: int = 0,
        observe: bool = False,
        timeout: float | None = None,
    ) -> FramedAttachStream:
        """Call ``terminal.attach`` and return a raw PTY framed stream."""
        params: dict[str, Any] = {
            "terminal": terminal,
            "cols": cols,
            "rows": rows,
        }
        if history:
            params["history"] = history
        if observe:
            params["observe"] = True
        result = await self.call("terminal.attach", params, timeout=timeout)
        if not isinstance(result, dict):
            raise CoreClientError("terminal.attach returned non-object result")
        channel = result.get("channel")
        if type(channel) is not int or channel <= 0:
            raise CoreClientError("terminal.attach did not return a framed channel")
        self._closed_channels.discard(channel)
        inbox = self._get_or_create_inbox(channel)
        return FramedAttachStream(self, channel, inbox, result)

    async def machine_exec(
        self,
        *,
        argv: Sequence[str] | None = None,
        line: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        input: bytes | None = None,
        on: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run a command without a terminal via ``machine.exec``."""
        params: dict[str, Any] = {}
        if argv is not None:
            params["argv"] = list(argv)
        if line is not None:
            params["line"] = line
        if cwd is not None:
            params["cwd"] = cwd
        if env is not None:
            params["env"] = dict(env)
        if input is not None:
            params["input"] = base64.b64encode(input).decode("ascii")
        if on is not None:
            params["on"] = on
        if timeout is not None:
            params["timeout"] = float(timeout)
        rpc_timeout = max(self.rpc_timeout, (float(timeout) if timeout is not None else 60.0) + 5.0)
        return await self.call("machine.exec", params, timeout=rpc_timeout)

    async def file_read(
        self,
        path: str,
        *,
        cwd: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        on: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Read a file on the core host or a peer machine via ``file.read``."""
        params: dict[str, Any] = {"path": path}
        if cwd is not None:
            params["cwd"] = cwd
        if offset is not None:
            params["offset"] = offset
        if limit is not None:
            params["limit"] = limit
        if on is not None:
            params["on"] = on
        return await self.call("file.read", params, timeout=timeout)

    async def file_write(
        self,
        path: str,
        data: bytes | str,
        *,
        cwd: str | None = None,
        on: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Write a file atomically on the core host or a peer machine via ``file.write``."""
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        params: dict[str, Any] = {
            "path": path,
            "data": base64.b64encode(raw).decode("ascii"),
        }
        if cwd is not None:
            params["cwd"] = cwd
        if on is not None:
            params["on"] = on
        return await self.call("file.write", params, timeout=timeout)

    async def terminal_put(
        self,
        terminal: str,
        name: str,
        data: bytes,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Upload a file beside a live terminal via ``terminal.put``."""
        params = {
            "terminal": terminal,
            "name": name,
            "data": base64.b64encode(data).decode("ascii"),
        }
        return await self.call("terminal.put", params, timeout=timeout)

    async def aclose(self) -> None:
        """Close the framed connection, cancel background tasks, and reap the subprocess."""
        if self._closed:
            return
        self._closed = True
        self._fail_all("framed core client closed")

        process = self._process
        self._process = None
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass

        tasks = [task for task in (self._reader_task, self._stderr_task) if task is not None]
        self._reader_task = None
        self._stderr_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        if process is not None:
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(process.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        await process.wait()
            else:
                await process.wait()

        self._channels.clear()
        self._closed_channels.clear()

    async def __aenter__(self) -> FramedCoreClient:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
