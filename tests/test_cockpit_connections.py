"""Tests for Phase 2A multi-connection backend, API routing, remote launches, and AgentChat."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from herdr_master.cockpit.agent_chat import AgentChat, terminal_session
from herdr_master.cockpit.agent_chat_host import (
    _file_uri_to_path,
    _norm_path,
    candidate,
    correlate,
    open_database,
)
from herdr_master.cockpit.connections import (
    DEFAULT_LOCAL_ID,
    ConnectionManager,
    ConnectionProfile,
    ConnectionStore,
    build_connection_argv,
    default_connections_dir,
)
from herdr_master.cockpit.core_bridge import CockpitError
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.services import CockpitServices
from herdr_master.herdr.core_aihead import (
    ensure_core_aihead,
    write_remote_core_query_file,
)
from herdr_master.herdr.core_delegation import delegate_core_task, launch_core_workflow


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class FakeBridge:
    def __init__(
        self,
        name: str = "local",
        *,
        is_remote: bool = False,
        machines: list[dict] | None = None,
        host_profile: dict[str, str] | None = None,
        fail_status: str | None = None,
    ) -> None:
        self.name = name
        self.is_remote = is_remote
        self.socket_path = None if is_remote else Path(f"/tmp/{name}.sock")
        self.connect_command = ("ssh", "-T", "--", name, "hc connect") if is_remote else None
        self.machines = list(machines or [])
        self.host_profile = dict(
            host_profile or {"os": "linux", "arch": "x86_64", "home": "/home/dev", "shell": "sh"}
        )
        self.fail_status = fail_status
        self.started = False
        self.stopped = False
        self.calls: list[tuple[str, tuple, dict]] = []
        self.rpc_calls: list[tuple[str, dict | None]] = []
        self.written_files: list[tuple[str, bytes, str | None]] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def status(self) -> dict:
        self.calls.append(("status", (), {}))
        if self.fail_status:
            raise CockpitError(self.fail_status, status_code=503, code="core_unavailable")
        return {
            "status": {"version": "0.5.0", "host": self.name},
            "machines": {"machines": list(self.machines)},
            "socket_path": str(self.socket_path or ""),
        }

    async def probe_host_profile(self, *, on: str | None = None, refresh: bool = False) -> dict:
        self.calls.append(("probe_host_profile", (), {"on": on, "refresh": refresh}))
        return dict(self.host_profile)

    async def list_machines(self) -> dict:
        self.calls.append(("list_machines", (), {}))
        return {"machines": list(self.machines)}

    async def list_terminals(self, *, all_terminals: bool = True, labels=None) -> dict:
        self.calls.append(("list_terminals", (), {"all_terminals": all_terminals}))
        return {"terminals": [{"address": f"{self.name}-t1", "state": "live", "labels": {}}]}

    async def get_terminal(self, address: str) -> dict:
        self.calls.append(("get_terminal", (address,), {}))
        return {"address": address, "state": "live"}

    async def run_terminal(self, **kwargs) -> dict:
        self.calls.append(("run_terminal", (), kwargs))
        return {"address": f"{self.name}-run", "state": "live"}

    async def label_terminal(self, address: str, labels: dict) -> dict:
        self.calls.append(("label_terminal", (address, labels), {}))
        return {"ok": True}

    async def file_write(
        self, path: str, data: bytes | str, *, cwd: str | None = None, on: str | None = None
    ) -> dict:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.written_files.append((path, raw, on))
        return {"path": path, "bytes": len(raw)}

    async def rpc(self, method: str, params: dict | None = None, *, timeout=None) -> dict:
        self.rpc_calls.append((method, params))
        if method == "terminal.run":
            return {"address": f"{self.name}-spawned", "state": "live"}
        if method == "terminal.list":
            return {"terminals": []}
        return {}

    async def subscribe_events(self):
        yield {"type": "snapshot", "connection": self.name, "terminals": []}


class FakeServices:
    def __init__(self, name: str = "local") -> None:
        self.name = name
        self.started = False
        self.closed = False
        self.calls: list[tuple[str, tuple, dict]] = []

    def start(self) -> None:
        self.started = True

    async def aclose(self) -> None:
        self.closed = True

    async def workspace_summary(self) -> dict:
        return {"name": self.name}

    def get_stt_status(self) -> dict:
        return {"enabled": False}

    async def discover_host_capabilities(self, **kwargs) -> dict:
        self.calls.append(("discover_host_capabilities", (), kwargs))
        return {"host": self.name, **kwargs}

    async def list_host_harnesses(self, **kwargs) -> dict:
        self.calls.append(("list_host_harnesses", (), kwargs))
        return {"host": self.name, **kwargs}

    async def start_harness_op(self, kind: str, action: str, **kwargs) -> dict:
        self.calls.append(("start_harness_op", (kind, action), kwargs))
        return {"host": self.name, "kind": kind, "action": action, **kwargs}

    async def install_skills_to_host(self, **kwargs) -> dict:
        self.calls.append(("install_skills_to_host", (), kwargs))
        return {"host": self.name, **kwargs}

    async def list_folders(self, **kwargs) -> dict:
        self.calls.append(("list_folders", (), kwargs))
        return {"host": self.name, **kwargs}

    async def browse_folders(self, path: str | None, **kwargs) -> dict:
        self.calls.append(("browse_folders", (path,), kwargs))
        return {"host": self.name, "path": path, **kwargs}


async def _http(server: CockpitServer, path: str, *, method: str = "GET", body: dict | None = None):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = {
        "Host": f"127.0.0.1:{server.port}",
        "X-Cockpit-Token": server.config.token,
        "Content-Type": "application/json",
        "Content-Length": str(len(raw_body)),
    }
    writer.write(
        (
            f"{method} {path} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            + "\r\n"
        ).encode("ascii")
        + raw_body
    )
    await writer.drain()
    response = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, _, payload = response.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("ascii")
    status_code = int(status_line.split(" ")[1])
    return status_code, json.loads(payload.decode("utf-8")) if payload else {}


# ---------------------------------------------------------------------------
# 1. ConnectionProfile validation & argv builders
# ---------------------------------------------------------------------------


def test_connection_profile_rejects_secrets_and_injection():
    for secret_key in ("password", "passphrase", "private_key", "token", "secret"):
        with pytest.raises(CockpitError) as exc:
            ConnectionProfile.from_dict(
                {"kind": "ssh", "host": "box.example", secret_key: "top-secret"}
            )
        assert exc.value.status_code == 400

    # Option injection checks
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="ssh", host="-oProxyCommand=evil")
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="ssh", host="box", user="-oEvil")
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="wsl", distro="-e")
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="ssh", host="box", port=70000)
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="ssh", host="box", port=True)  # type: ignore[arg-type]
    with pytest.raises(CockpitError):
        ConnectionProfile(id="bad", name="Bad", kind="ssh", host="box", remote_os_hint="plan9")


def test_build_connection_argv_all_kinds():
    local_default = ConnectionProfile.default_local()
    assert build_connection_argv(local_default) == ("hc", "connect")
    local_sess = ConnectionProfile.default_local(session="work")
    assert build_connection_argv(local_sess, executable="/opt/hc") == (
        "/opt/hc",
        "connect",
        "--session",
        "work",
    )

    wsl = ConnectionProfile(
        id="wsl-ubuntu",
        name="Ubuntu",
        kind="wsl",
        distro="Ubuntu-24.04",
        user="pank",
        session="dev",
    )
    wsl_argv = build_connection_argv(wsl)
    assert wsl_argv[:7] == ("wsl.exe", "-d", "Ubuntu-24.04", "-u", "pank", "-e", "sh")
    assert wsl_argv[7] == "-lc"
    assert "$HOME/.local/bin" in wsl_argv[8]
    assert "exec hc connect --session dev" in wsl_argv[8]

    ssh_unix = ConnectionProfile(
        id="prod",
        name="Prod",
        kind="ssh",
        host="prod.internal",
        user="ops",
        port=2222,
        session="main",
    )
    ssh_argv = build_connection_argv(ssh_unix)
    assert ssh_argv[:7] == ("ssh", "-T", "-o", "BatchMode=yes", "-p", "2222", "--")
    assert ssh_argv[7] == "ops@prod.internal"
    assert "$HOME/.local/bin" in ssh_argv[8]
    assert "exec hc connect --session main" in ssh_argv[8]

    ssh_win = ConnectionProfile(
        id="winbox",
        name="Windows Box",
        kind="ssh",
        host="10.0.0.5",
        remote_os_hint="windows",
        session="team",
    )
    win_argv = build_connection_argv(ssh_win)
    assert win_argv == (
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "--",
        "10.0.0.5",
        "hc connect --session team",
    )

    cmd_str = ConnectionProfile(
        id="docker",
        name="Docker",
        kind="command",
        command="docker exec -i dev hc connect",
        session="ci",
    )
    assert build_connection_argv(cmd_str) == (
        "docker",
        "exec",
        "-i",
        "dev",
        "hc",
        "connect",
        "--session",
        "ci",
    )

    cmd_list = ConnectionProfile(
        id="custom",
        name="Custom",
        kind="command",
        command=("tailscale", "ssh", "dev", "hc connect"),
    )
    assert build_connection_argv(cmd_list) == ("tailscale", "ssh", "dev", "hc connect")


# ---------------------------------------------------------------------------
# 2. ConnectionStore persistence & locking
# ---------------------------------------------------------------------------


def test_connection_store_persistence_default_local_and_config_dir(tmp_path):
    store = ConnectionStore(tmp_path / "cfg")
    profiles, active = store.load()
    assert [p.id for p in profiles] == [DEFAULT_LOCAL_ID]
    assert active == DEFAULT_LOCAL_ID
    assert not store.path.exists()

    ssh = ConnectionProfile(id="devbox", name="DevBox", kind="ssh", host="dev.local")
    store.add(ssh)
    assert store.path.is_file()
    assert (store.config_dir / ".connections.lock").exists()
    # Atomic write leaves no stray temp files
    assert not list(store.config_dir.glob(".connections-*"))

    # Duplicate rejected with 409
    with pytest.raises(CockpitError) as dup:
        store.add(ssh)
    assert dup.value.status_code == 409

    store.set_active("devbox")
    reloaded = ConnectionStore(tmp_path / "cfg")
    profiles2, active2 = reloaded.load()
    assert [p.id for p in profiles2] == [DEFAULT_LOCAL_ID, "devbox"]
    assert active2 == "devbox"

    # Cannot remove local
    with pytest.raises(CockpitError) as rem_local:
        reloaded.remove(DEFAULT_LOCAL_ID)
    assert rem_local.value.status_code == 400

    # Removing active connection resets active_id to local
    reloaded.remove("devbox")
    profiles3, active3 = reloaded.load()
    assert [p.id for p in profiles3] == [DEFAULT_LOCAL_ID]
    assert active3 == DEFAULT_LOCAL_ID

    # Corrupt file still recovers default local profile
    store.path.write_text("{not-json", encoding="utf-8")
    recovered, active_rec = store.load()
    assert [p.id for p in recovered] == [DEFAULT_LOCAL_ID]
    assert active_rec == DEFAULT_LOCAL_ID

    # Platform config dir check
    win_dir = default_connections_dir(
        os_name="nt", environ={"APPDATA": str(tmp_path / "AppData" / "Roaming")}
    )
    assert win_dir == tmp_path / "AppData" / "Roaming" / "aihead-cockpit"
    unix_dir = default_connections_dir(os_name="posix", environ={})
    assert unix_dir == Path.home() / ".config" / "aihead-cockpit"


# ---------------------------------------------------------------------------
# 3. ConnectionManager lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_manager_lifecycle_and_cli_override(tmp_path):
    created_bridges: dict[str, FakeBridge] = {}
    created_services: dict[str, FakeServices] = {}

    def make_bridge(profile: ConnectionProfile) -> FakeBridge:
        bridge = FakeBridge(
            profile.id,
            is_remote=profile.kind != "local",
            machines=[{"name": f"{profile.id}-peer", "os": "linux"}],
            host_profile={
                "os": profile.remote_os_hint or "linux",
                "arch": "x86_64",
                "home": "/home/remote",
                "shell": "sh",
            },
            fail_status="ssh unreachable" if profile.id == "dead" else None,
        )
        created_bridges[profile.id] = bridge
        return bridge

    def make_services(profile: ConnectionProfile, _bridge: FakeBridge) -> FakeServices:
        svc = FakeServices(profile.id)
        created_services[profile.id] = svc
        return svc

    mgr = ConnectionManager(
        config_dir=tmp_path,
        project_root=tmp_path,
        bridge_factory=make_bridge,
        services_factory=make_services,
    )
    # Lazy: no bridges created yet
    assert created_bridges == {}

    await mgr.start_active()
    assert list(created_bridges) == ["local"]
    assert created_bridges["local"].started is True

    # Add SSH connection with test=True
    added = await mgr.add_connection(
        {"id": "box1", "name": "Box 1", "kind": "ssh", "host": "box1.local", "test": True}
    )
    assert added["test"]["ok"] is True
    assert added["connection"]["status"] == "connected"
    assert added["connection"]["host_profile"]["home"] == "/home/remote"
    assert added["connection"]["machines"] == [{"name": "box1-peer", "os": "linux"}]

    # Add unreachable connection with test=True -> saved, test reports failure
    failed = await mgr.add_connection(
        {"id": "dead", "name": "Dead Box", "kind": "ssh", "host": "dead.local"}, test=True
    )
    assert failed["test"]["ok"] is False
    assert "ssh unreachable" in failed["test"]["error"]
    assert failed["connection"]["status"] == "error"

    # Activate box1
    activated = await mgr.select_active("box1")
    assert activated["active_id"] == "box1"
    assert mgr.active_id == "box1"
    assert created_bridges["box1"].started is True
    assert created_services["box1"].started is True

    # Remove active connection -> closes it and falls back to local
    removed = await mgr.remove_connection("box1")
    assert removed == {"removed": "box1", "active_id": "local"}
    assert created_bridges["box1"].stopped is True
    assert created_services["box1"].closed is True
    assert mgr.active_id == "local"

    await mgr.close_all()
    assert created_bridges["local"].stopped is True

    # CLI connect_command override creates ephemeral active connection
    cli_mgr = ConnectionManager(
        config_dir=tmp_path,
        project_root=tmp_path,
        connect_command=("ssh", "-T", "--", "cli-host", "hc connect"),
        bridge_factory=make_bridge,
        services_factory=make_services,
    )
    assert cli_mgr.active_id == "cli"
    assert cli_mgr.active_entry.ephemeral is True
    with pytest.raises(CockpitError) as rm_cli:
        await cli_mgr.remove_connection("cli")
    assert rm_cli.value.status_code == 400


# ---------------------------------------------------------------------------
# 4. Server REST endpoints (/api/connections*, /api/machines) & ?conn= / ?on=
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_connections_api_and_conn_on_routing(tmp_path):
    bridges: dict[str, FakeBridge] = {}
    services: dict[str, FakeServices] = {}

    def make_bridge(profile: ConnectionProfile) -> FakeBridge:
        b = FakeBridge(
            profile.id,
            is_remote=profile.kind != "local",
            machines=[{"name": f"{profile.id}-node", "os": "linux"}],
        )
        bridges[profile.id] = b
        return b

    def make_services(profile: ConnectionProfile, _b: FakeBridge) -> FakeServices:
        s = FakeServices(profile.id)
        services[profile.id] = s
        return s

    mgr = ConnectionManager(
        config_dir=tmp_path,
        project_root=tmp_path,
        bridge_factory=make_bridge,
        services_factory=make_services,
    )
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=tmp_path),
        connections=mgr,
    )
    await server.start()
    try:
        # GET /api/connections
        status, data = await _http(server, "/api/connections")
        assert status == 200
        assert data["active_id"] == "local"
        assert [c["id"] for c in data["connections"]] == ["local"]

        # POST /api/connections (with test=True)
        status, created = await _http(
            server,
            "/api/connections",
            method="POST",
            body={"id": "gpu", "name": "GPU Box", "kind": "ssh", "host": "gpu.lan", "test": True},
        )
        assert status == 201
        assert created["connection"]["id"] == "gpu"
        assert created["test"]["ok"] is True

        # POST /api/connections/{id}/test
        status, tested = await _http(server, "/api/connections/gpu/test", method="POST")
        assert status == 200
        assert tested["ok"] is True

        # GET /api/machines for default (local) and explicit ?conn=gpu
        status, local_machines = await _http(server, "/api/machines")
        assert status == 200
        assert local_machines == {
            "connection_id": "local",
            "machines": [{"name": "local-node", "os": "linux"}],
        }
        status, gpu_machines = await _http(server, "/api/machines?conn=gpu")
        assert status == 200
        assert gpu_machines == {
            "connection_id": "gpu",
            "machines": [{"name": "gpu-node", "os": "linux"}],
        }

        # Unknown ?conn= returns 404 across REST & SSE
        status, _ = await _http(server, "/api/terminals?conn=missing")
        assert status == 404
        status, _ = await _http(server, "/api/machines?conn=missing")
        assert status == 404
        status, _ = await _http(server, "/api/events?conn=missing")
        assert status == 404

        # ?conn=gpu routes /api/terminals to gpu bridge without changing active_id
        status, terms = await _http(server, "/api/terminals?conn=gpu")
        assert status == 200
        assert terms["terminals"][0]["address"] == "gpu-t1"

        # ?on= peer routing across capabilities, harnesses, skills, folders, and terminal run
        status, caps = await _http(
            server, "/api/host/capabilities?conn=gpu&on=win-peer&refresh=true"
        )
        assert status == 200
        assert caps == {"host": "gpu", "refresh": True, "on": "win-peer"}

        status, harnesses = await _http(server, "/api/host/harnesses?conn=gpu&on=win-peer")
        assert status == 200
        assert harnesses == {"host": "gpu", "refresh": False, "on": "win-peer"}

        status, op = await _http(
            server,
            "/api/host/harnesses/pi/install?conn=gpu",
            method="POST",
            body={"on": "win-peer"},
        )
        assert status == 202
        assert op == {"host": "gpu", "kind": "pi", "action": "install", "on": "win-peer"}

        status, skills = await _http(
            server,
            "/api/host/skills/install?conn=gpu",
            method="POST",
            body={"harnesses": ["pi"], "on": "win-peer"},
        )
        assert status == 200
        assert skills["host"] == "gpu"
        assert skills["on"] == "win-peer"

        status, folders = await _http(server, "/api/folders?conn=gpu&on=win-peer")
        assert status == 200
        assert folders == {"host": "gpu", "on": "win-peer"}

        status, browse = await _http(server, "/api/folders/browse?conn=gpu&on=win-peer&path=/work")
        assert status == 200
        assert browse == {"host": "gpu", "path": "/work", "on": "win-peer"}

        status, ran = await _http(
            server,
            "/api/terminals?conn=gpu&on=win-peer",
            method="POST",
            body={"argv": ["echo", "hi"]},
        )
        assert status == 201
        assert ran["address"] == "gpu-run"
        assert bridges["gpu"].calls[-1] == (
            "run_terminal",
            (),
            {"argv": ["echo", "hi"], "on": "win-peer"},
        )

        # POST /api/connections/{id}/activate switches default active connection
        status, act = await _http(server, "/api/connections/gpu/activate", method="POST")
        assert status == 200
        assert act["active_id"] == "gpu"
        status, default_terms = await _http(server, "/api/terminals")
        assert status == 200
        assert default_terms["terminals"][0]["address"] == "gpu-t1"

        # DELETE /api/connections/local rejected (400), DELETE /api/connections/gpu succeeds (200)
        status, _ = await _http(server, "/api/connections/local", method="DELETE")
        assert status == 400
        status, deleted = await _http(server, "/api/connections/gpu", method="DELETE")
        assert status == 200
        assert deleted == {"removed": "gpu", "active_id": "local"}
        assert bridges["gpu"].stopped is True
        assert services["gpu"].closed is True
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 5. Remote Core launches & Hermes query_file via CoreBridge.file_write
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_core_launches_route_through_bridge_and_remote_hermes_query_file(
    tmp_path, monkeypatch
):
    # Ensure local core_client is NEVER called when bridge is provided.
    def _forbid_local(*_args, **_kwargs):
        raise AssertionError("local core_client must not be used when bridge is provided")

    monkeypatch.setattr("herdr_master.herdr.core_client.request", _forbid_local)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_list", _forbid_local)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", _forbid_local)

    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text(
        '[ai_head]\nbinding = "hermes:anthropic/claude-sonnet-4"\n',
        encoding="utf-8",
    )

    # Test Windows remote target with Hermes query_file
    win_bridge = FakeBridge(
        "win-remote",
        is_remote=True,
        host_profile={
            "os": "windows",
            "arch": "x86_64",
            "home": r"C:\Users\dev",
            "shell": "powershell",
        },
    )

    head_res = await ensure_core_aihead(
        backend="core",
        config_path=cfg_path,
        cwd=r"C:\Users\dev\repo",
        verify_cwd=False,
        kind="hermes",
        model="anthropic/claude-sonnet-4",
        bridge=win_bridge,
        on="win-node",
    )
    assert head_res.created is True
    assert head_res.prompt_status == "query_file_unconfirmed"
    assert len(win_bridge.written_files) == 1
    q_path, q_bytes, q_on = win_bridge.written_files[0]
    assert q_path.startswith(r"C:\Users\dev\.herdr-master\core-queries\aihead-hermes-")
    assert q_on == "win-node"
    assert b"C:\\Users\\dev\\repo" in q_bytes
    assert win_bridge.rpc_calls[-1][0] == "terminal.run"
    run_params = win_bridge.rpc_calls[-1][1]
    assert run_params is not None
    assert run_params["on"] == "win-node"
    assert run_params["cwd"] == r"C:\Users\dev\repo"
    assert q_path in run_params["argv"]

    # Test delegate_core_task with Hermes remote query_file
    worker_res = await delegate_core_task(
        "Fix remote bug",
        cwd=r"C:\Users\dev\repo",
        harness="hermes",
        model="anthropic/claude-sonnet-4",
        config_path=cfg_path,
        parent="t1",
        bridge=win_bridge,
        on="win-node",
        verify_cwd=False,
    )
    assert worker_res.address == "win-remote-spawned"
    assert len(win_bridge.written_files) == 2
    assert win_bridge.written_files[1][0].startswith(
        r"C:\Users\dev\.herdr-master\core-queries\worker-hermes-"
    )
    assert win_bridge.rpc_calls[-1][1]["on"] == "win-node"

    # Test launch_core_workflow with Hermes remote query_file on POSIX remote
    unix_bridge = FakeBridge(
        "unix-remote",
        is_remote=True,
        host_profile={"os": "linux", "arch": "x86_64", "home": "/home/ops", "shell": "sh"},
    )
    wf_res = await launch_core_workflow(
        "ergo",
        "Ship feature",
        cwd="/home/ops/app",
        config_path=cfg_path,
        harness="hermes",
        model="anthropic/claude-sonnet-4",
        allow_standalone=True,
        verify_cwd=False,
        bridge=unix_bridge,
    )
    assert wf_res.address == "unix-remote-spawned"
    assert len(unix_bridge.written_files) == 1
    assert unix_bridge.written_files[0][0].startswith(
        "/home/ops/.local/state/herdr-master/core-queries/workflow-ergo-hermes-"
    )

    # Direct write_remote_core_query_file with explicit query_dir
    explicit_path = await write_remote_core_query_file(
        unix_bridge, "hello", prefix="test", query_dir="/tmp/qdir"
    )
    assert explicit_path.startswith("/tmp/qdir/test-")


@pytest.mark.asyncio
async def test_services_forwards_bridge_and_on_to_core_launches(tmp_path, monkeypatch):
    from dataclasses import dataclass

    @dataclass
    class DummyRes:
        address: str = "t9"
        state: str = "live"

    head_mock = AsyncMock(return_value=DummyRes())
    wf_mock = AsyncMock(return_value=DummyRes())
    worker_mock = AsyncMock(return_value=DummyRes())
    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", head_mock)
    monkeypatch.setattr("herdr_master.cockpit.services.launch_core_workflow", wf_mock)
    monkeypatch.setattr("herdr_master.cockpit.services.delegate_core_task", worker_mock)

    bridge = FakeBridge("ssh1", is_remote=True)
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    monkeypatch.setattr(service, "_resolve_launch_cwd", AsyncMock(return_value=Path("/remote/app")))
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/usr/local/bin/pi")
    )

    await service.ensure_aihead(cwd="/remote/app", on="peer-a")
    assert head_mock.await_args.kwargs["bridge"] is bridge
    assert head_mock.await_args.kwargs["on"] == "peer-a"

    await service.launch_workflow(skill="ergo", intent="ship", cwd="/remote/app", on="peer-a")
    assert wf_mock.await_args.kwargs["bridge"] is bridge
    assert wf_mock.await_args.kwargs["on"] == "peer-a"

    await service.launch_worker(objective="audit", parent="t1", on="peer-a")
    assert worker_mock.await_args.kwargs["bridge"] is bridge
    assert worker_mock.await_args.kwargs["on"] == "peer-a"
    assert worker_mock.await_args.kwargs["verify_cwd"] is False


# ---------------------------------------------------------------------------
# 6. AgentChat Python detection, graceful degradation, and Windows paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_chat_detects_python_fallback_and_degrades_gracefully(tmp_path):
    term = {
        "address": "t1",
        "state": "live",
        "created_ms": 1_798_000_000_000,
        "foreground": {"name": r"C:\Users\dev\.local\bin\codex.exe", "pid": 42, "cwd": r"C:\repo"},
        "name": "WinCodex",
        "labels": {"aihead.role": "head"},
        "status": {"state": "working", "app": "codex"},
    }

    # Case 1: python3 missing, python is Python 2, py -3 succeeds
    probe_calls: list[list[str]] = []
    exec_argv_used: list[list[str]] = []

    class PyFallbackBridge:
        socket_path = None
        connect_command = ("ssh", "winbox", "hc connect")

        async def list_terminals(self, *, all_terminals: bool):
            return {"terminals": [term]}

        async def machine_exec(self, *, argv, timeout=None, **_kwargs):
            probe_calls.append(list(argv))
            if argv[0] == "python3":
                return {"code": 9009, "stdout": _b64(""), "stderr": _b64("not found")}
            if argv[0] == "python":
                return {"code": 0, "stdout": _b64("2\n"), "stderr": _b64("")}
            if argv[:2] == ["py", "-3"]:
                return {"code": 0, "stdout": _b64("3\n"), "stderr": _b64("")}
            return {"code": 1, "stdout": _b64(""), "stderr": _b64("")}

        async def exec_with_stdin(self, argv, payload, *, timeout):
            exec_argv_used.append(list(argv))
            return {"exit_code": 0, "text": json.dumps({"links": {}, "messages": []})}

    chat = AgentChat(PyFallbackBridge(), tmp_path)
    listing = await chat.list()
    assert listing["error"] == ""
    assert len(listing["sessions"]) == 1
    assert listing["sessions"][0]["kind"] == "codex"
    assert [c[0] for c in probe_calls] == ["python3", "python", "py"]
    assert exec_argv_used[0][:3] == ["py", "-3", "-c"]

    # Case 2: No Python 3 available on target -> graceful error, live session still returned
    class NoPythonBridge:
        socket_path = None
        connect_command = ("ssh", "minimal", "hc connect")

        async def list_terminals(self, *, all_terminals: bool):
            return {"terminals": [term]}

        async def machine_exec(self, *, argv, timeout=None, **_kwargs):
            return {"code": 127, "stdout": _b64(""), "stderr": _b64("command not found")}

        async def exec_with_stdin(self, argv, payload, *, timeout):
            raise AssertionError("exec_with_stdin should not run without Python 3")

    chat_no_py = AgentChat(NoPythonBridge(), tmp_path)
    degraded = await chat_no_py.list()
    assert "Python 3" in degraded["error"]
    assert len(degraded["sessions"]) == 1
    assert degraded["messages"] == []


def test_agent_chat_windows_executable_and_transcript_paths(tmp_path):
    # Windows shell excluded, Windows .exe harness detected
    ps_term = {
        "address": "t1",
        "state": "live",
        "created_ms": 1_798_000_000_000,
        "foreground": {"name": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"},
        "labels": {"aihead.harness": "codex"},
    }
    assert terminal_session(ps_term) is None

    win_codex = {
        "address": "t2",
        "state": "live",
        "created_ms": 1_798_000_000_000,
        "foreground": {
            "name": r"C:\Users\dev\.local\bin\codex.exe",
            "pid": 9,
            "cwd": r"C:\Work\App",
        },
        "name": "Win",
        "labels": {},
    }
    session = terminal_session(win_codex)
    assert session is not None
    assert session["kind"] == "codex"

    # Windows URI & path normalization + correlation
    assert _file_uri_to_path("file:///C:/Users/Alice/My%20Repo") == "C:/Users/Alice/My Repo"
    assert _norm_path(r"C:\Users\Alice\Repo\\") == _norm_path("c:/users/alice/repo")

    item = candidate(
        "codex",
        "sess-1",
        "C:/Users/Alice/Repo",
        "Release",
        1_798_000_000_000,
        1_798_000_001_000,
        r"C:\Users\Alice\.codex\sessions\rollout-1.jsonl",
    )
    matched = correlate(
        {
            "kind": "codex",
            "id": "t2",
            "title": "Release | Repo",
            "cwd": r"c:\users\alice\repo\\",
            "created": 1_798_000_000_000,
            "argv": [],
            "live": True,
        },
        [item],
        None,
    )
    assert matched == item

    # open_database handles relative paths without crashing on Path.as_uri()
    db_file = tmp_path / "test.db"
    with sqlite3.connect(db_file) as db:
        db.execute("CREATE TABLE t (x INT)")
        db.execute("INSERT INTO t VALUES (1)")
    with open_database(db_file) as ro_db:
        assert ro_db.execute("SELECT x FROM t").fetchone() == (1,)
