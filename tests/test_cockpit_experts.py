"""Tests for Cockpit Experts store, YAML+Markdown format, REST API, export/import, and CLI."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import threading
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from herdr_master.cli import cockpit as cockpit_cli
from herdr_master.cli.main import aihead_app
from herdr_master.cockpit import experts as experts_module
from herdr_master.cockpit.core_bridge import CockpitError
from herdr_master.cockpit.experts import (
    EXPERT_SCHEMA_VERSION,
    MAX_INSTRUCTIONS_BYTES,
    Expert,
    ExpertStore,
    default_experts_dir,
    parse_expert_markdown,
    render_expert_markdown,
    slugify_expert_name,
    validate_slug,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer


async def _raw_http(
    server: CockpitServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    auth: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    req_headers = {
        "Host": f"127.0.0.1:{server.port}",
        "Content-Length": str(len(body)),
        **(headers or {}),
    }
    if auth and "X-Cockpit-Token" not in req_headers:
        req_headers["X-Cockpit-Token"] = server.config.token
    writer.write(
        (
            f"{method} {path} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
            + "\r\n"
        ).encode("ascii")
        + body
    )
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, _, payload = raw.partition(b"\r\n\r\n")
    head_lines = head.decode("iso-8859-1").split("\r\n")
    status_code = int(head_lines[0].split(" ", 2)[1])
    resp_headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.lower().strip()] = v.strip()
    return status_code, resp_headers, payload


async def _json_http(
    server: CockpitServer,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    auth: bool = True,
) -> tuple[int, dict[str, str], dict]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = {"Content-Type": "application/json"} if body is not None else {}
    status, resp_headers, payload = await _raw_http(
        server, path, method=method, headers=headers, body=raw_body, auth=auth
    )
    return status, resp_headers, json.loads(payload.decode("utf-8")) if payload else {}


class _ExplodingBridge:
    """Bridge stub that fails if any connection-dependent method is ever called."""

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def __getattr__(self, name: str):
        raise AssertionError(f"Bridge.{name} should not be called by connection-independent route")


class _ExplodingServices:
    """Services stub that fails if any connection-dependent method is ever called."""

    def start(self) -> None:
        pass

    async def aclose(self) -> None:
        pass

    def __getattr__(self, name: str):
        raise AssertionError(
            f"Services.{name} should not be called by connection-independent route"
        )


# ---------------------------------------------------------------------------
# 1. Path resolution, slug & schema validation, YAML+Markdown roundtrip
# ---------------------------------------------------------------------------


def test_default_experts_dir_unix_windows_and_override(tmp_path):
    unix_dir = default_experts_dir(os_name="posix", environ={})
    assert unix_dir == Path.home() / ".config" / "aihead-cockpit" / "experts"

    win_dir = default_experts_dir(
        os_name="nt", environ={"APPDATA": r"C:\Users\dev\AppData\Roaming"}
    )
    assert win_dir == Path(r"C:\Users\dev\AppData\Roaming") / "aihead-cockpit" / "experts"

    win_fallback = default_experts_dir(os_name="nt", environ={})
    assert win_fallback == Path.home() / "AppData" / "Roaming" / "aihead-cockpit" / "experts"

    override = tmp_path / "custom-experts"
    assert default_experts_dir(
        os_name="posix", environ={"AIHEAD_COCKPIT_EXPERTS_DIR": str(override)}
    ) == override


def test_slug_validation_and_slugify():
    for valid in ("a", "postgres-perf-reviewer", "sql_v2", "0-alpha_1", "a" * 64):
        assert validate_slug(valid) == valid

    for invalid in (
        "",
        " ",
        "UpperCase",
        "-leading-dash",
        "_leading_underscore",
        "../etc/passwd",
        "a/b",
        r"a\b",
        "foo..bar",
        "bad\x00slug",
        "bad\nslug",
        "with space",
        "a" * 65,
        123,
    ):
        with pytest.raises(CockpitError) as exc:
            validate_slug(invalid)
        assert exc.value.status_code == 400

    assert (
        slugify_expert_name("PostgreSQL Performance Reviewer!")
        == "postgresql-performance-reviewer"
    )
    assert validate_slug(slugify_expert_name("!!!"))


def test_expert_field_validation_constraints():
    base = {
        "schema_version": 1,
        "id": "sql-auditor",
        "name": "SQL Auditor",
        "description": "Reviews SQL queries.",
        "harness": "claude",
        "model": "claude-sonnet-4-6",
        "effort": "xhigh",
        "tags": ["Database", "performance", "database"],
        "created_at": "2026-12-26T20:00:00Z",
        "updated_at": "2026-12-26T20:00:00Z",
        "instructions": "# Role\r\nAudit queries.\r\n",
    }
    expert = Expert(**base)
    assert expert.effort == "max"
    assert expert.tags == ("database", "performance")
    assert expert.instructions == "# Role\nAudit queries.\n"

    # schema_version must be exact int 1 (not bool True, not 2)
    with pytest.raises(CockpitError):
        Expert(**{**base, "schema_version": True})  # type: ignore[arg-type]
    with pytest.raises(CockpitError):
        Expert(**{**base, "schema_version": 2})

    # invalid harness
    with pytest.raises(CockpitError):
        Expert(**{**base, "harness": "unknown-harness"})

    # bypass flags rejected in model
    for flag in ("--yolo", "--dangerously-skip-permissions", "sonnet --auto"):
        with pytest.raises(CockpitError):
            Expert(**{**base, "model": flag})

    # invalid effort
    with pytest.raises(CockpitError):
        Expert(**{**base, "effort": "turbo"})

    # multiline description or control chars rejected
    with pytest.raises(CockpitError):
        Expert(**{**base, "description": "line1\nline2"})
    with pytest.raises(CockpitError):
        Expert(**{**base, "name": "Bad\x00Name"})

    # too many tags / invalid tag
    with pytest.raises(CockpitError):
        Expert(**{**base, "tags": [f"t{i}" for i in range(21)]})
    with pytest.raises(CockpitError):
        Expert(**{**base, "tags": ["bad tag"]})

    # empty / oversized / NUL instructions
    with pytest.raises(CockpitError):
        Expert(**{**base, "instructions": "   \n  "})
    with pytest.raises(CockpitError):
        Expert(**{**base, "instructions": "hello\x00world"})
    with pytest.raises(CockpitError):
        Expert(**{**base, "instructions": "x" * (MAX_INSTRUCTIONS_BYTES + 1)})


def test_yaml_markdown_roundtrip_deterministic():
    expert = Expert(
        schema_version=EXPERT_SCHEMA_VERSION,
        id="postgres-perf-reviewer",
        name="PostgreSQL: Performance & Index Reviewer",
        description="Audits SQL queries, indexes: EXPLAIN plans #fast.",
        harness="claude",
        model="claude-sonnet-4-6",
        effort="high",
        tags=("database", "performance"),
        created_at="2026-12-26T20:00:00Z",
        updated_at="2026-12-26T20:05:00Z",
        instructions=(
            "# Role\n\n"
            "You are a PostgreSQL performance specialist.\n\n"
            "---\n\n"
            "## Checklist\n\n"
            "- Check sequential scans\n"
            "- Inspect index selectivity\n"
        ),
    )
    rendered = render_expert_markdown(expert)
    assert rendered.startswith("---\nschema_version: 1\n")
    parsed = parse_expert_markdown(rendered, expected_id="postgres-perf-reviewer")
    assert parsed == expert
    assert render_expert_markdown(parsed) == rendered

    # Filename mismatch fails closed
    with pytest.raises(CockpitError):
        parse_expert_markdown(rendered, expected_id="other-id")

    # Missing frontmatter delimiter rejected
    with pytest.raises(CockpitError):
        parse_expert_markdown("# No frontmatter\n")


# ---------------------------------------------------------------------------
# 2. ExpertStore CRUD, locking, atomic 0700/0600 writes, and symlink safety
# ---------------------------------------------------------------------------


def test_expert_store_crud_permissions_and_locking(tmp_path, monkeypatch):
    experts_dir = tmp_path / "experts"
    store = ExpertStore(experts_dir)

    # Empty read does not create directory
    assert store.list_experts() == []
    assert not experts_dir.exists()

    lock_calls: list[bool] = []
    real_file_lock = experts_module.file_lock

    def tracked_lock(path, *, shared=False):
        lock_calls.append(shared)
        return real_file_lock(path, shared=shared)

    monkeypatch.setattr(experts_module, "file_lock", tracked_lock)

    created = store.create_expert(
        {
            "name": "SQL Auditor",
            "description": "Audits queries and indexes",
            "harness": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "xhigh",
            "tags": ["database", "SQL"],
            "instructions": "# Role\nAudit SQL carefully.",
        }
    )
    assert created.id == "sql-auditor"
    assert created.effort == "max"
    assert created.tags == ("database", "sql")
    assert lock_calls[-1] is False  # exclusive lock for create

    target_file = experts_dir / "sql-auditor.md"
    assert target_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(experts_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(target_file.stat().st_mode) == 0o600
    # No leftover atomic temp files
    assert not list(experts_dir.glob(".expert-*"))

    # Duplicate creation -> 409
    with pytest.raises(CockpitError) as dup_exc:
        store.create_expert({"id": "sql-auditor", "name": "Dup", "instructions": "Body"})
    assert dup_exc.value.status_code == 409

    # Get & list (shared lock)
    fetched = store.get_expert("sql-auditor")
    assert fetched == created
    assert lock_calls[-1] is True

    store.create_expert(
        {
            "id": "alpha-reviewer",
            "name": "Alpha Reviewer",
            "description": "Code reviews",
            "tags": ["review"],
            "instructions": "Review carefully.",
        }
    )
    listed = store.list_experts()
    assert [e.id for e in listed] == ["alpha-reviewer", "sql-auditor"]
    assert [e.id for e in store.list_experts(tag="database")] == ["sql-auditor"]
    assert [e.id for e in store.list_experts(q="indexes")] == ["sql-auditor"]

    # Update preserves id & created_at, rejects unknown/immutable fields
    updated = store.update_expert(
        "sql-auditor",
        {"description": "Deep SQL audit", "effort": "medium"},
    )
    assert updated.id == "sql-auditor"
    assert updated.created_at == created.created_at
    assert updated.description == "Deep SQL audit"
    assert updated.effort == "medium"
    assert updated.instructions == created.instructions

    with pytest.raises(CockpitError) as bad_upd:
        store.update_expert("sql-auditor", {"id": "renamed"})
    assert bad_upd.value.status_code == 400

    # Delete & 404 after deletion
    assert store.delete_expert("sql-auditor") == "sql-auditor"
    assert not target_file.exists()
    with pytest.raises(CockpitError) as missing:
        store.get_expert("sql-auditor")
    assert missing.value.status_code == 404


def test_expert_store_rejects_symlinks(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX symlink permissions test")

    # Symlinked experts_dir
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "experts-link"
    link_dir.symlink_to(real_dir)
    store_link = ExpertStore(link_dir)
    with pytest.raises(CockpitError) as exc:
        store_link.create_expert({"id": "a", "name": "A", "instructions": "Body"})
    assert exc.value.code == "unsafe_path"

    # Symlinked target file inside valid directory
    good_dir = tmp_path / "good-experts"
    store = ExpertStore(good_dir)
    store.create_expert({"id": "ok", "name": "OK", "instructions": "Body"})
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (good_dir / "evil.md").symlink_to(outside)

    # list_experts ignores symlinked file
    assert [e.id for e in store.list_experts()] == ["ok"]
    # direct get/update/delete refuses symlinked file
    for fn in (
        lambda: store.get_expert("evil"),
        lambda: store.update_expert("evil", {"name": "X"}),
        lambda: store.delete_expert("evil"),
    ):
        with pytest.raises(CockpitError) as sym_exc:
            fn()
        assert sym_exc.value.code == "unsafe_path"


# ---------------------------------------------------------------------------
# 3. Export & Import (.md and .json, skip/rename/overwrite, dry_run)
# ---------------------------------------------------------------------------


def test_export_and_import_modes_and_dry_run(tmp_path):
    src = ExpertStore(tmp_path / "src")
    e1 = src.create_expert(
        {
            "id": "sql-auditor",
            "name": "SQL Auditor",
            "description": "SQL checks",
            "harness": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "high",
            "tags": ["database"],
            "instructions": "# SQL\nCheck plans.",
        }
    )
    e2 = src.create_expert(
        {
            "id": "sec-reviewer",
            "name": "Security Reviewer",
            "harness": "codex",
            "tags": ["security"],
            "instructions": "# Security\nCheck auth.",
        }
    )

    # Single .md export
    md_name, md_ct, md_bytes = src.export_experts(ids=["sql-auditor"], fmt="md")
    assert md_name == "sql-auditor.md"
    assert md_ct == "text/markdown; charset=utf-8"
    assert parse_expert_markdown(md_bytes.decode("utf-8"), expected_id="sql-auditor") == e1

    # Multi .md export fails with 400; unknown fails with 404
    with pytest.raises(CockpitError) as multi_err:
        src.export_experts(fmt="md")
    assert multi_err.value.status_code == 400
    with pytest.raises(CockpitError) as miss_err:
        src.export_experts(ids=["missing"], fmt="md")
    assert miss_err.value.status_code == 404

    # JSON bundle export
    json_name, json_ct, json_bytes = src.export_experts(fmt="json")
    assert json_name == "aihead-experts.json"
    assert json_ct == "application/json"
    bundle = json.loads(json_bytes.decode("utf-8"))
    assert bundle["schema_version"] == 1
    assert "exported_at" in bundle
    assert [item["id"] for item in bundle["experts"]] == [e2.id, e1.id]

    # Dry-run import into non-existent destination must not create dir or files
    dst_dir = tmp_path / "dst"
    dst = ExpertStore(dst_dir)
    preview = dst.import_experts(bundle, conflict="skip", dry_run=True)
    assert preview["dry_run"] is True
    assert preview["summary"] == {"create": 2, "overwrite": 0, "rename": 0, "skip": 0, "error": 0}
    assert not dst_dir.exists()

    # Real import of single .md
    md_res = dst.import_experts(md_bytes.decode("utf-8"), conflict="skip", dry_run=False)
    assert md_res["summary"]["create"] == 1
    original_created_at = dst.get_expert("sql-auditor").created_at

    # Import JSON bundle with conflict='skip'
    skip_res = dst.import_experts(bundle, conflict="skip", dry_run=False)
    assert skip_res["summary"] == {"create": 1, "overwrite": 0, "rename": 0, "skip": 1, "error": 0}

    # Import again with conflict='rename'
    rename_res = dst.import_experts(bundle, conflict="rename", dry_run=False)
    assert rename_res["summary"] == {
        "create": 0,
        "overwrite": 0,
        "rename": 2,
        "skip": 0,
        "error": 0,
    }
    resolved_ids = {item["resolved_id"] for item in rename_res["items"]}
    assert resolved_ids == {"sql-auditor-2", "sec-reviewer-2"}
    assert dst.get_expert("sql-auditor-2").name == "SQL Auditor"

    # Import modified expert with conflict='overwrite' preserves created_at
    modified = dict(e1.to_dict(include_instructions=True), description="Updated via import")
    ow_res = dst.import_experts(
        {"schema_version": 1, "experts": [modified]}, conflict="overwrite", dry_run=False
    )
    assert ow_res["summary"]["overwrite"] == 1
    after = dst.get_expert("sql-auditor")
    assert after.description == "Updated via import"
    assert after.created_at == original_created_at

    # Rename respects 64-char slug limit
    long_id = "a" * 64
    dst.create_expert({"id": long_id, "name": "Long", "instructions": "Body"})
    long_rename = dst.import_experts(
        {"experts": [{"id": long_id, "name": "Long 2", "instructions": "Body 2"}]},
        conflict="rename",
        dry_run=False,
    )
    renamed_id = long_rename["items"][0]["resolved_id"]
    assert len(renamed_id) <= 64
    assert renamed_id.endswith("-2")

    # Per-item validation errors are reported without crashing valid items
    mixed = dst.import_experts(
        {
            "schema_version": 1,
            "experts": [
                {"id": "good-one", "name": "Good", "instructions": "Valid body"},
                {"id": "bad/slug", "name": "Bad", "instructions": "Body"},
            ],
        },
        conflict="skip",
        dry_run=False,
    )
    assert mixed["summary"]["create"] == 1
    assert mixed["summary"]["error"] == 1
    assert dst.get_expert("good-one").name == "Good"


# ---------------------------------------------------------------------------
# 4. REST API /api/experts* (auth + connection-independence + export/import)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rest_api_experts_crud_export_import_connection_independent(tmp_path):
    server = CockpitServer(
        CockpitConfig(
            port=0,
            token="top-secret-token-1234",
            auth_dir=tmp_path / "auth",
            experts_dir=tmp_path / "experts",
        ),
        bridge=_ExplodingBridge(),
        services=_ExplodingServices(),
    )
    await server.start()
    try:
        # Unauthenticated request rejected with 401
        status, _, _ = await _json_http(server, "/api/experts", auth=False)
        assert status == 401

        # Empty list works with zero active connections (bridge/services untouched)
        status, _, payload = await _json_http(server, "/api/experts")
        assert status == 200
        assert payload == {"experts": []}

        # POST /api/experts -> 201
        status, _, created = await _json_http(
            server,
            "/api/experts",
            method="POST",
            body={
                "name": "Postgres Reviewer",
                "description": "Audits indexes",
                "harness": "claude",
                "model": "claude-sonnet-4-6",
                "effort": "high",
                "tags": ["db", "perf"],
                "instructions": "# Role\nReview SQL.",
            },
        )
        assert status == 201
        assert created["id"] == "postgres-reviewer"
        assert created["instructions"] == "# Role\nReview SQL.\n"

        # Duplicate POST -> 409
        status, _, _ = await _json_http(
            server,
            "/api/experts",
            method="POST",
            body={"id": "postgres-reviewer", "name": "Dup", "instructions": "X"},
        )
        assert status == 409

        # GET /api/experts defaults to include_instructions=false
        status, _, listed = await _json_http(server, "/api/experts?q=index&tag=db")
        assert status == 200
        assert len(listed["experts"]) == 1
        assert "instructions" not in listed["experts"][0]

        # GET /api/experts?include_instructions=true includes instructions
        status, _, listed_full = await _json_http(
            server, "/api/experts?include_instructions=true"
        )
        assert status == 200
        assert listed_full["experts"][0]["instructions"] == "# Role\nReview SQL.\n"

        # Invalid include_instructions -> 400
        status, _, _ = await _json_http(server, "/api/experts?include_instructions=maybe")
        assert status == 400

        # GET /api/experts/<id> -> 200 / 404 / 400 traversal
        status, _, fetched = await _json_http(server, "/api/experts/postgres-reviewer")
        assert status == 200
        assert fetched["name"] == "Postgres Reviewer"

        status, _, _ = await _json_http(server, "/api/experts/does-not-exist")
        assert status == 404

        status, _, _ = await _json_http(server, "/api/experts/..%2Fsecret")
        assert status == 400

        # PUT /api/experts/<id> -> 200 (and 404 for missing)
        status, _, updated = await _json_http(
            server,
            "/api/experts/postgres-reviewer",
            method="PUT",
            body={"description": "Updated desc", "effort": "max"},
        )
        assert status == 200
        assert updated["description"] == "Updated desc"
        assert updated["effort"] == "max"
        assert updated["created_at"] == created["created_at"]

        status, _, _ = await _json_http(
            server,
            "/api/experts/missing",
            method="PUT",
            body={"description": "Nope"},
        )
        assert status == 404

        # GET /api/experts/export (md + json)
        status, md_headers, md_body = await _raw_http(
            server, "/api/experts/export?ids=postgres-reviewer&format=md"
        )
        assert status == 200
        assert md_headers["content-type"] == "text/markdown; charset=utf-8"
        assert md_headers["content-disposition"] == 'attachment; filename="postgres-reviewer.md"'
        assert b"id: postgres-reviewer" in md_body

        status, json_headers, json_body = await _raw_http(
            server, "/api/experts/export?format=json"
        )
        assert status == 200
        assert json_headers["content-type"] == "application/json"
        assert json_headers["content-disposition"] == 'attachment; filename="aihead-experts.json"'
        bundle = json.loads(json_body.decode("utf-8"))
        assert bundle["schema_version"] == 1
        assert len(bundle["experts"]) == 1

        # POST /api/experts/import (raw text/markdown + dry_run + rename)
        status, _, dry_resp = await _raw_http(
            server,
            "/api/experts/import?conflict=rename&dry_run=true",
            method="POST",
            headers={"Content-Type": "text/markdown"},
            body=md_body,
        )
        assert status == 200
        dry_json = json.loads(dry_resp.decode("utf-8"))
        assert dry_json["dry_run"] is True
        assert dry_json["items"][0]["action"] == "rename"
        assert dry_json["items"][0]["resolved_id"] == "postgres-reviewer-2"

        # Confirm real import via JSON envelope
        status, _, imp_json = await _json_http(
            server,
            "/api/experts/import",
            method="POST",
            body={
                "format": "md",
                "content": md_body.decode("utf-8"),
                "conflict": "rename",
                "dry_run": False,
            },
        )
        assert status == 200
        assert imp_json["summary"]["rename"] == 1

        # DELETE /api/experts/<id> -> 200 and 404 on second delete
        status, _, deleted = await _json_http(
            server, "/api/experts/postgres-reviewer-2", method="DELETE"
        )
        assert status == 200
        assert deleted == {"deleted": "postgres-reviewer-2"}

        status, _, _ = await _json_http(
            server, "/api/experts/postgres-reviewer-2", method="DELETE"
        )
        assert status == 404
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 5. CLI: expert-list, expert-show, expert-post (local + HTTP mode)
# ---------------------------------------------------------------------------


def test_cli_experts_local_store(tmp_path):
    runner = CliRunner()
    experts_dir = tmp_path / "experts"
    env = {"AIHEAD_COCKPIT_EXPERTS_DIR": str(experts_dir)}

    # Empty list
    res_empty = runner.invoke(aihead_app, ["cockpit", "expert-list", "--json"], env=env)
    assert res_empty.exit_code == 0, res_empty.output
    assert json.loads(res_empty.output) == {"experts": []}

    # Post via --instructions and --tags
    res_post = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "expert-post",
            "--name",
            "Postgres Reviewer",
            "--description",
            "Reviews SQL",
            "--harness",
            "claude",
            "--model",
            "claude-sonnet-4-6",
            "--effort",
            "high",
            "--tags",
            "database,performance",
            "--instructions",
            "# Role\nReview SQL queries.",
            "--json",
        ],
        env=env,
    )
    assert res_post.exit_code == 0, res_post.output
    created = json.loads(res_post.output)
    assert created["id"] == "postgres-reviewer"
    assert created["tags"] == ["database", "performance"]

    # Duplicate without --overwrite fails
    res_dup = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "expert-post",
            "--name",
            "Postgres Reviewer",
            "--instructions",
            "Other",
        ],
        env=env,
    )
    assert res_dup.exit_code != 0

    # Overwrite via --instructions-file (and --body-file alias check)
    body_file = tmp_path / "inst.md"
    body_file.write_text("# Updated Role\nCheck EXPLAIN ANALYZE.\n", encoding="utf-8")
    res_ow = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "expert-post",
            "--id",
            "postgres-reviewer",
            "--name",
            "Postgres Reviewer v2",
            "--description",
            "Updated summary",
            "--harness",
            "claude",
            "--tag",
            "db",
            "--instructions-file",
            str(body_file),
            "--overwrite",
            "--json",
        ],
        env=env,
    )
    assert res_ow.exit_code == 0, res_ow.output
    updated = json.loads(res_ow.output)
    assert updated["created_at"] == created["created_at"]
    assert updated["name"] == "Postgres Reviewer v2"
    assert "EXPLAIN ANALYZE" in updated["instructions"]

    # expert-list (plain and --json)
    res_list = runner.invoke(aihead_app, ["cockpit", "expert-list"], env=env)
    assert res_list.exit_code == 0
    assert "postgres-reviewer" in res_list.output
    assert "Postgres Reviewer v2" in res_list.output

    # expert-show (plain and --json)
    res_show = runner.invoke(
        aihead_app, ["cockpit", "expert-show", "postgres-reviewer", "--json"], env=env
    )
    assert res_show.exit_code == 0
    shown = json.loads(res_show.output)
    assert shown["id"] == "postgres-reviewer"
    assert "EXPLAIN ANALYZE" in shown["instructions"]

    res_show_plain = runner.invoke(
        aihead_app, ["cockpit", "expert-show", "postgres-reviewer"], env=env
    )
    assert res_show_plain.exit_code == 0
    assert "EXPLAIN ANALYZE" in res_show_plain.output

    # Missing id exits non-zero
    res_missing = runner.invoke(aihead_app, ["cockpit", "expert-show", "nope"], env=env)
    assert res_missing.exit_code != 0


def test_cli_experts_http_mode_token_safety_and_overwrite(monkeypatch):
    runner = CliRunner()
    secret_token = "super-secret-cockpit-token-xyz"
    requests_seen: list[tuple[str, str, dict[str, str], bytes | None]] = []

    class _FakeResp:
        def __init__(self, status: int, data: dict) -> None:
            self.status = status
            self._raw = json.dumps(data).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=10.0):
        headers = {k.lower(): v for k, v in req.header_items()}
        requests_seen.append((req.get_method(), req.full_url, headers, req.data))
        assert timeout == 10.0
        # Token must be in X-Cockpit-Token header and NEVER in URL query
        assert headers.get("x-cockpit-token") == secret_token
        assert secret_token not in req.full_url

        if req.get_method() == "GET" and req.full_url.endswith("/api/experts"):
            return _FakeResp(
                200,
                {
                    "experts": [
                        {
                            "schema_version": 1,
                            "id": "remote-expert",
                            "name": "Remote Expert",
                            "description": "From host",
                            "harness": "agy",
                            "model": None,
                            "effort": "high",
                            "tags": ["remote"],
                            "created_at": "2026-12-26T20:00:00Z",
                            "updated_at": "2026-12-26T20:00:00Z",
                        }
                    ]
                },
            )
        if req.get_method() == "GET" and req.full_url.endswith("/api/experts/remote-expert"):
            return _FakeResp(
                200,
                {
                    "schema_version": 1,
                    "id": "remote-expert",
                    "name": "Remote Expert",
                    "description": "From host",
                    "harness": "agy",
                    "model": None,
                    "effort": "high",
                    "tags": ["remote"],
                    "created_at": "2026-12-26T20:00:00Z",
                    "updated_at": "2026-12-26T20:00:00Z",
                    "instructions": "# Remote\nHello.\n",
                },
            )
        if req.get_method() == "POST" and req.full_url.endswith("/api/experts"):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                hdrs=MagicMock(),
                fp=io.BytesIO(
                    json.dumps(
                        {"error": {"code": "conflict", "message": "Expert already exists"}}
                    ).encode("utf-8")
                ),
            )
        if req.get_method() == "PUT" and req.full_url.endswith("/api/experts/remote-expert"):
            sent = json.loads((req.data or b"{}").decode("utf-8"))
            assert "id" not in sent
            return _FakeResp(
                200,
                {
                    "schema_version": 1,
                    "id": "remote-expert",
                    **sent,
                    "created_at": "2026-12-26T20:00:00Z",
                    "updated_at": "2026-12-26T21:00:00Z",
                },
            )
        raise AssertionError(f"Unexpected HTTP call: {req.get_method()} {req.full_url}")

    monkeypatch.setattr(cockpit_cli.urllib.request, "urlopen", fake_urlopen)
    env = {
        "AIHEAD_COCKPIT_URL": "http://127.0.0.1:7420",
        "AIHEAD_COCKPIT_TOKEN": secret_token,
    }

    r_list = runner.invoke(aihead_app, ["cockpit", "expert-list", "--json"], env=env)
    assert r_list.exit_code == 0, r_list.output
    assert json.loads(r_list.output)["experts"][0]["id"] == "remote-expert"

    r_show = runner.invoke(
        aihead_app, ["cockpit", "expert-show", "remote-expert", "--json"], env=env
    )
    assert r_show.exit_code == 0, r_show.output
    assert json.loads(r_show.output)["instructions"] == "# Remote\nHello.\n"

    # expert-post with --overwrite falls back from 409 POST to PUT
    r_post = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "expert-post",
            "--id",
            "remote-expert",
            "--name",
            "Remote Expert",
            "--description",
            "Updated",
            "--harness",
            "agy",
            "--body",
            "# Updated\nBody",
            "--overwrite",
            "--json",
        ],
        env=env,
    )
    assert r_post.exit_code == 0, r_post.output
    assert json.loads(r_post.output)["id"] == "remote-expert"
    assert [m for m, _, _, _ in requests_seen] == ["GET", "GET", "POST", "PUT"]

    # Reject non-http(s) URL scheme
    r_bad_url = runner.invoke(
        aihead_app,
        ["cockpit", "expert-list"],
        env={"AIHEAD_COCKPIT_URL": "file:///etc/passwd", "AIHEAD_COCKPIT_TOKEN": secret_token},
    )
    assert r_bad_url.exit_code != 0
    assert secret_token not in r_bad_url.output

    # Token is scrubbed if an error message ever echoes it
    def failing_urlopen(req, timeout=10.0):
        raise urllib.error.URLError(f"failed talking to server with {secret_token}")

    monkeypatch.setattr(cockpit_cli.urllib.request, "urlopen", failing_urlopen)
    r_err = runner.invoke(aihead_app, ["cockpit", "expert-list"], env=env)
    assert r_err.exit_code != 0
    assert secret_token not in r_err.output
    assert "[REDACTED]" in r_err.output


def test_cli_experts_http_end_to_end_live_server(tmp_path):
    """Verify CLI HTTP transport against a real live CockpitServer."""
    token = "live-test-token-abcdef1234"
    ready = threading.Event()
    stop_evt = threading.Event()
    holder: dict[str, object] = {}

    def run_server() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def main() -> None:
            server = CockpitServer(
                CockpitConfig(
                    port=0,
                    token=token,
                    auth_dir=tmp_path / "auth",
                    experts_dir=tmp_path / "experts",
                ),
                bridge=_ExplodingBridge(),
                services=_ExplodingServices(),
            )
            await server.start()
            holder["port"] = server.port
            ready.set()
            try:
                while not stop_evt.is_set():
                    await asyncio.sleep(0.02)
            finally:
                await server.stop()

        loop.run_until_complete(main())
        loop.close()

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0)
    try:
        env = {
            "AIHEAD_COCKPIT_URL": f"http://127.0.0.1:{holder['port']}",
            "AIHEAD_COCKPIT_TOKEN": token,
        }
        runner = CliRunner()
        r_create = runner.invoke(
            aihead_app,
            [
                "cockpit",
                "expert-post",
                "--name",
                "Live Expert",
                "--harness",
                "claude",
                "--instructions",
                "# Live\nWorks over HTTP.",
                "--json",
            ],
            env=env,
        )
        assert r_create.exit_code == 0, r_create.output
        assert json.loads(r_create.output)["id"] == "live-expert"

        r_list = runner.invoke(aihead_app, ["cockpit", "expert-list", "--json"], env=env)
        assert r_list.exit_code == 0, r_list.output
        assert [e["id"] for e in json.loads(r_list.output)["experts"]] == ["live-expert"]

        r_show = runner.invoke(
            aihead_app, ["cockpit", "expert-show", "live-expert", "--json"], env=env
        )
        assert r_show.exit_code == 0, r_show.output
        assert json.loads(r_show.output)["instructions"] == "# Live\nWorks over HTTP.\n"
    finally:
        stop_evt.set()
        thread.join(timeout=5.0)
