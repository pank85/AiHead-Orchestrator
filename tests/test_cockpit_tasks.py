"""Task ledger tests for the cockpit tasks API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from herdr_master.cockpit.crons import terminal_status
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.tasks import PRUNE_MS, TaskStore


def test_record_running_task(tmp_path):
    store = TaskStore(tmp_path)
    task = store.record("fix the bug", session_address="t1abc", origin="ai", host="local")
    assert task["status"] == "running"
    assert task["origin"] == "ai"
    assert task["host"] == "local"
    assert task["objective"] == "fix the bug"
    assert task["created_ms"] == task["updated_ms"]
    assert len(task["id"]) == 32
    # persisted
    assert TaskStore(tmp_path).get(task["id"]) == task


def test_record_defaults_origin_and_host(tmp_path):
    store = TaskStore(tmp_path)
    task = store.record(None, session_address=None, origin="bogus")
    assert task["origin"] == "user"
    assert task["host"] == "local"
    assert task["objective"] == ""
    assert task["session_address"] is None


def test_lifecycle_transitions(tmp_path):
    store = TaskStore(tmp_path)
    first = store.record("a", session_address="t1", origin="cron")
    second = store.record("b", session_address="t2", origin="expert")
    third = store.record("c", session_address="t3", origin="ai")

    # newest first
    assert [t["id"] for t in store.list()] == [third["id"], second["id"], first["id"]]

    done = store.finish(first["id"], "done")
    assert done["status"] == "done" and done["updated_ms"] >= done["created_ms"]
    assert store.get(first["id"])["status"] == "done"
    assert store.finish("missing", "done") is None

    try:
        store.finish(second["id"], "running")
    except ValueError as exc:
        assert "status" in str(exc)
    else:
        raise AssertionError("finish() must reject non-terminal statuses")


def test_terminal_status_mapping():
    assert terminal_status({"exit_code": 0, "reason": "exited"}) == "done"
    assert terminal_status({"exit_code": None}) == "done"
    assert terminal_status({"exit_code": 3, "reason": "exited"}) == "failed"
    assert terminal_status({"reason": "killed"}) == "cancelled"
    assert terminal_status({"exit_code": 0, "signal": 9}) == "cancelled"


def test_handle_event_finishes_matching_running_tasks(tmp_path):
    store = TaskStore(tmp_path)
    run = store.record("a", session_address="t1", origin="cron")
    other = store.record("b", session_address="t2", origin="user")

    assert store.handle_event({"type": "status", "terminal": "t1"}) == []
    assert store.handle_event({"type": "finished", "terminal": "nope", "data": {}}) == []

    finished = store.handle_event(
        {"type": "finished", "terminal": "t1", "data": {"exit_code": 2, "reason": "exited"}}
    )
    assert [t["id"] for t in finished] == [run["id"]]
    assert store.get(run["id"])["status"] == "failed"
    assert store.get(other["id"])["status"] == "running"

    # a second finished event for the same address is a no-op (already terminal)
    assert store.handle_event({"type": "finished", "terminal": "t1", "data": {}}) == []


def test_prune_finished_tasks_older_than_week(tmp_path):
    now = 1_800_000_000_000
    store = TaskStore(tmp_path)
    old_done = store.record("old", session_address="t1", origin="cron")
    old_running = store.record("still running", session_address="t2", origin="ai")
    fresh = store.record("fresh", session_address="t3", origin="user")
    store.finish(old_done["id"], "done")
    store.finish(fresh["id"], "done")
    # backdate: old_done finished 8 days ago, fresh finished just now.
    doc = store.load()

    def apply(d):
        for t in d["tasks"]:
            if t["id"] == old_done["id"]:
                t["updated_ms"] = now - PRUNE_MS - 1000
            elif t["id"] == old_running["id"]:
                t["created_ms"] = t["updated_ms"] = now - PRUNE_MS - 1000
            elif t["id"] == fresh["id"]:
                t["updated_ms"] = now - 1000

    store.mutate(apply)
    del store

    reloaded = TaskStore(tmp_path, now_ms=now)
    ids = [t["id"] for t in reloaded.list()]
    assert old_done["id"] not in ids
    assert old_running["id"] in ids  # running tasks are never pruned
    assert fresh["id"] in ids
    assert doc["tasks"]  # sanity: ledger had entries before reload


# --- route + hooks -----------------------------------------------------------


def _headers(server, body=b""):
    return {
        "Host": f"127.0.0.1:{server.port}",
        "X-Cockpit-Token": server.config.token,
        **({"Content-Type": "application/json"} if body else {}),
        "Content-Length": str(len(body)),
    }


async def _request(server, path, method="GET", body=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    payload = json.dumps(body).encode() if body is not None else b""
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in _headers(server, payload).items()
    )
    writer.write(head.encode() + b"\r\n" + payload)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    status = int(raw.split(b" ", 2)[1])
    return status, json.loads(raw.split(b"\r\n\r\n", 1)[1] or b"null")


async def test_tasks_route_newest_first(tmp_path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    try:
        server.tasks.record("one", session_address="t1", origin="ai")
        server.tasks.record("two", session_address="t2", origin="cron")
        status, data = await _request(server, "/api/tasks")
        assert status == 200
        assert [t["objective"] for t in data["tasks"]] == ["two", "one"]
        assert set(data["tasks"][0]) == {
            "id", "objective", "info", "verdict", "status", "session_address", "origin", "host",
            "created_ms", "updated_ms",
        }
    finally:
        await server.stop()


async def test_launch_hooks_record_tasks(tmp_path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    try:
        await server._record_launch(
            {"address": "t1", "created": True}, "first", origin="ai", on=None
        )
        await server._record_launch({"address": "t2"}, "second", origin="expert", on=None)
        await server._record_launch({"address": "t3"}, "third", origin="user", on=None)
        # ensure that re-used an existing session records nothing
        await server._record_launch(
            {"address": "t1", "created": False}, "nope", origin="ai", on=None
        )
        await server._record_launch({"error": "x"}, "nope", origin="ai", on=None)
        await server._record_launch("garbage", "nope", origin="ai", on=None)
        tasks = server.tasks.list()
        assert [t["objective"] for t in tasks] == ["third", "second", "first"]
        assert [t["origin"] for t in tasks] == ["user", "expert", "ai"]
        assert tasks[1]["host"] == "local"

        # the event loop closes running tasks by session address
        await server.services.handle_task_event_async(
            server.tasks, {"type": "finished", "terminal": "t2", "data": {"exit_code": 0}}
        )
        assert [t["status"] for t in server.tasks.list()] == ["running", "done", "running"]
    finally:
        await server.stop()


async def test_cockpit_env_includes_token_header(tmp_path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    try:
        env = server._cockpit_env_for_target(server.bridge)
        assert env is None or env["X-Cockpit-Token"] == server.config.token
    finally:
        await server.stop()


def test_delete_task(tmp_path):
    store = TaskStore(tmp_path)
    task = store.record("remove me", origin="manual", status="pending")
    assert task["origin"] == "manual"
    assert task["status"] == "pending"
    assert task["session_address"] is None
    assert store.delete(task["id"]) is True
    assert store.get(task["id"]) is None
    assert TaskStore(tmp_path).get(task["id"]) is None
    assert store.delete(task["id"]) is False
    assert store.delete("missing") is False


async def test_tasks_post_and_delete_routes(tmp_path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    try:
        status, err = await _request(server, "/api/tasks", method="POST", body={"objective": "   "})
        assert status == 400
        assert "objective" in err["error"]["message"]

        status, created = await _request(
            server,
            "/api/tasks",
            method="POST",
            body={"objective": "write docs", "origin": "manual", "status": "pending"},
        )
        assert status == 201
        task = created["task"]
        assert task["objective"] == "write docs"
        assert task["origin"] == "manual"
        assert task["status"] == "pending"
        assert task["session_address"] is None
        assert task["host"] == "local"

        status, listed = await _request(server, "/api/tasks")
        assert status == 200
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]

        status, deleted = await _request(server, f"/api/tasks/{task['id']}", method="DELETE")
        assert status == 200
        assert deleted == {"deleted": task["id"]}

        status, missing = await _request(server, f"/api/tasks/{task['id']}", method="DELETE")
        assert status == 404
        assert missing["error"]["code"] == "not_found"
    finally:
        await server.stop()


class _FakeRemoteTasksBridge:
    is_remote = True

    def __init__(self, home="/remote/alice", os_name="linux"):
        self.home = home
        self.os_name = os_name
        self.files: dict[str, str] = {}
        self.reads: list[tuple[str, str | None]] = []
        self.writes: list[tuple[str, str | None]] = []

    async def probe_host_profile(self, *, on=None, refresh=False):
        return {"os": self.os_name, "home": self.home}

    async def file_read(self, path, *, on=None):
        from herdr_master.cockpit.services import CockpitError

        self.reads.append((path, on))
        if path not in self.files:
            raise CockpitError("not found", status_code=404, code="not_found")
        return {"text": self.files[path]}

    async def file_write(self, path, text, *, on=None):
        self.writes.append((path, on))
        self.files[path] = text
        return {"ok": True}

    async def connect(self):
        return None

    async def close(self):
        return None

    async def subscribe_events(self):
        if False:
            yield {}

    async def unsubscribe_events(self):
        return None


async def test_tasks_remote_host_fs_crud(tmp_path):
    bridge = _FakeRemoteTasksBridge()
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=bridge,
    )
    await server.start()
    expected_path = "/remote/alice/.herdr-master/cockpit/tasks.json"
    try:
        # Missing remote tasks.json returns empty list
        status, listed = await _request(server, "/api/tasks")
        assert status == 200
        assert listed == {"tasks": []}
        assert (expected_path, None) in bridge.reads

        # POST writes remote tasks.json, never local TaskStore
        status, created = await _request(
            server,
            "/api/tasks",
            method="POST",
            body={"objective": "remote job", "origin": "manual", "status": "pending"},
        )
        assert status == 201
        task = created["task"]
        assert task["objective"] == "remote job"
        assert task["origin"] == "manual"
        assert task["status"] == "pending"
        assert expected_path in bridge.files
        assert server.tasks.list() == []
        assert not (Path(tmp_path) / "tasks.json").exists()

        # GET reads back created task
        status, listed = await _request(server, "/api/tasks")
        assert status == 200
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]

        # DELETE removes from remote tasks.json; second DELETE returns 404
        status, deleted = await _request(server, f"/api/tasks/{task['id']}", method="DELETE")
        assert status == 200
        assert deleted == {"deleted": task["id"]}
        assert json.loads(bridge.files[expected_path])["tasks"] == []

        status, missing = await _request(server, f"/api/tasks/{task['id']}", method="DELETE")
        assert status == 404
        assert missing["error"]["code"] == "not_found"
    finally:
        await server.stop()


async def test_tasks_on_query_uses_remote_host_fs(tmp_path):
    bridge = _FakeRemoteTasksBridge()
    bridge.is_remote = False
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=bridge,
    )
    await server.start()
    expected_path = "/remote/alice/.herdr-master/cockpit/tasks.json"
    try:
        status, created = await _request(
            server,
            "/api/tasks?on=box1",
            method="POST",
            body={"objective": "boxed task"},
        )
        assert status == 201
        task = created["task"]
        assert task["host"] == "box1"
        assert (expected_path, "box1") in bridge.writes
        assert server.tasks.list() == []

        status, listed = await _request(server, "/api/tasks?on=box1")
        assert status == 200
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]

        status, deleted = await _request(server, f"/api/tasks/{task['id']}?on=box1", method="DELETE")
        assert status == 200
        assert deleted == {"deleted": task["id"]}
    finally:
        await server.stop()


def test_task_store_info_and_verdict(tmp_path):
    store = TaskStore(tmp_path)
    task = store.record("audit auth", info="Check cookie flags and CSRF", origin="ai")
    assert task["info"] == "Check cookie flags and CSRF"
    assert task["verdict"] is None

    finished = store.finish(task["id"], "done", verdict="All checks passed")
    assert finished["status"] == "done"
    assert finished["verdict"] == "All checks passed"
    reloaded = TaskStore(tmp_path).get(task["id"])
    assert reloaded["info"] == "Check cookie flags and CSRF"
    assert reloaded["verdict"] == "All checks passed"

    # finish() without verdict preserves existing verdict
    updated = store.finish(task["id"], "failed")
    assert updated["status"] == "failed"
    assert updated["verdict"] == "All checks passed"


async def test_tasks_api_info_and_verdict(tmp_path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    try:
        status, err = await _request(
            server, "/api/tasks", method="POST", body={"objective": "x", "info": 123}
        )
        assert status == 400
        assert "info" in err["error"]["message"]

        status, created = await _request(
            server,
            "/api/tasks",
            method="POST",
            body={
                "objective": "ship feature",
                "info": "Includes API and UI",
                "verdict": "Approved",
                "status": "done",
            },
        )
        assert status == 201
        task = created["task"]
        assert task["info"] == "Includes API and UI"
        assert task["verdict"] == "Approved"

        status, listed = await _request(server, "/api/tasks")
        assert status == 200
        assert listed["tasks"][0]["info"] == "Includes API and UI"
        assert listed["tasks"][0]["verdict"] == "Approved"
    finally:
        await server.stop()


async def test_tasks_remote_host_fs_info_and_verdict(tmp_path):
    bridge = _FakeRemoteTasksBridge()
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=bridge,
    )
    await server.start()
    try:
        status, created = await _request(
            server,
            "/api/tasks",
            method="POST",
            body={
                "objective": "remote audit",
                "info": "Check remote logs",
                "verdict": "Clean",
                "status": "done",
            },
        )
        assert status == 201
        task = created["task"]
        assert task["info"] == "Check remote logs"
        assert task["verdict"] == "Clean"

        status, listed = await _request(server, "/api/tasks")
        assert status == 200
        assert listed["tasks"][0]["info"] == "Check remote logs"
        assert listed["tasks"][0]["verdict"] == "Clean"
    finally:
        await server.stop()


async def test_tasks_post_body_on_and_conn_routing(tmp_path, monkeypatch):
    from herdr_master.cockpit.services import CockpitServices

    local_bridge = _FakeRemoteTasksBridge(home="/local/home")
    local_bridge.is_remote = False
    remote_bridge = _FakeRemoteTasksBridge(home="/remote/win", os_name="windows")
    remote_services = CockpitServices(
        bridge=remote_bridge,
        project_root=tmp_path,
        dropbox_dir=tmp_path / "dropbox",
    )

    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=local_bridge,
    )
    orig_resolve = server._resolve_target

    async def fake_resolve(query):
        conn_vals = query.get("conn") if isinstance(query, dict) else None
        if conn_vals and conn_vals[0] == "remote1":
            return remote_bridge, remote_services
        return await orig_resolve(query)

    monkeypatch.setattr(server, "_resolve_target", fake_resolve)
    await server.start()
    expected_path = r"\remote\win\.herdr-master\cockpit\tasks.json"
    try:
        # POST with ?conn=remote1 and `on` in JSON body honors both conn and body on
        status, created = await _request(
            server,
            "/api/tasks?conn=remote1",
            method="POST",
            body={"objective": "win task", "on": "win-peer"},
        )
        assert status == 201
        task = created["task"]
        assert task["host"] == "win-peer"
        assert (expected_path, "win-peer") in remote_bridge.writes
        assert not local_bridge.writes
        assert server.tasks.list() == []

        # GET with ?conn=remote1&on=win-peer reads from remote_services
        status, listed = await _request(server, "/api/tasks?conn=remote1&on=win-peer")
        assert status == 200
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]

        # DELETE with ?conn=remote1&on=win-peer deletes via remote_services
        status, deleted = await _request(
            server, f"/api/tasks/{task['id']}?conn=remote1&on=win-peer", method="DELETE"
        )
        assert status == 200
        assert deleted == {"deleted": task["id"]}
        assert json.loads(remote_bridge.files[expected_path])["tasks"] == []
    finally:
        await server.stop()


async def test_record_launch_finish_and_event_remote_host_fs(tmp_path):
    bridge = _FakeRemoteTasksBridge(home="/remote/docker")
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=bridge,
    )
    await server.start()
    expected_path = "/remote/docker/.herdr-master/cockpit/tasks.json"
    try:
        await server._record_launch(
            {"address": "t99"}, "remote worker", origin="user", on=None, services=server.services
        )
        assert expected_path in bridge.files
        assert server.tasks.list() == []
        doc = json.loads(bridge.files[expected_path])
        assert len(doc["tasks"]) == 1
        task_id = doc["tasks"][0]["id"]
        assert doc["tasks"][0]["status"] == "running"

        finished = await server.services.handle_task_event_async(
            server.tasks,
            {"type": "finished", "terminal": "t99", "data": {"exit_code": 0}},
        )
        assert len(finished) == 1 and finished[0]["status"] == "done"
        assert json.loads(bridge.files[expected_path])["tasks"][0]["status"] == "done"

        updated = await server.services.finish_task_async(
            server.tasks, task_id, "failed", verdict="oops"
        )
        assert updated is not None and updated["status"] == "failed"
        assert updated["verdict"] == "oops"
        saved = json.loads(bridge.files[expected_path])["tasks"][0]
        assert saved["status"] == "failed" and saved["verdict"] == "oops"

        # Peer-targeted launch records to remote host FS with host="box"
        await server._record_launch(
            {"address": "t100"}, "peer expert", origin="expert", on="box", services=server.services
        )
        assert (expected_path, "box") in bridge.writes
        peer_tasks = [
            t for t in json.loads(bridge.files[expected_path])["tasks"] if t["objective"] == "peer expert"
        ]
        assert len(peer_tasks) == 1 and peer_tasks[0]["host"] == "box"
    finally:
        await server.stop()


def test_o_nofollow_guard_and_no_orchestration_local_fallback(tmp_path, monkeypatch):
    import os

    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    sample = tmp_path / "note.md"
    sample.write_text("hello windows\n", encoding="utf-8")
    loaded = CockpitServices._read_safe_regular_file(sample)
    assert loaded is not None
    assert loaded[0] == "hello windows\n"

    # Local fallback stays safe when project_root has no .orchestration directory
    svc = CockpitServices(
        bridge=_FakeRemoteTasksBridge(),
        project_root=tmp_path / "no-orch",
        dropbox_dir=tmp_path / "dropbox",
    )
    (tmp_path / "no-orch").mkdir()
    assert svc._dropbox_dirs("inbox") == []
    assert svc._store() == {}
    assert svc.list_runs() == {"runs": []}


# --- TaskNotifier ------------------------------------------------------------


class _FakeNotifierBridge:
    def __init__(self, terminals: list[dict], *, fail_addresses: set[str] | None = None):
        self.terminals = terminals
        self.fail_addresses = set(fail_addresses or ())
        self.sent: list[tuple[str, str, bool]] = []

    async def list_terminals(self, *, all_terminals=True, labels=None):
        return {"terminals": list(self.terminals)}

    async def send_terminal(self, address: str, text: str, *, force: bool = False):
        if address in self.fail_addresses:
            raise RuntimeError(f"terminal {address} still starting")
        self.sent.append((address, text, force))
        return {"ok": True}


def _aihead_terminal(
    address: str = "t1head",
    *,
    state: str = "live",
    status: str | dict | None = "idle",
    role: str = "head",
    name: str = "aihead-proj",
    parent: str | None = None,
) -> dict:
    term: dict = {
        "address": address,
        "state": state,
        "name": name,
        "labels": {"aihead.role": role, "aihead.name": name},
    }
    if status is not None:
        term["status"] = {"state": status} if isinstance(status, str) else status
    if parent is not None:
        term["parent"] = parent
    return term


async def test_task_notifier_notifies_live_idle_aihead_only(tmp_path):
    from herdr_master.cockpit.tasks import TaskNotifier

    store = TaskStore(tmp_path)
    pending = store.record("Investigate webhook latency", origin="manual", status="pending")
    unassigned_running = store.record("Triage backlog", origin="user", status="running")
    assigned_running = store.record(
        "Active worker job", session_address="t9worker", origin="ai", status="running"
    )
    # Also inject queued & scheduled tasks directly to verify OPEN_TASK_STATUSES handling.
    store.mutate(
        lambda doc: doc["tasks"].extend(
            [
                {"id": "queued0001", "objective": "Queued job", "status": "queued"},
                {"id": "sched0001", "objective": "Scheduled job", "status": "scheduled"},
            ]
        )
    )

    bridge = _FakeNotifierBridge(
        [
            _aihead_terminal("t1head", state="live", status="idle"),
            _aihead_terminal("t2busy", state="live", status="working"),
            _aihead_terminal("t3dead", state="finished", status="idle"),
            _aihead_terminal("t4worker", state="live", status="idle", role="worker", name="worker-1"),
            _aihead_terminal("t5child", state="live", status="idle", parent="t1head"),
        ]
    )

    notifier = TaskNotifier(store, bridge_getter=lambda: bridge, interval_s=60.0)
    count = await notifier.scan_once()

    assert count == 1
    assert len(bridge.sent) == 1
    addr, message, force = bridge.sent[0]
    assert addr == "t1head"
    assert force is False
    assert pending["id"][:8] in message
    assert unassigned_running["id"][:8] in message
    assert "queued00" in message
    assert "sched000" in message
    assert assigned_running["id"][:8] not in message


async def test_task_notifier_dedup_and_cooldown_prevents_spam(tmp_path):
    from herdr_master.cockpit.tasks import TaskNotifier

    now = [1000.0]
    store = TaskStore(tmp_path)
    task = store.record("Review PR #42", origin="manual", status="pending")
    bridge = _FakeNotifierBridge([_aihead_terminal("t1head")])

    notifier = TaskNotifier(
        store,
        bridge_getter=lambda: bridge,
        cooldown_s=1800.0,
        clock=lambda: now[0],
    )

    assert await notifier.scan_once() == 1
    assert len(bridge.sent) == 1

    # Second scan inside cooldown window must not spam
    now[0] += 600.0
    assert await notifier.scan_once() == 0
    assert len(bridge.sent) == 1

    # New task triggers notification only for the new task while old task stays on cooldown
    task2 = store.record("Fix flaky test", origin="manual", status="pending")
    now[0] += 60.0
    assert await notifier.scan_once() == 1
    assert len(bridge.sent) == 2
    assert task2["id"][:8] in bridge.sent[1][1]
    assert task["id"][:8] not in bridge.sent[1][1]

    # Once cooldown expires, open tasks can be notified again
    now[0] += 1800.0
    assert await notifier.scan_once() == 1
    assert len(bridge.sent) == 3
    assert task["id"][:8] in bridge.sent[2][1]


async def test_task_notifier_ignores_completed_cancelled_and_failed_tasks(tmp_path):
    from herdr_master.cockpit.tasks import TaskNotifier

    store = TaskStore(tmp_path)
    t_done = store.record("Done job", origin="manual", status="pending")
    t_failed = store.record("Failed job", origin="manual", status="pending")
    t_cancelled = store.record("Cancelled job", origin="manual", status="pending")
    store.finish(t_done["id"], "done")
    store.finish(t_failed["id"], "failed")
    store.finish(t_cancelled["id"], "cancelled")
    store.mutate(
        lambda doc: doc["tasks"].extend(
            [
                {"id": "comp0001", "objective": "Completed", "status": "completed"},
                {"id": "canc0001", "objective": "Canceled", "status": "canceled"},
            ]
        )
    )

    bridge = _FakeNotifierBridge([_aihead_terminal("t1head")])
    notifier = TaskNotifier(store, bridge_getter=lambda: bridge)

    assert await notifier.scan_once() == 0
    assert bridge.sent == []


async def test_task_notifier_handles_send_errors_gracefully(tmp_path):
    from herdr_master.cockpit.tasks import TaskNotifier

    store = TaskStore(tmp_path)
    task = store.record("Deploy hotfix", origin="manual", status="pending")
    bridge = _FakeNotifierBridge(
        [_aihead_terminal("t1flaky"), _aihead_terminal("t2healthy")],
        fail_addresses={"t1flaky"},
    )
    notifier = TaskNotifier(store, bridge_getter=lambda: bridge)

    # First pass: t1flaky fails safely, t2healthy still receives notification
    assert await notifier.scan_once() == 1
    assert [addr for addr, _, _ in bridge.sent] == ["t2healthy"]
    assert task["id"][:8] in bridge.sent[0][1]

    # Once t1flaky recovers, it is retried (failed delivery was not cached in cooldown)
    bridge.fail_addresses.clear()
    assert await notifier.scan_once() == 1
    assert [addr for addr, _, _ in bridge.sent] == ["t2healthy", "t1flaky"]


async def test_task_notifier_interval_env_and_disable(tmp_path):
    from herdr_master.cockpit.tasks import (
        DEFAULT_NOTIFY_INTERVAL_S,
        NOTIFY_INTERVAL_ENV,
        TaskNotifier,
        resolve_notify_interval,
    )

    assert resolve_notify_interval(environ={}) == DEFAULT_NOTIFY_INTERVAL_S
    assert resolve_notify_interval(environ={NOTIFY_INTERVAL_ENV: "15"}) == 15.0
    assert resolve_notify_interval(environ={NOTIFY_INTERVAL_ENV: "0"}) == 0.0
    assert resolve_notify_interval(environ={NOTIFY_INTERVAL_ENV: "bad"}) == DEFAULT_NOTIFY_INTERVAL_S

    store = TaskStore(tmp_path)
    disabled = TaskNotifier(
        store,
        bridge_getter=lambda: None,
        environ={NOTIFY_INTERVAL_ENV: "0"},
    )
    disabled.start()
    assert disabled.running is False
    await disabled.aclose()

    enabled = TaskNotifier(
        store,
        bridge_getter=lambda: None,
        environ={NOTIFY_INTERVAL_ENV: "60"},
    )
    enabled.start()
    try:
        assert enabled.running is True
    finally:
        await enabled.aclose()
    assert enabled.running is False
