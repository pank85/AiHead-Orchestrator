import asyncio
import base64
import json
import struct
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from herdr_master.cockpit import server as server_module
from herdr_master.cockpit.server import CockpitConfig, CockpitServer, validate_bind_config
from herdr_master.cockpit.services import CockpitServices


class PtyAttachUnavailableError(Exception):
    pass


class FakePty:
    def __init__(self):
        self.writes = []
        self.sizes = []
        self.closed = False
        self.chunks = asyncio.Queue()

    def write(self, data):
        self.writes.append(data)

    def resize(self, cols, rows):
        self.sizes.append((cols, rows))

    async def read_chunks(self):
        while True:
            yield await self.chunks.get()

    async def aclose(self):
        self.closed = True


class _Fanout:
    """`events.put(...)` fans out to every subscriber, like the real CoreBridge."""

    def __init__(self):
        self.queues: set = set()

    async def put(self, item):
        for queue in tuple(self.queues):
            queue.put_nowait(item)


class Bridge:
    def __init__(self):
        self.calls = []
        self.events = _Fanout()
        self.pty = None

    async def start(self):
        pass

    async def stop(self):
        pass

    async def status(self):
        return {"connected": True}

    async def subscribe_events(self):
        queue = asyncio.Queue()
        self.events.queues.add(queue)
        try:
            yield {"type": "snapshot", "terminals": []}
            while True:
                yield await queue.get()
        finally:
            self.events.queues.discard(queue)

    async def open_pty_attach(self, addr, **kwargs):
        self.calls.append(("open_pty_attach", (addr,), kwargs))
        if self.pty is None:
            raise PtyAttachUnavailableError()
        return self.pty

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name == "list_terminals":
                return {"terminals": [], "hidden_finished": 0}
            if name == "list_machines":
                return {"machines": []}
            if name == "read_terminal":
                return {"text": "screen", "complete": True, "how": "capture", "why": "test"}
            return {"method": name}

        return call


class Services:
    def __init__(self):
        self.calls = []

    async def workspace_summary(self):
        return {"name": "test"}

    async def list_tasks_async(self, task_store, *, on=None):
        self.calls.append(("list_tasks_async", (task_store,), {"on": on}))
        return task_store.list()

    async def record_task_async(self, task_store, objective, *, on=None, **kwargs):
        self.calls.append(("record_task_async", (task_store, objective), {"on": on, **kwargs}))
        return task_store.record(objective, **kwargs)

    async def delete_task_async(self, task_store, task_id, *, on=None):
        self.calls.append(("delete_task_async", (task_store, task_id), {"on": on}))
        return task_store.delete(task_id)

    async def finish_task_async(self, task_store, task_id, status, *, verdict=None, on=None):
        self.calls.append(
            ("finish_task_async", (task_store, task_id, status), {"verdict": verdict, "on": on})
        )
        return task_store.finish(task_id, status, verdict=verdict)

    async def handle_task_event_async(self, task_store, event, *, on=None):
        self.calls.append(("handle_task_event_async", (task_store, event), {"on": on}))
        return task_store.handle_event(event)

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"method": name}

        if name in {
            "get_aihead_status",
            "ensure_aihead",
            "launch_agent",
            "send_aihead_objective",
            "update_aihead_settings",
            "launch_workflow",
            "launch_worker",
            "discover_host_capabilities",
            "install_skills_to_host",
            "list_host_harnesses",
            "start_harness_op",
            "list_harness_jobs",
            "get_harness_job",
            "cancel_harness_job",
            "save_settings",
            "discover_settings_models",
            "evaluate_settings_models",
        }:

            async def async_call(*args, **kwargs):
                return call(*args, **kwargs)

            return async_call
        return call


@pytest.fixture
async def server():
    instance = CockpitServer(
        CockpitConfig(port=0, token="secret"), bridge=Bridge(), services=Services()
    )
    await instance.start()
    yield instance
    await instance.stop()


async def request(server, path, *, method="GET", headers=None, body=b""):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    headers = {"Host": f"127.0.0.1:{server.port}", **(headers or {})}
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


@pytest.mark.asyncio
async def test_pwa_public_install_assets_are_fixed_and_host_checked(server):
    paths = (
        "/static/manifest.webmanifest", "/static/icon-192.png", "/static/icon-512.png",
        "/static/icon-maskable-512.png",
    )
    for path in paths:
        response = await request(server, path)
        assert b"200 OK" in response
        assert b"Cache-Control: no-store" in response
        assert b"403 Forbidden" in await request(server, path, headers={"Host": "evil.example"})
        assert b"401 Unauthorized" in await request(server, path, method="POST")
        assert b"403 Forbidden" in await request(
            server, path, method="POST", headers={"Origin": "https://evil.example"}
        )
    manifest = await request(server, paths[0])
    assert b"Content-Type: application/manifest+json" in manifest
    payload = json.loads(manifest.split(b"\r\n\r\n", 1)[1])
    assert payload["scope"] == "/"
    assert {icon["src"] for icon in payload["icons"]} == set(paths[1:])
    for path in paths[1:]:
        response = await request(server, path)
        assert b"Content-Type: image/png" in response
        assert response.split(b"\r\n\r\n", 1)[1].startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_pwa_other_assets_remain_authenticated(server):
    for path in (
        "/sw.js", "/static/offline.html", "/static/pwa.js", "/static/index.html",
        "/static/styles.css", "/static/icon-other.png", "/static/../server.py",
    ):
        assert b"401 Unauthorized" in await request(server, path)
    for path in ("/sw.js", "/static/offline.html", "/static/pwa.js"):
        response = await request(server, path, headers={"X-Cockpit-Token": "secret"})
        assert b"200 OK" in response
        assert b"Cache-Control: no-store" in response
    response = await request(server, "/sw.js", headers={"X-Cockpit-Token": "secret"})
    assert b"Content-Type: text/javascript" in response


@pytest.mark.asyncio
async def test_folder_browse_auth_and_results(server, tmp_path, monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    cfg = SimpleNamespace(projects=SimpleNamespace(default_folder=None, favorites=[]))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    server.services = CockpitServices(project_root=tmp_path, bridge=server.bridge)
    child = tmp_path / "sub + folder"
    child.mkdir()
    endpoint = "/api/folders/browse"
    assert b"401 Unauthorized" in await request(server, endpoint)

    async def get(query):
        response = await request(server, endpoint + query, headers={"X-Cockpit-Token": "secret"})
        head, body = response.split(b"\r\n\r\n", 1)
        return head.split(b" ")[1], json.loads(body)

    status, payload = await get("?path=")
    assert status == b"200"
    assert payload["directories"] == [{"name": str(tmp_path), "path": str(tmp_path)}]

    status, payload = await get("?" + urlencode({"path": str(tmp_path)}))
    assert status == b"200"
    assert payload["directories"] == [{"name": child.name, "path": str(child)}]

    status, payload = await get("?" + urlencode({"path": str(child)}))
    assert status == b"200"
    assert payload["parent"] == str(tmp_path)

    status, payload = await get("?" + urlencode({"path": str(tmp_path.parent)}))
    assert status == b"403"
    assert payload["error"]["code"] == "folder_forbidden"

    status, payload = await get("?" + urlencode({"path": str(tmp_path / "not-mounted")}))
    assert status == b"404"
    assert payload["error"]["code"] == "folder_unavailable"
    assert "not available from the Cockpit" in payload["error"]["message"]


@pytest.mark.asyncio
async def test_put_upload(server):
    async def put_file(address, filename, content):
        return {"path": "/remote/" + filename, "filename": filename, "size": len(content)}

    server.bridge.put_file = put_file
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}

    async def post(payload):
        return await request(
            server,
            "/api/terminals/t1/put",
            method="POST",
            headers=headers,
            body=json.dumps(payload).encode(),
        )

    response = await post({"filename": "x.png", "data_base64": base64.b64encode(b"abc").decode()})
    assert b"200 OK" in response and b'"path": "/remote/x.png"' in response
    response = await post({"filename": "x", "data_base64": "not base64!"})
    assert b"400 Bad Request" in response
    response = await post(
        {"filename": "x", "data_base64": base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode()}
    )
    assert b"413" in response


def test_bind_validation():
    with pytest.raises(ValueError):
        validate_bind_config(CockpitConfig(host="0.0.0.0", allow_remote=True, token="short"))
    assert validate_bind_config(CockpitConfig(port=0)).token
    with pytest.raises(ValueError):
        validate_bind_config(CockpitConfig(token="bad\r\nheader"))
    assert (
        validate_bind_config(
            CockpitConfig(host="0.0.0.0", allow_remote=True, token="abcdefghijklmnop")
        ).token
        == "abcdefghijklmnop"
    )


@pytest.mark.asyncio
async def test_reminder_routes_return_503_for_scope_failure_and_409_for_conflict(server):
    from herdr_master.cockpit.reminders import (
        Qualified,
        ReminderConflict,
        ReminderHostCapability,
        Unqualified,
    )

    class ReminderServices:
        async def reminder_capability(self, *, on=None):
            if on is not None:
                return ReminderHostCapability(Unqualified("remote_host"))
            return ReminderHostCapability(
                Qualified("local", ("host", "core", "/project"))
            )

        async def list_reminders(self, **_kwargs):
            return []

        async def sync_reminders(self, **_kwargs):
            return []

        async def dismiss_reminder(self, *_args, **_kwargs):
            raise ReminderConflict("reminder assignment changed")

    server.services = ReminderServices()
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}
    remote = await request(server, "/api/reminders?on=host-b", headers=headers)
    assert b"503 Service Unavailable" in remote
    assert json.loads(remote.split(b"\r\n\r\n", 1)[1])["reason"] == "remote_host"

    conflict = await request(
        server, "/api/reminders/rem-1/dismiss", method="POST", headers=headers,
        body=json.dumps({"epoch": 1}).encode(),
    )
    assert b"409 Conflict" in conflict
    assert json.loads(conflict.split(b"\r\n\r\n", 1)[1])["code"] == "conflict"

    async def scope_mismatch(*, on=None):
        return ReminderHostCapability(Unqualified("scope_mismatch"))

    server.services.reminder_capability = scope_mismatch
    mismatch = await request(server, "/api/reminders", headers=headers)
    assert b"503 Service Unavailable" in mismatch
    assert json.loads(mismatch.split(b"\r\n\r\n", 1)[1])["reason"] == "scope_mismatch"


