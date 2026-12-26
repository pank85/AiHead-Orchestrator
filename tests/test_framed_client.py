"""Unit tests for the async binary framed client (herdr_master.herdr.framed_client)."""

from __future__ import annotations

import asyncio
import base64
import struct
import sys
import textwrap
from pathlib import Path

import pytest

from herdr_master.herdr.core_client import CoreClientError, CoreRPCError
from herdr_master.herdr.framed_client import (
    FRAME_HEADER,
    MAX_FRAME_PAYLOAD,
    FramedCoreClient,
    FrameKind,
    decode_frame_header,
    encode_credit,
    encode_frame,
    encode_resize,
)

_FAKE_FRAMED_SERVER = textwrap.dedent(
    """
    import base64
    import json
    import os
    import struct
    import sys
    import time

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

    mode = os.environ.get("FAKE_MODE", "normal")

    # Plain-mode hello handshake
    hello_line = stdin.readline()
    if not hello_line:
        sys.exit(0)
    hello = json.loads(hello_line)
    assert hello["method"] == "hello"
    if mode == "no_framed":
        stdout.write(json.dumps({
            "jsonrpc": "2.0", "id": hello["id"], "result": {"framed": False, "generation": 1}
        }).encode() + b"\\n")
        stdout.flush()
        sys.exit(0)
    if mode == "hello_error":
        stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": hello["id"],
            "error": {
                "code": -32000,
                "message": "unsupported_generation",
                "data": {"kind": "unsupported_generation"},
            },
        }).encode() + b"\\n")
        stdout.flush()
        sys.exit(0)
    if mode == "early_eof":
        sys.stderr.write("boom on startup\\n")
        sys.stderr.flush()
        sys.exit(1)

    stdout.write(json.dumps({
        "jsonrpc": "2.0",
        "id": hello["id"],
        "result": {
            "framed": True,
            "generation": hello["params"].get("generation", 1),
            "version": "0.1.23",
            "core": {"id": "fake-core", "name": "fake-host"},
            "features": ["framed", "attach", "events"],
            "methods": [
                "hello", "server.status", "terminal.attach", "events.subscribe",
                "machine.exec", "file.read", "file.write", "terminal.put",
            ],
        },
    }).encode() + b"\\n")
    stdout.flush()

    next_channel = 1
    delayed = []
    recorded_frames = []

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

            if method == "slow":
                # Defer reply until "fast" arrives to prove out-of-order multiplexing.
                delayed.append((rid, params))
                continue
            if method == "fast":
                write_rpc({"jsonrpc": "2.0", "method": "ignored.note", "params": {"x": 1}})
                write_rpc({"jsonrpc": "2.0", "id": rid, "result": {"fast": params.get("v")}})
                for drid, dparams in delayed:
                    write_rpc({"jsonrpc": "2.0", "id": drid, "result": {"slow": dparams.get("v")}})
                delayed.clear()
                continue
            if method == "rpc.fail":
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
            if method == "drop.now":
                sys.exit(0)
            if method == "events.subscribe":
                ev_ch = next_channel
                next_channel += 1
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "channel": ev_ch,
                        "seq": 10,
                        "terminals": [{"address": "t1"}],
                    },
                })
                # Send split JSON line across two frames + a second line in one frame
                ev1 = json.dumps({
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"seq": 11, "type": "created", "terminal": "t2"},
                }).encode() + b"\\n"
                ev2 = json.dumps({
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"seq": 12, "type": "finished", "terminal": "t2"},
                }).encode() + b"\\n"
                write_frame(ev_ch, 0, ev1[:15])
                write_frame(ev_ch, 0, ev1[15:] + ev2)
                continue
            if method == "terminal.attach":
                att_ch = next_channel
                next_channel += 1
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
                write_frame(att_ch, 0, b"INITIAL-PAINT")
                continue
            if method == "debug.frames":
                write_rpc({"jsonrpc": "2.0", "id": rid, "result": {"frames": recorded_frames}})
                continue
            if method in {"machine.exec", "file.read", "file.write", "terminal.put"}:
                write_rpc({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"method": method, "params": params},
                })
                continue
            write_rpc({"jsonrpc": "2.0", "id": rid, "result": {"echo": method, "params": params}})
        else:
            entry = {"ch": ch, "kind": kind}
            if kind == 1 and len(payload) == 4:
                entry["credit"] = struct.unpack("<I", payload)[0]
            elif kind == 3 and len(payload) == 4:
                cols, rows = struct.unpack("<HH", payload)
                entry["cols"] = cols
                entry["rows"] = rows
            else:
                entry["data"] = base64.b64encode(payload).decode("ascii")
            recorded_frames.append(entry)
            if kind == 0:
                # Echo attach input back to client
                write_frame(ch, 0, b"ECHO:" + payload)
            elif kind == 2:
                # Echo CLOSE back
                write_frame(ch, 2, b"")
    """
)


