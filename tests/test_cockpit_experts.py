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
    legacy_experts_dir,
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
    expected_shared = Path.home() / ".herdr-master" / "cockpit" / "experts"
    assert default_experts_dir(os_name="posix", environ={}) == expected_shared
    assert (
        default_experts_dir(os_name="nt", environ={"APPDATA": r"C:\Users\dev\AppData\Roaming"})
        == expected_shared
    )

    # Legacy per-client paths retained for non-destructive migration
    assert legacy_experts_dir(os_name="posix", environ={}) == (
        Path.home() / ".config" / "aihead-cockpit" / "experts"
    )
    assert legacy_experts_dir(
        os_name="nt", environ={"APPDATA": r"C:\Users\dev\AppData\Roaming"}
    ) == (Path(r"C:\Users\dev\AppData\Roaming") / "aihead-cockpit" / "experts")
    assert legacy_experts_dir(os_name="nt", environ={}) == (
        Path.home() / "AppData" / "Roaming" / "aihead-cockpit" / "experts"
    )

    override = tmp_path / "custom-experts"
    assert default_experts_dir(
        os_name="posix", environ={"AIHEAD_COCKPIT_EXPERTS_DIR": str(override)}
    ) == override


def test_expert_store_legacy_migration_non_destructive(tmp_path):
    legacy_dir = tmp_path / "legacy-experts"
    legacy_store = ExpertStore(legacy_dir)
    created = legacy_store.create_expert(
        {
            "id": "legacy-sql",
            "name": "Legacy SQL",
            "description": "From old config dir",
            "harness": "claude",
            "instructions": "# Role\nCheck queries.",
        }
    )
    if os.name != "nt":
        outside = tmp_path / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        (legacy_dir / "bad-link.md").symlink_to(outside)

    new_dir = tmp_path / "shared-experts"
    store = ExpertStore(new_dir, legacy_dir=legacy_dir)

    # dry_run import inspects legacy experts read-only without creating new_dir
    preview = store.import_experts(
        {"experts": [{"id": "legacy-sql", "name": "Dup", "instructions": "Body"}]},
        conflict="skip",
        dry_run=True,
    )
    assert preview["summary"]["skip"] == 1
    assert not new_dir.exists()

    # First normal read migrates non-destructively (skips symlinks, leaves legacy untouched)
    listed = store.list_experts()
    assert [e.id for e in listed] == ["legacy-sql"]
    assert listed[0] == created
    assert (new_dir / "legacy-sql.md").is_file()
    assert not (new_dir / "bad-link.md").exists()
    assert (legacy_dir / "legacy-sql.md").is_file()

    # Deleting migrated expert does not resurrect it from legacy on a new store instance
    assert store.delete_expert("legacy-sql") == "legacy-sql"
    store2 = ExpertStore(new_dir, legacy_dir=legacy_dir)
    assert store2.list_experts() == []
    assert (legacy_dir / "legacy-sql.md").is_file()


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


# ---------------------------------------------------------------------------
# Phase B: Optional model build_core_argv, 8-harness launch_expert,
# POST /api/experts/<id>/launch, Hermes remote query_file, token safety, & UI
# ---------------------------------------------------------------------------


def test_build_core_argv_optional_model_all_8_harnesses():
    from herdr_master.core.catalog import CORE_BYPASS_FLAGS, CatalogError, build_core_argv

    # Flag & positional harnesses without explicit model
    assert build_core_argv(
        "agy", None, "high", executable="/bin/agy", prompt_text="hello"
    ) == ["/bin/agy", "--effort", "high", "--prompt-interactive", "hello"]
    assert build_core_argv(
        "pi", "", "medium", executable="/bin/pi", prompt_text="hello"
    ) == ["/bin/pi", "--thinking", "medium", "--", "hello"]
    assert build_core_argv(
        "claude", None, "high", executable="/bin/claude", prompt_text="hello"
    ) == ["/bin/claude", "--", "think harder\n\nhello"]
    assert build_core_argv(
        "opencode", "", "low", executable="/bin/opencode", prompt_text="hello"
    ) == ["/bin/opencode", "--prompt", "think\n\nhello"]
    assert build_core_argv(
        "kilo", None, "max", executable="/bin/kilo", prompt_text="hello"
    ) == ["/bin/kilo", "--", "ultrathink\n\nhello"]
    assert build_core_argv(
        "hermes", None, "medium", executable="/bin/hermes", query_path="/tmp/q.md"
    ) == ["/bin/hermes", "chat", "--reasoning", "medium", "--query-file", "/tmp/q.md"]
    assert build_core_argv(
        "codex", None, None, executable="/bin/codex", prompt_text="hello"
    ) == ["/bin/codex", "--", "hello"]
    assert build_core_argv(
        "codex", None, "high", executable="/bin/codex", prompt_text="hello"
    ) == ["/bin/codex", "-c", "model_reasoning_effort=high", "--", "hello"]
    assert build_core_argv(
        "gemini", "", None, executable="/bin/gemini", prompt_text="hello"
    ) == ["/bin/gemini", "--prompt-interactive", "hello"]

    # Effort rejected on harnesses without effort_flag or prompt_effort
    # (codex now carries effort via -c model_reasoning_effort, so it accepts it)
    for no_effort in ("gemini",):
        with pytest.raises(CatalogError, match="no effort"):
            build_core_argv(
                no_effort, None, "high", executable=f"/bin/{no_effort}", prompt_text="hello"
            )

    # Never emit bypass flags even without model
    with pytest.raises(CatalogError, match="permission-bypass"):
        build_core_argv(
            "claude", None, None, executable="/bin/claude", prompt_text="hi", skip_permissions=True
        )
    for flag in CORE_BYPASS_FLAGS:
        with pytest.raises(CatalogError):
            build_core_argv("claude", flag, None, executable="/bin/claude", prompt_text="hi")