@pytest.mark.asyncio
async def test_auth_and_cookie(server):
    assert b"401 Unauthorized" in await request(server, "/api/health")
    response = await request(server, "/?token=secret")
    assert b"302 Found" in response
    assert b"HttpOnly; SameSite=Strict; Path=/" in response
    response = await request(
        server, "/api/health", headers={"Cookie": "aihead_cockpit_session=secret"}
    )
    assert b"200 OK" in response
    assert json.loads(response.split(b"\r\n\r\n")[1])["ok"]
    assert b"Content-Security-Policy:" in response
    assert b"Referrer-Policy: same-origin\r\n" in response


@pytest.mark.asyncio
async def test_host_origin_and_traversal(server):
    assert b"403 Forbidden" in await request(server, "/api/health", headers={"Host": "evil.test"})
    assert b"403 Forbidden" in await request(
        server, "/api/auth/session", method="POST", headers={"Origin": "http://evil.test"}
    )
    response = await request(server, "/static/../secret", headers={"X-Cockpit-Token": "secret"})
    assert b"403 Forbidden" in response


async def test_proxy_origin_default_port(tmp_path):
    instance = CockpitServer(
        CockpitConfig(
            port=0,
            token="secret",
            auth_dir=tmp_path,
            behind_proxy=True,
            public_origin="https://aihead.pkatopodis.me",
        ),
        bridge=Bridge(),
        services=Services(),
    )
    await instance.start()
    try:
        for host in ("aihead.pkatopodis.me", "aihead.pkatopodis.me:443"):
            for origin in ("https://aihead.pkatopodis.me", "https://aihead.pkatopodis.me:443"):
                response = await request(
                    instance,
                    "/api/auth/session",
                    method="POST",
                    headers={"Host": host, "Origin": origin},
                    body=b'{"token":"secret"}',
                )
                assert b"200 OK" in response
            response = await request(
                instance,
                "/api/auth/session",
                method="POST",
                headers={"Host": host, "Origin": "https://evil.example"},
            )
            assert b"403 Forbidden" in response
    finally:
        await instance.stop()


@pytest.mark.parametrize(
    "path,exception,status",
    [
        ("totp", server_module.AuthError, b"401 Unauthorized"),
        ("pair", server_module.RateLimitError, b"429 Too Many Requests"),
    ],
)
async def test_login_form_errors(server, monkeypatch, path, exception, status):
    monkeypatch.setattr(server.auth_store, "totp_enabled", lambda: True)

    def fail(*args, **kwargs):
        raise exception("bad <code>")

    name = "verify_totp_and_issue_device" if path == "totp" else "redeem_pairing_code"
    monkeypatch.setattr(server.auth_store, name, fail)
    response = await request(
        server,
        f"/api/auth/{path}",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=b"code=123456",
    )
    assert status in response
    assert b"text/html" in response and b"bad &lt;code&gt;" in response
    assert b"Bitwarden / Authenticator (6-digit TOTP code)" in response
    assert b'action="/api/auth/session"' in response and b"<script" not in response
    response = await request(
        server,
        f"/api/auth/{path}",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=b"{}",
    )
    assert status in response and b"application/json" in response


async def test_vendored_terminal_assets(server):
    headers = {"X-Cockpit-Token": "secret"}
    for name in ("xterm.js", "xterm.css", "addon-fit.js"):
        assert b"200 OK" in await request(server, f"/static/vendor/{name}", headers=headers)
    assert b"403 Forbidden" in await request(
        server, "/static/vendor/../../server.py", headers=headers
    )


async def test_terminal_font_controls_are_served(server):
    headers = {"X-Cockpit-Token": "secret"}
    page = await request(server, "/", headers=headers)
    assert b"200 OK" in page
    for action in ("Decrease", "Increase"):
        control = (
            f'<button id="terminal-font-{action.lower()}" type="button" '
            f'aria-label="{action} terminal font size"'
        )
        assert control.encode() in page
    for name in ("app.js", "terminal.js", "styles.css"):
        assert b"200 OK" in await request(server, f"/static/{name}", headers=headers)


async def test_terminal_launcher_markup_is_served(server):
    page = await request(server, "/", headers={"X-Cockpit-Token": "secret"})
    assert b"200 OK" in page
    dialog = page.split(b'<dialog id="spawn-dialog" aria-labelledby="spawn-title">')[1]
    dialog = dialog.split(b"</dialog>")[0]
    kinds = dialog.split(b'<select name="terminal_type" required autofocus')[1]
    kinds = kinds.split(b"</select>")[0]
    assert kinds.count(b"<option ") == 4
    assert b'<option value="" disabled selected>' in kinds
    assert b'<option value="shell">Shell (terminal)</option>' in kinds
    assert b'<option value="agent">AI Agent (harness)</option>' in kinds
    assert b'<option value="expert">Saved Expert</option>' in kinds
    assert b'<fieldset id="spawn-agent" hidden disabled>' in dialog
    assert b'<legend>Harness options</legend>' in dialog
    assert b'id="spawn-merge-requests" class="check" hidden' in dialog
    assert b'name="use_merge_requests" type="checkbox" checked> Use Merge Requests' in dialog
    assert b'<option value="">No skill</option>' in dialog
    assert b'name="cwd" list="folder-options"' in dialog
    assert b'aria-label="Favorite and recent folders"' in dialog
    assert b'aria-label="Run a command \xe2\x80\x94 open a shell or custom command terminal"' in page