@pytest.fixture
def fake_server_script(tmp_path: Path) -> Path:
    script = tmp_path / "fake_framed_server.py"
    script.write_text(_FAKE_FRAMED_SERVER, encoding="utf-8")
    return script


def test_frame_encode_decode_and_validation():
    assert FRAME_HEADER.size == 9
    assert int(FrameKind.DATA) == 0
    assert int(FrameKind.CREDIT) == 1
    assert int(FrameKind.CLOSE) == 2
    assert int(FrameKind.RESIZE) == 3
    assert int(FrameKind.FOCUS) == 4
    assert int(FrameKind.FACTS) == 5
    assert int(FrameKind.AUTOMATIC_INPUT) == 6

    raw = encode_frame(7, FrameKind.DATA, b"hello")
    assert len(raw) == 9 + 5
    assert raw[:9] == struct.pack("<IBI", 7, 0, 5)
    assert decode_frame_header(raw[:9]) == (7, FrameKind.DATA, 5)

    # Unknown future frame kind is decoded cleanly as raw int.
    unknown_hdr = struct.pack("<IBI", 2, 99, 0)
    assert decode_frame_header(unknown_hdr) == (2, 99, 0)

    assert encode_credit(4096) == struct.pack("<I", 4096)
    assert encode_resize(120, 40) == struct.pack("<HH", 120, 40)

    with pytest.raises(ValueError):
        encode_frame(-1, FrameKind.DATA, b"")
    with pytest.raises(ValueError):
        encode_frame(0, 256, b"")
    with pytest.raises(ValueError):
        encode_frame(0, FrameKind.DATA, b"x" * (MAX_FRAME_PAYLOAD + 1))
    with pytest.raises(CoreClientError):
        decode_frame_header(b"short")
    with pytest.raises(CoreClientError):
        decode_frame_header(struct.pack("<IBI", 0, 0, MAX_FRAME_PAYLOAD + 1))
    with pytest.raises(ValueError):
        encode_resize(70000, 24)
    with pytest.raises(ValueError):
        encode_credit(-1)


@pytest.mark.asyncio
async def test_concurrent_rpc_multiplexing_and_errors(fake_server_script: Path):
    async with FramedCoreClient(command=[sys.executable, str(fake_server_script)]) as client:
        assert client.connected
        assert client.hello_result is not None
        assert client.hello_result["framed"] is True
        assert "framed" in client.features

        slow_task = asyncio.create_task(client.call("slow", {"v": "first"}))
        await asyncio.sleep(0.02)
        fast_result = await client.call("fast", {"v": "second"})
        slow_result = await slow_task
        assert fast_result == {"fast": "second"}
        assert slow_result == {"slow": "first"}

        with pytest.raises(CoreRPCError) as exc_info:
            await client.call("rpc.fail")
        assert exc_info.value.code == -32000
        assert exc_info.value.data == {"kind": "not_found"}

    assert client.closed


@pytest.mark.asyncio
async def test_disconnect_rejects_inflight_rpcs(fake_server_script: Path):
    client = FramedCoreClient(command=[sys.executable, str(fake_server_script)], rpc_timeout=2.0)
    await client.connect()
    try:
        pending = asyncio.create_task(client.call("slow", {"v": 1}))
        await asyncio.sleep(0.02)
        drop_task = asyncio.create_task(client.call("drop.now"))
        with pytest.raises(CoreClientError):
            await pending
        with pytest.raises(CoreClientError):
            await drop_task
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_handshake_failure_modes(fake_server_script: Path):
    for mode, exc_type in (
        ("no_framed", CoreClientError),
        ("hello_error", CoreRPCError),
        ("early_eof", CoreClientError),
    ):
        client = FramedCoreClient(
            command=[sys.executable, str(fake_server_script)],
            env={"FAKE_MODE": mode},
            rpc_timeout=2.0,
        )
        with pytest.raises(exc_type):
            await client.connect()
        assert client.closed


