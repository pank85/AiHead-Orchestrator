"""Tests for third-party skills store, service helpers, and SkillDiscovery integration."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from herdr_master.cockpit import skills_store
from herdr_master.cockpit.mcp import SkillDiscovery
from herdr_master.cockpit.services import CockpitError, CockpitServices


def _make_service(tmp_path: Path) -> CockpitServices:
    project_root = tmp_path / "project"
    project_root.mkdir(parents=True, exist_ok=True)
    dropbox_dir = tmp_path / "state"
    bridge = MagicMock()
    return CockpitServices(
        project_root=project_root,
        bridge=bridge,
        dropbox_dir=dropbox_dir,
        auth_dir=tmp_path / "auth",
    )


def test_inline_crud_and_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    content = "---\nname: my-skill\ndescription: A test skill\n---\n\n# My Skill\nBody."
    created = skills_store.install_inline(
        state_dir,
        name="my-skill",
        content=content,
        tags=["utils", "utils", " demo "],
    )
    assert created["name"] == "my-skill"
    assert created["source"] == "third_party"
    assert created["origin"] == "inline"
    assert created["enabled"] is True
    assert created["description"] == "A test skill"
    assert created["tags"] == ["utils", "demo"]

    reg = skills_store.registry_path(state_dir)
    assert reg.is_file()
    mode = stat.S_IMODE(reg.stat().st_mode)
    assert mode == 0o600

    items = skills_store.list_installed(state_dir)
    assert [i["name"] for i in items] == ["my-skill"]

    detail = skills_store.get_installed(state_dir, "my-skill")
    assert "Body." in detail["body"]
    assert detail["rendered"] == detail["body"]

    updated = skills_store.update_skill(
        state_dir,
        "my-skill",
        enabled=False,
        tags=["updated"],
        description="Updated desc",
    )
    assert updated["enabled"] is False
    assert updated["tags"] == ["updated"]
    assert updated["description"] == "Updated desc"

    assert len(skills_store.list_installed(state_dir, include_disabled=False)) == 0
    assert len(skills_store.list_installed(state_dir, include_disabled=True)) == 1

    deleted = skills_store.delete_skill(state_dir, "my-skill")
    assert deleted == {"deleted": True, "name": "my-skill"}
    assert skills_store.list_installed(state_dir) == []


def test_local_install_copies_allowed_subdirs_and_skips_symlinks(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    src = tmp_path / "local-skill"
    src.mkdir()
    (src / "SKILL.md").write_text(
        "---\ndescription: Local copied skill\n---\n\nHello local.", encoding="utf-8"
    )
    (src / "references").mkdir()
    (src / "references" / "guide.md").write_text("Guide text", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    os.symlink(outside, src / "references" / "escape.md")

    created = skills_store.install_local(
        state_dir, source_path=src, name="local-skill", tags=["local"]
    )
    assert created["origin"] == "local"
    assert created["description"] == "Local copied skill"

    installed_dir = skills_store.installed_root(state_dir) / "local-skill"
    assert (installed_dir / "SKILL.md").is_file()
    assert (installed_dir / "references" / "guide.md").is_file()
    assert not (installed_dir / "references" / "escape.md").exists()


def test_path_traversal_and_symlink_source_rejected(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    for bad_name in ("../evil", "a/b", "a\\b", "..", "", ".hidden/../x"):
        with pytest.raises(skills_store.SkillStoreError):
            skills_store.install_inline(state_dir, name=bad_name, content="# Bad")

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (real_dir / "SKILL.md").write_text("# Real", encoding="utf-8")
    sym_dir = tmp_path / "sym"
    os.symlink(real_dir, sym_dir)
    with pytest.raises(skills_store.SkillStoreError):
        skills_store.install_local(state_dir, source_path=sym_dir, name="sym-skill")


def test_canonical_skills_protected(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    for name in ("aihead", "ergo", "council", "orchestration"):
        with pytest.raises(skills_store.SkillStoreError) as exc:
            skills_store.install_inline(state_dir, name=name, content="# Override")
        assert exc.value.status_code == 403
        with pytest.raises(skills_store.SkillStoreError) as exc:
            skills_store.update_skill(state_dir, name, enabled=False)
        assert exc.value.status_code == 403
        with pytest.raises(skills_store.SkillStoreError) as exc:
            skills_store.delete_skill(state_dir, name)
        assert exc.value.status_code == 403


def test_service_skills_endpoints(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    created = svc.install_skill(
        {
            "mode": "inline",
            "name": "svc-skill",
            "content": "---\ndescription: From service\n---\n\nContent",
            "tags": ["svc"],
        }
    )
    assert created["name"] == "svc-skill"

    listed = svc.list_skills()["skills"]
    canonical = [s for s in listed if s.get("source") == "canonical"]
    third_party = [s for s in listed if s.get("source") == "third_party"]
    assert any(s["name"] == "aihead" for s in canonical)
    assert [s["name"] for s in third_party] == ["svc-skill"]

    detail = svc.get_skill_detail("svc-skill")
    assert detail["source"] == "third_party"
    assert "Content" in detail["body"]

    updated = svc.update_skill("svc-skill", {"enabled": False})
    assert updated["enabled"] is False

    with pytest.raises(CockpitError) as exc:
        svc.delete_skill("aihead")
    assert exc.value.status_code == 403

    svc.delete_skill("svc-skill")
    assert not any(s["name"] == "svc-skill" for s in svc.list_skills()["skills"])


def test_skill_discovery_filters_disabled_third_party(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    skills_store.install_inline(
        state_dir,
        name="enabled-skill",
        content="---\ndescription: Visible\n---\n\nVisible body",
        enabled=True,
    )
    skills_store.install_inline(
        state_dir,
        name="disabled-skill",
        content="---\ndescription: Hidden\n---\n\nHidden body",
        enabled=False,
    )

    discovery = SkillDiscovery(project_root=tmp_path / "empty", state_dir=state_dir)
    names = {item.name for item in discovery.discover()}
    assert "enabled-skill" in names
    assert "disabled-skill" not in names


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    import subprocess

    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    for rel, content in files.items():
        path = repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_git_url_rejects_file_and_local_path(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "skill-repo"
    _init_git_repo(repo_dir, {"SKILL.md": "---\ndescription: local\n---\n"})

    with pytest.raises(skills_store.SkillStoreError) as exc_file:
        skills_store.install_git(state_dir, url=f"file://{repo_dir}")
    assert exc_file.value.code == "invalid_url"

    with pytest.raises(skills_store.SkillStoreError) as exc_path:
        skills_store.install_git(state_dir, url=str(repo_dir))
    assert exc_path.value.code == "invalid_url"


def test_git_import_and_sync_preserves_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "skill-repo"
    sha1 = _init_git_repo(
        repo_dir,
        {
            "skills/demo/SKILL.md": "---\ndescription: v1 git skill\n---\n\nVersion 1",
            "skills/demo/references/note.md": "note v1",
        },
    )

    def _fake_clone(url: str, dest: Path, ref: str | None = None) -> str:
        assert url == "https://example.com/skill-repo.git"
        subprocess.run(
            ["git", "clone", "--depth", "1", str(repo_dir), str(dest)],
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, check=True, capture_output=True, text=True
        ).stdout.strip()

    monkeypatch.setattr(skills_store, "_clone_git_repo", _fake_clone)

    installed = skills_store.install_git(
        state_dir,
        url="https://example.com/skill-repo.git",
        ref="main",
        subdir="skills/demo",
        name="git-demo",
        tags=["git", "v1"],
        enabled=False,
    )
    assert installed["origin"] == "git"
    assert installed["commit"] == sha1
    assert installed["origin_subdir"] == "skills/demo"
    assert installed["description"] == "v1 git skill"
    assert installed["synced_at"] is not None
    assert installed["enabled"] is False
    assert installed["tags"] == ["git", "v1"]

    # Commit v2 in the source repo
    (repo_dir / "skills/demo/SKILL.md").write_text(
        "---\ndescription: v2 git skill\n---\n\nVersion 2", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=repo_dir, check=True, capture_output=True)
    sha2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert sha2 != sha1

    synced = skills_store.sync_skill(state_dir, "git-demo")
    assert synced["commit"] == sha2
    assert synced["description"] == "v2 git skill"
    # Preserves enabled and tags
    assert synced["enabled"] is False
    assert synced["tags"] == ["git", "v1"]

    detail = skills_store.get_installed(state_dir, "git-demo")
    assert "Version 2" in detail["body"]


def test_archive_zip_and_targz_import_and_sync(tmp_path: Path) -> None:
    import hashlib
    import io
    import tarfile
    import zipfile

    state_dir = tmp_path / "state"

    # ZIP with top-level wrapper dir
    zip_path = tmp_path / "my-zip-skill.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("my-zip-skill/SKILL.md", "---\ndescription: Zip skill\n---\n\nZip body")
        zf.writestr("my-zip-skill/references/a.md", "ref a")
    zip_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()

    z_item = skills_store.install_archive(state_dir, archive_path=zip_path, tags=["zip"])
    assert z_item["name"] == "my-zip-skill"
    assert z_item["origin"] == "archive"
    assert z_item["sha256"] == zip_sha
    assert z_item["description"] == "Zip skill"

    # tar.gz at root
    tar_path = tmp_path / "my-tar-skill.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        data = b"---\ndescription: Tar skill\n---\n\nTar body"
        info = tarfile.TarInfo("SKILL.md")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    tar_sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()

    t_item = skills_store.install_archive(state_dir, archive_path=tar_path, name="my-tar-skill")
    assert t_item["origin"] == "archive"
    assert t_item["sha256"] == tar_sha
    assert t_item["description"] == "Tar skill"

    # Sync updates sha256 when local archive changes
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("my-zip-skill/SKILL.md", "---\ndescription: Zip v2\n---\n\nZip body v2")
    new_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    synced = skills_store.sync_skill(state_dir, "my-zip-skill")
    assert synced["sha256"] == new_sha
    assert synced["description"] == "Zip v2"
    assert synced["tags"] == ["zip"]


def test_archive_slip_and_symlink_rejected(tmp_path: Path) -> None:
    import io
    import tarfile
    import zipfile

    state_dir = tmp_path / "state"

    bad_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwned")
    with pytest.raises(skills_store.SkillStoreError) as exc:
        skills_store.install_archive(state_dir, archive_path=bad_zip, name="bad-zip")
    assert exc.value.code == "zip_slip"

    bad_tar = tmp_path / "slip.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(skills_store.SkillStoreError) as exc:
        skills_store.install_archive(state_dir, archive_path=bad_tar, name="bad-tar")
    assert exc.value.code == "tar_slip"

    sym_tar = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        info = tarfile.TarInfo("SKILL.md")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(skills_store.SkillStoreError) as exc:
        skills_store.install_archive(state_dir, archive_path=sym_tar, name="sym-tar")
    assert exc.value.code == "tar_slip"


def test_sync_rejects_inline_and_canonical(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    svc.install_skill({"mode": "inline", "name": "inline-only", "content": "# Inline"})

    with pytest.raises(CockpitError) as exc:
        svc.sync_skill("inline-only")
    assert exc.value.status_code == 400

    with pytest.raises(CockpitError) as exc:
        svc.sync_skill("aihead")
    assert exc.value.status_code == 403


def test_list_references_and_subpath_read_and_traversal_rejection(tmp_path: Path) -> None:
    from herdr_master.cockpit.mcp import SkillDiscovery

    svc = _make_service(tmp_path)
    src = tmp_path / "ref-skill"
    (src / "references" / "nested").mkdir(parents=True)
    (src / "SKILL.md").write_text("---\ndescription: Has refs\n---\n# Ref Skill\n", encoding="utf-8")
    (src / "references" / "guide.md").write_text("# Guide\nHello reference.\n", encoding="utf-8")
    (src / "references" / "nested" / "deep.md").write_text("deep ref\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret", encoding="utf-8")

    svc.install_skill({"mode": "local", "path": str(src), "name": "ref-skill"})
    detail = svc.get_skill_detail("ref-skill")
    assert detail["references"] == ["references/guide.md", "references/nested/deep.md"]

    # Service subpath read
    ref_doc = svc.get_skill_detail("ref-skill", path="references/guide.md")
    assert ref_doc["path"] == "references/guide.md"
    assert "Hello reference." in ref_doc["content"]

    # MCP SkillDiscovery subpath read
    installed_root = skills_store._safe_installed_dir(tmp_path / "state", "ref-skill").parent
    sd = SkillDiscovery(roots=[installed_root])
    res = sd.read_skill("ref-skill", path="references/nested/deep.md")
    assert res["path"] == "references/nested/deep.md"
    assert "deep ref" in res["content"]

    # Traversal and symlink rejection
    with pytest.raises(ValueError, match="traversal|Invalid"):
        sd.read_skill("ref-skill", path="../secret.txt")
    with pytest.raises(ValueError, match="traversal|Invalid"):
        sd.read_skill("ref-skill", path="/etc/passwd")
    with pytest.raises(CockpitError) as exc:
        svc.get_skill_detail("ref-skill", path="../../secret.txt")
    assert exc.value.status_code == 400

    sym = installed_root / "ref-skill" / "references" / "evil.md"
    sym.symlink_to(outside)
    assert "references/evil.md" not in svc.get_skill_detail("ref-skill")["references"]
    with pytest.raises(ValueError, match="Symlink"):
        sd.read_skill("ref-skill", path="references/evil.md")


def test_push_skill_to_host(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    src = tmp_path / "host-skill"
    src.mkdir()
    (src / "SKILL.md").write_text("# Host Skill\n", encoding="utf-8")
    skills_store.install_local(state_dir, source_path=str(src), name="host-skill")

    host_dir = tmp_path / "host-skills"
    result = skills_store.push_skill_to_host(state_dir, "host-skill", host_dir)
    assert result["status"] == "synced"
    assert (host_dir / "host-skill" / "SKILL.md").read_text(encoding="utf-8") == "# Host Skill\n"


def test_cli_skill_list_and_skill_read(tmp_path: Path, monkeypatch) -> None:
    import json
    from typer.testing import CliRunner
    from herdr_master.cli import cockpit as cockpit_cli

    calls: list[tuple[str, str, dict | None]] = []

    def fake_http_json(base_url, token, method, path, *, query=None, body=None, timeout=15.0):
        calls.append((method, path, query))
        if path == "/api/skills":
            return {"skills": [{"name": "ref-skill", "source": "third_party", "enabled": True, "description": "Has refs"}]}
        if path == "/api/skills/ref-skill" and query == {"path": "references/guide.md"}:
            return {"name": "ref-skill", "path": "references/guide.md", "content": "# Guide\n"}
        return {"name": "ref-skill", "rendered": "# Ref Skill\n"}

    monkeypatch.setenv("AIHEAD_COCKPIT_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("AIHEAD_COCKPIT_TOKEN", "tok")
    monkeypatch.setattr(cockpit_cli, "_cockpit_http_json", fake_http_json)

    runner = CliRunner()
    res_list = runner.invoke(cockpit_cli.cockpit_app, ["skill-list", "--json"])
    assert res_list.exit_code == 0, res_list.output
    assert json.loads(res_list.output)["skills"][0]["name"] == "ref-skill"

    res_read = runner.invoke(cockpit_cli.cockpit_app, ["skill-read", "ref-skill", "--path", "references/guide.md"])
    assert res_read.exit_code == 0, res_read.output
    assert "# Guide" in res_read.output
    assert ("GET", "/api/skills/ref-skill", {"path": "references/guide.md"}) in calls


def test_skill_discovery_read_skill_rejects_disabled_third_party(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    skills_store.install_inline(
        state_dir,
        name="disabled-read",
        content="---\ndescription: Hidden\n---\n\nHidden body",
        enabled=False,
    )
    discovery = SkillDiscovery(project_root=tmp_path / "empty", state_dir=state_dir)
    with pytest.raises((FileNotFoundError, KeyError, ValueError)):
        discovery.read_skill("disabled-read")


def test_copy_bounded_enforces_total_byte_cap() -> None:
    import io

    src = io.BytesIO(b"a" * 1024)
    dst = io.BytesIO()
    with pytest.raises(skills_store.SkillStoreError) as exc:
        skills_store._copy_bounded(src, dst, max_file_bytes=2048, remaining_total_bytes=512)
    assert exc.value.code == "file_too_large"

    # Exactly at the limit succeeds.
    src_ok = io.BytesIO(b"b" * 512)
    dst_ok = io.BytesIO()
    copied = skills_store._copy_bounded(src_ok, dst_ok, max_file_bytes=2048, remaining_total_bytes=512)
    assert copied == 512
    assert dst_ok.getvalue() == b"b" * 512


def test_parse_github_blob_and_tree_urls() -> None:
    assert skills_store._parse_github_url(
        "https://github.com/owner/repo/blob/main/skills/ponytail/SKILL.md"
    ) == ("https://github.com/owner/repo.git", "main", "skills/ponytail")
    assert skills_store._parse_github_url(
        "https://github.com/owner/repo/blob/v1.2.3/SKILL.md"
    ) == ("https://github.com/owner/repo.git", "v1.2.3", None)
    assert skills_store._parse_github_url(
        "https://github.com/owner/repo/tree/dev/skills/demo/"
    ) == ("https://github.com/owner/repo.git", "dev", "skills/demo")
    assert skills_store._parse_github_url(
        "https://github.com/owner/repo.git"
    ) == ("https://github.com/owner/repo.git", None, None)


def test_git_auto_detects_single_nested_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "single-nested"
    _init_git_repo(
        repo_dir,
        {
            "README.md": "repo readme",
            "skills/solo/SKILL.md": "---\ndescription: Solo nested skill\n---\n\nSolo body",
        },
    )

    def _fake_clone(url: str, dest: Path, ref: str | None = None) -> str:
        subprocess.run(
            ["git", "clone", "--depth", "1", str(repo_dir), str(dest)],
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, check=True, capture_output=True, text=True
        ).stdout.strip()

    monkeypatch.setattr(skills_store, "_clone_git_repo", _fake_clone)

    installed = skills_store.install_git(state_dir, url="https://example.com/single-nested.git")
    assert installed["name"] == "solo"
    assert installed["origin_subdir"] == "skills/solo"
    assert installed["description"] == "Solo nested skill"


def test_git_multiple_skills_matches_name_or_lists_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "multi-repo"
    _init_git_repo(
        repo_dir,
        {
            "skills/alpha/SKILL.md": "---\ndescription: Alpha skill\n---\n\nAlpha",
            "skills/beta/SKILL.md": "---\ndescription: Beta skill\n---\n\nBeta",
        },
    )

    def _fake_clone(url: str, dest: Path, ref: str | None = None) -> str:
        subprocess.run(
            ["git", "clone", "--depth", "1", str(repo_dir), str(dest)],
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, check=True, capture_output=True, text=True
        ).stdout.strip()

    monkeypatch.setattr(skills_store, "_clone_git_repo", _fake_clone)

    # Matching name auto-selects the candidate
    matched = skills_store.install_git(
        state_dir, url="https://example.com/multi-repo.git", name="beta"
    )
    assert matched["name"] == "beta"
    assert matched["origin_subdir"] == "skills/beta"
    assert matched["description"] == "Beta skill"

    # Non-matching name raises a clear error listing all candidates
    with pytest.raises(skills_store.SkillStoreError) as exc:
        skills_store.install_git(
            state_dir, url="https://example.com/multi-repo.git", name="gamma"
        )
    assert exc.value.code == "multiple_skills"
    assert "skills/alpha" in str(exc.value)
    assert "skills/beta" in str(exc.value)