async def test_static_containment(server, tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    (static / "app.js").write_text("hello")
    (tmp_path / "private").write_text("secret")
    (static / "link").symlink_to(tmp_path / "private")
    monkeypatch.setattr(server_module, "_STATIC", static)
    headers = {"X-Cockpit-Token": "secret"}
    assert b"200 OK" in await request(server, "/static/app.js", headers=headers)
    assert b"403 Forbidden" in await request(server, "/static/link", headers=headers)
    assert b"403 Forbidden" in await request(server, "/static/%2e%2e/private", headers=headers)
    assert b"404 Not Found" in await request(server, "/static/missing", headers=headers)


async def test_session_exchange(server):
    response = await request(server, "/api/auth/session", method="POST", body=b'{"token":"secret"}')
    assert b"200 OK" in response
    assert b"Set-Cookie:" in response
    response = await request(server, "/api/auth/session", method="POST", body=b'{"token":"bad"}')
    assert b"401 Unauthorized" in response


CASES = [
    ("GET", "/api/health", None, 200, None),
    ("GET", "/api/terminals?all=true", None, 200, "list_terminals"),
    ("POST", "/api/terminals", {"argv": ["echo", "hi"]}, 201, "run_terminal"),
    ("GET", "/api/terminals/t1", None, 200, "get_terminal"),
    ("GET", "/api/terminals/t1/read?lines=42", None, 200, "read_terminal"),
    ("POST", "/api/terminals/t1/send", {"text": "hi", "force": True}, 200, "send_terminal"),
    ("POST", "/api/terminals/t1/keys", {"keys": ["enter"]}, 200, "send_keys"),
    ("POST", "/api/terminals/t1/interrupt", {}, 200, "interrupt_terminal"),
    ("POST", "/api/terminals/t1/keep", {"keep": True}, 200, "keep_terminal"),
    ("POST", "/api/terminals/t1/label", {"labels": {"role": "coder"}}, 200, "label_terminal"),
    ("POST", "/api/terminals/t1/kill", {}, 200, "kill_terminal"),
    ("DELETE", "/api/terminals/t1", None, 200, "remove_terminal"),
    ("GET", "/api/templates", None, 200, "list_templates"),
    ("GET", "/api/aihead", None, 200, "get_aihead_status"),
    ("POST", "/api/aihead/ensure", {"kind": "pi"}, 200, "ensure_aihead"),
    ("POST", "/api/aihead/ensure", {"use_merge_requests": False}, 200, "ensure_aihead"),
    ("POST", "/api/agents/launch", {"harness": "pi"}, 201, "launch_agent"),
    ("POST", "/api/aihead/send", {"text": "work"}, 200, "send_aihead_objective"),
    ("PATCH", "/api/aihead/settings", {"automode": True}, 200, "update_aihead_settings"),
    ("GET", "/api/settings", None, 200, "get_settings"),
    ("PUT", "/api/settings", {"values": {"harnesses": {"pi": True}}}, 200, "save_settings"),
    ("POST", "/api/settings/discover-models", {"harness": "pi"}, 200, "discover_settings_models"),
    (
        "POST",
        "/api/settings/discover-models",
        {"harnesses": ["pi", "agy"]},
        200,
        "discover_settings_models",
    ),
    ("POST", "/api/settings/discover-models", {"all": True}, 200, "discover_settings_models"),
    ("POST", "/api/settings/evaluate-models", {}, 200, "evaluate_settings_models"),
    (
        "POST",
        "/api/settings/coder-scope-preview",
        {"mode": "herdr", "harness": "pi"},
        200,
        "preview_coder_scope",
    ),
    ("GET", "/api/skills", None, 200, "list_skills"),
    ("GET", "/api/skills/ergo?harness=pi", None, 200, "get_skill_detail"),
    ("GET", "/api/host/capabilities?refresh=true", None, 200, "discover_host_capabilities"),
    ("GET", "/api/host/harnesses?refresh=true", None, 200, "list_host_harnesses"),
    ("GET", "/api/host/harnesses/jobs", None, 200, "list_harness_jobs"),
    ("GET", "/api/host/harnesses/jobs/job123", None, 200, "get_harness_job"),
    ("POST", "/api/host/harnesses/claude/install", {}, 202, "start_harness_op"),
    ("POST", "/api/host/harnesses/claude/update", {}, 202, "start_harness_op"),
    ("POST", "/api/host/harnesses/jobs/job123/cancel", {}, 200, "cancel_harness_job"),
    ("POST", "/api/host/skills/install", {"all_harnesses": False}, 200, "install_skills_to_host"),
    ("POST", "/api/workflows/launch", {"skill": "ergo", "intent": "x"}, 201, "launch_workflow"),
    ("POST", "/api/workers/launch", {"objective": "x", "parent": "t1"}, 201, "launch_worker"),
    ("GET", "/api/catalog", None, 200, "get_catalog"),
    ("GET", "/api/squad?mode=core&worker_mode=pi", None, 200, "get_squad_preview"),
    ("POST", "/api/proposal", {"task": "x"}, 200, "evaluate_proposal"),
    ("POST", "/api/route/validate", {"steps": []}, 200, "validate_route_plan"),
    ("GET", "/api/runs", None, 200, "list_runs"),
    ("GET", "/api/runs/artifact?path=run%2Fplan.md", None, 200, "read_artifact"),
    ("GET", "/api/crons", None, 200, None),
    ("POST", "/api/crons", {"schedule": "0 9 * * *", "prompt": "x"}, 201, None),
    ("POST", "/api/crons", {"schedule": "daily", "prompt": "x"}, 400, None),
    ("GET", "/api/crons/nope", None, 404, None),
    ("PATCH", "/api/crons/nope", {"enabled": False}, 404, None),
    ("DELETE", "/api/crons/nope", None, 404, None),
    ("POST", "/api/crons/nope/run", None, 404, None),
    ("GET", "/api/tasks", None, 200, None),
]


@pytest.mark.asyncio
async def test_crons_and_tasks_routes_smoke(server):
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}
    body = json.dumps({"name": "lint", "schedule": "0 9 * * 1", "prompt": "run lint"}).encode()
    created = json.loads(
        (await request(server, "/api/crons", method="POST", headers=headers, body=body))
        .split(b"\r\n\r\n", 1)[1]
    )
    assert created["enabled"] is True and created["kind"] == "prompt" and created["on"] == "local"
    raw = await request(server, "/api/crons", headers=headers)
    listing = json.loads(raw.split(b"\r\n\r\n", 1)[1])
    assert listing["volatile"] is False
    assert [c for c in listing["crons"] if c["id"] == created["id"]] == [created]
    fetched = json.loads(
        (await request(server, f"/api/crons/{created['id']}", headers=headers))
        .split(b"\r\n\r\n", 1)[1]
    )
    assert fetched == created
    patched = json.loads(
        (await request(server, f"/api/crons/{created['id']}", method="PATCH", headers=headers,
                       body=json.dumps({"effort": "high", "timeout_s": 60}).encode())
        ).split(b"\r\n\r\n", 1)[1]
    )
    assert patched["effort"] == "high"
    assert patched["timeout_s"] == 60 and patched["name"] == "lint"
    deleted = json.loads(
        (await request(server, f"/api/crons/{created['id']}", method="DELETE", headers=headers))
        .split(b"\r\n\r\n", 1)[1]
    )
    assert deleted == {"deleted": created["id"]}
    assert b"404 Not Found" in await request(server, f"/api/crons/{created['id']}", headers=headers)

    server.tasks.record("smoke task", session_address="t1", origin="ai")
    raw = await request(server, "/api/tasks", headers=headers)
    tasks = json.loads(raw.split(b"\r\n\r\n", 1)[1])
    smoke = [t for t in tasks["tasks"] if t["objective"] == "smoke task"]
    assert smoke and all(t["status"] == "running" and t["origin"] == "ai" for t in smoke)
    assert smoke[0] == tasks["tasks"][0]  # newest entry is the one we just recorded
    assert tasks["tasks"][0]["created_ms"] >= tasks["tasks"][-1]["created_ms"]  # newest first


@pytest.mark.asyncio
async def test_launches_inject_cockpit_token_and_record_tasks(server, monkeypatch):
    monkeypatch.setenv("AIHEAD_COCKPIT_ADVERTISE_URL", "http://127.0.0.1:8123")
    recorded: list[dict] = []

    async def fake_launch(**kwargs):
        recorded.append(kwargs)
        return {"address": "tw1", "state": "spawned"}

    async def fake_ensure(**kwargs):
        recorded.append(kwargs)
        return {"address": "ta1", "state": "started", "created": True}

    server.services.launch_worker = fake_launch
    server.services.ensure_aihead = fake_ensure
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}
    started_ms = server.tasks.list()[0]["created_ms"] if server.tasks.list() else 0

    def fresh() -> list:
        return [t for t in server.tasks.list() if t["created_ms"] > started_ms]

    response = await request(
        server, "/api/workers/launch", method="POST", headers=headers,
        body=json.dumps({"objective": "build it", "parent": "t1"}).encode(),
    )
    assert b" 201 " in response
    response = await request(
        server, "/api/aihead/ensure", method="POST", headers=headers, body=b'{"kind": "pi"}'
    )
    assert b" 200 " in response
    for call in recorded:
        assert call["env"]["X-Cockpit-Token"] == "secret"
        assert call["env"]["AIHEAD_COCKPIT_URL"].startswith("http://127.0.0.1:8123")
    assert "keep" not in recorded[0] and "standalone" not in recorded[0]  # defaults apply
    launch_tasks = fresh()
    assert {t["session_address"] for t in launch_tasks} == {"tw1", "ta1"}
    assert {t["objective"] for t in launch_tasks} == {"build it", "AiHead session"}
    assert {t["origin"] for t in launch_tasks} == {"user", "ai"}
    assert all(t["status"] == "running" for t in launch_tasks)
    # terminal events close them (this is what _jobs_loop does with Core events)
    server.tasks.handle_event({"type": "finished", "terminal": "tw1", "data": {"exit_code": 0}})
    server.tasks.handle_event({"type": "finished", "terminal": "ta1", "data": {"exit_code": 1}})
    by_addr = {t["session_address"]: t["status"] for t in fresh()}
    assert by_addr["tw1"] == "done" and by_addr["ta1"] == "failed"