def test_build_expert_prompt_with_and_without_task():
    from herdr_master.cockpit.experts import build_expert_prompt

    exp = Expert(
        id="sql-auditor",
        name="SQL Auditor",
        instructions="# Role\nAudit PostgreSQL queries.\n",
        created_at="2026-12-26T20:00:00Z",
        updated_at="2026-12-26T20:00:00Z",
    )
    with_task = build_expert_prompt(exp, task="Check orders table index")
    assert "# Expert: SQL Auditor (sql-auditor)" in with_task
    assert "# Role\nAudit PostgreSQL queries." in with_task
    assert "---\nTask:\nCheck orders table index" in with_task

    without_task = build_expert_prompt(exp, task="   ")
    assert "# Expert: SQL Auditor (sql-auditor)" in without_task
    assert "Confirm you have loaded these Expert instructions" in without_task
    assert "Task:" not in without_task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "model", "effort", "check_delivery"),
    [
        ("agy", "gemini-3.8-flash-medium", "medium", "flag"),
        ("agy", None, "high", "flag"),
        ("pi", "xai/grok-4.7", "high", "positional_sep"),
        ("pi", None, "low", "positional_sep"),
        ("claude", "claude-sonnet-4-6", "high", "prompt_effort"),
        ("claude", None, "medium", "prompt_effort"),
        ("opencode", "openai/gpt-5", "low", "flag_prompt_effort"),
        ("opencode", None, "max", "flag_prompt_effort"),
        ("kilo", "kilo/kilo-auto/free", "max", "prompt_effort"),
        ("kilo", None, "low", "prompt_effort"),
        ("codex", "o3", None, "positional_sep"),
        ("codex", None, None, "positional_sep"),
        ("gemini", "gemini-2.5-pro", None, "flag"),
        ("gemini", None, None, "flag"),
        ("hermes", "openai/gpt-5", "medium", "query_file"),
        ("hermes", None, "high", "query_file"),
    ],
)
async def test_launch_expert_all_8_harnesses(
    tmp_path, monkeypatch, harness, model, effort, check_delivery
):
    from herdr_master.cockpit.services import CockpitServices
    from herdr_master.core.catalog import CORE_BYPASS_FLAGS

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    calls: list[dict] = []

    class FakeBridge:
        socket_path = tmp_path / "core.sock"
        is_remote = False

        async def run_terminal(self, **kwargs):
            calls.append(kwargs)
            return {"address": "t42a", "state": "live"}

    services = CockpitServices(project_root=tmp_path, bridge=FakeBridge())
    monkeypatch.setattr(
        services, "_resolve_host_harness_executable", lambda *_a, **_kw: _async_none()
    )

    exp = Expert(
        id="perf-reviewer",
        name="Perf Reviewer",
        instructions="# Role\nProfile hot paths.\n",
        harness=harness,
        model=model,
        effort=effort,
        created_at="2026-12-26T20:00:00Z",
        updated_at="2026-12-26T20:00:00Z",
    )
    res = await services.launch_expert(exp, task="Inspect query latency")
    assert res["address"] == "t42a"
    assert res["expert_id"] == "perf-reviewer"
    assert res["harness"] == harness
    assert res["model"] == model
    assert res["effort"] == effort
    assert len(calls) == 1

    argv = calls[0]["argv"]
    assert all(flag not in argv for flag in CORE_BYPASS_FLAGS)
    assert calls[0]["labels"] == {
        "aihead.role": "expert",
        "aihead.expert": "perf-reviewer",
        "aihead.harness": harness,
    }
    assert calls[0]["name"] == "perf-reviewer"

    effort_prefixes = ("think\n\n", "think hard\n\n", "think harder\n\n", "ultrathink\n\n")
    if check_delivery == "query_file":
        assert argv[1] == "chat"
        q_idx = argv.index("--query-file")
        qpath = Path(argv[q_idx + 1])
        assert qpath.is_file()
        content = qpath.read_text(encoding="utf-8")
        assert "# Expert: Perf Reviewer (perf-reviewer)" in content
        assert "Inspect query latency" in content
        qpath.unlink(missing_ok=True)
    elif check_delivery == "flag":
        assert "--prompt-interactive" in argv
        assert "Inspect query latency" in argv[-1]
    elif check_delivery == "positional_sep":
        assert "--" in argv
        assert "Inspect query latency" in argv[-1]
    elif check_delivery == "prompt_effort":
        assert "--" in argv
        prompt_arg = argv[-1]
        assert "Inspect query latency" in prompt_arg
        assert any(prompt_arg.startswith(p) for p in effort_prefixes)
    elif check_delivery == "flag_prompt_effort":
        assert "--prompt" in argv
        prompt_arg = argv[-1]
        assert "Inspect query latency" in prompt_arg
        assert any(prompt_arg.startswith(p) for p in effort_prefixes)


