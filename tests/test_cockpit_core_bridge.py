"""Unit tests for CoreBridge framed wiring, cross-OS import safety, and encoded peer routing."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import struct
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from herdr_master.cockpit import core_bridge
from herdr_master.cockpit.core_bridge import (
    CoreBridge,
    PtyAttachSession,
    PtyAttachUnavailableError,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.herdr import core_client
from herdr_master.herdr.framed_client import FramedCoreClient

_FAKE_BRIDGE_SERVER = textwrap.dedent(
    """
    import base64
    import json
    import struct
    import sys

    HDR = struct.Struct("<IBI")
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    def read_exact(n):
        buf = bytearray()
        while len(buf) < n:
            chunk = stdin.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def write_frame(ch, kind, payload=b""):
        stdout.write(HDR.pack(ch, kind, len(payload)) + payload)
        stdout.flush()

    def write_rpc(msg):
        write_frame(0, 0, json.dumps(msg).encode("utf-8"))

    hello = json.loads(stdin.readline())
    stdout.write(json.dumps({
        "jsonrpc": "2.0",
        "id": hello["id"],
        "result": {
            "framed": True,
            "generation": 1,
            "version": "0.1.23",
            "core": {"id": "bridge-core", "name": "bridge-host"},
            "features": ["framed", "attach", "events"],
            "methods": [],
        },
    }).encode() + b"\\n")
    stdout.flush()

    next_ch = 1
    resizes = []
    closed_channels = []

    while True:
        raw_hdr = read_exact(9)
        if raw_hdr is None:
            break
        ch, kind, length = HDR.unpack(raw_hdr)
        payload = read_exact(length) if length else b""
        if payload is None:
            break

        if ch == 0 and kind == 0:
            req = json.loads(payload)
            rid = req["id"]
            method = req["method"]
            params = req.get("params") or {}
            if method == "terminal.attach":
                if params.get("terminal") == "missing":
                    write_rpc({
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {
                            "code": -32000,
                            "message": "not_found",
                            "data": {"kind": "not_found"},
                        },
                    })
                    continue
                att_ch = next_ch
                next_ch += 1
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "channel": att_ch,
                        "terminal": {"address": params["terminal"]},
                        "resize_notifications": False,
                        "automatic_input": True,
                    },
                })
                paint = f"ATTACH:{params['terminal']}:{params['cols']}x{params['rows']}"
                write_frame(att_ch, 0, paint.encode())
            elif method == "events.subscribe":
                ev_ch = next_ch
                next_ch += 1
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "channel": ev_ch,
                        "seq": 1,
                        "terminals": [{"address": "vps/t3"}],
                    },
                })
                ev = json.dumps({
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"seq": 2, "type": "title", "terminal": "vps/t3"},
                }).encode() + b"\\n"
                write_frame(ev_ch, 0, ev)
            elif method == "machine.exec":
                raw_in = base64.b64decode(params["input"]) if params.get("input") else b""
                joined = ",".join(params.get("argv") or [])
                out = (joined + ":" + raw_in.decode("utf-8", errors="replace")).encode()
                write_rpc({
                    "jsonrpc": "2.0", "id": rid,
                    "result": {
                        "code": 0,
                        "stdout": base64.b64encode(out).decode("ascii"),
                        "stderr": "",
                        "timed_out": False,
                        "truncated": False,
                        "ms": 3,
                    },
                })
            elif method == "file.read":
                write_rpc({
                    "jsonrpc": "2.0", "id": rid,
                    "result": {"text": "line1\\n", "first": 1, "last": 1, "lines": 1},
                })
            elif method == "file.write":
                raw = base64.b64decode(params["data"])
                write_rpc({
                    "jsonrpc": "2.0", "id": rid,
                    "result": {"path": params["path"], "bytes": len(raw)},
                })
            elif method == "terminal.put":
                raw = base64.b64decode(params["data"])
                landed = f"/files/{params['terminal']}/{params['name']}"
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"path": landed, "bytes": len(raw)},
                })
            elif method == "debug.state":
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"resizes": resizes, "closed": closed_channels},
                })
            else:
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"method": method, "params": params},
                })
        else:
            if kind == 0:
                write_frame(ch, 0, b"IN:" + payload)
            elif kind == 3 and len(payload) == 4:
                resizes.append(list(struct.unpack("<HH", payload)))
            elif kind == 2:
                closed_channels.append(ch)
                write_frame(ch, 2, b"")
    """
)


def test_core_bridge_has_no_posix_only_imports_and_core_client_intact():
    src = Path(core_bridge.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"pty", "fcntl", "termios"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in forbidden
        elif isinstance(node, ast.ImportFrom):
            assert node.module not in forbidden

    # Leave open_pinned_core intact in core_client.py for other callers.
    assert callable(core_client.open_pinned_core)
    assert callable(core_client.open_pinned_endpoint)


def test_core_bridge_windows_init_does_not_require_unix_socket(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(core_bridge.os, "name", "nt")
    bridge = CoreBridge(session="win-session")
    assert bridge.endpoint is None
    assert bridge.socket_path is None
    assert bridge.session == "win-session"


def test_core_bridge_posix_init_without_xdg_or_socket_falls_back_to_framed_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if core_bridge.os.name == "nt":
        pytest.skip("POSIX fallback test")
    for key in ("XDG_RUNTIME_DIR", "HC_SOCKET", "HC_TERMINAL_SOCKET", "HC_SESSION"):
        monkeypatch.delenv(key, raising=False)

    # Unset XDG_RUNTIME_DIR falls back cleanly to framed hc connect --session default.
    bridge = CoreBridge()
    assert bridge.endpoint is None
    assert bridge.socket_path is None
    assert bridge.session == "default"

    # Explicit session with unset XDG_RUNTIME_DIR preserves the requested session.
    custom = CoreBridge(session="dev")
    assert custom.endpoint is None
    assert custom.socket_path is None
    assert custom.session == "dev"

    # Existing XDG_RUNTIME_DIR without a running Core socket also falls back cleanly.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    missing_sock_bridge = CoreBridge()
    assert missing_sock_bridge.endpoint is None
    assert missing_sock_bridge.socket_path is None
    assert missing_sock_bridge.session == "default"

    # Explicit --socket, ambiguous HC_SOCKET, and invalid HC_SESSION still fail closed.
    with pytest.raises(core_client.CoreClientError, match="socket path is missing"):
        CoreBridge(socket_path=tmp_path / "missing.sock")

    monkeypatch.setenv("HC_SOCKET", str(tmp_path / "ambiguous.sock"))
    with pytest.raises(core_client.CoreClientError, match="ambiguous endpoint"):
        CoreBridge()
    monkeypatch.delenv("HC_SOCKET")

    monkeypatch.setenv("HC_SESSION", "../bad")
    with pytest.raises(core_client.CoreClientError, match="explicit socket required"):
        CoreBridge()


@pytest.mark.asyncio
async def test_core_bridge_framed_attach_events_exec_file_and_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    script = tmp_path / "fake_bridge_server.py"
    script.write_text(_FAKE_BRIDGE_SERVER, encoding="utf-8")

    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")

    async def fake_open() -> FramedCoreClient:
        client = FramedCoreClient(command=[sys.executable, str(script)], rpc_timeout=5.0)
        await client.connect()
        return client

    monkeypatch.setattr(bridge, "_open", fake_open)

    try:
        # Interactive framed attach
        attach = await bridge.open_pty_attach("vps/t3", cols=95, rows=28)
        assert isinstance(attach, PtyAttachSession)
        chunks = attach.read_chunks()
        assert await asyncio.wait_for(anext(chunks), 2.0) == b"ATTACH:vps/t3:95x28"
        attach.write(b"pwd\n")
        assert await asyncio.wait_for(anext(chunks), 2.0) == b"IN:pwd\n"
        # Resize clamps to [20..500] x [5..200]
        attach.resize(10, 999)
        attach.resize(140, 40)
        await attach.aclose()
        assert attach.closed

        state = await bridge._rpc("debug.state")
        assert state["resizes"] == [[20, 200], [140, 40]]
        assert attach.channel in state["closed"]

        # Unavailable attach maps to PtyAttachUnavailableError
        with pytest.raises(PtyAttachUnavailableError):
            await bridge.open_pty_attach("missing")

        # Event subscription over framed channel
        await bridge.start()
        sub = bridge.subscribe_events()
        snap = await asyncio.wait_for(anext(sub), 2.0)
        assert snap["type"] == "snapshot"
        assert snap["terminals"] == [{"address": "vps/t3"}]
        ev = await asyncio.wait_for(anext(sub), 2.0)
        assert ev["type"] == "title" and ev["terminal"] == "vps/t3"
        await sub.aclose()

        # machine_exec / exec_probe / exec_with_stdin
        probe = await bridge.exec_probe(["echo", "ok"])
        assert probe == {"exit_code": 0, "text": "echo,ok:"}
        with_in = await bridge.exec_with_stdin(["cat"], b"payload")
        assert with_in == {"exit_code": 0, "text": "cat:payload", "stderr": ""}

        # file_read / file_write
        fread = await bridge.file_read("/etc/hosts", on="vps")
        assert fread["text"] == "line1\n"
        fwrite = await bridge.file_write("/tmp/a.txt", "abc", on="vps")
        assert fwrite == {"path": "/tmp/a.txt", "bytes": 3}

        # put_file via terminal.put
        put_res = await bridge.put_file("vps/t3", "../dir/pic.png", b"PNG")
        assert put_res == {
            "path": "/files/vps/t3/pic.png",
            "filename": "pic.png",
            "size": 3,
        }
    finally:
        await bridge.stop()


# ---- Encoded peer terminal address routing (machine%2Ft7 -> machine/t7) ----


class _RecordingPty:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.sizes: list[tuple[int, int]] = []
        self.closed = False
        self.chunks: asyncio.Queue[bytes] = asyncio.Queue()

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))

    async def read_chunks(self):
        while True:
            yield await self.chunks.get()

    async def aclose(self) -> None:
        self.closed = True


class _RecordingBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.pty: _RecordingPty | None = None

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def open_pty_attach(self, addr: str, **kwargs):
        self.calls.append(("open_pty_attach", (addr,), kwargs))
        if self.pty is None:
            raise PtyAttachUnavailableError("no pty")
        return self.pty

    def __getattr__(self, name: str):
        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name == "put_file":
                addr, filename, content = args
                return {
                    "path": f"/files/{addr}/{filename}",
                    "filename": filename,
                    "size": len(content),
                }
            if name == "read_terminal":
                return {"text": "peer-screen", "complete": True}
            return {"ok": True, "addr": args[0] if args else None}

        return call


async def _http_request(
    server: CockpitServer, path: str, *, method: str = "GET", body: bytes = b""
):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    headers = {
        "Host": f"127.0.0.1:{server.port}",
        "X-Cockpit-Token": "secret",
        "Content-Type": "application/json",
    }
    writer.write(
        (
            f"{method} {path} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            + f"Content-Length: {len(body)}\r\n\r\n"
        ).encode()
        + body
    )
    await writer.drain()
    data = await reader.read()
    writer.close()
    await writer.wait_closed()
    return data


async def _ws_read(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first, second = await asyncio.wait_for(reader.readexactly(2), 2)
    length = second & 127
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    return first & 15, await reader.readexactly(length)


async def _ws_send(writer: asyncio.StreamWriter, data, opcode: int = 1) -> None:
    payload = json.dumps(data).encode() if not isinstance(data, bytes) else data
    mask = b"1234"
    size = len(payload)
    if size < 126:
        length = bytes([0x80 | size])
    elif size < 65536:
        length = b"\xfe" + struct.pack("!H", size)
    else:
        length = b"\xff" + struct.pack("!Q", size)
    writer.write(
        bytes([0x80 | opcode])
        + length
        + mask
        + bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
    )
    await writer.drain()


@pytest.mark.asyncio
async def test_encoded_peer_terminal_rest_routes(tmp_path: Path):
    bridge = _RecordingBridge()
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=tmp_path),
        bridge=bridge,
        services=SimpleNamespace(),
    )
    await server.start()
    try:
        resp = await _http_request(server, "/api/terminals/machine%2Ft7")
        assert b"200 OK" in resp
        assert ("get_terminal", ("machine/t7",), {}) in bridge.calls

        resp = await _http_request(server, "/api/terminals/machine%2Ft7/read?lines=50")
        assert b"200 OK" in resp
        assert ("read_terminal", ("machine/t7",), {"lines": 50}) in bridge.calls

        resp = await _http_request(
            server,
            "/api/terminals/vps%2Ft3/send",
            method="POST",
            body=json.dumps({"text": "hello", "force": True}).encode(),
        )
        assert b"200 OK" in resp
        assert ("send_terminal", ("vps/t3", "hello"), {"force": True}) in bridge.calls

        # Large put (> 1 MiB) verifies is_put checks raw segments before unquote.
        big_data = b"a" * (1200 * 1024)
        resp = await _http_request(
            server,
            "/api/terminals/vps%2Ft3/put",
            method="POST",
            body=json.dumps(
                {"filename": "big.bin", "data_base64": base64.b64encode(big_data).decode()}
            ).encode(),
        )
        assert b"200 OK" in resp
        assert any(c[0] == "put_file" and c[1][0] == "vps/t3" for c in bridge.calls)

        resp = await _http_request(server, "/api/terminals/machine%2Ft7", method="DELETE")
        assert b"200 OK" in resp
        assert ("remove_terminal", ("machine/t7",), {}) in bridge.calls

        # Unencoded slash in peer address must still 404.
        assert b"404 Not Found" in await _http_request(server, "/api/terminals/machine/t7")
        assert b"404 Not Found" in await _http_request(
            server,
            "/api/terminals/machine/t7/send",
            method="POST",
            body=b'{"text":"hi"}',
        )
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_encoded_peer_terminal_websocket_route(tmp_path: Path):
    bridge = _RecordingBridge()
    pty = bridge.pty = _RecordingPty()
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=tmp_path),
        bridge=bridge,
        services=SimpleNamespace(),
    )
    await server.start()
    try:
        # Unencoded slash must 404.
        bad_resp = await _http_request(server, "/ws/terminals/machine/t7")
        assert b"404 Not Found" in bad_resp

        # Encoded peer address resolves to "machine/t7".
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(
            (
                f"GET /ws/terminals/machine%2Ft7?cols=100&rows=32 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                "X-Cockpit-Token: secret\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        assert b"101 Switching Protocols" in headers
        assert json.loads((await _ws_read(reader))[1]) == {"type": "mode", "mode": "pty"}

        await pty.chunks.put(b"peer-out")
        assert json.loads((await _ws_read(reader))[1]) == {
            "type": "output",
            "data": base64.b64encode(b"peer-out").decode(),
        }
        await _ws_send(writer, {"type": "input", "data": "ls\n"})
        await _ws_send(writer, {"type": "resize", "cols": 110, "rows": 35})
        await _ws_send(writer, {"type": "keys", "keys": ["ctrl+c"]})
        await _ws_send(writer, b"", opcode=8)
        await _ws_read(reader)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.02)

        assert ("get_terminal", ("machine/t7",), {}) in bridge.calls
        assert ("open_pty_attach", ("machine/t7",), {"cols": 100, "rows": 32}) in bridge.calls
        assert ("send_keys", ("machine/t7", ["ctrl+c"]), {}) in bridge.calls
        assert pty.writes == [b"ls\n"]
        assert pty.sizes == [(110, 35)]
        assert pty.closed
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_probe_host_profile_unix_windows_fallback_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from herdr_master.cockpit.core_bridge import CockpitError

    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")
    calls: list[tuple[list[str] | None, str | None]] = []

    def _b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    async def fake_machine_exec(*, argv=None, on=None, timeout=None, **_kwargs):
        calls.append((list(argv) if argv else None, on))
        if on == "mac":
            return {"code": 0, "stdout": _b64("Darwin arm64\n/Users/alice\n"), "stderr": ""}
        if on == "win":
            if argv and argv[0] == "sh":
                raise CockpitError("sh not found", status_code=502, code="core_rpc_error")
            return {
                "code": 0,
                "stdout": _b64("Windows_NT\r\nC:\\Users\\alice\r\nAMD64\r\n"),
                "stderr": "",
            }
        if on == "gitbash":
            if argv and argv[0] == "sh":
                return {
                    "code": 0,
                    "stdout": _b64("MINGW64_NT-10.0 x86_64\n/c/Users/bob\n"),
                    "stderr": "",
                }
            return {
                "code": 0,
                "stdout": _b64("Windows_NT\r\nC:\\Users\\bob\r\nARM64\r\n"),
                "stderr": "",
            }
        return {"code": 0, "stdout": _b64("Linux x86_64\n/home/dev\n"), "stderr": ""}

    monkeypatch.setattr(bridge, "machine_exec", fake_machine_exec)

    # Local Linux probe (cmd.exe probed first, then sh fallback) + cache hit
    linux = await bridge.probe_host_profile()
    assert linux == {"os": "linux", "arch": "x86_64", "home": "/home/dev", "shell": "sh"}
    assert await bridge.probe_host_profile() == linux
    assert len(calls) == 2
    assert calls[0][0][0] == "cmd.exe"
    assert calls[1][0][:2] == ["sh", "-c"]
    assert "$HOME" in calls[1][0][2]

    # macOS peer target
    mac = await bridge.probe_host_profile(on="mac")
    assert mac == {"os": "darwin", "arch": "arm64", "home": "/Users/alice", "shell": "sh"}

    # Windows succeeds immediately on cmd.exe without invoking sh
    before_win = len(calls)
    win = await bridge.probe_host_profile(on="win")
    assert win == {
        "os": "windows",
        "arch": "x86_64",
        "home": "C:\\Users\\alice",
        "shell": "powershell",
    }
    assert len(calls) == before_win + 1
    assert calls[-1][0][0] == "cmd.exe"
    assert await bridge.probe_host_profile(on="win") == win  # Cached per machine

    # Windows host with Git Bash sh on PATH still resolves via cmd.exe first
    gitbash = await bridge.probe_host_profile(on="gitbash")
    assert gitbash == {
        "os": "windows",
        "arch": "arm64",
        "home": "C:\\Users\\bob",
        "shell": "powershell",
    }

    # refresh=True re-probes
    before = len(calls)
    await bridge.probe_host_profile(refresh=True)
    assert len(calls) == before + 2


@pytest.mark.asyncio
async def test_core_bridge_connect_command_and_run_terminal_on_machine(
    monkeypatch: pytest.MonkeyPatch,
):
    bridge = CoreBridge(connect_command=["ssh", "-T", "--", "winbox", "hc", "connect"])
    assert bridge.is_remote is True
    assert bridge.endpoint is None
    assert bridge.socket_path is None

    rpc_calls: list[tuple[str, dict]] = []

    async def fake_rpc(method: str, params=None, *, timeout=None):
        rpc_calls.append((method, dict(params or {})))
        return {"address": "winbox/t1"}

    async def fake_profile(*, on=None, refresh=False):
        return {
            "os": "windows",
            "arch": "x86_64",
            "home": "C:\\Users\\alice",
            "shell": "powershell",
        }

    monkeypatch.setattr(bridge, "_rpc", fake_rpc)
    monkeypatch.setattr(bridge, "probe_host_profile", fake_profile)

    await bridge.run_terminal(
        argv=["powershell.exe", "-Command", "claude update"],
        cwd="~/projects/demo",
        on="winbox",
        keep=True,
        no_parent=True,
    )
    assert rpc_calls[-1][0] == "terminal.run"
    assert rpc_calls[-1][1]["on"] == "winbox"
    assert rpc_calls[-1][1]["cwd"] == "C:\\Users\\alice\\projects\\demo"
    assert rpc_calls[-1][1]["keep"] is True
    assert rpc_calls[-1][1]["no_parent"] is True


@pytest.mark.asyncio
async def test_exec_with_stdin_forwards_on_and_separates_stderr():
    import base64

    recorded: list[dict] = []

    class RecordingBridge(CoreBridge):
        def __init__(self) -> None:
            self.connect_command = None
            self.socket_path = None

        async def machine_exec(
            self,
            argv=None,
            *,
            line=None,
            cwd=None,
            env=None,
            input=None,
            on=None,
            timeout=None,
        ):
            recorded.append(
                {"argv": argv, "cwd": cwd, "input": input, "on": on, "timeout": timeout}
            )
            return {
                "code": 0,
                "stdout": base64.b64encode(b'{"ok": true}').decode("ascii"),
                "stderr": base64.b64encode(b"warning on stderr\n").decode("ascii"),
                "timed_out": False,
            }

    bridge = RecordingBridge()
    result = await bridge.exec_with_stdin(["python3", "-c", "pass"], b"abc", timeout=9, on="vps")
    assert result == {
        "exit_code": 0,
        "text": '{"ok": true}',
        "stderr": "warning on stderr\n",
    }
    assert recorded == [
        {
            "argv": ["python3", "-c", "pass"],
            "cwd": None,
            "input": b"abc",
            "on": "vps",
            "timeout": 9.0,
        }
    ]


@pytest.mark.asyncio
async def test_probe_host_profile_prefers_windows_over_wsl_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")
    seen_argv: list[list[str]] = []

    def _b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    async def fake_machine_exec(*, argv=None, on=None, timeout=None, **_kwargs):
        seen_argv.append(list(argv or []))
        if argv and argv[0] == "cmd.exe":
            return {
                "code": 0,
                "stdout": _b64("Windows_NT\r\nC:\\Users\\pank\r\nAMD64\r\n"),
                "stderr": "",
            }
        # Simulate WSL sh on Windows PATH returning Linux
        return {"code": 0, "stdout": _b64("Linux x86_64\n/home/wsl\n"), "stderr": ""}

    monkeypatch.setattr(bridge, "machine_exec", fake_machine_exec)
    profile = await bridge.probe_host_profile()
    assert profile == {
        "os": "windows",
        "arch": "x86_64",
        "home": "C:\\Users\\pank",
        "shell": "powershell",
    }
    assert len(seen_argv) == 1
    assert seen_argv[0][0] == "cmd.exe"


@pytest.mark.asyncio
async def test_send_terminal_uses_timeout_above_60s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock", rpc_timeout=10.0)
    captured: list[tuple[str, dict | None, float | None]] = []

    async def fake_rpc(method, params=None, *, timeout=None):
        captured.append((method, params, timeout))
        return {"turn": 1, "started": True, "status": "running"}

    monkeypatch.setattr(bridge, "_rpc", fake_rpc)
    receipt = await bridge.send_terminal("win/t1", "hello", force=True)
    assert receipt == {"turn": 1, "started": True, "status": "running"}
    assert len(captured) == 1
    method, params, timeout = captured[0]
    assert method == "terminal.send"
    assert params == {"terminal": "win/t1", "text": "hello", "force": True}
    assert timeout is not None and timeout > 60.0
