import json

import pytest

from herdr_master.cockpit import server as server_module
from test_cockpit_server import request, server  # noqa: F401


def _parse(raw: bytes) -> tuple[int, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].split()[1])
    return status, body


@pytest.mark.asyncio
async def test_api_docs_list_and_read(server):
    status, body = _parse(
        await request(
            server,
            "/api/docs",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status == 200
    payload = json.loads(body)
    docs = payload["docs"]
    filenames = {d["filename"] for d in docs}
    assert "centralized-skills.md" in filenames
    assert "cockpit-guide.md" in filenames
    assert "README.md" in filenames

    skills_entry = next(d for d in docs if d["filename"] == "centralized-skills.md")
    assert skills_entry["name"] == "centralized-skills"
    assert skills_entry["title"] == "Centralized Skills"

    status, body = _parse(
        await request(
            server,
            "/api/docs/centralized-skills.md",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status == 200
    doc = json.loads(body)
    assert doc["name"] == "centralized-skills"
    assert doc["title"] == "Centralized Skills"
    assert "Experts vs. Skills" in doc["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_name",
    [
        "../README.md",
        "..%2FREADME.md",
        "foo%5Cbar.md",
        "notes.txt",
        "README",
        "..hidden.md",
    ],
)
async def test_api_docs_rejects_traversal_and_non_md(server, bad_name):
    status, _body = _parse(
        await request(
            server,
            f"/api/docs/{bad_name}",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status in (400, 404)


@pytest.mark.asyncio
async def test_api_docs_missing_file_returns_404(server):
    status, _body = _parse(
        await request(
            server,
            "/api/docs/does-not-exist.md",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status == 404


@pytest.mark.asyncio
async def test_api_docs_blocks_symlink_escape(server, tmp_path, monkeypatch):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("# Secret\nshould not be readable\n", encoding="utf-8")
    link = docs_dir / "escape.md"
    link.symlink_to(outside)
    monkeypatch.setattr(server_module, "_DOCS_DIR", docs_dir)

    status, body = _parse(
        await request(
            server,
            "/api/docs",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status == 200
    assert json.loads(body)["docs"] == []

    status, _body = _parse(
        await request(
            server,
            "/api/docs/escape.md",
            headers={"Authorization": f"Bearer {server.config.token}"},
        )
    )
    assert status == 400


def test_resolve_docs_dir_fallback(tmp_path):
    missing_repo = tmp_path / "missing_docs"
    bundled = tmp_path / "_docs"
    bundled.mkdir()
    assert server_module._resolve_docs_dir(missing_repo, bundled) == bundled

    existing_repo = tmp_path / "docs"
    existing_repo.mkdir()
    assert server_module._resolve_docs_dir(existing_repo, bundled) == existing_repo