async def _async_none():
    return None


@pytest.mark.asyncio
async def test_launch_expert_hermes_remote_uses_write_remote_core_query_file(tmp_path, monkeypatch):
    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    written: list[dict] = []
    run_calls: list[dict] = []

    class RemoteBridge:
        socket_path = tmp_path / "core.sock"
        is_remote = True

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "linux", "arch": "x86_64", "home": "/home/remote-dev", "shell": "sh"}

        async def file_write(self, path, data, *, cwd=None, on=None):
            written.append({"path": path, "data": data, "on": on})
            return {"path": path}

        async def run_terminal(self, **kwargs):
            run_calls.append(kwargs)
            return {"address": "peer1/t9a", "state": "live"}

    services = CockpitServices(project_root=tmp_path, bridge=RemoteBridge())
    exp = Expert(
        id="hermes-expert",
        name="Hermes Expert",
        instructions="# Role\nRemote analysis.\n",
        harness="hermes",
        model="openai/gpt-5",
        effort="high",
        created_at="2026-12-26T20:00:00Z",
        updated_at="2026-12-26T20:00:00Z",
    )
    res = await services.launch_expert(
        exp, cwd="/srv/repo", name="remote-hermes", task="Check remote logs", on="gpu-box"
    )
    assert res["address"] == "peer1/t9a"
    assert len(written) == 1
    assert written[0]["on"] == "gpu-box"
    expected_prefix = (
        "/home/remote-dev/.local/state/herdr-master/core-queries/expert-hermes-expert-"
    )
    assert written[0]["path"].startswith(expected_prefix)
    decoded = written[0]["data"].decode("utf-8")
    assert "# Expert: Hermes Expert (hermes-expert)" in decoded
    assert "Check remote logs" in decoded
    assert run_calls[0]["on"] == "gpu-box"
    assert "--query-file" in run_calls[0]["argv"]
    assert written[0]["path"] in run_calls[0]["argv"]
    assert "--reasoning" in run_calls[0]["argv"]


