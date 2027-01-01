"""Focused tests for lightweight git checkpoint, diff, and rollback helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from herdr_master.cockpit.git_checkpoints import (
    CHECKPOINT_PREFIX,
    GitCheckpointError,
    create_checkpoint,
    get_diff,
    list_checkpoints,
    rollback_to_checkpoint,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


@pytest.fixture()
def temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "hello.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_create_checkpoint_clean_and_list(temp_repo: Path) -> None:
    cp = create_checkpoint(temp_repo, label="clean state")
    assert cp["ref"].startswith(CHECKPOINT_PREFIX)
    assert cp["dirty"] is False
    assert cp["sha"] == _git(temp_repo, "rev-parse", "HEAD")

    listed = list_checkpoints(temp_repo)
    assert len(listed) == 1
    assert listed[0]["ref"] == cp["ref"]
    assert listed[0]["sha"] == cp["sha"]


def test_create_checkpoint_dirty_diff_and_rollback(temp_repo: Path) -> None:
    branch_before = _git(temp_repo, "rev-parse", "HEAD")

    (temp_repo / "hello.txt").write_text("v2\n", encoding="utf-8")
    cp = create_checkpoint(temp_repo, label="dirty-v2")
    assert cp["ref"].startswith(CHECKPOINT_PREFIX)
    assert cp["dirty"] is True
    # Active branch HEAD must not be modified.
    assert _git(temp_repo, "rev-parse", "HEAD") == branch_before

    diff = get_diff(temp_repo)
    assert diff["truncated"] is False
    assert diff["files"] == [{"status": "M", "path": "hello.txt"}]
    assert "-v1" in diff["diff"]
    assert "+v2" in diff["diff"]

    # Overwrite with v3, then roll back to dirty-v2 checkpoint.
    (temp_repo / "hello.txt").write_text("v3\n", encoding="utf-8")
    res = rollback_to_checkpoint(temp_repo, cp["ref"])
    assert res["restored"] is True
    assert (temp_repo / "hello.txt").read_text(encoding="utf-8") == "v2\n"
    assert _git(temp_repo, "rev-parse", "HEAD") == branch_before


def test_diff_truncates_large_output(temp_repo: Path) -> None:
    (temp_repo / "hello.txt").write_text("x" * 2000 + "\n", encoding="utf-8")
    diff = get_diff(temp_repo, max_bytes=200)
    assert diff["truncated"] is True
    assert len(diff["diff"].encode("utf-8")) <= 200


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "HEAD",
        "refs/heads/main",
        "refs/aihead/checkpoints/",
        "refs/aihead/checkpoints/../heads/main",
        "refs/aihead/checkpoints/foo bar",
    ],
)
def test_rollback_rejects_invalid_ref(temp_repo: Path, bad_ref: str) -> None:
    with pytest.raises(GitCheckpointError):
        rollback_to_checkpoint(temp_repo, bad_ref)


def test_rejects_non_git_directory(tmp_path: Path) -> None:
    with pytest.raises(GitCheckpointError):
        create_checkpoint(tmp_path)
    with pytest.raises(GitCheckpointError):
        list_checkpoints(tmp_path)
    with pytest.raises(GitCheckpointError):
        get_diff(tmp_path)


@pytest.mark.asyncio
async def test_api_git_allows_live_terminal_cwd_dict_and_rejects_outside(
    temp_repo: Path, tmp_path: Path
) -> None:
    from herdr_master.cockpit.server import CockpitConfig, CockpitServer, HTTPError

    project_root = tmp_path / "project"
    project_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    class _FakeBridge:
        async def list_terminals(self):
            return {"terminals": [{"address": "t1", "cwd": str(temp_repo)}]}

    class _FakeServices:
        def __init__(self, root: Path):
            self.project_root = root
            self.effect_queue = None

    server = CockpitServer(
        CockpitConfig(project_root=project_root, auth_dir=tmp_path / "auth"),
        bridge=_FakeBridge(),
        services=_FakeServices(project_root),
    )

    # Live terminal worktree CWD is allowed (list_terminals returns {"terminals": [...]}).
    res, status = await server._dispatch("GET", "/api/git/checkpoints", {"cwd": [str(temp_repo)]}, {})
    assert status == 200
    assert res == {"checkpoints": []}

    # Directory outside allowed roots and live terminals is rejected with 403.
    with pytest.raises(HTTPError) as exc:
        await server._dispatch("GET", "/api/git/checkpoints", {"cwd": [str(outside)]}, {})
    assert exc.value.status_code == 403
