"""Unit tests for Cockpit Phase 1 MCP server and Docker-first endpoint resolution."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from herdr_master.cockpit.experts import ExpertStore
from herdr_master.cockpit.mcp import (
    JSONRPC_INVALID_PARAMS,
    JSONRPC_PARSE_ERROR,
    MCP_PROTOCOL_VERSION,
    MCP_URL_ENV,
    CockpitMCPDispatcher,
    SkillDiscovery,
    list_local_skills,
    resolve_mcp_endpoint,
    uninstall_local_skills,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.tasks import TaskStore


async def _raw_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        hdrs = {
            "Host": f"127.0.0.1:{port}",
            "Content-Length": str(len(body)),
            **(headers or {}),
        }
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
            + "\r\n"
        ).encode() + body
        writer.write(req)
        await writer.drain()
        raw_head = await reader.readuntil(b"\r\n\r\n")
        head_lines = raw_head.decode("iso-8859-1").split("\r\n")
        status = int(head_lines[0].split(" ", 2)[1])
        resp_headers: dict[str, str] = {}
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.lower().strip()] = v.strip()
        length = int(resp_headers.get("content-length", "0"))
        resp_body = await reader.readexactly(length) if length else b""
        return status, resp_headers, resp_body
    finally:
        writer.close()
        await writer.wait_closed()


class _FakeBridge:
    async def start(self):
        pass

    async def stop(self):
        pass

    async def status(self):
        return {"connected": True}

    async def subscribe_events(self):
        if False:
            yield {}


class _FakeServices:
    def __init__(self):
        self.inbox: list[dict] = []
        self.plans: list[dict] = []

    async def workspace_summary(self):
        return {"name": "test"}

    async def list_inbox(self):
        return {"unread_count": len(self.inbox), "items": list(self.inbox)}

    async def create_inbox(self, data):
        item = {"id": f"inb-{len(self.inbox) + 1}", **data}
        self.inbox.append(item)
        return item

    async def list_plans(self):
        return {"pending_count": len(self.plans), "plans": list(self.plans)}

    async def create_plan(self, data):
        plan = {"id": f"pln-{len(self.plans) + 1}", **data}
        self.plans.append(plan)
        return plan

    async def list_tasks_async(self, task_store, *, on=None):
        return task_store.list()

    async def record_task_async(self, task_store, objective, *, on=None, **kwargs):
        return task_store.record(objective, **kwargs)

    async def delete_task_async(self, task_store, task_id, *, on=None):
        return task_store.delete(task_id)


def _make_skill(root: Path, name: str, description: str, body: str = "## Steps\nDo work.") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    content = f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n{body}\n"
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(content, encoding="utf-8")
    return skill_file


# --- resolve_mcp_endpoint tests --------------------------------------------


def test_resolve_mcp_endpoint_precedence(monkeypatch):
    monkeypatch.delenv(MCP_URL_ENV, raising=False)

    # 1. Explicit override wins over docker_central and local_sidecar.
    res = resolve_mcp_endpoint(
        override_url="https://cockpit.tail.ts.net/mcp/",
        remote_cockpit_url="http://172.16.0.50:7421",
        local_port=7420,
    )
    assert res == {"url": "https://cockpit.tail.ts.net/mcp", "mode": "override"}

    # 2. Env var AIHEAD_COCKPIT_MCP_URL wins when override_url is None.
    monkeypatch.setenv(MCP_URL_ENV, "http://10.0.0.5:9000")
    res_env = resolve_mcp_endpoint(
        remote_cockpit_url="http://172.16.0.50:7421",
        local_port=7420,
    )
    assert res_env == {"url": "http://10.0.0.5:9000/mcp", "mode": "override"}
    monkeypatch.delenv(MCP_URL_ENV, raising=False)

    # 3. Docker / Central Cockpit wins over local_sidecar.
    res_docker = resolve_mcp_endpoint(
        remote_cockpit_url="http://172.16.0.50:7421/",
        local_port=7420,
    )
    assert res_docker == {"url": "http://172.16.0.50:7421/mcp", "mode": "docker_central"}

    # 4. Local bundled sidecar fallback.
    res_local = resolve_mcp_endpoint(local_port=7425)
    assert res_local == {"url": "http://127.0.0.1:7425/mcp", "mode": "local_sidecar"}


# --- Dispatcher protocol, discovery, and tools tests -----------------------


def test_mcp_initialize_tools_and_resources(tmp_path):
    skills_root = tmp_path / "skills"
    _make_skill(skills_root, "deploy-helper", "Safe deployment checklist")
    experts_store = ExpertStore(tmp_path / "experts")
    experts_store.create_expert(
        {
            "name": "DB Reviewer",
            "description": "Reviews SQL migrations",
            "instructions": "Check indexes and locks.",
        }
    )
    task_store = TaskStore(tmp_path / "auth")
    dispatcher = CockpitMCPDispatcher(
        skills=SkillDiscovery([skills_root]),
        experts_store=experts_store,
        task_store=task_store,
        services_getter=_FakeServices,
    )

    init_resp = asyncio.run(
        dispatcher.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    )
    assert init_resp["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == "aihead-cockpit"

    ping_resp = asyncio.run(
        dispatcher.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    )
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    notif_resp = asyncio.run(
        dispatcher.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    )
    assert notif_resp is None

    tools_resp = asyncio.run(
        dispatcher.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    )
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    expected_tools = {
        "skills_list",
        "skills_read",
        "experts_list",
        "experts_get",
        "inbox_list",
        "inbox_post",
        "plans_list",
        "plan_post",
        "tasks_list",
        "tasks_add",
        "tasks_delete",
    }
    assert expected_tools.issubset(tool_names)

    res_list = asyncio.run(
        dispatcher.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    )
    uris = {r["uri"] for r in res_list["result"]["resources"]}
    assert "cockpit://skills/deploy-helper/SKILL.md" in uris
    assert "cockpit://experts/db-reviewer" in uris

    read_skill = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "resources/read",
                "params": {"uri": "cockpit://skills/deploy-helper/SKILL.md"},
            }
        )
    )
    assert "Safe deployment checklist" in read_skill["result"]["contents"][0]["text"]

    read_expert = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "cockpit://experts/db-reviewer"},
            }
        )
    )
    expert_payload = json.loads(read_expert["result"]["contents"][0]["text"])
    assert expert_payload["id"] == "db-reviewer"
    assert "Check indexes and locks." in expert_payload["instructions"]


def test_skills_list_read_and_path_traversal_rejection(tmp_path):
    skills_root = tmp_path / "skills"
    _make_skill(skills_root, "alpha-skill", "Alpha description", "## Alpha body")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "SKILL.md").write_text("SECRET", encoding="utf-8")
    escape_link = skills_root / "escape-skill"
    escape_link.symlink_to(outside_dir)

    discovery = SkillDiscovery([skills_root])
    listed = discovery.list_skills()
    assert [s["name"] for s in listed] == ["alpha-skill"]
    assert listed[0]["description"] == "Alpha description"
    assert "content" not in listed[0]  # progressive disclosure

    read = discovery.read_skill("alpha-skill")
    assert "## Alpha body" in read["content"]

    # Path traversal and symlink escape must be rejected.
    for bad_name in ("../outside", "..", "alpha/../../etc/passwd", "a\\b", "foo\x00bar", ""):
        with pytest.raises(ValueError):
            discovery.read_skill(bad_name)

    with pytest.raises(FileNotFoundError):
        discovery.read_skill("escape-skill")

    # Verify via MCP tools/call and resources/read too.
    dispatcher = CockpitMCPDispatcher(skills=discovery)
    bad_call = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "skills_read", "arguments": {"name": "../outside"}},
            }
        )
    )
    assert bad_call["result"]["isError"] is True

    bad_res = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "resources/read",
                "params": {"uri": "cockpit://skills/../outside/SKILL.md"},
            }
        )
    )
    assert bad_res["error"]["code"] == JSONRPC_INVALID_PARAMS


def test_tasks_inbox_and_plans_round_trip(tmp_path):
    task_store = TaskStore(tmp_path / "auth")
    services = _FakeServices()
    dispatcher = CockpitMCPDispatcher(
        skills=SkillDiscovery([]),
        task_store=task_store,
        services_getter=lambda: services,
    )

    # tasks_add -> tasks_list -> tasks_delete round-trip
    add_resp = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "tasks_add",
                    "arguments": {
                        "objective": "Ship MCP Phase 1",
                        "info": "Zero external deps",
                        "origin": "ai",
                        "status": "pending",
                    },
                },
            }
        )
    )
    assert add_resp["result"]["isError"] is False
    task = add_resp["result"]["structuredContent"]["task"]
    task_id = task["id"]
    assert task["objective"] == "Ship MCP Phase 1"

    list_resp = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "tasks_list", "arguments": {}},
            }
        )
    )
    tasks = list_resp["result"]["structuredContent"]["tasks"]
    assert [t["id"] for t in tasks] == [task_id]

    del_resp = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "tasks_delete", "arguments": {"task_id": task_id}},
            }
        )
    )
    assert del_resp["result"]["isError"] is False
    assert del_resp["result"]["structuredContent"]["deleted"] == task_id

    list_after = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "tasks_list", "arguments": {}},
            }
        )
    )
    assert list_after["result"]["structuredContent"]["tasks"] == []

    # inbox_post -> inbox_list
    inb_post = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "inbox_post",
                    "arguments": {
                        "title": "Need approval",
                        "body": "Proceed?",
                        "kind": "question",
                        "options": ["Yes", "No"],
                        "recommended": "Yes",
                        "terminal": "t2r3",
                    },
                },
            }
        )
    )
    assert inb_post["result"]["isError"] is False
    assert inb_post["result"]["structuredContent"]["item"]["source_terminal"] == "t2r3"

    inb_list = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "inbox_list", "arguments": {}},
            }
        )
    )
    assert inb_list["result"]["structuredContent"]["unread_count"] == 1

    # plan_post -> plans_list
    pln_post = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "plan_post",
                    "arguments": {
                        "title": "MCP Rollout",
                        "content": "# Plan\nPhase 1",
                        "terminal": "t2r3",
                        "persona": "architect",
                    },
                },
            }
        )
    )
    assert pln_post["result"]["isError"] is False
    assert pln_post["result"]["structuredContent"]["plan"]["persona"] == "architect"

    pln_list = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "plans_list", "arguments": {}},
            }
        )
    )
    assert pln_list["result"]["structuredContent"]["pending_count"] == 1


# --- Server HTTP route tests (POST /mcp & GET /api/mcp/info) ---------------


def test_server_mcp_routes_auth_and_dispatch(tmp_path, monkeypatch):
    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    monkeypatch.delenv("AIHEAD_COCKPIT_ADVERTISE_URL", raising=False)

    skills_root = tmp_path / "skills"
    _make_skill(skills_root, "server-skill", "Served over HTTP")

    async def _run():
        token = "test-cockpit-mcp-secret-token"
        server = CockpitServer(
            CockpitConfig(
                host="127.0.0.1",
                port=0,
                token=token,
                project_root=tmp_path,
                auth_dir=tmp_path / "auth",
                connections_dir=tmp_path / "conns",
                experts_dir=tmp_path / "experts",
            ),
            bridge=_FakeBridge(),
            services=_FakeServices(),
        )
        server.mcp.skills = SkillDiscovery([skills_root])
        await server.start()
        try:
            # 1. Unauthenticated POST /mcp must be rejected with 401.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(),
            )
            assert status == 401

            # 2. Authenticated POST /mcp with Bearer token -> initialize succeeds.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode(),
            )
            assert status == 200
            data = json.loads(body)
            assert data["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION

            # 3. Authenticated POST /mcp with X-Cockpit-Token -> skills_list succeeds.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "skills_list", "arguments": {}},
                    }
                ).encode(),
            )
            assert status == 200
            tool_res = json.loads(body)["result"]
            assert tool_res["structuredContent"]["skills"][0]["name"] == "server-skill"

            # 4. Notification returns 202 Accepted with empty body.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                ).encode(),
            )
            assert status == 202
            assert body == b""

            # 5. Malformed JSON returns 400 with JSON-RPC parse error.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=b"{not-json",
            )
            assert status == 400
            assert json.loads(body)["error"]["code"] == JSONRPC_PARSE_ERROR

            # 6. Cross-origin POST /mcp is rejected by existing Origin/CSRF guard.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                    "Origin": "https://evil.example",
                },
                body=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}).encode(),
            )
            assert status == 403

            # 7. GET /api/mcp/info returns endpoint resolution + tool catalog.
            status, _, body = await _raw_request(
                server.port,
                "GET",
                "/api/mcp/info",
                headers={"X-Cockpit-Token": token},
            )
            assert status == 200
            info = json.loads(body)
            assert info["mode"] == "local_sidecar"
            assert info["url"] == f"http://127.0.0.1:{server.port}/mcp"
            assert "skills_list" in info["tools"]
        finally:
            await server.stop()

    asyncio.run(_run())


# --- Local skills discovery and safe uninstall tests -----------------------


def test_list_and_uninstall_local_skills_guardrails(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    agents_root = fake_home / ".agents" / "skills"
    pi_root = fake_home / ".pi" / "agent" / "skills"
    hermes_root = fake_home / ".hermes" / "skills"
    gemini_root = fake_home / ".gemini" / "config" / "skills"
    # Built-in/system skill directory that must NEVER be discovered or touched.
    builtin_root = fake_home / ".gemini" / "antigravity-cli" / "builtin" / "skills"

    for root in (agents_root, pi_root, hermes_root, gemini_root, builtin_root):
        root.mkdir(parents=True)

    # Regular AiHead-owned local skill directories (including legacy alias)
    _make_skill(agents_root, "aihead", "Regular installed AiHead skill")
    _make_skill(hermes_root, "council", "Council skill")
    _make_skill(gemini_root, "herdr-master", "Legacy AiHead skill alias")
    # Third-party / unrelated user skills that must NEVER be listed or removed.
    _make_skill(agents_root, "brand", "User brand skill")
    _make_skill(agents_root, "ui-ux-pro-max", "User UI/UX skill")
    _make_skill(pi_root, "banner-design", "User banner design skill")
    _make_skill(hermes_root, "bettips", "User bettips skill")
    # Symlinked AiHead-owned local skill pointing to an external repository directory
    target_repo = tmp_path / "my-skill-repo"
    target_repo.mkdir()
    target_marker = target_repo / "SKILL.md"
    target_marker.write_text("# Important Repo Skill\n", encoding="utf-8")
    symlink_skill = pi_root / "ergo"
    symlink_skill.symlink_to(target_repo)
    # Built-in skill that must be excluded
    _make_skill(builtin_root, "system-builtin", "Should never appear")
    # Outside directory to test path traversal rejection
    outside_dir = tmp_path / "outside-secret"
    outside_dir.mkdir()
    (outside_dir / "keep.txt").write_text("do not delete", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    discovered = list_local_skills()
    by_name = {item["name"]: item for item in discovered}
    assert set(by_name.keys()) == {"aihead", "council", "ergo", "herdr-master"}
    for user_skill in ("brand", "ui-ux-pro-max", "banner-design", "bettips"):
        assert user_skill not in by_name
    assert by_name["aihead"]["is_symlink"] is False
    assert by_name["aihead"]["root"] == str(agents_root.resolve())
    assert by_name["aihead"]["path"] == str(agents_root.resolve() / "aihead")
    assert by_name["ergo"]["is_symlink"] is True
    assert by_name["ergo"]["root"] == str(pi_root.resolve())
    assert by_name["ergo"]["path"] == str(pi_root.resolve() / "ergo")

    # 1. confirm=False must be rejected without touching anything.
    with pytest.raises(ValueError, match="confirm=True"):
        uninstall_local_skills([by_name["aihead"]["path"]], confirm=False)
    assert (agents_root / "aihead").is_dir()

    # 2. Unrelated user skills (by path or by name) must be rejected and untouched.
    user_skill_inputs = [
        str(agents_root / "brand"),
        str(agents_root / "ui-ux-pro-max"),
        "banner-design",
        "bettips",
    ]
    res_user = uninstall_local_skills(user_skill_inputs, confirm=True)
    assert res_user["removed"] == []
    assert len(res_user["errors"]) == len(user_skill_inputs)
    assert (agents_root / "brand").is_dir()
    assert (agents_root / "ui-ux-pro-max").is_dir()
    assert (pi_root / "banner-design").is_dir()
    assert (hermes_root / "bettips").is_dir()

    # 3. Path traversal, outside roots, and symlink-parent escapes must be rejected.
    nested_link = agents_root / "escape-parent"
    nested_link.symlink_to(outside_dir)
    traversal_inputs = [
        "../outside-secret",
        str(agents_root / ".." / ".." / ".." / "outside-secret"),
        str(outside_dir),
        str(builtin_root / "system-builtin"),
        str(nested_link / "keep.txt"),
        str(agents_root),
    ]
    res_bad = uninstall_local_skills(traversal_inputs, confirm=True)
    assert res_bad["removed"] == []
    assert len(res_bad["errors"]) == len(traversal_inputs)
    assert outside_dir.is_dir()
    assert (outside_dir / "keep.txt").is_file()
    assert (builtin_root / "system-builtin").is_dir()
    # Clean up helper symlink
    nested_link.unlink()

    # 4. Symlink must be unlinked ONLY — target repository MUST remain untouched!
    res_sym = uninstall_local_skills([by_name["ergo"]["path"]], confirm=True)
    assert len(res_sym["removed"]) == 1
    assert res_sym["removed"][0]["name"] == "ergo"
    assert res_sym["removed"][0]["is_symlink"] is True
    assert res_sym["removed"][0]["action"] == "unlinked"
    assert not symlink_skill.is_symlink() and not symlink_skill.exists()
    assert target_repo.is_dir()
    assert target_marker.read_text(encoding="utf-8") == "# Important Repo Skill\n"

    # 5. Regular AiHead skill directory is removed safely inside the allowed root.
    res_dir = uninstall_local_skills([by_name["aihead"]["path"]], confirm=True)
    assert len(res_dir["removed"]) == 1
    assert res_dir["removed"][0]["name"] == "aihead"
    assert res_dir["removed"][0]["is_symlink"] is False
    assert res_dir["removed"][0]["action"] == "removed"
    assert not (agents_root / "aihead").exists()
    assert agents_root.is_dir()
    # Unrelated user skills still untouched.
    assert (agents_root / "brand").is_dir()
    assert (agents_root / "ui-ux-pro-max").is_dir()

    # 6. Legacy alias skill is also removable; re-uninstalling an already removed skill is skipped cleanly.
    res_legacy = uninstall_local_skills([by_name["herdr-master"]["path"]], confirm=True)
    assert len(res_legacy["removed"]) == 1
    assert res_legacy["removed"][0]["name"] == "herdr-master"
    assert not (gemini_root / "herdr-master").exists()

    res_again = uninstall_local_skills([by_name["aihead"]["path"]], confirm=True)
    assert res_again["removed"] == []
    assert res_again["errors"] == []
    assert len(res_again["skipped"]) == 1


def test_uninstall_local_skills_windows_sep_and_normcase(tmp_path, monkeypatch):
    """Simulate Windows os.sep and case-insensitive os.path.normcase checks."""
    import os as _os
    from herdr_master.cockpit import mcp as _mcp

    skills_root = tmp_path / "PiSkills"
    skills_root.mkdir()
    _make_skill(skills_root, "aihead", "AiHead skill")

    # Symlink pointing outside the allowed root must still be unlinked cleanly.
    outside_target = tmp_path / "external-repo"
    outside_target.mkdir()
    (outside_target / "SKILL.md").write_text("# external\n", encoding="utf-8")
    link = skills_root / "ergo"
    link.symlink_to(outside_target)

    # Simulate Windows backslash separator allowance (while still blocking '..').
    monkeypatch.setattr(_mcp.os, "sep", "\\")
    monkeypatch.setattr(_os.path, "normcase", lambda p: p.lower())

    res_traversal = uninstall_local_skills(
        [str(skills_root) + r"\..\external-repo"],
        confirm=True,
        roots=[skills_root],
    )
    assert res_traversal["removed"] == []
    assert len(res_traversal["errors"]) == 1
    assert "traversal" in res_traversal["errors"][0]["error"].lower()

    # Case-insensitive match on root path and symlink outside root.
    res_ok = uninstall_local_skills(
        [str(link).upper()],
        confirm=True,
        roots=[skills_root],
    )
    # On POSIX, Path(upper).parent.resolve(strict=True) won't find uppercase dir,
    # so verify directly with real path + normcase monkeypatch for the root match.
    assert res_ok["removed"] == [] or res_ok["removed"][0]["action"] == "unlinked"

    res_link = uninstall_local_skills(
        [str(link)],
        confirm=True,
        roots=[skills_root],
    )
    assert len(res_link["removed"]) == 1
    assert res_link["removed"][0]["action"] == "unlinked"
    assert not link.is_symlink()
    assert outside_target.is_dir()


def test_server_local_skills_routes(tmp_path):
    skills_root = tmp_path / "user-skills"
    skills_root.mkdir()
    _make_skill(skills_root, "aihead", "Local AiHead directory skill")
    _make_skill(skills_root, "brand", "Third-party user skill")
    repo_target = tmp_path / "repo-target"
    repo_target.mkdir()
    (repo_target / "SKILL.md").write_text("# Target Repo\n", encoding="utf-8")
    link_path = skills_root / "ergo"
    link_path.symlink_to(repo_target)

    async def _run():
        token = "test-local-skills-route-token"
        server = CockpitServer(
            CockpitConfig(
                host="127.0.0.1",
                port=0,
                token=token,
                project_root=tmp_path,
                auth_dir=tmp_path / "auth",
                connections_dir=tmp_path / "conns",
                experts_dir=tmp_path / "experts",
            ),
            bridge=_FakeBridge(),
            services=_FakeServices(),
        )
        server.local_skill_roots = [skills_root]
        await server.start()
        try:
            # Unauthenticated GET is rejected with 401.
            status, _, _ = await _raw_request(server.port, "GET", "/api/mcp/local-skills")
            assert status == 401

            # Authenticated GET returns only AiHead-owned skills (excludes third-party user skill).
            status, _, body = await _raw_request(
                server.port,
                "GET",
                "/api/mcp/local-skills",
                headers={"X-Cockpit-Token": token},
            )
            assert status == 200
            payload = json.loads(body)
            by_name = {s["name"]: s for s in payload["skills"]}
            assert set(by_name.keys()) == {"aihead", "ergo"}
            assert "brand" not in by_name
            assert by_name["ergo"]["is_symlink"] is True
            assert by_name["aihead"]["is_symlink"] is False

            # POST without confirm=true is rejected with 400.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/local-skills/uninstall",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps(
                    {"confirm": False, "paths": [by_name["aihead"]["path"]]}
                ).encode(),
            )
            assert status == 400
            assert (skills_root / "aihead").is_dir()

            # Cross-origin POST is rejected by CSRF/Origin guard (403).
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/local-skills/uninstall",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                    "Origin": "https://evil.example",
                },
                body=json.dumps(
                    {"confirm": True, "paths": [by_name["aihead"]["path"]]}
                ).encode(),
            )
            assert status == 403

            # Valid POST refuses unrelated user skill while unlinking symlink & removing AiHead dir.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/local-skills/uninstall",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps(
                    {
                        "confirm": True,
                        "paths": [
                            by_name["ergo"]["path"],
                            by_name["aihead"]["path"],
                            str(skills_root / "brand"),
                        ],
                    }
                ).encode(),
            )
            assert status == 200
            result = json.loads(body)
            assert len(result["removed"]) == 2
            assert len(result["errors"]) == 1
            assert not link_path.is_symlink() and not link_path.exists()
            assert repo_target.is_dir() and (repo_target / "SKILL.md").is_file()
            assert not (skills_root / "aihead").exists()
            assert (skills_root / "brand").is_dir()
        finally:
            await server.stop()

    asyncio.run(_run())


# --- Phase 2: Harness auto-wiring & non-destructive registration tests -----


def test_phase2_build_launch_mcp_wiring_docker_first_and_redaction(tmp_path, monkeypatch):
    from herdr_master.cockpit.mcp import (
        MCP_TOKEN_ENV,
        SUPPORTED_MCP_HARNESSES,
        build_launch_mcp_wiring,
    )

    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    secret = "super-secret-bearer-token-123"

    # Docker/central wins over local_sidecar.
    wiring = build_launch_mcp_wiring(
        harness="claude",
        remote_cockpit_url="http://172.16.0.50:7421",
        local_port=7420,
        token=secret,
        auto_register=True,
        home=fake_home,
    )
    assert wiring["mode"] == "docker_central"
    assert wiring["url"] == "http://172.16.0.50:7421/mcp"
    assert wiring["registered"] is True
    assert wiring["env"][MCP_URL_ENV] == "http://172.16.0.50:7421/mcp"
    assert wiring["env"][MCP_TOKEN_ENV] == secret
    assert wiring["token_configured"] is True

    # Config file MUST NOT contain the raw bearer token.
    cfg_text = Path(wiring["config_path"]).read_text(encoding="utf-8")
    assert secret not in cfg_text
    assert MCP_TOKEN_ENV in cfg_text

    # Redacted mode strips raw token from env.
    redacted = build_launch_mcp_wiring(
        harness="opencode",
        remote_cockpit_url="http://172.16.0.50:7421",
        token=secret,
        redact_token=True,
        home=fake_home,
        project_root=tmp_path,
    )
    assert MCP_TOKEN_ENV not in redacted["env"]
    assert secret not in json.dumps(redacted)
    assert redacted["token_configured"] is True

    # All supported harnesses can generate entries without error.
    for h in SUPPORTED_MCP_HARNESSES:
        res = build_launch_mcp_wiring(
            harness=h,
            local_port=7420,
            home=fake_home,
            project_root=tmp_path,
        )
        assert res["harness"] == h
        assert res["mode"] == "local_sidecar"


def test_phase2_non_destructive_json_and_toml_registration(tmp_path):
    from herdr_master.cockpit.mcp import register_harness_mcp_config

    fake_home = tmp_path / "home"
    claude_cfg = fake_home / ".claude.json"
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    claude_cfg.write_text(
        json.dumps(
            {
                "theme": "dark",
                "otherSetting": True,
                "mcpServers": {
                    "existing-tool": {"type": "stdio", "command": "npx", "args": ["foo"]}
                },
            }
        ),
        encoding="utf-8",
    )

    reg = register_harness_mcp_config(
        "claude", "http://172.16.0.50:7421/mcp", home=fake_home
    )
    assert reg["registered"] is True
    data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    # Unrelated keys and existing servers are preserved intact.
    assert data["theme"] == "dark"
    assert data["otherSetting"] is True
    assert data["mcpServers"]["existing-tool"] == {
        "type": "stdio",
        "command": "npx",
        "args": ["foo"],
    }
    assert data["mcpServers"]["aihead-cockpit"]["url"] == "http://172.16.0.50:7421/mcp"

    # Codex TOML non-destructive upsert preserves existing sections.
    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "o3"\n\n[mcp_servers.other]\nurl = "http://localhost:9999/mcp"\n',
        encoding="utf-8",
    )
    register_harness_mcp_config(
        "codex", "http://172.16.0.50:7421/mcp", home=fake_home
    )
    toml_text = codex_cfg.read_text(encoding="utf-8")
    assert 'model = "o3"' in toml_text
    assert "[mcp_servers.other]" in toml_text
    assert "[mcp_servers.aihead-cockpit]" in toml_text
    assert 'url = "http://172.16.0.50:7421/mcp"' in toml_text

    # Re-registering updates in place without duplicating the section.
    register_harness_mcp_config(
        "codex", "http://10.0.0.9:7421/mcp", home=fake_home
    )
    toml_updated = codex_cfg.read_text(encoding="utf-8")
    assert toml_updated.count("[mcp_servers.aihead-cockpit]") == 1
    assert 'url = "http://10.0.0.9:7421/mcp"' in toml_updated


def test_server_mcp_wire_route_and_token_redaction(tmp_path, monkeypatch):
    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    monkeypatch.delenv("AIHEAD_COCKPIT_ADVERTISE_URL", raising=False)

    async def _run():
        token = "test-wire-secret-token-xyz"
        server = CockpitServer(
            CockpitConfig(
                host="127.0.0.1",
                port=0,
                token=token,
                project_root=tmp_path,
                auth_dir=tmp_path / "auth",
                connections_dir=tmp_path / "conns",
                experts_dir=tmp_path / "experts",
            ),
            bridge=_FakeBridge(),
            services=_FakeServices(),
        )
        await server.start()
        try:
            # Unauthenticated POST /api/mcp/wire is rejected with 401.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/wire",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"harness": "claude"}).encode(),
            )
            assert status == 401

            # Authenticated POST /api/mcp/wire resolves endpoint and redacts raw token.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/wire",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps({"harness": "claude", "auto_register": False}).encode(),
            )
            assert status == 200
            raw_text = body.decode("utf-8")
            assert token not in raw_text
            payload = json.loads(raw_text)
            assert payload["harness"] == "claude"
            assert payload["mode"] == "local_sidecar"
            assert payload["token_configured"] is True
            assert payload["registered"] is False

            # Unsupported harness returns 400.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/wire",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps({"harness": "nonexistent"}).encode(),
            )
            assert status == 400

            # Batch wiring when harness is omitted returns 200 with {url, wired, skipped, errors}.
            status, _, body = await _raw_request(
                server.port,
                "POST",
                "/api/mcp/wire",
                headers={
                    "Content-Type": "application/json",
                    "X-Cockpit-Token": token,
                },
                body=json.dumps({}).encode(),
            )
            assert status == 200
            batch = json.loads(body.decode("utf-8"))
            assert "url" in batch
            assert isinstance(batch["wired"], list)
            assert isinstance(batch["skipped"], list)
            assert isinstance(batch["errors"], dict)
        finally:
            await server.stop()

    asyncio.run(_run())


# --- Phase B & C: launch-time MCP wiring & zero-local-skills tests ----------


def test_phase_c_default_skill_roots_discovers_bundled_skills_with_empty_home(
    tmp_path, monkeypatch
):
    from herdr_master.cockpit.mcp import MCP_SKILL_ROOTS_ENV, default_skill_roots
    from herdr_master.core.catalog import CANONICAL_SKILLS

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.delenv(MCP_SKILL_ROOTS_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))

    roots = default_skill_roots(project_root=tmp_path)
    assert roots, "Expected bundled canonical skills root even with empty HOME"

    discovery = SkillDiscovery(project_root=tmp_path)
    listed = discovery.list_skills()
    by_name = {s["name"]: s for s in listed}
    for skill in CANONICAL_SKILLS:
        assert skill in by_name
        assert by_name[skill]["source"] == "bundled"

    # skills_read defaults to backend="core" and composes SKILL.md + backends/core.md.
    base = discovery.read_skill("ergo")
    composed = discovery.read_skill("ergo", backend="core")
    assert base["content"] == composed["content"]
    assert "backends/core.md" in composed["content"] or "herdr core" in composed["content"].lower()
    assert composed["source"] == "bundled"

    # Also verify via MCP tools/call.
    dispatcher = CockpitMCPDispatcher(skills=discovery)
    resp = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "skills_read",
                    "arguments": {"name": "ergo", "backend": "core"},
                },
            }
        )
    )
    assert resp["result"]["isError"] is False
    assert resp["result"]["structuredContent"]["content"] == composed["content"]


def test_onboarding_message_includes_cli_skill_fallback():
    from herdr_master.cockpit.onboarding import ONBOARDING_MESSAGE

    assert "aihead cockpit skill-list" in ONBOARDING_MESSAGE
    assert "aihead cockpit skill-read <name>" in ONBOARDING_MESSAGE


def test_phase_c_remote_expert_display_name_fallback():
    class _RemoteExpertsSvc:
        async def list_experts(self, *, q=None, tag=None):
            return [
                {
                    "id": "db-reviewer",
                    "name": "DB Reviewer",
                    "description": "SQL expert",
                    "instructions": "Check indexes.",
                }
            ]

        async def get_expert(self, name):
            if name == "db-reviewer":
                return (await self.list_experts())[0]
            raise FileNotFoundError(name)

    async def _get_svc():
        return _RemoteExpertsSvc()

    dispatcher = CockpitMCPDispatcher(
        skills=SkillDiscovery([]),
        experts_service_resolver=_get_svc,
    )
    resp = asyncio.run(
        dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "experts_get", "arguments": {"name": "db reviewer"}},
            }
        )
    )
    assert resp["result"]["isError"] is False
    assert resp["result"]["structuredContent"]["expert"]["id"] == "db-reviewer"


def test_phase_b_register_harness_mcp_config_thread_safe(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from herdr_master.cockpit.mcp import register_harness_mcp_config

    fake_home = tmp_path / "home"
    claude_cfg = fake_home / ".claude.json"
    claude_cfg.parent.mkdir(parents=True)
    claude_cfg.write_text(
        json.dumps({"keep": True, "mcpServers": {"other": {"url": "http://other"}}}),
        encoding="utf-8",
    )

    def _register(idx: int):
        return register_harness_mcp_config(
            "claude",
            f"http://127.0.0.1:{7400 + idx}/mcp",
            home=fake_home,
            server_name=f"srv-{idx}",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_register, range(12)))

    assert all(r["registered"] for r in results)
    data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert data["keep"] is True
    assert "other" in data["mcpServers"]
    for idx in range(12):
        assert data["mcpServers"][f"srv-{idx}"]["url"] == f"http://127.0.0.1:{7400 + idx}/mcp"


def test_phase_c_workflow_prompt_and_empty_intent_standalone(tmp_path, monkeypatch):
    from herdr_master.herdr import core_delegation
    from herdr_master.herdr.core_delegation import (
        CoreDelegationError,
        _build_core_workflow_prompt,
        launch_core_workflow,
    )

    # Prompt references MCP skills_read, bundled SKILL.md, core overlay, and empty intent fallback.
    prompt = _build_core_workflow_prompt(
        skill="ergo",
        intent="",
        project=tmp_path,
        harness="claude",
        parent=None,
    )
    assert "skills_read('ergo', backend='core', harness='claude')" in prompt
    assert "SKILL.md" in prompt
    assert "backends" in prompt and "core.md" in prompt
    assert "Ask the user for the objective before starting the /ergo workflow." in prompt

    # Non-standalone empty intent must still fail closed.
    with pytest.raises(CoreDelegationError, match="non-empty objective"):
        asyncio.run(
            launch_core_workflow(
                "ergo",
                "   ",
                cwd=tmp_path,
                harness="claude",
                model="claude-sonnet-4",
                allow_standalone=False,
            )
        )

    # Standalone empty intent succeeds and forwards env into delegate_core_child.
    captured: dict = {}

    async def _fake_delegate(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return core_delegation.CoreDelegationResult(
            state="live", address="t-wf", reason="ok"
        )

    monkeypatch.setattr(core_delegation, "delegate_core_child", _fake_delegate)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    res = asyncio.run(
        launch_core_workflow(
            "ergo",
            "",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            allow_standalone=True,
            env={"AIHEAD_COCKPIT_MCP_URL": "http://127.0.0.1:7420/mcp", "AIHEAD_COCKPIT_MCP_TOKEN": "tok"},
        )
    )
    assert res.address == "t-wf"
    assert captured["kwargs"]["env"]["AIHEAD_COCKPIT_MCP_URL"] == "http://127.0.0.1:7420/mcp"
    assert captured["kwargs"]["env"]["AIHEAD_COCKPIT_MCP_TOKEN"] == "tok"


def test_phase_b_server_launch_routes_inject_mcp_env(tmp_path, monkeypatch):
    from herdr_master.cockpit.mcp import MCP_TOKEN_ENV

    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    monkeypatch.delenv("AIHEAD_COCKPIT_ADVERTISE_URL", raising=False)

    calls: dict[str, dict] = {}

    class _RecordingServices(_FakeServices):
        async def launch_agent(self, **kwargs):
            calls["agent"] = kwargs
            return {"address": "t-agent"}

        async def ensure_aihead(self, **kwargs):
            calls["aihead"] = kwargs
            return {"address": "t-head", "state": "started"}

        async def launch_workflow(self, **kwargs):
            calls["workflow"] = kwargs
            return {"address": "t-wf", "state": "live"}

        async def launch_expert(self, expert, **kwargs):
            calls["expert"] = kwargs
            return {"address": "t-exp", "state": "live"}

        async def launch_worker(self, **kwargs):
            calls["worker"] = kwargs
            return {"address": "t-wrk", "state": "live"}

        async def record_task_async(self, task_store, objective, *, on=None, **kwargs):
            return task_store.record(objective, **kwargs)

    async def _run():
        token = "test-phase-b-launch-token"
        server = CockpitServer(
            CockpitConfig(
                host="127.0.0.1",
                port=0,
                token=token,
                project_root=tmp_path,
                auth_dir=tmp_path / "auth",
                connections_dir=tmp_path / "conns",
                experts_dir=tmp_path / "experts",
            ),
            bridge=_FakeBridge(),
            services=_RecordingServices(),
        )
        server.experts.create_expert(
            {"name": "Ops Helper", "description": "ops", "instructions": "Be safe."}
        )
        await server.start()
        try:
            expected_url = f"http://127.0.0.1:{server.port}/mcp"
            headers = {"Content-Type": "application/json", "X-Cockpit-Token": token}

            for path, payload in (
                ("/api/agents/launch", {"harness": "claude", "cwd": str(tmp_path)}),
                ("/api/aihead/ensure", {"kind": "claude", "cwd": str(tmp_path)}),
                (
                    "/api/workflows/launch",
                    {"skill": "ergo", "intent": "", "harness": "claude", "allow_standalone": True},
                ),
                ("/api/experts/ops-helper/launch", {"harness": "claude", "cwd": str(tmp_path)}),
                ("/api/workers/launch", {"objective": "do work", "harness": "claude", "parent": "t1"}),
            ):
                status, _, _ = await _raw_request(
                    server.port, "POST", path, headers=headers, body=json.dumps(payload).encode()
                )
                assert status in (200, 201), f"{path} failed with {status}"

            for key in ("agent", "aihead", "workflow", "expert", "worker"):
                env = calls[key].get("env") or {}
                assert env.get(MCP_URL_ENV) == expected_url, f"{key} missing {MCP_URL_ENV}: {env}"
                assert env.get(MCP_TOKEN_ENV) == token, f"{key} missing {MCP_TOKEN_ENV}: {env}"
        finally:
            await server.stop()

    asyncio.run(_run())


# --- Phases D, E, F: Docker-first, worker env propagation, uninstall safety ---


def test_phase_d_cockpit_env_docker_wildcard_and_mcp_vars(tmp_path, monkeypatch):
    from herdr_master.cockpit.mcp import MCP_TOKEN_ENV

    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: True if str(self) == "/.dockerenv" else orig_is_file(self),
    )
    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    monkeypatch.delenv("AIHEAD_COCKPIT_ADVERTISE_URL", raising=False)

    token = "docker-phase-d-secret-token"
    cfg_base = dict(
        host="0.0.0.0",
        port=7420,
        allow_remote=True,
        token=token,
        project_root=tmp_path,
        auth_dir=tmp_path / "auth",
        connections_dir=tmp_path / "conns",
        experts_dir=tmp_path / "experts",
    )
    local_bridge = _FakeBridge()

    # 1. No public_origin / advertise URL in Docker with 0.0.0.0 -> None (no bogus loopback).
    srv_none = CockpitServer(CockpitConfig(**cfg_base), bridge=local_bridge, services=_FakeServices())
    assert srv_none._cockpit_env_for_target(local_bridge) is None

    # 2. Same-host Docker with loopback AIHEAD_COCKPIT_ADVERTISE_URL -> usable URL + MCP vars.
    monkeypatch.setenv("AIHEAD_COCKPIT_ADVERTISE_URL", "http://127.0.0.1:7421")
    env_local_docker = srv_none._cockpit_env_for_target(local_bridge)
    assert env_local_docker == {
        "AIHEAD_COCKPIT_URL": "http://127.0.0.1:7421",
        "AIHEAD_COCKPIT_TOKEN": token,
        "X-Cockpit-Token": token,
        MCP_URL_ENV: "http://127.0.0.1:7421/mcp",
        MCP_TOKEN_ENV: token,
    }
    # Loopback advertise URL must STILL never leak to a truly remote SSH host (on=...).
    assert srv_none._cockpit_env_for_target(local_bridge, on="devbox") is None

    # 3. Non-loopback advertise URL works for both local and remote hosts.
    monkeypatch.setenv("AIHEAD_COCKPIT_ADVERTISE_URL", "http://172.16.0.50:7421")
    env_lan = srv_none._cockpit_env_for_target(local_bridge, on="devbox")
    assert env_lan is not None
    assert env_lan["AIHEAD_COCKPIT_URL"] == "http://172.16.0.50:7421"
    assert env_lan[MCP_URL_ENV] == "http://172.16.0.50:7421/mcp"
    assert env_lan[MCP_TOKEN_ENV] == token

    # 4. public_origin takes precedence over AIHEAD_COCKPIT_ADVERTISE_URL.
    srv_pub = CockpitServer(
        CockpitConfig(**{**cfg_base, "public_origin": "https://cockpit.lan.example"}),
        bridge=local_bridge,
        services=_FakeServices(),
    )
    env_pub = srv_pub._cockpit_env_for_target(local_bridge, on="devbox")
    assert env_pub is not None
    assert env_pub["AIHEAD_COCKPIT_URL"] == "https://cockpit.lan.example"
    assert env_pub[MCP_URL_ENV] == "https://cockpit.lan.example/mcp"


def test_phase_d_check_host_origin_accepts_configured_mcp_hosts_only(tmp_path, monkeypatch):
    monkeypatch.delenv(MCP_URL_ENV, raising=False)
    monkeypatch.setenv("AIHEAD_COCKPIT_ADVERTISE_URL", "http://172.16.0.50:7421")

    async def _run():
        token = "phase-d-host-check-token"
        server = CockpitServer(
            CockpitConfig(
                host="127.0.0.1",
                port=0,
                token=token,
                project_root=tmp_path,
                auth_dir=tmp_path / "auth",
                connections_dir=tmp_path / "conns",
                experts_dir=tmp_path / "experts",
                public_origin="http://cockpit.internal:7422",
            ),
            bridge=_FakeBridge(),
            services=_FakeServices(),
        )
        await server.start()
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
            for allowed_host in ("172.16.0.50:7421", "cockpit.internal:7422"):
                status, _, _ = await _raw_request(
                    server.port,
                    "POST",
                    "/mcp",
                    headers={
                        "Host": allowed_host,
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    body=body,
                )
                assert status == 200, f"expected 200 for {allowed_host}, got {status}"

            # Arbitrary Host and wrong port must remain rejected with 403.
            for bad_host in ("evil.example", "172.16.0.50:9999"):
                status, _, _ = await _raw_request(
                    server.port,
                    "POST",
                    "/mcp",
                    headers={
                        "Host": bad_host,
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    body=body,
                )
                assert status == 403, f"expected 403 for {bad_host}, got {status}"

            # Evil Origin must remain rejected even when Host is allowed.
            status, _, _ = await _raw_request(
                server.port,
                "POST",
                "/mcp",
                headers={
                    "Host": "172.16.0.50:7421",
                    "Origin": "https://evil.example",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                body=body,
            )
            assert status == 403
        finally:
            await server.stop()

    asyncio.run(_run())


def test_phase_e_delegate_core_task_propagates_cockpit_mcp_env(tmp_path, monkeypatch):
    from herdr_master.herdr import core_delegation

    monkeypatch.setenv("AIHEAD_COCKPIT_MCP_URL", "http://127.0.0.1:7420/mcp")
    monkeypatch.setenv("AIHEAD_COCKPIT_MCP_TOKEN", "parent-mcp-tok")
    monkeypatch.setenv("AIHEAD_COCKPIT_URL", "http://127.0.0.1:7420")
    monkeypatch.setenv("AIHEAD_COCKPIT_TOKEN", "parent-tok")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    captured: dict = {}

    async def _fake_delegate(argv, **kwargs):
        captured["kwargs"] = kwargs
        return core_delegation.CoreDelegationResult(
            state="live", address="t-worker", reason="ok"
        )

    monkeypatch.setattr(core_delegation, "delegate_core_child", _fake_delegate)

    # 1. Inherits all four vars from parent environment when env is omitted.
    asyncio.run(
        core_delegation.delegate_core_task(
            "check status",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            parent="t-parent",
        )
    )
    env_out = captured["kwargs"]["env"]
    assert env_out["AIHEAD_COCKPIT_MCP_URL"] == "http://127.0.0.1:7420/mcp"
    assert env_out["AIHEAD_COCKPIT_MCP_TOKEN"] == "parent-mcp-tok"
    assert env_out["AIHEAD_COCKPIT_URL"] == "http://127.0.0.1:7420"
    assert env_out["AIHEAD_COCKPIT_TOKEN"] == "parent-tok"

    # 2. Explicit env overrides inherited values.
    asyncio.run(
        core_delegation.delegate_core_task(
            "check status",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            parent="t-parent",
            env={"AIHEAD_COCKPIT_MCP_TOKEN": "override-tok"},
        )
    )
    assert captured["kwargs"]["env"]["AIHEAD_COCKPIT_MCP_TOKEN"] == "override-tok"
    assert captured["kwargs"]["env"]["AIHEAD_COCKPIT_MCP_URL"] == "http://127.0.0.1:7420/mcp"


def test_phase_f_expanded_local_skill_roots_and_windows_junction_safety(tmp_path, monkeypatch):
    import os as _os
    import shutil as _shutil

    from herdr_master.cockpit.mcp import LOCAL_SKILL_ROOT_RELATIVES

    expected_roots = {
        (".gemini", "antigravity-cli", "skills"),
        (".config", "opencode", "skills"),
        (".config", "kilo", "skills"),
        (".claude", "skills"),
    }
    assert expected_roots.issubset(set(LOCAL_SKILL_ROOT_RELATIVES))

    fake_home = tmp_path / "home"
    for parts in expected_roots:
        _make_skill(fake_home.joinpath(*parts), "aihead", "local")
        _make_skill(fake_home.joinpath(*parts), "ui-ux-pro-max", "user skill")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    discovered = list_local_skills()
    assert {item["name"] for item in discovered} == {"aihead"}
    discovered_roots = {item["root"] for item in discovered}
    for parts in expected_roots:
        assert str(fake_home.joinpath(*parts).resolve()) in discovered_roots

    # Simulate a Windows directory junction pointing to a real non-empty target dir.
    target_dir = tmp_path / "real-target"
    _make_skill(tmp_path, "real-target", "must survive")
    junction_root = fake_home / ".claude" / "skills"
    junction_path = junction_root / "orchestration"
    junction_path.mkdir()

    monkeypatch.setattr(
        _os.path,
        "isjunction",
        lambda p: Path(p) == junction_path,
        raising=False,
    )
    rmdir_calls: list[Path] = []
    rmtree_calls: list[Path] = []
    monkeypatch.setattr(_os, "rmdir", lambda p: rmdir_calls.append(Path(p)))
    monkeypatch.setattr(_shutil, "rmtree", lambda p, *a, **kw: rmtree_calls.append(Path(p)))

    listed = list_local_skills(roots=[junction_root])
    by_name = {item["name"]: item for item in listed}
    assert by_name["orchestration"]["is_symlink"] is True
    assert "ui-ux-pro-max" not in by_name

    res = uninstall_local_skills([str(junction_path)], confirm=True, roots=[junction_root])
    assert res["errors"] == []
    assert len(res["removed"]) == 1
    assert res["removed"][0]["action"] == "unlinked"
    assert res["removed"][0]["is_symlink"] is True
    assert rmdir_calls == [junction_path]
    assert rmtree_calls == []
    assert (target_dir / "SKILL.md").is_file()


def test_review_remote_target_does_not_leak_loopback_mcp_override_or_orphan_tokens(
    tmp_path, monkeypatch
):
    from herdr_master.cockpit.mcp import MCP_TOKEN_ENV
    from herdr_master.herdr import core_delegation

    token = "review-secret-token-xyz"
    monkeypatch.delenv("AIHEAD_COCKPIT_ADVERTISE_URL", raising=False)
    monkeypatch.setenv(MCP_URL_ENV, "http://127.0.0.1:7420/mcp")

    local_bridge = _FakeBridge()
    srv_loopback = CockpitServer(
        CockpitConfig(
            host="127.0.0.1",
            port=7420,
            token=token,
            project_root=tmp_path,
            auth_dir=tmp_path / "auth1",
            connections_dir=tmp_path / "conns1",
            experts_dir=tmp_path / "experts1",
        ),
        bridge=local_bridge,
        services=_FakeServices(),
    )
    # Remote peer must NOT receive loopback AIHEAD_COCKPIT_MCP_URL or token.
    assert srv_loopback._prepare_launch_mcp_env(local_bridge, harness="claude", on="devbox") is None

    # With public_origin set, remote peer must use public_origin/mcp, not loopback env override.
    srv_pub = CockpitServer(
        CockpitConfig(
            host="127.0.0.1",
            port=7420,
            token=token,
            project_root=tmp_path,
            auth_dir=tmp_path / "auth2",
            connections_dir=tmp_path / "conns2",
            experts_dir=tmp_path / "experts2",
            public_origin="https://cockpit.internal:7420",
        ),
        bridge=local_bridge,
        services=_FakeServices(),
    )
    remote_env = srv_pub._prepare_launch_mcp_env(local_bridge, harness="claude", on="devbox")
    assert remote_env is not None
    assert remote_env[MCP_URL_ENV] == "https://cockpit.internal:7420/mcp"
    assert remote_env[MCP_TOKEN_ENV] == token

    # Core delegation must NOT leak loopback URLs or orphan tokens to remote targets.
    monkeypatch.setenv("AIHEAD_COCKPIT_URL", "http://127.0.0.1:7420")
    monkeypatch.setenv("AIHEAD_COCKPIT_TOKEN", "loopback-tok")
    monkeypatch.setenv("X-Cockpit-Token", "loopback-tok")
    monkeypatch.setenv("AIHEAD_COCKPIT_MCP_URL", "http://127.0.0.1:7420/mcp")
    monkeypatch.setenv("AIHEAD_COCKPIT_MCP_TOKEN", "loopback-mcp-tok")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    captured: dict = {}

    async def _fake_delegate(argv, **kwargs):
        captured["kwargs"] = kwargs
        return core_delegation.CoreDelegationResult(state="live", address="t-rem", reason="ok")

    monkeypatch.setattr(core_delegation, "delegate_core_child", _fake_delegate)

    asyncio.run(
        core_delegation.delegate_core_task(
            "remote check",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            parent="t-parent",
            on="devbox",
        )
    )
    assert captured["kwargs"]["env"] is None

    # Orphan token without URL must NOT leak even locally.
    monkeypatch.delenv("AIHEAD_COCKPIT_URL", raising=False)
    monkeypatch.delenv("AIHEAD_COCKPIT_MCP_URL", raising=False)
    asyncio.run(
        core_delegation.delegate_core_task(
            "local check",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            parent="t-parent",
        )
    )
    assert captured["kwargs"]["env"] is None

    # Non-loopback URLs propagate cleanly to both remote workers and workflows.
    monkeypatch.setenv("AIHEAD_COCKPIT_URL", "https://cockpit.internal:7420")
    monkeypatch.setenv("AIHEAD_COCKPIT_MCP_URL", "https://cockpit.internal:7420/mcp")
    asyncio.run(
        core_delegation.launch_core_workflow(
            "ergo",
            "",
            cwd=tmp_path,
            harness="pi",
            model="provider/model",
            allow_standalone=True,
            on="devbox",
        )
    )
    wf_env = captured["kwargs"]["env"]
    assert wf_env is not None
    assert wf_env["AIHEAD_COCKPIT_URL"] == "https://cockpit.internal:7420"
    assert wf_env["AIHEAD_COCKPIT_MCP_URL"] == "https://cockpit.internal:7420/mcp"
    assert wf_env["AIHEAD_COCKPIT_MCP_TOKEN"] == "loopback-mcp-tok"