@pytest.mark.asyncio
async def test_api_experts_launch_overrides_404_and_env_token_safety(tmp_path, monkeypatch):
    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    token = "launch-secret-token-123456"
    run_calls: list[dict] = []

    class StubBridge:
        def __init__(self, *, is_remote: bool = False):
            self.socket_path = tmp_path / "core.sock"
            self.is_remote = is_remote

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "linux", "arch": "x86_64", "home": "/home/remote", "shell": "sh"}

        async def file_write(self, path, data, *, cwd=None, on=None):
            return {"path": path}

        async def run_terminal(self, **kwargs):
            run_calls.append(kwargs)
            return {"address": "t88x", "state": "live"}

    bridge = StubBridge(is_remote=False)
    services = CockpitServices(project_root=tmp_path, bridge=bridge)
    monkeypatch.setattr(
        services, "_resolve_host_harness_executable", lambda *_a, **_kw: _async_none()
    )

    server = CockpitServer(
        CockpitConfig(
            port=0,
            token=token,
            project_root=tmp_path,
            auth_dir=tmp_path / "auth",
            experts_dir=tmp_path / "experts",
        ),
        bridge=bridge,
        services=services,
    )
    await server.start()
    try:
        # 1. Auth required
        status_unauth, _, _ = await _json_http(
            server, "/api/experts/missing/launch", method="POST", body={}, auth=False
        )
        assert status_unauth == 401

        # 2. 404 for missing expert
        status_404, _, err_404 = await _json_http(
            server, "/api/experts/does-not-exist/launch", method="POST", body={}
        )
        assert status_404 == 404
        assert err_404["error"]["code"] == "not_found"

        # 3. Create expert with proposed defaults
        st_c, _, created = await _json_http(
            server,
            "/api/experts",
            method="POST",
            body={
                "id": "db-reviewer",
                "name": "DB Reviewer",
                "harness": "claude",
                "model": "claude-sonnet-4-6",
                "effort": "high",
                "instructions": "# DB\nReview migrations.\n",
            },
        )
        assert st_c == 201 and created["id"] == "db-reviewer"

        # 4. Local launch: overrides + loopback AIHEAD_COCKPIT_URL in env only
        st_l, _, launched = await _json_http(
            server,
            "/api/experts/db-reviewer/launch",
            method="POST",
            body={
                "harness": "pi",
                "model": "xai/grok-4.7",
                "effort": "medium",
                "name": "db-custom",
                "task": "Review 0042.sql",
            },
        )
        assert st_l == 201
        assert launched["address"] == "t88x"
        assert launched["expert_id"] == "db-reviewer"
        assert launched["harness"] == "pi"
        assert launched["model"] == "xai/grok-4.7"
        assert launched["effort"] == "medium"
        assert launched["name"] == "db-custom"
        local_call = run_calls[-1]
        assert local_call["env"]["AIHEAD_COCKPIT_URL"] == f"http://127.0.0.1:{server.port}"
        assert local_call["env"]["AIHEAD_COCKPIT_TOKEN"] == token
        assert all(token not in arg for arg in local_call["argv"])
        assert all(token not in str(v) for v in local_call["labels"].values())

        # 5. Explicit empty model/effort clears saved defaults (switching to codex works cleanly!)
        st_clear, _, cleared = await _json_http(
            server,
            "/api/experts/db-reviewer/launch",
            method="POST",
            body={"harness": "codex", "model": "", "effort": ""},
        )
        assert st_clear == 201
        assert cleared["harness"] == "codex"
        assert cleared["model"] is None
        assert cleared["effort"] is None
        assert "--model" not in run_calls[-1]["argv"]

        # 6. Remote peer (?on=devbox) with loopback bind MUST NOT pass 127.0.0.1 URL or token
        st_rem, _, _ = await _json_http(
            server,
            "/api/experts/db-reviewer/launch?on=devbox",
            method="POST",
            body={"cwd": "/srv/app"},
        )
        assert st_rem == 201
        remote_call = run_calls[-1]
        assert remote_call["on"] == "devbox"
        assert "env" not in remote_call

        # 7. Unknown field rejected with 400
        st_bad, _, _ = await _json_http(
            server,
            "/api/experts/db-reviewer/launch",
            method="POST",
            body={"skip_permissions": True},
        )
        assert st_bad == 400
    finally:
        await server.stop()

    # 8. Remote target with non-loopback public_origin propagates safe origin in env
    pub_calls: list[dict] = []
    remote_bridge = StubBridge(is_remote=True)
    remote_bridge.run_terminal = lambda **kw: _record_and_return(pub_calls, kw)
    remote_services = CockpitServices(project_root=tmp_path, bridge=remote_bridge)
    server_pub = CockpitServer(
        CockpitConfig(
            port=0,
            token=token,
            project_root=tmp_path,
            auth_dir=tmp_path / "auth2",
            experts_dir=tmp_path / "experts",
            public_origin="https://cockpit.internal:7420",
        ),
        bridge=remote_bridge,
        services=remote_services,
    )
    await server_pub.start()
    try:
        st_pub, _, _ = await _json_http(
            server_pub,
            "/api/experts/db-reviewer/launch?on=devbox",
            method="POST",
            body={"cwd": "/srv/app"},
        )
        assert st_pub == 201
        assert pub_calls[-1]["env"] == {
            "AIHEAD_COCKPIT_URL": "https://cockpit.internal:7420",
            "AIHEAD_COCKPIT_TOKEN": token,
            "X-Cockpit-Token": token,
        }
    finally:
        await server_pub.stop()


async def _record_and_return(bucket: list[dict], kw: dict) -> dict:
    bucket.append(kw)
    return {"address": "remote/t1", "state": "live"}


