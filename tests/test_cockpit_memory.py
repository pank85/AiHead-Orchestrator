"""Tests for cross-harness SQLite memory store, MCP tools, and REST API."""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.request

import pytest

from herdr_master.cockpit.mcp import CockpitMCPDispatcher
from herdr_master.cockpit.memory import (
    MAX_DRAWER_BYTES,
    MemoryBackend,
    MemoryError,
    MemorySecretError,
    SqliteMemoryStore,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer


def test_store_protocol_and_permissions(tmp_path):
    mem_dir = tmp_path / "memory"
    store = SqliteMemoryStore(mem_dir)
    assert isinstance(store, MemoryBackend)
    assert store.db_path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(mem_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(store.db_path.stat().st_mode) == 0o600
    st = store.status()
    assert st["backend"] == "sqlite-fts5"
    assert st["drawer_count"] == 0


def test_crud_and_dedup(tmp_path):
    store = SqliteMemoryStore(tmp_path / "memory")
    first = store.add_drawer(
        content="Remember how SQLite FTS5 porter stemming works.",
        title="FTS5 note",
        wing="aihead",
        room="architecture",
        tags=["sqlite", "fts5", "sqlite"],
    )
    assert first["deduplicated"] is False
    assert first["tags"] == ["sqlite", "fts5"]

    dup = store.add_drawer(
        content="Remember how SQLite FTS5 porter stemming works.",
        title="Duplicate",
        wing="aihead",
        room="architecture",
    )
    assert dup["deduplicated"] is True
    assert dup["id"] == first["id"]

    other_room = store.add_drawer(
        content="Remember how SQLite FTS5 porter stemming works.",
        wing="aihead",
        room="other",
    )
    assert other_room["deduplicated"] is False
    assert other_room["id"] != first["id"]

    fetched = store.get_drawer(first["id"])
    assert fetched is not None
    assert fetched["title"] == "FTS5 note"

    rooms = store.list_rooms(wing="aihead")
    assert len(rooms) == 2
    assert {r["room"] for r in rooms} == {"architecture", "other"}

    assert store.delete_drawer(first["id"]) is True
    assert store.delete_drawer(first["id"]) is False
    assert store.get_drawer(first["id"]) is None


def test_size_cap_rejected(tmp_path):
    store = SqliteMemoryStore(tmp_path / "memory")
    with pytest.raises(MemoryError, match="bytes limit"):
        store.add_drawer(content="x" * (MAX_DRAWER_BYTES + 1))


def test_fts_search_and_escaping(tmp_path):
    store = SqliteMemoryStore(tmp_path / "memory")
    store.add_drawer(
        content="Updated src/foo-bar.py to handle retries cleanly.",
        title="Retry helper",
        wing="repo",
        room="bugs",
    )
    hits = store.search_drawers("src/foo-bar.py")
    assert len(hits) == 1
    assert hits[0]["title"] == "Retry helper"

    # Empty query returns recent drawers filtered by wing/room.
    assert len(store.search_drawers("", wing="repo", room="bugs")) == 1
    assert store.search_drawers("", wing="missing") == []


@pytest.mark.parametrize(
    "secret",
    [
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_123456789012345678901234567890123456",
        "sk-1234567890123456789012345",
        "sk-ant-1234567890123456789012345",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----",
    ],
)
def test_secret_rejection(tmp_path, secret):
    store = SqliteMemoryStore(tmp_path / "memory")
    with pytest.raises(MemorySecretError, match="aihead cockpit vault"):
        store.add_drawer(content=f"token is {secret}")


def test_cockpit_token_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("AIHEAD_COCKPIT_TOKEN", "super-secret-cockpit-token-123")
    store = SqliteMemoryStore(tmp_path / "memory")
    with pytest.raises(MemorySecretError, match="AIHEAD_COCKPIT_TOKEN"):
        store.add_drawer(content="leaked super-secret-cockpit-token-123 here")


@pytest.mark.asyncio
async def test_mcp_memory_tools(tmp_path):
    dispatcher = CockpitMCPDispatcher(state_dir=tmp_path)
    names = dispatcher.tool_names()
    for tool in ("memory_add", "memory_search", "memory_get", "memory_list_rooms", "memory_delete"):
        assert tool in names

    async def call(tool_name, arguments):
        resp = await dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
        assert resp is not None
        return resp["result"]

    added = await call(
        "memory_add",
        {"content": "Fix src/foo-bar.py parser edge case", "title": "Parser fix", "wing": "core", "room": "fixes"},
    )
    assert added["isError"] is False
    drawer_id = added["structuredContent"]["drawer"]["id"]

    found = await call("memory_search", {"query": "src/foo-bar.py", "wing": "core"})
    assert len(found["structuredContent"]["drawers"]) == 1

    got = await call("memory_get", {"drawer_id": drawer_id})
    assert got["structuredContent"]["drawer"]["title"] == "Parser fix"

    rooms = await call("memory_list_rooms", {})
    assert rooms["structuredContent"]["rooms"][0]["room"] == "fixes"

    deleted = await call("memory_delete", {"drawer_id": drawer_id})
    assert deleted["structuredContent"]["deleted"] == drawer_id


@pytest.mark.asyncio
async def test_rest_memory_endpoints(tmp_path):
    token = "test-memory-token-123456"
    server = CockpitServer(
        CockpitConfig(
            host="127.0.0.1",
            port=0,
            project_root=tmp_path,
            token=token,
            auth_dir=tmp_path / "auth",
        )
    )
    await server.start()
    base = f"http://127.0.0.1:{server.port}"

    def req(method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-Cockpit-Token": token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    try:
        import asyncio

        status, created = await asyncio.to_thread(
            req,
            "POST",
            "/api/memory",
            {"content": "REST note for src/foo-bar.py", "title": "REST", "wing": "w", "room": "r"},
        )
        assert status == 201
        drawer_id = created["drawer"]["id"]

        status, overview = await asyncio.to_thread(req, "GET", "/api/memory")
        assert status == 200
        assert overview["status"]["drawer_count"] == 1
        assert len(overview["rooms"]) == 1

        status, search = await asyncio.to_thread(req, "GET", "/api/memory/search?q=src%2Ffoo-bar.py&wing=w")
        assert status == 200
        assert len(search["drawers"]) == 1

        status, deleted = await asyncio.to_thread(req, "DELETE", f"/api/memory/{drawer_id}")
        assert status == 200
        assert deleted["deleted"] == drawer_id

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            await asyncio.to_thread(req, "POST", "/api/memory", {"content": "AKIAIOSFODNN7EXAMPLE"})
        assert exc_info.value.code == 400
    finally:
        await server.stop()