@pytest.mark.asyncio
async def test_event_subscription_lines_and_credit(fake_server_script: Path):
    async with FramedCoreClient(command=[sys.executable, str(fake_server_script)]) as client:
        stream = await client.subscribe_events()
        assert stream.snapshot["seq"] == 10
        assert stream.snapshot["terminals"] == [{"address": "t1"}]

        received = []
        async for ev in stream:
            received.append(ev)
            if len(received) == 2:
                break
        await stream.aclose()
        assert [ev["params"]["seq"] for ev in received] == [11, 12]

        # Verify CREDIT and CLOSE frames were sent on the event channel
        debug = await client.call("debug.frames")
        ev_frames = [f for f in debug["frames"] if f["ch"] == stream.channel]
        credits = [f["credit"] for f in ev_frames if f["kind"] == int(FrameKind.CREDIT)]
        assert sum(credits) > 0
        assert any(f["kind"] == int(FrameKind.CLOSE) for f in ev_frames)


@pytest.mark.asyncio
async def test_attach_data_credit_resize_focus_and_close(fake_server_script: Path):
    async with FramedCoreClient(command=[sys.executable, str(fake_server_script)]) as client:
        attach = await client.attach("vps/t3", cols=100, rows=30)
        chunks = attach.read_chunks()
        first = await asyncio.wait_for(anext(chunks), timeout=2.0)
        assert first == b"INITIAL-PAINT"

        attach.resize(132, 42)
        attach.send_focus(True)
        attach.write(b"ls -la\n")
        echoed = await asyncio.wait_for(anext(chunks), timeout=2.0)
        assert echoed == b"ECHO:ls -la\n"

        await attach.aclose()
        assert attach.closed

        debug = await client.call("debug.frames")
        ch_frames = [f for f in debug["frames"] if f["ch"] == attach.channel]
        credits = [f["credit"] for f in ch_frames if f["kind"] == int(FrameKind.CREDIT)]
        assert sum(credits) == len(b"INITIAL-PAINT") + len(b"ECHO:ls -la\n")
        assert any(
            f["kind"] == int(FrameKind.RESIZE) and f["cols"] == 132 and f["rows"] == 42
            for f in ch_frames
        )
        assert any(f["kind"] == int(FrameKind.FOCUS) for f in ch_frames)
        assert any(f["kind"] == int(FrameKind.CLOSE) for f in ch_frames)


@pytest.mark.asyncio
async def test_convenience_rpc_helpers(fake_server_script: Path):
    async with FramedCoreClient(command=[sys.executable, str(fake_server_script)]) as client:
        exec_res = await client.machine_exec(
            argv=["echo", "hi"],
            cwd="/tmp",
            env={"A": "1"},
            input=b"stdin-bytes",
            on="vps",
            timeout=15.0,
        )
        assert exec_res["method"] == "machine.exec"
        assert exec_res["params"]["argv"] == ["echo", "hi"]
        assert exec_res["params"]["cwd"] == "/tmp"
        assert exec_res["params"]["env"] == {"A": "1"}
        assert base64.b64decode(exec_res["params"]["input"]) == b"stdin-bytes"
        assert exec_res["params"]["on"] == "vps"
        assert exec_res["params"]["timeout"] == 15.0

        read_res = await client.file_read("/etc/hosts", offset=1, limit=10, on="vps")
        assert read_res["method"] == "file.read"
        assert read_res["params"] == {"path": "/etc/hosts", "offset": 1, "limit": 10, "on": "vps"}

        write_res = await client.file_write("/tmp/out.txt", "hello world", cwd="/tmp", on="vps")
        assert write_res["method"] == "file.write"
        assert base64.b64decode(write_res["params"]["data"]) == b"hello world"
        assert write_res["params"]["on"] == "vps"

        put_res = await client.terminal_put("vps/t3", "shot.png", b"\x89PNG")
        assert put_res["method"] == "terminal.put"
        assert put_res["params"]["terminal"] == "vps/t3"
        assert put_res["params"]["name"] == "shot.png"
        assert base64.b64decode(put_res["params"]["data"]) == b"\x89PNG"