@pytest.mark.asyncio
async def test_cockpit_ui_experts_markup_and_js_behavior(tmp_path):
    import shutil
    import subprocess

    server = CockpitServer(
        CockpitConfig(
            port=0,
            token="ui-secret-token-123456",
            project_root=tmp_path,
            auth_dir=tmp_path / "auth",
            experts_dir=tmp_path / "experts",
        ),
        bridge=_ExplodingBridge(),
        services=_ExplodingServices(),
    )
    await server.start()
    try:
        st, _, html_bytes = await _raw_http(server, "/")
        assert st == 200
        for marker in (
            b"pwa.js?v=29",
            b"styles.css?v=29",
            b"app.js?v=29",
            b'<option value="expert">Expert</option>',
            b'id="spawn-expert-section"',
            b'id="spawn-expert-select"',
            b'id="spawn-expert-preview"',
            b'id="spawn-expert-task"',
            b'id="tab-experts"',
            b'id="view-experts"',
            b'id="experts-search"',
            b'id="experts-list"',
            b'id="experts-form"',
            b'id="experts-export-all"',
            b'id="experts-import-dialog"',
            b'id="experts-import-preview-btn"',
            b'id="experts-import-commit-btn"',
        ):
            assert marker in html_bytes, f"Missing UI marker: {marker!r}"
    finally:
        await server.stop()

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for JS behavior tests")

    static_dir = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static"
    app_src = (static_dir / "app.js").read_text(encoding="utf-8")
    settings_js = static_dir / "settings.js"

    # Extract decorateApiRequest, launcher expert functions, and resolveInitialRoute
    decorate_js = app_src[
        app_src.index("const apiTimeoutMs") : app_src.index("async function api(")
    ]
    launcher_js = (
        app_src[
            app_src.index("function launcherSessionName(prefix, cwd) {") : app_src.index(
                "async function openLauncher("
            )
        ]
        + "\n"
        + app_src[
            app_src.index("function selectedLauncherExpert(form) {") : app_src.index(
                "$('#spawn-form').elements.harness.onchange="
            )
        ]
        + "\n"
        + app_src[app_src.index("$('#spawn-form').onsubmit=async e=>{") :].split("\n};", 1)[0]
        + "\n};\n"
    )
    route_js = app_src[
        app_src.index("function resolveInitialRoute(") : app_src.index("function setupViews()")
    ]

    script = f"""
import assert from 'node:assert/strict';
import {{createSettingsController}} from {json.dumps(settings_js.as_uri())};

// 1. settings.js switchTab('experts') delegates via onOpenExperts
let expertsOpened = 0;
const sCtrl = createSettingsController({{
  api: async () => ({{}}),
  notice: () => {{}},
  onOpenExperts: () => {{ expertsOpened += 1; }},
}});
sCtrl.switchTab('experts');
assert.equal(expertsOpened, 1);

// 2. decorateApiRequest & resolveInitialRoute
const state = {{
  conn: 'ssh-dev',
  machine: 'gpu1',
  skills: [],
  experts: [
    {{
      id: 'pg-perf',
      name: 'PG Perf',
      description: 'SQL tuning',
      harness: 'claude',
      model: 'claude-sonnet-4-6',
      effort: 'high',
      tags: ['db'],
    }},
  ],
  models: {{
    claude: ['claude-sonnet-4-6'],
    codex: ['o3'],
    kilo: ['kilo/free'],
  }},
  aihead: {{binding: {{kind: 'pi'}}}},
  harnesses: {{
    claude: {{effort_flag: null, prompt_effort: true}},
    opencode: {{effort_flag: null, prompt_effort: true}},
    kilo: {{effort_flag: null, prompt_effort: true}},
    pi: {{effort_flag: '--thinking', prompt_effort: false}},
    codex: {{effort_flag: null, prompt_effort: false}},
    gemini: {{effort_flag: null, prompt_effort: false}},
  }},
}};
{decorate_js}

// All /api/experts*, /api/inbox*, /api/plans*, /api/agent-chat routes attach conn and on
assert.equal(decorateApiRequest('/api/experts', 'GET').url, '/api/experts?conn=ssh-dev&on=gpu1');
assert.equal(
  decorateApiRequest('/api/experts/pg-perf', 'GET').url,
  '/api/experts/pg-perf?conn=ssh-dev&on=gpu1',
);
assert.equal(
  decorateApiRequest('/api/experts/export?format=json', 'GET').url,
  '/api/experts/export?format=json&conn=ssh-dev&on=gpu1',
);
assert.equal(
  decorateApiRequest('/api/experts/pg-perf', 'PUT', {{name: 'Updated'}}).url,
  '/api/experts/pg-perf?conn=ssh-dev&on=gpu1',
);
assert.equal(
  decorateApiRequest('/api/experts/pg-perf', 'DELETE').url,
  '/api/experts/pg-perf?conn=ssh-dev&on=gpu1',
);
const createExpReq = decorateApiRequest('/api/experts', 'POST', {{name: 'New'}});
assert.equal(createExpReq.body.on, 'gpu1');
const importExpReq = decorateApiRequest('/api/experts/import', 'POST', {{experts: []}});
assert.equal(importExpReq.body.on, 'gpu1');
const launchReq = decorateApiRequest('/api/experts/pg-perf/launch', 'POST', {{task: 'Audit'}});
assert.equal(launchReq.url, '/api/experts/pg-perf/launch?conn=ssh-dev&on=gpu1');
assert.equal(launchReq.body.on, 'gpu1');
assert.equal(decorateApiRequest('/api/inbox', 'GET').url, '/api/inbox?conn=ssh-dev&on=gpu1');
assert.equal(
  decorateApiRequest('/api/inbox/i1/reply', 'POST', {{text: 'ok'}}).body.on,
  'gpu1',
);
assert.equal(
  decorateApiRequest('/api/inbox/i1', 'DELETE').url,
  '/api/inbox/i1?conn=ssh-dev&on=gpu1',
);
assert.equal(decorateApiRequest('/api/plans', 'GET').url, '/api/plans?conn=ssh-dev&on=gpu1');
assert.equal(
  decorateApiRequest('/api/plans/drop:p1', 'GET').url,
  '/api/plans/drop:p1?conn=ssh-dev&on=gpu1',
);
assert.equal(
  decorateApiRequest('/api/plans/drop:p1/decide', 'POST', {{decision: 'approve'}}).body.on,
  'gpu1',
);
assert.equal(
  decorateApiRequest('/api/plans/drop:p1', 'DELETE').url,
  '/api/plans/drop:p1?conn=ssh-dev&on=gpu1',
);
assert.equal(
  decorateApiRequest('/api/agent-chat?refresh=true', 'GET').url,
  '/api/agent-chat?refresh=true&conn=ssh-dev&on=gpu1',
);

const SYSTEM_TABS = ['harnesses', 'catalog', 'voice', 'devices', 'diagnostics'];
const LEGACY_SYSTEM_ROUTES = new Set(['system']);
const SETTINGS_SUBROUTES = new Set(['aihead', 'workflows', 'models', 'voice']);
const location = {{pathname: '/', hash: ''}};
{route_js}
assert.deepEqual(resolveInitialRoute('/', '#/experts'), {{view: 'experts'}});
assert.deepEqual(resolveInitialRoute('/', '#/settings/experts'), {{view: 'experts'}});
assert.deepEqual(resolveInitialRoute('/', '#/settings?tab=experts'), {{view: 'experts'}});

// 3. New -> Expert pre-fill, prompt_effort enablement, and launch payload
const dom = {{}};
const $ = k => dom[k] ??= {{}};
const makeSelect = () => ({{
  value: '', disabled: false, options: [],
  replaceChildren(...opts) {{ this.options = opts; }},
  add(opt) {{ this.options.push(opt); }},
}});
class Option {{
  constructor(label, value) {{
    this.label = label;
    this.textContent = label;
    this.value = value;
  }}
}}
const form = $('#spawn-form');
form.elements = {{
  terminal_type: {{value: 'expert', disabled: false}},
  expert: {{value: 'pg-perf', disabled: false}},
  skill: {{value: '', disabled: false}},
  cwd: {{value: '/srv/repo', disabled: false}},
  name: {{value: '', disabled: false}},
  harness: makeSelect(),
  model_select: makeSelect(),
  model_custom: {{value: '', disabled: false}},
  effort: {{value: '', disabled: false}},
  intent: {{value: '', disabled: false, required: false}},
  expert_task: {{value: 'Analyze slow JOIN', disabled: false}},
  automode: {{checked: false}},
  use_merge_requests: {{checked: true}},
  allow_standalone: {{checked: true}},
  argv: {{value: ''}},
  keep: {{checked: false}},
}};
$('#spawn-submit').disabled = false;
$('#spawn-submit').textContent = 'Launch';
$('#spawn-dialog').close = () => {{}};
const pathBasename = p => String(p || '').split('/').filter(Boolean).pop() || '';
const setSpawnError = msg => {{ if (msg) throw new Error(msg); }};
const suggestSessionName = () => {{
  form.elements.name.value = launcherSessionName(
    form.elements.expert.value,
    form.elements.cwd.value,
  );
}};
const notice = () => {{}};
const refreshFleet = async () => {{}};
const openTerminal = () => {{}};
const apiCalls = [];
const api = async (url, method, data) => {{
  apiCalls.push({{url, method, data}});
  return {{address: 't55e', state: 'live'}};
}};
{launcher_js}

// Selecting Expert pre-fills defaults & enables effort for prompt_effort harness
updateLauncher();
assert.equal(form.elements.harness.value, 'claude');
assert.equal(form.elements.model_select.value, 'claude-sonnet-4-6');
assert.equal(form.elements.effort.value, 'high');
assert.equal(form.elements.effort.disabled, false);
assert.equal($('#spawn-effort-hint').hidden, true);
assert.equal(form.elements.name.value, 'pg-perf-repo');

// Switching harness to kilo (prompt_effort=true) keeps effort enabled
form.elements.harness.value = 'kilo';
updateLauncherEffort(form, '');
assert.equal(form.elements.effort.disabled, false);

// Switching harness to codex (neither effort_flag nor prompt_effort) disables & clears effort
form.elements.harness.value = 'codex';
updateLauncherEffort(form, '');
assert.equal(form.elements.effort.disabled, true);
assert.equal(form.elements.effort.value, '');
assert.equal($('#spawn-effort-hint').hidden, false);

// Submitting after editing harness to codex & clearing model sends explicit model:'' & effort:''
form.elements.model_select.value = '';
await form.onsubmit({{preventDefault() {{}}, currentTarget: form}});
assert.equal(apiCalls.length, 1);
assert.equal(apiCalls[0].url, '/api/experts/pg-perf/launch');
assert.equal(apiCalls[0].method, 'POST');
assert.deepEqual(apiCalls[0].data, {{
  cwd: '/srv/repo',
  name: 'pg-perf-repo',
  harness: 'codex',
  model: '',
  effort: '',
  task: 'Analyze slow JOIN',
}});
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# Host-shared remote Experts via hc (POSIX & Windows CoreBridge)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_experts_crud_export_import_posix_and_symlink_safety(tmp_path, monkeypatch):
    import base64

    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    secret = tmp_path / "outside-secret.md"
    secret.write_text("TOP SECRET", encoding="utf-8")

    class RemotePosixBridge:
        is_remote = True

        def __init__(self) -> None:
            self.reads: list[str] = []
            self.writes: list[str] = []

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "linux", "arch": "x86_64", "home": str(remote_home), "shell": "sh"}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            self.reads.append(path)
            p = Path(path)
            if not p.is_file():
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": p.read_text(encoding="utf-8")}

        async def file_write(self, path, data, *, cwd=None, on=None):
            self.writes.append(path)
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

    bridge = RemotePosixBridge()
    local_root = tmp_path / "local_client"
    local_root.mkdir()
    service = CockpitServices(project_root=local_root, bridge=bridge)
    remote_experts_dir = remote_home / ".herdr-master" / "cockpit" / "experts"

    # Empty remote dir returns []
    assert await service.list_experts() == []
    assert not remote_experts_dir.exists()

    # Create writes <remote_home>/.herdr-master/cockpit/experts/<slug>.md
    created = await service.create_expert(
        {
            "name": "Postgres Perf",
            "description": "Audits indexes",
            "harness": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "high",
            "tags": ["database", "perf"],
            "instructions": "# Role\nInspect EXPLAIN plans.",
        }
    )
    assert created.id == "postgres-perf"
    expected_file = remote_experts_dir / "postgres-perf.md"
    assert expected_file.is_file()
    assert str(expected_file) in bridge.writes

    # Duplicate create -> 409
    with pytest.raises(CockpitError) as dup_exc:
        await service.create_expert({"id": "postgres-perf", "name": "Dup", "instructions": "Body"})
    assert dup_exc.value.status_code == 409

    # Get & list with search/tag filters
    fetched = await service.get_expert("postgres-perf")
    assert fetched == created
    assert [e.id for e in await service.list_experts(q="indexes", tag="database")] == [
        "postgres-perf"
    ]

    # Symlink safety on Unix: list ignores symlink, direct get/update/delete reject with 400
    if os.name != "nt":
        (remote_experts_dir / "evil.md").symlink_to(secret)
        assert [e.id for e in await service.list_experts()] == ["postgres-perf"]
        for coro in (
            service.get_expert("evil"),
            service.update_expert("evil", {"description": "Hacked"}),
            service.delete_expert("evil"),
        ):
            with pytest.raises(CockpitError) as sym_exc:
                await coro
            assert sym_exc.value.status_code == 400
            assert sym_exc.value.code == "unsafe_path"
        assert secret.is_file()

    # Update preserves created_at and writes updated content remotely
    updated = await service.update_expert(
        "postgres-perf", {"description": "Deep SQL audits", "effort": "max"}
    )
    assert updated.created_at == created.created_at
    assert updated.description == "Deep SQL audits"
    assert updated.effort == "max"
    assert (await service.get_expert("postgres-perf")).description == "Deep SQL audits"

    # Export (.md & .json)
    md_name, md_ct, md_bytes = await service.export_experts(ids=["postgres-perf"], fmt="md")
    assert md_name == "postgres-perf.md"
    assert md_ct == "text/markdown; charset=utf-8"
    assert b"Deep SQL audits" in md_bytes

    json_name, json_ct, json_bytes = await service.export_experts(fmt="json")
    assert json_name == "aihead-experts.json"
    assert json_ct == "application/json"
    bundle = json.loads(json_bytes.decode("utf-8"))
    assert [e["id"] for e in bundle["experts"]] == ["postgres-perf"]

    # Import dry_run makes zero writes; rename creates -2 remotely; overwrite preserves created_at
    writes_before = len(bridge.writes)
    dry = await service.import_experts(bundle, conflict="rename", dry_run=True)
    assert dry["dry_run"] is True
    assert dry["items"][0]["resolved_id"] == "postgres-perf-2"
    assert len(bridge.writes) == writes_before

    renamed = await service.import_experts(bundle, conflict="rename", dry_run=False)
    assert renamed["summary"]["rename"] == 1
    assert (remote_experts_dir / "postgres-perf-2.md").is_file()

    mod_bundle = {
        "schema_version": 1,
        "experts": [
            {**bundle["experts"][0], "description": "Overwritten remotely"},
        ],
    }
    overwritten = await service.import_experts(mod_bundle, conflict="overwrite", dry_run=False)
    assert overwritten["summary"]["overwrite"] == 1
    after_ow = await service.get_expert("postgres-perf")
    assert after_ow.description == "Overwritten remotely"
    assert after_ow.created_at == created.created_at

    # Delete removes remote file; second delete -> 404
    assert await service.delete_expert("postgres-perf-2") == "postgres-perf-2"
    assert not (remote_experts_dir / "postgres-perf-2.md").exists()
    with pytest.raises(CockpitError) as del_missing:
        await service.delete_expert("postgres-perf-2")
    assert del_missing.value.status_code == 404


@pytest.mark.asyncio
async def test_remote_experts_windows_paths_and_powershell(tmp_path, monkeypatch):
    import base64

    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    win_home = r"C:\Users\alice"
    win_experts_dir = r"C:\Users\alice\.herdr-master\cockpit\experts"
    files: dict[str, str] = {}
    exec_calls: list[tuple[list[str], dict | None]] = []

    class RemoteWindowsBridge:
        is_remote = True

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "windows", "arch": "x86_64", "home": win_home, "shell": "powershell"}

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
            exec_calls.append((list(argv or []), env))
            script = (argv or [""])[-1]
            if "Remove-Item" in script:
                target = f"{env['AIHEAD_DROPBOX_DIR']}\\{env['AIHEAD_DROPBOX_NAME']}"
                if target in files:
                    del files[target]
                    return {"code": 0, "stdout": "", "stderr": "", "timed_out": False}
                return {"code": 4, "stdout": "", "stderr": "", "timed_out": False}
            if "ConvertTo-Json" in script:
                prefix = f"{env['AIHEAD_DROPBOX_DIR']}\\"
                items = [
                    {"name": k[len(prefix) :], "mtime_ms": 9000, "size": len(v)}
                    for k, v in sorted(files.items())
                    if k.startswith(prefix)
                ]
                raw = json.dumps(items).encode("utf-8")
                return {
                    "code": 0,
                    "stdout": base64.b64encode(raw).decode("ascii"),
                    "stderr": "",
                    "timed_out": False,
                }
            target = f"{env['AIHEAD_DROPBOX_DIR']}\\{env['AIHEAD_DROPBOX_NAME']}"
            if target in files:
                raw = f"9000 {len(files[target])}".encode("utf-8")
                return {
                    "code": 0,
                    "stdout": base64.b64encode(raw).decode("ascii"),
                    "stderr": "",
                    "timed_out": False,
                }
            return {"code": 4, "stdout": "", "stderr": "", "timed_out": False}

    service = CockpitServices(project_root=tmp_path, bridge=RemoteWindowsBridge())

    created = await service.create_expert(
        {
            "id": "win-auditor",
            "name": "Win Auditor",
            "harness": "pi",
            "instructions": "# Role\nAudit Windows services.",
        }
    )
    expected_win_path = rf"{win_experts_dir}\win-auditor.md"
    assert expected_win_path in files
    assert (await service.get_expert("win-auditor")) == created
    assert [e.id for e in await service.list_experts()] == ["win-auditor"]
    assert any(argv and argv[0] == "powershell.exe" for argv, _ in exec_calls)
    assert await service.delete_expert("win-auditor") == "win-auditor"
    assert expected_win_path not in files


@pytest.mark.asyncio
async def test_remote_experts_peer_on_routing_on_local_connection(tmp_path, monkeypatch):
    import asyncio
    import base64

    from herdr_master.cockpit.services import CockpitServices

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    hp_home = tmp_path / "hp_home"
    hp_home.mkdir()
    local_experts = tmp_path / "local_experts"
    peer_calls: list[tuple[str, str | None]] = []

    class LocalBridgeWithPeer:
        is_remote = False

        async def probe_host_profile(self, *, on=None, refresh=False):
            peer_calls.append(("probe", on))
            return {"os": "linux", "arch": "x86_64", "home": str(hp_home), "shell": "sh"}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            peer_calls.append(("read", on))
            p = Path(path)
            if not p.is_file():
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": p.read_text(encoding="utf-8")}

        async def file_write(self, path, data, *, cwd=None, on=None):
            peer_calls.append(("write", on))
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            p.write_bytes(raw)
            return {"path": path, "bytes": len(raw)}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            peer_calls.append(("exec", on))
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

    service = CockpitServices(
        project_root=tmp_path,
        bridge=LocalBridgeWithPeer(),
        experts_dir=local_experts,
    )

    # Local mode (on=None) still writes to local ExpertStore without calling bridge
    await service.create_expert(
        {"id": "local-exp", "name": "Local Exp", "instructions": "# Local\nHi."}
    )
    assert peer_calls == []
    assert (local_experts / "local-exp.md").is_file()

    # Peer mode (on="hp") routes CRUD/export/import through bridge with on="hp"
    await service.create_expert(
        {"id": "hp-exp", "name": "HP Exp", "instructions": "# HP\nPeer."},
        on="hp",
    )
    assert [e.id for e in await service.list_experts(on="hp")] == ["hp-exp"]
    assert [e.id for e in await service.list_experts()] == ["local-exp"]
    await service.update_expert("hp-exp", {"description": "Peer updated"}, on="hp")
    assert (await service.get_expert("hp-exp", on="hp")).description == "Peer updated"
    _, _, exported = await service.export_experts(ids=["hp-exp"], fmt="md", on="hp")
    imported = await service.import_experts(
        exported.decode("utf-8"), conflict="rename", dry_run=False, on="hp"
    )
    assert imported["summary"]["rename"] == 1
    assert await service.delete_expert("hp-exp-2", on="hp") == "hp-exp-2"
    assert peer_calls and all(on_val == "hp" for _, on_val in peer_calls)