@pytest.mark.parametrize("method,path,payload,status,called", CASES)
async def test_rest_routes(server, method, path, payload, status, called):
    body = json.dumps(payload).encode() if payload is not None else b""
    response = await request(
        server, path, method=method, body=body, headers={"X-Cockpit-Token": "secret"}
    )
    head, body = response.split(b"\r\n\r\n", 1)
    assert f" {status} ".encode() in head
    assert json.loads(body)
    assert b"Content-Security-Policy:" in head
    assert b"X-Content-Type-Options: nosniff" in head
    assert b"X-Frame-Options: DENY" in head
    if called:
        calls = server.bridge.calls + server.services.calls
        assert called in [entry[0] for entry in calls]


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/terminals", {}),
        ("/api/terminals", {"argv": "oops"}),
        ("/api/terminals/t1/send", {}),
        ("/api/terminals/t1/send", {"text": 2}),
        ("/api/terminals/t1/keys", {"keys": [1]}),
        ("/api/terminals/t1/keep", {"keep": "true"}),
    ],
)
async def test_bad_rest_payloads(server, path, body):
    response = await request(
        server,
        path,
        method="POST",
        body=json.dumps(body).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"400 Bad Request" in response
    assert "error" in json.loads(response.split(b"\r\n\r\n", 1)[1])


async def test_squad_endpoint_rejects_legacy_herdr_mode(server):
    response = await request(
        server,
        "/api/squad?mode=herdr",
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"400 Bad Request" in response
    payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
    assert "herdr" in payload["error"]["message"].lower()


async def stream_request(server, path, extra=""):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(
        (
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"X-Cockpit-Token: secret\r\n{extra}\r\n"
        ).encode()
    )
    await writer.drain()
    headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    return reader, writer, headers


async def test_sse_snapshot_and_live(server):
    reader, writer, headers = await stream_request(server, "/api/events")
    assert b"200 OK" in headers and b"text/event-stream" in headers
    snapshot = await asyncio.wait_for(reader.readuntil(b"\n\n"), 2)
    assert b"event: snapshot" in snapshot
    await server.bridge.events.put({"type": "event", "seq": 1})
    live = await asyncio.wait_for(reader.readuntil(b"\n\n"), 2)
    assert b"event: core" in live and b'"seq": 1' in live
    writer.close()
    await writer.wait_closed()


WS_HEADERS = (
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
)


async def ws_read(reader):
    first, second = await asyncio.wait_for(reader.readexactly(2), 2)
    length = second & 127
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    return first & 15, await reader.readexactly(length)


async def ws_send(writer, data, opcode=1):
    payload = json.dumps(data).encode() if not isinstance(data, bytes) else data
    mask = b"abcd"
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


async def test_ws_cookie_requires_origin(server):
    headers = {
        "Cookie": "aihead_cockpit_session=secret",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    }
    response = await request(server, "/ws/events", headers=headers)
    assert b"403 Forbidden" in response
    response = await request(server, "/ws/events", headers={**headers, "Origin": "http://evil"})
    assert b"403 Forbidden" in response
    response = await request(server, "/ws/events", headers={**headers, "Host": "evil"})
    assert b"403 Forbidden" in response


async def test_ws_origin_and_events(server):
    reader, writer, headers = await stream_request(
        server, "/ws/events", WS_HEADERS + "Origin: http://evil.test\r\n"
    )
    assert b"403 Forbidden" in headers
    writer.close()
    await writer.wait_closed()
    reader, writer, headers = await stream_request(server, "/ws/events", WS_HEADERS)
    assert b"101 Switching Protocols" in headers
    assert b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in headers
    assert json.loads((await ws_read(reader))[1])["type"] == "snapshot"
    await server.bridge.events.put({"type": "event", "seq": 3})
    assert json.loads((await ws_read(reader))[1])["event"]["seq"] == 3
    await ws_send(writer, b"ping", opcode=9)
    assert await ws_read(reader) == (10, b"ping")
    await ws_send(writer, b"", opcode=8)
    assert (await ws_read(reader))[0] == 8
    writer.close()
    await writer.wait_closed()


async def test_ws_terminal_snapshot_fallback(server):
    reader, writer, headers = await stream_request(server, "/ws/terminals/t1", WS_HEADERS)
    assert b"101 Switching Protocols" in headers
    assert json.loads((await ws_read(reader))[1]) == {"type": "mode", "mode": "snapshot"}
    assert json.loads((await ws_read(reader))[1])["text"] == "screen"
    await ws_send(writer, {"type": "input", "data": "y" * 66000})
    await ws_send(writer, {"type": "input", "data": "x" * 200})
    await ws_send(writer, {"type": "input", "data": "hello"})
    await ws_send(writer, {"type": "keys", "keys": ["enter"]})
    await ws_send(writer, {"type": "refresh", "lines": 5})
    assert json.loads((await ws_read(reader))[1])["type"] == "snapshot"
    assert ("send_terminal", ("t1", "y" * 66000), {}) in server.bridge.calls
    assert ("send_terminal", ("t1", "x" * 200), {}) in server.bridge.calls
    assert ("send_terminal", ("t1", "hello"), {}) in server.bridge.calls
    assert ("send_keys", ("t1", ["enter"]), {}) in server.bridge.calls
    await ws_send(writer, b"", opcode=8)
    await ws_read(reader)
    writer.close()
    await writer.wait_closed()


async def test_ws_rejects_unmasked_frames(server):
    reader, writer, headers = await stream_request(server, "/ws/events", WS_HEADERS)
    assert b"101 Switching Protocols" in headers
    await ws_read(reader)
    writer.write(b"\x81\x02{}")
    await writer.drain()
    opcode, payload = await ws_read(reader)
    assert opcode == 8 and struct.unpack("!H", payload)[0] == 1002
    writer.close()
    await writer.wait_closed()


async def test_ws_terminal_pty_and_errors(server):
    pty = server.bridge.pty = FakePty()
    reader, writer, headers = await stream_request(
        server, "/ws/terminals/t1?cols=90&rows=25", WS_HEADERS
    )
    assert b"101 Switching Protocols" in headers
    assert json.loads((await ws_read(reader))[1])["mode"] == "pty"
    await pty.chunks.put(b"hello")
    assert json.loads((await ws_read(reader))[1])["data"] == "aGVsbG8="
    await ws_send(writer, {"type": "input", "data": "x"})
    await ws_send(writer, {"type": "resize", "cols": 100, "rows": 30})
    await ws_send(writer, {"type": "keys", "keys": ["enter"]})
    await ws_send(writer, b"bad json")
    assert json.loads((await ws_read(reader))[1])["type"] == "closed"
    assert (await ws_read(reader))[0] == 8
    writer.close()
    await writer.wait_closed()
    await asyncio.sleep(0)
    assert pty.writes == [b"x"] and pty.sizes == [(100, 30)] and pty.closed
    assert ("send_keys", ("t1", ["enter"]), {}) in server.bridge.calls


def test_inbox_plans_dispatch(tmp_path):
    from herdr_master.cockpit.core_bridge import CockpitError
    from herdr_master.cockpit.services import CockpitServices

    async def run():
        bridge = Bridge()
        services = CockpitServices(
            project_root=tmp_path, bridge=bridge, dropbox_dir=tmp_path / "dropbox"
        )
        server = CockpitServer(
            CockpitConfig(port=0, token="secret"), bridge=bridge, services=services
        )
        item, status = await server._dispatch(
            "POST", "/api/inbox", {}, {"kind": "question", "title": "Question", "body": "Details"}
        )
        assert status == 201
        listing, status = await server._dispatch("GET", "/api/inbox", {}, {})
        assert status == 200 and listing["unread_count"] == 1
        result, status = await server._dispatch(
            "POST", f"/api/inbox/{item['id']}/reply", {}, {"text": "yes"}
        )
        assert status == 200 and result["item"]["status"] == "answered"
        plan, status = await server._dispatch(
            "POST", "/api/plans", {}, {"title": "Plan", "plan": "Details"}
        )
        assert status == 201
        ai_plan, status = await server._dispatch(
            "POST",
            "/api/plans",
            {},
            {"title": "AI plan", "plan": "Details", "status": "approved_by_ai"},
        )
        assert status == 201 and ai_plan["status"] == "approved_by_ai"
        saved, status = await server._dispatch("GET", f"/api/plans/{ai_plan['id']}", {}, {})
        assert status == 200 and saved["status"] == "approved_by_ai"
        result, status = await server._dispatch(
            "POST", f"/api/plans/{plan['id']}/decide", {}, {"decision": "archive"}
        )
        assert status == 200 and result["plan"]["status"] == "archived"
        with pytest.raises(server_module.HTTPError) as exc:
            await server._dispatch(
                "POST", f"/api/plans/{plan['id']}/decide", {}, {"decision": "invalid"}
            )
        assert exc.value.status_code == 400
        pending, _ = await server._dispatch(
            "POST", "/api/plans", {}, {"title": "Pending", "plan": "Details"}
        )
        result, status = await server._dispatch("POST", "/api/plans/clear-non-pending", {}, {})
        assert status == 200 and result == {"deleted_count": 2, "pending_count": 1}
        assert (await services.get_plan(pending["id"]))["status"] == "pending"
        result, status = await server._dispatch("DELETE", f"/api/plans/{pending['id']}", {}, {})
        assert status == 200 and result == {"deleted": pending["id"]}
        result, status = await server._dispatch("POST", "/api/inbox/clear-non-pending", {}, {})
        assert status == 200 and result == {"deleted_count": 1, "unread_count": 0}
        new_item = await services.create_inbox({"kind": "update", "title": "New", "body": "body"})
        result, status = await server._dispatch("DELETE", f"/api/inbox/{new_item['id']}", {}, {})
        assert status == 200 and result == {"deleted": new_item["id"]}
        for path in ("/api/plans/run:../escape", "/api/plans/run:link"):
            if path.endswith("link"):
                (tmp_path / ".orchestration" / "link").symlink_to(
                    tmp_path, target_is_directory=True
                )
            with pytest.raises(CockpitError) as forbidden:
                await server._dispatch("DELETE", path, {}, {})
            assert forbidden.value.status_code == 403

    asyncio.run(run())


def test_persona_dispatch(tmp_path):
    from herdr_master.cockpit.services import CockpitServices

    async def run():
        bridge = Bridge()
        services = CockpitServices(project_root=tmp_path, bridge=bridge, persona_dir=tmp_path / "p")
        server = CockpitServer(
            CockpitConfig(port=0, token="secret"), bridge=bridge, services=services
        )
        persona, status = await server._dispatch("GET", "/api/persona", {}, {})
        assert status == 200 and not persona["is_custom"]
        assert persona["id"] == "human-architect"
        assert persona["name"] == "persona-human-architect"
        assert persona["launch_spec"]["model_source"] == "inherit"
        assert persona["launch_error"] is None
        assert "subagent" in persona["launch_options"] and "oneshot" in persona["launch_options"]

        persona, status = await server._dispatch("PUT", "/api/persona", {}, {"prompt": "custom"})
        assert status == 200 and persona["prompt"] == "custom"

        spec = {
            "mode": "oneshot",
            "model_source": "explicit",
            "harness": "pi",
            "model": "openai/gpt-5",
            "effort": "high",
        }
        persona, status = await server._dispatch("PUT", "/api/persona", {}, {"launch_spec": spec})
        assert status == 200 and persona["launch_spec"] == spec and persona["prompt"] == "custom"

        # Omitting launch_spec preserves it
        persona, status = await server._dispatch("PUT", "/api/persona", {}, {"prompt": "custom-2"})
        assert status == 200 and persona["launch_spec"] == spec

        # Prompt reset leaves launch_spec intact
        persona, status = await server._dispatch("POST", "/api/persona/reset", {}, {})
        assert status == 200 and not persona["is_custom"] and persona["launch_spec"] == spec

        persona, status = await server._dispatch(
            "POST", "/api/persona/decisions", {}, {"topic": "T", "decision": "D"}
        )
        assert status == 201 and "**Decision:** D" in persona["decisions"]

        # Null launch_spec clears it
        persona, status = await server._dispatch("PUT", "/api/persona", {}, {"launch_spec": None})
        assert status == 200 and persona["launch_spec"]["model_source"] == "inherit"

        # HTTP 400 contract for invalid launch_spec
        await server.start()
        try:
            bad = await request(
                server,
                "/api/persona",
                method="PUT",
                body=json.dumps(
                    {
                        "launch_spec": {
                            "mode": "oneshot",
                            "model_source": "explicit",
                            "harness": "pi",
                            "model": "no-provider-slash",
                        }
                    }
                ).encode(),
                headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
            )
            head, body = bad.split(b"\r\n\r\n", 1)
            assert b"400 Bad Request" in head
            payload = json.loads(body)
            assert isinstance(payload["error"], str) and payload["error"]
            assert payload["code"] == "invalid_persona_launch"
            assert payload["field"] == "launch_spec.model"

            bad_inherit = await request(
                server,
                "/api/persona",
                method="PUT",
                body=json.dumps(
                    {
                        "launch_spec": {
                            "mode": "oneshot",
                            "model_source": "inherit",
                        }
                    }
                ).encode(),
                headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
            )
            head2, body2 = bad_inherit.split(b"\r\n\r\n", 1)
            assert b"400 Bad Request" in head2
            payload2 = json.loads(body2)
            assert payload2["code"] == "invalid_persona_launch"
            assert payload2["field"] == "launch_spec.model_source"

            # Unknown top-level field rejected
            unknown = await request(
                server,
                "/api/persona",
                method="PUT",
                body=json.dumps({"bogus": 1}).encode(),
                headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
            )
            assert b"400 Bad Request" in unknown

            # Explicit JSON null for prompt/decisions rejected with 400 and preserves files
            for field in ("prompt", "decisions"):
                null_resp = await request(
                    server,
                    "/api/persona",
                    method="PUT",
                    body=json.dumps({field: None}).encode(),
                    headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
                )
                n_head, n_body = null_resp.split(b"\r\n\r\n", 1)
                assert b"400 Bad Request" in n_head
                assert f"{field} must be a string" in json.loads(n_body)["error"]["message"]
            preserved, status = await server._dispatch("GET", "/api/persona", {}, {})
            assert status == 200
            assert not preserved["is_custom"]
            assert "**Decision:** D" in preserved["decisions"]

            # Server propagates PersonaLaunchError.code instead of hardcoding invalid_persona_launch
            from herdr_master.core.persona import PersonaLaunchError

            orig_save = services.save_persona

            def raise_custom_code(**_kwargs):
                raise PersonaLaunchError(
                    "Route unavailable",
                    field="launch_spec.harness",
                    code="persona_route_unavailable",
                )

            services.save_persona = raise_custom_code
            try:
                custom_err = await request(
                    server,
                    "/api/persona",
                    method="PUT",
                    body=json.dumps({"launch_spec": {"mode": "oneshot"}}).encode(),
                    headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
                )
            finally:
                services.save_persona = orig_save
            c_head, c_body = custom_err.split(b"\r\n\r\n", 1)
            assert b"400 Bad Request" in c_head
            c_payload = json.loads(c_body)
            assert c_payload["code"] == "persona_route_unavailable"
            assert c_payload["field"] == "launch_spec.harness"

            # Focused Settings & Persona Launch UI markers served
            page = await request(server, "/", headers={"X-Cockpit-Token": "secret"})
            assert b"200 OK" in page
            for marker in (
                b'id="persona-launch-card"',
                b'id="persona-launch-form"',
                b'id="persona-save-launch"',
                b'id="persona-discard-launch"',
                b'id="persona-restore-launch"',
                b'id="settings-dest-aihead"',
                b'id="settings-dest-workflows"',
                b'id="settings-dest-models"',
                b'id="settings-dest-voice"',
                b'id="settings-workflow-selector"',
                b'id="view-system"',
                b'id="system-tabs"',
                b"Discard unsaved edits",
                b"Reload from disk",
                b"Save all settings changes",
            ):
                assert marker in page
            assert b'id="settings-dest-system"' not in page
            assert b'id="settings-system-selector"' not in page
        finally:
            await server.stop()

    asyncio.run(run())


async def test_terminals_accepts_plain_shell_and_line_and_workflow_errors_are_400(server):
    from herdr_master.herdr.core_delegation import CoreDelegationError

    for payload in ({"argv": []}, {"line": "python -m http.server"}):
        response = await request(
            server,
            "/api/terminals",
            method="POST",
            body=json.dumps(payload).encode(),
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"201 Created" in response

    bad = await request(
        server,
        "/api/terminals",
        method="POST",
        body=json.dumps({"line": "   "}).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"400 Bad Request" in bad

    async def fail_workflow(**_kwargs):
        raise CoreDelegationError("missing model for harness")

    server.services.launch_workflow = fail_workflow
    failed = await request(
        server,
        "/api/workflows/launch",
        method="POST",
        body=json.dumps({"skill": "ergo", "intent": "test"}).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"400 Bad Request" in failed
    assert b"missing model for harness" in failed


async def test_ensure_aihead_run_config_validation_and_forwarding(server):
    recorded: list[dict] = []

    async def fake_ensure(**kwargs):
        recorded.append(kwargs)
        return {"state": "started", "address": "t1"}

    server.services.ensure_aihead = fake_ensure

    valid_cfg = {
        "skills": ["ergo", "direct"],
        "harnesses": {"codex": False},
        "models": {"pi": ["litellm/coding-flash"]},
    }
    ok = await request(
        server,
        "/api/aihead/ensure",
        method="POST",
        body=json.dumps({"kind": "pi", "run_config": valid_cfg}).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"200 OK" in ok
    assert recorded[-1]["run_config"] == valid_cfg

    null_cfg = await request(
        server,
        "/api/aihead/ensure",
        method="POST",
        body=json.dumps({"kind": "pi", "run_config": None}).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"200 OK" in null_cfg
    assert recorded[-1]["run_config"] is None

    for bad_value in ("invalid", ["ergo"], 123, True):
        bad = await request(
            server,
            "/api/aihead/ensure",
            method="POST",
            body=json.dumps({"kind": "pi", "run_config": bad_value}).encode(),
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"400 Bad Request" in bad
        assert b"run_config has invalid type" in bad

    async def fail_ensure(**_kwargs):
        raise ValueError("unsupported workflow skill 'bogus'")

    server.services.ensure_aihead = fail_ensure
    rejected = await request(
        server,
        "/api/aihead/ensure",
        method="POST",
        body=json.dumps({"run_config": {"skills": ["bogus"]}}).encode(),
        headers={"X-Cockpit-Token": "secret"},
    )
    assert b"400 Bad Request" in rejected
    assert b"unsupported workflow skill" in rejected


async def test_host_harnesses_routes_auth_csrf_allowlist_and_locks(tmp_path):
    class LiveFakeBridge(Bridge):
        def __init__(self):
            super().__init__()
            self.terms = {}

        async def exec_probe(self, argv, *, timeout=15.0):
            return {
                "exit_code": 0,
                "text": (
                    "__AIHEAD_PROBE_START__\n"
                    "HOME=/home/host\n"
                    "HOST=testbox\n"
                    "TOOL:npm=1\n"
                    "TOOL:curl=1\n"
                    "TOOL:git=1\n"
                    "HARNESS:agy=/home/host/.local/bin/agy\n"
                    "VERSION:agy=1.6.0\n"
                    "__AIHEAD_PROBE_END__\n"
                ),
            }

        async def run_terminal(self, *, argv=None, no_parent=False, keep=False, labels=None):
            addr = f"th{len(self.terms) + 1}"
            self.terms[addr] = {"address": addr, "state": "live", "exit_code": None}
            return {"address": addr}

        async def get_terminal(self, address):
            return {"terminal": dict(self.terms[address])}

        async def read_terminal(self, address, *, lines=120):
            return {"text": "installing...\n"}

        async def kill_terminal(self, address):
            self.terms[address]["state"] = "finished"
            self.terms[address]["exit_code"] = -9
            return {"killed": address}

    bridge = LiveFakeBridge()
    services = CockpitServices(project_root=tmp_path, bridge=bridge)
    services._harness_jobs.poll_interval = 0.02
    srv = CockpitServer(CockpitConfig(port=0, token="secret"), bridge=bridge, services=services)
    await srv.start()
    try:
        # 1. Unauthenticated POST is rejected with 401
        unauth = await request(srv, "/api/host/harnesses/codex/install", method="POST", body=b"{}")
        assert b"401 Unauthorized" in unauth

        # 2. Cross-origin CSRF POST is rejected with 403
        csrf = await request(
            srv,
            "/api/host/harnesses/codex/install",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret", "Origin": "https://evil.example"},
        )
        assert b"403 Forbidden" in csrf

        # 3. Unknown harness rejected with 400
        bad = await request(
            srv,
            "/api/host/harnesses/evil-harness/install",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"400 Bad Request" in bad
        assert b"unknown_harness" in bad

        # 4. Manual-only agy install rejected with 501
        manual = await request(
            srv,
            "/api/host/harnesses/agy/install",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"501 Not Implemented" in manual
        assert b"manual_only" in manual

        # 5. Valid install returns 202, duplicate concurrent returns 409, cancel returns 200
        started = await request(
            srv,
            "/api/host/harnesses/codex/install",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret"},
        )
        head, body = started.split(b"\r\n\r\n", 1)
        assert b"202 Accepted" in head
        job = json.loads(body)
        assert job["harness"] == "codex"
        assert job["status"] == "running"

        conflict = await request(
            srv,
            "/api/host/harnesses/codex/install",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"409 Conflict" in conflict
        assert b"harness_op_in_progress" in conflict

        cancelled = await request(
            srv,
            f"/api/host/harnesses/jobs/{job['job_id']}/cancel",
            method="POST",
            body=b"{}",
            headers={"X-Cockpit-Token": "secret"},
        )
        c_head, c_body = cancelled.split(b"\r\n\r\n", 1)
        assert b"200 OK" in c_head
        assert json.loads(c_body)["status"] == "cancelled"
    finally:
        await srv.stop()


async def test_cockpit_static_index_includes_host_harnesses_ui(server):
    resp = await request(server, "/", headers={"X-Cockpit-Token": "secret"})
    assert b"200 OK" in resp
    for marker in (
        b'id="host-harnesses-card"',
        b'id="host-harnesses-body"',
        b'id="host-harness-sync-banner"',
        b'id="harness-op-dialog"',
        b'id="skills-manage-harnesses"',
    ):
        assert marker in resp


@pytest.mark.asyncio
async def test_stt_transcribe_auth_csrf_limit_and_happy_path(server):
    recorded = {}

    async def fake_transcribe(audio_bytes, *, content_type="", language=None):
        recorded["audio"] = audio_bytes
        recorded["content_type"] = content_type
        recorded["language"] = language
        return {"text": "hello cockpit", "provider": "wyoming", "latency_ms": 17}

    async def fake_test(payload):
        recorded["test_payload"] = payload
        return {"ok": True, "provider": "wyoming", "latency_ms": 9, "message": "Connected"}

    server.services.transcribe_stt = fake_transcribe
    server.services.test_stt_connection = fake_test

    # 1. Auth required -> 401
    unauth = await request(
        server,
        "/api/stt/transcribe",
        method="POST",
        headers={"Content-Type": "audio/wav"},
        body=b"RIFFdemo",
    )
    assert b"401 Unauthorized" in unauth

    unauth_test = await request(
        server,
        "/api/stt/test",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=b"{}",
    )
    assert b"401 Unauthorized" in unauth_test

    # 2. Cross-origin CSRF rejected -> 403
    csrf = await request(
        server,
        "/api/stt/transcribe",
        method="POST",
        headers={
            "X-Cockpit-Token": "secret",
            "Origin": "https://evil.example",
            "Content-Type": "audio/wav",
        },
        body=b"RIFFdemo",
    )
    assert b"403 Forbidden" in csrf

    csrf_test = await request(
        server,
        "/api/stt/test",
        method="POST",
        headers={
            "X-Cockpit-Token": "secret",
            "Origin": "https://evil.example",
            "Content-Type": "application/json",
        },
        body=b"{}",
    )
    assert b"403 Forbidden" in csrf_test

    # 3. > 15 MiB rejected with 413 before reading body / JSON parsing
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(
        (
            "POST /api/stt/transcribe HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            "X-Cockpit-Token: secret\r\n"
            "Content-Type: audio/wav\r\n"
            f"Content-Length: {15 * 1024 * 1024 + 1}\r\n\r\n"
        ).encode()
    )
    await writer.drain()
    too_large = await reader.read()
    writer.close()
    await writer.wait_closed()
    assert b"413 Payload Too Large" in too_large

    # 4. Happy path raw binary audio + ?language=el -> 200
    ok = await request(
        server,
        "/api/stt/transcribe?language=el",
        method="POST",
        headers={"X-Cockpit-Token": "secret", "Content-Type": "audio/wav"},
        body=b"RIFF\x00\x01\x02raw-binary",
    )
    head, body = ok.split(b"\r\n\r\n", 1)
    assert b"200 OK" in head
    payload = json.loads(body)
    assert payload == {"text": "hello cockpit", "provider": "wyoming", "latency_ms": 17}
    assert recorded["audio"] == b"RIFF\x00\x01\x02raw-binary"
    assert recorded["content_type"] == "audio/wav"
    assert recorded["language"] == "el"

    # 5. POST /api/stt/test happy path -> 200
    test_resp = await request(
        server,
        "/api/stt/test",
        method="POST",
        headers={"X-Cockpit-Token": "secret", "Content-Type": "application/json"},
        body=b'{"uri":"tcp://127.0.0.1:10300"}',
    )
    t_head, t_body = test_resp.split(b"\r\n\r\n", 1)
    assert b"200 OK" in t_head
    assert json.loads(t_body)["ok"] is True

    # 6. GET /api/stt/status & static stt.js + index markers
    status_resp = await request(server, "/api/stt/status", headers={"X-Cockpit-Token": "secret"})
    assert b"200 OK" in status_resp

    js_resp = await request(server, "/static/stt.js", headers={"X-Cockpit-Token": "secret"})
    assert b"200 OK" in js_resp and b"createSTTController" in js_resp

    page = await request(server, "/", headers={"X-Cockpit-Token": "secret"})
    assert b"200 OK" in page
    for marker in (
        b'id="send-mic"',
        b'id="send-mic-cancel"',
        b'id="stt-status"',
        b'id="settings-panel-stt"',
        b'id="close-idle-tabs"',
        b'aria-label="Close idle tabs (none idle)"',
        b"pwa.js?v=29",
        b"styles.css?v=29",
        b"app.js?v=29",
    ):
        assert marker in page


@pytest.mark.asyncio
async def test_agent_chat_routes_require_auth_and_preserve_target(server):
    calls = []

    async def listing():
        return {"messages": [], "sessions": [], "default_session": None}

    async def send(session_id, text):
        calls.append((session_id, text))
        return {"sent": True}

    server.services.agent_chat = SimpleNamespace(list=listing, send=send)
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}
    body = json.dumps({"session_id": "t1:123:456", "text": "Hello"}).encode()
    assert b"401 Unauthorized" in await request(server, "/api/agent-chat")
    assert b"401 Unauthorized" in await request(
        server, "/api/agent-chat/send", method="POST", body=body
    )
    assert b"403 Forbidden" in await request(
        server, "/api/agent-chat/send", method="POST", body=body,
        headers={**headers, "Origin": "https://evil.example"},
    )
    assert b"200 OK" in await request(server, "/api/agent-chat", headers=headers)
    assert b"200 OK" in await request(
        server, "/api/agent-chat/send", method="POST", body=body, headers=headers,
    )
    assert calls == [("t1:123:456", "Hello")]
    page = await request(server, "/", headers=headers)
    for marker in (b'id="tab-agent-chat"', b'id="agent-chat-badge"',
                   b'id="agent-chat-filters"', b'id="agent-chat-form"',
                   b'id="agent-chat-mic"', b'id="agent-chat-mic-cancel"'):
        assert marker in page


@pytest.mark.asyncio
async def test_multi_connection_ui_markers_and_static_assets(server):
    headers = {"X-Cockpit-Token": "secret"}
    page = await request(server, "/", headers=headers)
    assert b"200 OK" in page
    for marker in (
        b'id="conn-switcher"',
        b'id="conn-select"',
        b'id="conn-status-dot"',
        b'id="conn-manage-open"',
        b'id="connections-dialog"',
        b'aria-modal="true"',
        b'id="conn-list"',
        b'id="conn-add-form"',
        b'id="conn-kind"',
        b'id="conn-fields-ssh"',
        b'id="conn-fields-wsl"',
        b'id="conn-fields-command"',
        b'id="conn-fields-local"',
        b"ssh-agent",
    ):
        assert marker in page, f"Missing marker in /: {marker!r}"
    # Single unified connection/peer selector: no second host dropdown or top Manage button
    assert b'id="machine-switcher-row"' not in page
    assert b'id="machine-select"' not in page
    switcher_start = page.index(b'<div id="conn-switcher"')
    switcher_end = page.index(b"<nav ", switcher_start)
    switcher_html = page[switcher_start:switcher_end]
    assert b'id="conn-manage-open"' not in switcher_html

    # Combined Settings & Manage Connections menu lives in the sidebar footer next to Event Stream
    footer_start = page.index(b'<div class="fleet-footer">')
    footer_end = page.index(b"</aside>", footer_start)
    footer_html = page[footer_start:footer_end]
    for footer_marker in (
        b'<details class="events">',
        b'id="fleet-settings-toggle"',
        b'id="fleet-settings-menu"',
        b'role="menu"',
        b'id="conn-manage-open"',
        b'id="tab-settings"',
    ):
        assert footer_marker in footer_html, f"Missing marker in footer: {footer_marker!r}"
    # Ensure zero password inputs inside the connections dialog (zero-secret profile design)
    dialog_start = page.index(b'<dialog id="connections-dialog"')
    dialog_end = page.index(b"</dialog>", dialog_start)
    dialog_html = page[dialog_start:dialog_end]
    assert b'type="password"' not in dialog_html

    term_js = await request(server, "/static/terminal.js", headers=headers)
    assert b"200 OK" in term_js
    assert b"export function pathBasename" in term_js
    assert b"export function withQueryParams" in term_js

    app_js = await request(server, "/static/app.js", headers=headers)
    assert b"200 OK" in app_js
    assert b"decorateApiRequest" in app_js
    assert b"switchConnection" in app_js
    assert b"fleetHostInfo" in app_js
    assert b"terminalPeerName" in app_js
    assert b"fleet-host-group" in app_js

    styles_css = await request(server, "/static/styles.css", headers=headers)
    assert b"200 OK" in styles_css
    assert b".fleet-host-group" in styles_css
    assert b".fleet-host-header" in styles_css
    assert b".fleet-host-role" in styles_css


@pytest.mark.asyncio
async def test_remote_inbox_and_plans_server_dispatch(tmp_path):
    """Async inbox & plans HTTP routes await remote CoreBridge file/exec RPCs."""
    from herdr_master.cockpit.core_bridge import CockpitError
    from herdr_master.cockpit.services import CockpitServices

    files: dict[str, str] = {}

    class RemoteBridge:
        is_remote = True

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "linux", "arch": "x86_64", "home": "/remote/alice", "shell": "sh"}

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            if path not in files:
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": files[path]}

        async def file_write(self, path, data, *, cwd=None, on=None):
            text = data if isinstance(data, str) else data.decode("utf-8")
            files[path] = text
            return {"path": path, "bytes": len(text.encode("utf-8"))}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            return {"code": 0, "stdout": "", "stderr": "", "timed_out": False, "truncated": False}

    bridge = RemoteBridge()
    services = CockpitServices(project_root=tmp_path, bridge=bridge)
    server = CockpitServer(CockpitConfig(port=0, token="secret"), bridge=bridge, services=services)

    item, status = await server._dispatch(
        "POST", "/api/inbox", {}, {"kind": "question", "title": "Remote Q", "body": "Body"}
    )
    assert status == 201
    assert "/remote/alice/.herdr-master/cockpit/cockpit_inbox.json" in files

    inbox, status = await server._dispatch("GET", "/api/inbox", {}, {})
    assert status == 200 and inbox["unread_count"] == 1

    plan, status = await server._dispatch(
        "POST", "/api/plans", {}, {"title": "Remote Plan", "plan": "# Plan"}
    )
    assert status == 201
    plans, status = await server._dispatch("GET", "/api/plans", {}, {})
    assert status == 200 and plans["pending_count"] == 1
    got, status = await server._dispatch("GET", f"/api/plans/{plan['id']}", {}, {})
    assert status == 200 and got["title"] == "Remote Plan"
    _, status = await server._dispatch(
        "POST", f"/api/plans/{plan['id']}/decide", {}, {"decision": "archive"}
    )
    assert status == 200
    cleared, status = await server._dispatch("POST", "/api/plans/clear-non-pending", {}, {})
    assert status == 200 and cleared == {"deleted_count": 1, "pending_count": 0}
    deleted, status = await server._dispatch("DELETE", f"/api/inbox/{item['id']}", {}, {})
    assert status == 200 and deleted == {"deleted": item["id"]}


@pytest.mark.asyncio
async def test_quick_keys_order_svg_arrows_and_android_pwa_viewport(server):
    from html.parser import HTMLParser

    headers = {"X-Cockpit-Token": "secret"}
    page = await request(server, "/", headers=headers)
    assert b"200 OK" in page
    html = page.split(b"\r\n\r\n", 1)[1].decode("utf-8")

    assert "viewport-fit=cover" in html
    assert "interactive-widget=resizes-content" in html
    assert "/static/pwa.js?v=29" in html
    assert "/static/styles.css?v=29" in html
    assert "/static/app.js?v=29" in html

    class QuickKeysParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_quick_keys = False
            self.depth = 0
            self.current_btn = None
            self.buttons = []

        def handle_starttag(self, tag, attrs):
            attr_map = dict(attrs)
            if not self.in_quick_keys and tag == "div" and attr_map.get("id") == "quick-keys":
                self.in_quick_keys = True
                self.depth = 1
                return
            if not self.in_quick_keys:
                return
            if tag == "div":
                self.depth += 1
            elif tag == "button":
                self.current_btn = {
                    "attrs": attr_map,
                    "text": [],
                    "svgs": [],
                }
            elif tag == "svg" and self.current_btn is not None:
                self.current_btn["svgs"].append(attr_map)

        def handle_endtag(self, tag):
            if not self.in_quick_keys:
                return
            if tag == "button" and self.current_btn is not None:
                self.current_btn["text"] = "".join(self.current_btn["text"]).strip()
                self.buttons.append(self.current_btn)
                self.current_btn = None
            elif tag == "div":
                self.depth -= 1
                if self.depth == 0:
                    self.in_quick_keys = False

        def handle_data(self, data):
            if self.current_btn is not None:
                self.current_btn["text"].append(data)

    parser = QuickKeysParser()
    parser.feed(html)
    buttons = parser.buttons

    ordered_keys = [
        b["attrs"].get("data-keys")
        or b["attrs"].get("data-modifier")
        or b["attrs"].get("id")
        for b in buttons
    ]
    assert ordered_keys == [
        "esc",
        "ctrl+c",
        "ctrl",
        "up",
        "down",
        "left",
        "right",
        "attach-file",
        "enter",
        "tab",
        "y,enter",
        "interrupt",
        "keep",
        "labels",
        "kill",
        "remove",
    ]

    ctrl_btn = buttons[2]
    assert ctrl_btn["text"] == "Ctrl"
    assert ctrl_btn["attrs"].get("aria-pressed") == "false"

    expected_arrows = [
        (3, "up", "Arrow Up", "Up"),
        (4, "down", "Arrow Down", "Down"),
        (5, "left", "Arrow Left", "Left"),
        (6, "right", "Arrow Right", "Right"),
    ]
    for idx, data_key, aria_label, title in expected_arrows:
        btn = buttons[idx]
        assert btn["attrs"].get("data-keys") == data_key
        assert btn["attrs"].get("aria-label") == aria_label
        assert btn["attrs"].get("title") == title
        assert btn["text"] == ""
        assert len(btn["svgs"]) == 1
        assert btn["svgs"][0].get("aria-hidden") == "true"
        assert btn["svgs"][0].get("stroke") == "currentColor"

    styles_resp = await request(server, "/static/styles.css", headers=headers)
    assert b"200 OK" in styles_resp
    styles = styles_resp.split(b"\r\n\r\n", 1)[1].decode("utf-8")
    for css_marker in (
        "var(--app-height, 100dvh)",
        "env(safe-area-inset-bottom, 0px)",
        "overflow-x: auto",
        "display-mode: standalone",
    ):
        assert css_marker in styles, f"Missing CSS marker: {css_marker}"


@pytest.mark.asyncio
async def test_api_experts_connection_scoped_routing_and_active_default(tmp_path, monkeypatch):
    from pathlib import Path

    from herdr_master.cockpit.connections import (
        ConnectionManager,
        ConnectionProfile,
        ConnectionStore,
    )
    from herdr_master.cockpit.core_bridge import CockpitError
    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    local_experts = tmp_path / "local_experts"
    launched_terms: list[dict] = []

    class LocalStubBridge:
        is_remote = False
        socket_path = tmp_path / "local.sock"

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    class RemoteStubBridge:
        is_remote = True
        socket_path = tmp_path / "remote.sock"

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "linux", "arch": "x86_64", "home": str(remote_home), "shell": "sh"}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            p = Path(path)
            if not p.is_file():
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": p.read_text(encoding="utf-8")}

        async def file_write(self, path, data, *, cwd=None, on=None):
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            p.write_bytes(raw)
            return {"path": path, "bytes": len(raw)}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            proc = await asyncio.create_subprocess_exec(
                *(argv or []),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout or 10.0)
            return {
                "code": proc.returncode,
                "stdout": base64.b64encode(stdout).decode("ascii"),
                "stderr": base64.b64encode(stderr).decode("ascii"),
                "timed_out": False,
                "truncated": False,
            }

        async def run_terminal(self, **kwargs):
            launched_terms.append(kwargs)
            return {"address": "t99r", "state": "live"}

    conn_store = ConnectionStore(tmp_path / "conns")
    conn_store.save(
        [
            ConnectionProfile.default_local(),
            ConnectionProfile(id="ssh-dev", name="SSH Dev", kind="ssh", host="dev.example"),
        ],
        active_id="local",
    )

    local_bridge = LocalStubBridge()
    remote_bridge = RemoteStubBridge()
    local_services = CockpitServices(
        project_root=tmp_path, bridge=local_bridge, experts_dir=local_experts
    )
    remote_services = CockpitServices(project_root=tmp_path, bridge=remote_bridge)
    monkeypatch.setattr(
        remote_services,
        "_resolve_host_harness_executable",
        lambda *_a, **_kw: asyncio.sleep(0, result=None),
    )

    mgr = ConnectionManager(
        store=conn_store,
        project_root=tmp_path,
        bridge_factory=lambda p: local_bridge if p.id == "local" else remote_bridge,
        services_factory=lambda p, _b: local_services if p.id == "local" else remote_services,
    )
    srv = CockpitServer(
        CockpitConfig(
            port=0,
            token="secret",
            project_root=tmp_path,
            auth_dir=tmp_path / "auth",
            experts_dir=local_experts,
        ),
        connections=mgr,
    )
    await srv.start()
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}
    try:
        # 1. Default active connection (local): creates in local_experts
        resp = await request(
            srv,
            "/api/experts",
            method="POST",
            headers=headers,
            body=json.dumps(
                {"id": "local-only", "name": "Local Only", "instructions": "# Local\nHi."}
            ).encode(),
        )
        assert b"201 Created" in resp
        assert (local_experts / "local-only.md").is_file()

        # 2. Explicit ?conn=ssh-dev creates in remote_home/.herdr-master/cockpit/experts/
        resp = await request(
            srv,
            "/api/experts?conn=ssh-dev",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "id": "remote-only",
                    "name": "Remote Only",
                    "harness": "claude",
                    "instructions": "# Remote\nHello.",
                }
            ).encode(),
        )
        assert b"201 Created" in resp
        remote_file = remote_home / ".herdr-master" / "cockpit" / "experts" / "remote-only.md"
        assert remote_file.is_file()
        assert not (local_experts / "remote-only.md").exists()

        # 3. Listing with ?conn=ssh-dev vs default (local) stays isolated per host
        list_local = json.loads(
            (await request(srv, "/api/experts", headers={"X-Cockpit-Token": "secret"}))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert [e["id"] for e in list_local["experts"]] == ["local-only"]

        list_remote = json.loads(
            (
                await request(
                    srv, "/api/experts?conn=ssh-dev", headers={"X-Cockpit-Token": "secret"}
                )
            )
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert [e["id"] for e in list_remote["experts"]] == ["remote-only"]

        # 4. Export & import with ?conn=ssh-dev target the remote host
        exp_resp = await request(
            srv,
            "/api/experts/export?conn=ssh-dev&ids=remote-only&format=md",
            headers={"X-Cockpit-Token": "secret"},
        )
        assert b"200 OK" in exp_resp
        md_payload = exp_resp.split(b"\r\n\r\n", 1)[1]
        assert b"id: remote-only" in md_payload

        imp_resp = await request(
            srv,
            "/api/experts/import?conn=ssh-dev&conflict=rename",
            method="POST",
            headers={"X-Cockpit-Token": "secret", "Content-Type": "text/markdown"},
            body=md_payload,
        )
        assert b"200 OK" in imp_resp
        renamed_remote = (
            remote_home / ".herdr-master" / "cockpit" / "experts" / "remote-only-2.md"
        )
        assert renamed_remote.is_file()

        # 5. Launch with ?conn=ssh-dev loads Expert from remote host
        launch_resp = await request(
            srv,
            "/api/experts/remote-only/launch?conn=ssh-dev",
            method="POST",
            headers=headers,
            body=json.dumps({"cwd": str(remote_home)}).encode(),
        )
        assert b"201 Created" in launch_resp
        assert launched_terms and launched_terms[-1]["labels"]["aihead.expert"] == "remote-only"

        # 6. Activating ssh-dev makes calls WITHOUT ?conn= default to ssh-dev
        act_resp = await request(
            srv,
            "/api/connections/ssh-dev/activate",
            method="POST",
            headers=headers,
            body=b"{}",
        )
        assert b"200 OK" in act_resp
        list_active = json.loads(
            (await request(srv, "/api/experts", headers={"X-Cockpit-Token": "secret"}))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert {e["id"] for e in list_active["experts"]} == {"remote-only", "remote-only-2"}

        # 7. Unknown ?conn= returns 404
        bad_conn = await request(
            srv, "/api/experts?conn=does-not-exist", headers={"X-Cockpit-Token": "secret"}
        )
        assert b"404 Not Found" in bad_conn
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_api_inbox_plans_experts_forward_peer_on_query_and_body(tmp_path, monkeypatch):
    from pathlib import Path

    from herdr_master.cockpit.connections import (
        ConnectionManager,
        ConnectionProfile,
        ConnectionStore,
    )
    from herdr_master.cockpit.core_bridge import CockpitError
    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    hp_home = tmp_path / "hp_home"
    hp_home.mkdir()
    local_experts = tmp_path / "local_experts"
    local_dropbox = tmp_path / "local_dropbox"
    recorded_on: list[tuple[str, str | None]] = []
    launched_terms: list[dict] = []

    class PeerAwareLocalBridge:
        is_remote = False
        socket_path = tmp_path / "local.sock"

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            return {"sent": True}

        async def probe_host_profile(self, *, on=None, refresh=False):
            recorded_on.append(("probe_host_profile", on))
            assert on == "hp"
            return {"os": "linux", "arch": "x86_64", "home": str(hp_home), "shell": "sh"}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            recorded_on.append(("file_read", on))
            p = Path(path)
            if not p.is_file():
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": p.read_text(encoding="utf-8")}

        async def file_write(self, path, data, *, cwd=None, on=None):
            recorded_on.append(("file_write", on))
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            p.write_bytes(raw)
            return {"path": path, "bytes": len(raw)}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            recorded_on.append(("machine_exec", on))
            proc = await asyncio.create_subprocess_exec(
                *(argv or []),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout or 10.0)
            return {
                "code": proc.returncode,
                "stdout": base64.b64encode(stdout).decode("ascii"),
                "stderr": base64.b64encode(stderr).decode("ascii"),
                "timed_out": False,
                "truncated": False,
            }

        async def run_terminal(self, **kwargs):
            recorded_on.append(("run_terminal", kwargs.get("on")))
            launched_terms.append(kwargs)
            return {"address": "hp/t77", "state": "live"}

    conn_store = ConnectionStore(tmp_path / "conns")
    conn_store.save([ConnectionProfile.default_local()], active_id="local")
    bridge = PeerAwareLocalBridge()
    services = CockpitServices(
        project_root=tmp_path,
        bridge=bridge,
        dropbox_dir=local_dropbox,
        experts_dir=local_experts,
    )
    monkeypatch.setattr(
        services,
        "_resolve_host_harness_executable",
        lambda *_a, **_kw: asyncio.sleep(0, result=None),
    )

    mgr = ConnectionManager(
        store=conn_store,
        project_root=tmp_path,
        bridge_factory=lambda _p: bridge,
        services_factory=lambda _p, _b: services,
    )
    srv = CockpitServer(
        CockpitConfig(
            port=0,
            token="secret",
            project_root=tmp_path,
            auth_dir=tmp_path / "auth",
            experts_dir=local_experts,
        ),
        connections=mgr,
    )
    await srv.start()
    auth = {"X-Cockpit-Token": "secret"}
    json_headers = {**auth, "Content-Type": "application/json"}
    try:
        # --- Inbox with ?conn=local&on=hp and body.on='hp' ---
        resp = await request(
            srv,
            "/api/inbox?conn=local",
            method="POST",
            headers=json_headers,
            body=json.dumps(
                {"kind": "question", "title": "Peer Q", "body": "On hp", "on": "hp"}
            ).encode(),
        )
        assert b"201 Created" in resp
        created_inbox = json.loads(resp.split(b"\r\n\r\n", 1)[1].decode())

        list_inbox = json.loads(
            (await request(srv, "/api/inbox?conn=local&on=hp", headers=auth))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert [i["id"] for i in list_inbox["items"]] == [created_inbox["id"]]

        # Local inbox stays empty
        local_inbox = json.loads(
            (await request(srv, "/api/inbox?conn=local", headers=auth))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert local_inbox["items"] == []

        del_inbox = await request(
            srv,
            f"/api/inbox/{created_inbox['id']}?conn=local&on=hp",
            method="DELETE",
            headers=auth,
        )
        assert b"200 OK" in del_inbox

        # --- Plans with ?conn=local&on=hp and body.on='hp' ---
        resp = await request(
            srv,
            "/api/plans?conn=local",
            method="POST",
            headers=json_headers,
            body=json.dumps({"title": "HP Plan", "plan": "# Plan on hp", "on": "hp"}).encode(),
        )
        assert b"201 Created" in resp
        created_plan = json.loads(resp.split(b"\r\n\r\n", 1)[1].decode())

        list_plans = json.loads(
            (await request(srv, "/api/plans?conn=local&on=hp", headers=auth))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert [p["id"] for p in list_plans["plans"]] == [created_plan["id"]]

        detail_plan = json.loads(
            (await request(srv, f"/api/plans/{created_plan['id']}?conn=local&on=hp", headers=auth))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert detail_plan["title"] == "HP Plan"

        decide_resp = await request(
            srv,
            f"/api/plans/{created_plan['id']}/decide?conn=local",
            method="POST",
            headers=json_headers,
            body=json.dumps({"decision": "approve", "note": "LGTM", "on": "hp"}).encode(),
        )
        assert b"200 OK" in decide_resp

        del_plan = await request(
            srv,
            f"/api/plans/{created_plan['id']}?conn=local&on=hp",
            method="DELETE",
            headers=auth,
        )
        assert b"200 OK" in del_plan

        # --- Experts with ?conn=local&on=hp and body.on='hp' ---
        create_exp = await request(
            srv,
            "/api/experts?conn=local",
            method="POST",
            headers=json_headers,
            body=json.dumps(
                {
                    "id": "hp-specialist",
                    "name": "HP Specialist",
                    "harness": "claude",
                    "instructions": "# HP\nPeer expert.",
                    "on": "hp",
                }
            ).encode(),
        )
        assert b"201 Created" in create_exp
        assert (hp_home / ".herdr-master" / "cockpit" / "experts" / "hp-specialist.md").is_file()
        assert not (local_experts / "hp-specialist.md").exists()

        list_exp = json.loads(
            (await request(srv, "/api/experts?conn=local&on=hp", headers=auth))
            .split(b"\r\n\r\n", 1)[1]
            .decode()
        )
        assert [e["id"] for e in list_exp["experts"]] == ["hp-specialist"]

        put_exp = await request(
            srv,
            "/api/experts/hp-specialist?conn=local&on=hp",
            method="PUT",
            headers=json_headers,
            body=json.dumps({"description": "Updated on hp"}).encode(),
        )
        assert b"200 OK" in put_exp

        exp_dl = await request(
            srv,
            "/api/experts/export?conn=local&on=hp&ids=hp-specialist&format=md",
            headers=auth,
        )
        assert b"200 OK" in exp_dl
        assert b"id: hp-specialist" in exp_dl

        launch_exp = await request(
            srv,
            "/api/experts/hp-specialist/launch?conn=local&on=hp",
            method="POST",
            headers=json_headers,
            body=json.dumps({"cwd": str(hp_home), "on": "hp"}).encode(),
        )
        assert b"201 Created" in launch_exp
        assert launched_terms and launched_terms[-1]["on"] == "hp"

        del_exp = await request(
            srv,
            "/api/experts/hp-specialist?conn=local&on=hp",
            method="DELETE",
            headers=auth,
        )
        assert b"200 OK" in del_exp
        assert not (hp_home / ".herdr-master" / "cockpit" / "experts" / "hp-specialist.md").exists()

        # Every single bridge call recorded during peer-scoped operations forwarded on='hp'
        assert recorded_on
        assert all(on_val == "hp" for _, on_val in recorded_on), recorded_on
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_tasks_routes_honor_conn_and_on(server, monkeypatch):
    remote_services = Services()
    orig_resolve = server._resolve_target

    async def fake_resolve(query):
        if query.get("conn") == ["remote-win"]:
            return server.bridge, remote_services
        return await orig_resolve(query)

    monkeypatch.setattr(server, "_resolve_target", fake_resolve)
    headers = {"X-Cockpit-Token": "secret", "Content-Type": "application/json"}

    post_resp = await request(
        server,
        "/api/tasks?conn=remote-win",
        method="POST",
        headers=headers,
        body=json.dumps({"objective": "sync tasks", "on": "win-host"}).encode(),
    )
    assert b"201 Created" in post_resp
    created = json.loads(post_resp.split(b"\r\n\r\n", 1)[1])["task"]

    get_resp = await request(server, "/api/tasks?conn=remote-win&on=win-host", headers=headers)
    assert b"200 OK" in get_resp

    del_resp = await request(
        server,
        f"/api/tasks/{created['id']}?conn=remote-win&on=win-host",
        method="DELETE",
        headers=headers,
    )
    assert b"200 OK" in del_resp

    call_names_and_on = [(name, kw.get("on")) for name, _, kw in remote_services.calls]
    assert ("record_task_async", "win-host") in call_names_and_on
    assert ("list_tasks_async", "win-host") in call_names_and_on
    assert ("delete_task_async", "win-host") in call_names_and_on
