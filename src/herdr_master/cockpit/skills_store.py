"""Central store for third-party skills installed in AiHead Cockpit."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from herdr_master.cockpit.fs_lock import file_lock
from herdr_master.core.skill_resources import CANONICAL_SKILLS

ALLOWED_SUBDIRS = frozenset(
    {"references", "assets", "templates", "scripts", "backends", "harnesses"}
)
_SAFE_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB per file safety cap
_MAX_TOTAL_BYTES = 20 * 1024 * 1024  # 20 MiB total archive extraction cap
_MAX_SKILL_FILES = 200
_GIT_TIMEOUT_SECONDS = 60
_ALLOWED_GIT_SCHEMES = ("https://", "http://", "ssh://", "git://", "git@")
_GITHUB_BLOB_TREE_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/(blob|tree)/([^/]+)(?:/(.*))?$"
)


class SkillStoreError(ValueError):
    """Domain error raised by the third-party skills store."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_name(name: str) -> str:
    """Validate skill name via mcp.validate_skill_name (no traversal/control chars)."""
    from herdr_master.cockpit.mcp import validate_skill_name

    try:
        cleaned = validate_skill_name(name)
    except ValueError as exc:
        raise SkillStoreError(str(exc), status_code=400, code="invalid_name") from exc
    if not _SAFE_SKILL_NAME_RE.match(cleaned):
        raise SkillStoreError(
            f"Invalid skill name: {name!r}", status_code=400, code="invalid_name"
        )
    return cleaned


def _reject_canonical(name: str) -> None:
    if name in CANONICAL_SKILLS:
        raise SkillStoreError(
            f"Canonical skill '{name}' is built-in and cannot be modified or deleted.",
            status_code=403,
            code="canonical_protected",
        )


def _extract_description(content: str) -> str:
    """Extract a short description from SKILL.md YAML frontmatter or first line."""
    lines = content.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:80]:
            stripped = line.strip()
            if stripped == "---":
                break
            if stripped.lower().startswith("description:"):
                value = stripped.split(":", 1)[1].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                return value
    for line in lines:
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:200]
    return ""


def _normalize_tags(tags: list[str] | tuple[str, ...] | None) -> list[str]:
    if not tags:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned[:40])
    return out[:20]


def skills_dir(state_dir: Path | str) -> Path:
    return Path(state_dir) / "skills"


def registry_path(state_dir: Path | str) -> Path:
    return skills_dir(state_dir) / "registry.json"


def installed_root(state_dir: Path | str) -> Path:
    return skills_dir(state_dir) / "installed"


def _lock_path(state_dir: Path | str) -> Path:
    return skills_dir(state_dir) / ".registry.lock"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".registry.", suffix=".tmp", dir=os.fspath(path.parent)
    )
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_registry_unlocked(state_dir: Path | str) -> dict[str, Any]:
    path = registry_path(state_dir)
    if not path.is_file():
        return {"version": 1, "skills": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SkillStoreError(
            f"Failed to read skills registry: {exc}",
            status_code=500,
            code="registry_corrupt",
        ) from exc
    if not isinstance(raw, dict):
        return {"version": 1, "skills": {}}
    skills = raw.get("skills")
    if not isinstance(skills, dict):
        raw["skills"] = {}
    raw.setdefault("version", 1)
    return raw


def _save_registry_unlocked(state_dir: Path | str, data: dict[str, Any]) -> None:
    _atomic_write_json(registry_path(state_dir), data)


def _safe_installed_dir(state_dir: Path | str, name: str) -> Path:
    root = installed_root(state_dir).resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root) or target == root:
        raise SkillStoreError(
            f"Unsafe skill path for '{name}'", status_code=400, code="path_traversal"
        )
    return target


def _safe_copy_tree(src_dir: Path, dst_dir: Path) -> None:
    """Copy allowed skill files from ``src_dir`` into ``dst_dir`` without following symlinks."""
    src_root = src_dir.resolve()
    if not src_root.is_dir():
        raise SkillStoreError(
            f"Source path is not a directory: {src_dir}",
            status_code=400,
            code="invalid_source",
        )
    skill_md = src_dir / "SKILL.md"
    if skill_md.is_symlink() or not skill_md.is_file():
        raise SkillStoreError(
            "Source directory must contain a regular SKILL.md file.",
            status_code=400,
            code="missing_skill_md",
        )
    if not skill_md.resolve().is_relative_to(src_root):
        raise SkillStoreError(
            "SKILL.md resolves outside source directory.",
            status_code=400,
            code="path_traversal",
        )
    skill_size = skill_md.stat().st_size
    if skill_size > _MAX_FILE_BYTES:
        raise SkillStoreError(
            "SKILL.md exceeds maximum allowed size.",
            status_code=400,
            code="file_too_large",
        )
    total_bytes = skill_size
    if total_bytes > _MAX_TOTAL_BYTES:
        raise SkillStoreError(
            "Skill exceeds maximum allowed total size.",
            status_code=400,
            code="file_too_large",
        )

    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(skill_md, dst_dir / "SKILL.md")
    copied_files = 1

    for sub_name in ALLOWED_SUBDIRS:
        sub_src = src_dir / sub_name
        if not sub_src.exists() or sub_src.is_symlink() or not sub_src.is_dir():
            continue
        if not sub_src.resolve().is_relative_to(src_root):
            continue
        for current_root, dirnames, filenames in os.walk(sub_src, followlinks=False):
            current_path = Path(current_root)
            # Prune symlinked directories
            dirnames[:] = [
                d for d in dirnames if not (current_path / d).is_symlink()
            ]
            rel_dir = current_path.relative_to(src_dir)
            out_dir = dst_dir / rel_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            for fname in filenames:
                file_path = current_path / fname
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                try:
                    resolved = file_path.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(src_root):
                    continue
                file_size = file_path.stat().st_size
                if file_size > _MAX_FILE_BYTES:
                    raise SkillStoreError(
                        f"File exceeds maximum allowed size: {rel_dir / fname}",
                        status_code=400,
                        code="file_too_large",
                    )
                total_bytes += file_size
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise SkillStoreError(
                        "Skill exceeds maximum allowed total size.",
                        status_code=400,
                        code="file_too_large",
                    )
                copied_files += 1
                if copied_files > _MAX_SKILL_FILES:
                    raise SkillStoreError(
                        f"Skill exceeds maximum file count ({_MAX_SKILL_FILES}).",
                        status_code=400,
                        code="too_many_files",
                    )
                shutil.copy2(file_path, out_dir / fname)


def _format_entry(state_dir: Path | str, name: str, entry: dict[str, Any]) -> dict[str, Any]:
    skill_dir = _safe_installed_dir(state_dir, name)
    skill_file = skill_dir / "SKILL.md"
    line_count = 0
    if skill_file.is_file() and not skill_file.is_symlink():
        try:
            line_count = len(skill_file.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            line_count = 0
    return {
        "name": name,
        "title": name,
        "description": entry.get("description", ""),
        "source": "third_party",
        "origin": entry.get("origin", "inline"),
        "origin_path": entry.get("origin_path"),
        "origin_url": entry.get("origin_url"),
        "origin_ref": entry.get("origin_ref"),
        "origin_subdir": entry.get("origin_subdir"),
        "commit": entry.get("commit"),
        "sha256": entry.get("sha256"),
        "synced_at": entry.get("synced_at"),
        "enabled": bool(entry.get("enabled", True)),
        "tags": list(entry.get("tags") or []),
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
        "line_count": line_count,
        "launchable_workflow": False,
        "has_core_overlay": False,
        "harness_overlays": [],
    }


def list_installed(
    state_dir: Path | str, *, include_disabled: bool = True
) -> list[dict[str, Any]]:
    with file_lock(_lock_path(state_dir), shared=True):
        registry = _load_registry_unlocked(state_dir)
        skills_map = registry.get("skills", {})
        items = []
        for name in sorted(skills_map.keys(), key=str.lower):
            entry = skills_map[name]
            if not isinstance(entry, dict):
                continue
            if not include_disabled and not entry.get("enabled", True):
                continue
            items.append(_format_entry(state_dir, name, entry))
        return items


def is_skill_enabled(state_dir: Path | str, name: str) -> bool:
    """Return True if ``name`` is registered and enabled (or not in registry)."""
    try:
        safe_name = _validate_name(name)
    except SkillStoreError:
        return False
    path = registry_path(state_dir)
    if not path.is_file():
        return True
    try:
        with file_lock(_lock_path(state_dir), shared=True):
            registry = _load_registry_unlocked(state_dir)
            entry = registry.get("skills", {}).get(safe_name)
            if not isinstance(entry, dict):
                return False
            return bool(entry.get("enabled", True))
    except SkillStoreError:
        return False


def list_references(skill_dir: Path) -> list[str]:
    """Return sorted relative POSIX paths for safe files inside references/."""
    refs_dir = skill_dir / "references"
    if not refs_dir.is_dir() or refs_dir.is_symlink():
        return []
    try:
        refs_resolved = refs_dir.resolve()
        skill_resolved = skill_dir.resolve()
    except OSError:
        return []
    if not refs_resolved.is_relative_to(skill_resolved):
        return []
    out: list[str] = []
    for candidate in sorted(refs_resolved.rglob("*"), key=lambda p: p.as_posix().lower()):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(refs_resolved):
            continue
        rel = resolved.relative_to(skill_resolved).as_posix()
        out.append(rel)
    return out


def get_installed(state_dir: Path | str, name: str) -> dict[str, Any]:
    safe_name = _validate_name(name)
    with file_lock(_lock_path(state_dir), shared=True):
        registry = _load_registry_unlocked(state_dir)
        entry = registry.get("skills", {}).get(safe_name)
        if not isinstance(entry, dict):
            raise SkillStoreError(
                f"Skill not found: {safe_name}", status_code=404, code="not_found"
            )
        skill_dir = _safe_installed_dir(state_dir, safe_name)
        skill_file = skill_dir / "SKILL.md"
        body = ""
        if skill_file.is_file() and not skill_file.is_symlink():
            body = skill_file.read_text(encoding="utf-8")
        meta = _format_entry(state_dir, safe_name, entry)
        meta.update(
            {
                "body": body,
                "core_overlay": "",
                "harness_overlay": "",
                "rendered": body,
                "references": list_references(skill_dir),
            }
        )
        return meta


def install_inline(
    state_dir: Path | str,
    *,
    name: str,
    content: str,
    description: str = "",
    tags: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    safe_name = _validate_name(name)
    _reject_canonical(safe_name)
    if not isinstance(content, str) or not content.strip():
        raise SkillStoreError(
            "Skill content (SKILL.md) cannot be empty.",
            status_code=400,
            code="empty_content",
        )
    if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
        raise SkillStoreError(
            "Skill content exceeds maximum allowed size.",
            status_code=400,
            code="file_too_large",
        )
    norm_tags = _normalize_tags(tags)
    desc = (description or "").strip() or _extract_description(content)
    now = _now_iso()

    with file_lock(_lock_path(state_dir), shared=False):
        registry = _load_registry_unlocked(state_dir)
        skills_map = registry.setdefault("skills", {})
        if safe_name in skills_map:
            raise SkillStoreError(
                f"Skill '{safe_name}' already exists.",
                status_code=409,
                code="already_exists",
            )
        root = installed_root(state_dir)
        root.mkdir(parents=True, exist_ok=True)
        skill_dir = _safe_installed_dir(state_dir, safe_name)
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text(content, encoding="utf-8")
        try:
            os.chmod(skill_file, 0o600)
        except OSError:
            pass
        entry = {
            "name": safe_name,
            "description": desc,
            "origin": "inline",
            "origin_path": None,
            "enabled": bool(enabled),
            "tags": norm_tags,
            "created_at": now,
            "updated_at": now,
        }
        skills_map[safe_name] = entry
        _save_registry_unlocked(state_dir, registry)
        return _format_entry(state_dir, safe_name, entry)


def install_local(
    state_dir: Path | str,
    *,
    source_path: str | Path,
    name: str | None = None,
    tags: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    if not source_path or not str(source_path).strip():
        raise SkillStoreError(
            "Source directory path is required.",
            status_code=400,
            code="invalid_source",
        )
    src = Path(source_path).expanduser()
    if src.is_symlink():
        raise SkillStoreError(
            "Source path must not be a symlink.",
            status_code=400,
            code="path_traversal",
        )
    if not src.is_dir():
        raise SkillStoreError(
            f"Source directory does not exist: {src}",
            status_code=400,
            code="invalid_source",
        )
    safe_name = _validate_name(name or src.name)
    _reject_canonical(safe_name)
    norm_tags = _normalize_tags(tags)
    now = _now_iso()

    with file_lock(_lock_path(state_dir), shared=False):
        registry = _load_registry_unlocked(state_dir)
        skills_map = registry.setdefault("skills", {})
        if safe_name in skills_map:
            raise SkillStoreError(
                f"Skill '{safe_name}' already exists.",
                status_code=409,
                code="already_exists",
            )
        root = installed_root(state_dir)
        root.mkdir(parents=True, exist_ok=True)
        skill_dir = _safe_installed_dir(state_dir, safe_name)
        try:
            _safe_copy_tree(src, skill_dir)
        except Exception:
            if skill_dir.exists():
                shutil.rmtree(skill_dir, ignore_errors=True)
            raise
        skill_file = skill_dir / "SKILL.md"
        text = skill_file.read_text(encoding="utf-8")
        desc = _extract_description(text)
        entry = {
            "name": safe_name,
            "description": desc,
            "origin": "local",
            "origin_path": str(src.resolve()),
            "enabled": bool(enabled),
            "tags": norm_tags,
            "created_at": now,
            "updated_at": now,
        }
        skills_map[safe_name] = entry
        _save_registry_unlocked(state_dir, registry)
        return _format_entry(state_dir, safe_name, entry)


def update_skill(
    state_dir: Path | str,
    name: str,
    *,
    enabled: bool | None = None,
    tags: list[str] | None = None,
    description: str | None = None,
    content: str | None = None,
) -> dict[str, Any]:
    safe_name = _validate_name(name)
    _reject_canonical(safe_name)
    with file_lock(_lock_path(state_dir), shared=False):
        registry = _load_registry_unlocked(state_dir)
        skills_map = registry.get("skills", {})
        entry = skills_map.get(safe_name)
        if not isinstance(entry, dict):
            raise SkillStoreError(
                f"Skill not found: {safe_name}", status_code=404, code="not_found"
            )
        if enabled is not None:
            if not isinstance(enabled, bool):
                raise SkillStoreError(
                    "enabled must be a boolean", status_code=400, code="bad_request"
                )
            entry["enabled"] = enabled
        if tags is not None:
            entry["tags"] = _normalize_tags(tags)
        if content is not None:
            if not isinstance(content, str) or not content.strip():
                raise SkillStoreError(
                    "Skill content cannot be empty.",
                    status_code=400,
                    code="empty_content",
                )
            if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
                raise SkillStoreError(
                    "Skill content exceeds maximum allowed size.",
                    status_code=400,
                    code="file_too_large",
                )
            skill_dir = _safe_installed_dir(state_dir, safe_name)
            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_file = skill_dir / "SKILL.md"
            skill_file.write_text(content, encoding="utf-8")
            try:
                os.chmod(skill_file, 0o600)
            except OSError:
                pass
            if description is None:
                entry["description"] = _extract_description(content)
        if description is not None:
            entry["description"] = description.strip()[:500]
        entry["updated_at"] = _now_iso()
        skills_map[safe_name] = entry
        _save_registry_unlocked(state_dir, registry)
        return _format_entry(state_dir, safe_name, entry)


def delete_skill(state_dir: Path | str, name: str) -> dict[str, Any]:
    safe_name = _validate_name(name)
    _reject_canonical(safe_name)
    with file_lock(_lock_path(state_dir), shared=False):
        registry = _load_registry_unlocked(state_dir)
        skills_map = registry.get("skills", {})
        if safe_name not in skills_map:
            raise SkillStoreError(
                f"Skill not found: {safe_name}", status_code=404, code="not_found"
            )
        skill_dir = _safe_installed_dir(state_dir, safe_name)
        if skill_dir.exists() and not skill_dir.is_symlink():
            shutil.rmtree(skill_dir)
        elif skill_dir.is_symlink():
            skill_dir.unlink()
        del skills_map[safe_name]
        _save_registry_unlocked(state_dir, registry)
        return {"deleted": True, "name": safe_name}


def _validate_git_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise SkillStoreError("Git repository URL is required.", status_code=400, code="invalid_url")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise SkillStoreError("Git URL contains invalid characters.", status_code=400, code="invalid_url")
    if cleaned.startswith("-"):
        raise SkillStoreError("Git URL must not start with '-'.", status_code=400, code="invalid_url")
    if not cleaned.startswith(_ALLOWED_GIT_SCHEMES):
        raise SkillStoreError(
            "Unsupported git URL scheme. Use https://, http://, ssh://, git://, or git@.",
            status_code=400,
            code="invalid_url",
        )
    return cleaned


def _validate_subdir(subdir: str | None) -> str | None:
    if not subdir:
        return None
    cleaned = subdir.strip().strip("/")
    if not cleaned:
        return None
    if cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise SkillStoreError("Invalid subdir path.", status_code=400, code="path_traversal")
    parts = [p for p in cleaned.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise SkillStoreError("Subdir must not contain '.' or '..'.", status_code=400, code="path_traversal")
    return "/".join(parts)


def _parse_github_url(url: str) -> tuple[str, str | None, str | None]:
    """Parse a GitHub blob/tree URL into ``(clone_url, ref, subdir)``."""
    stripped = url.strip().split("?", 1)[0].split("#", 1)[0]
    match = _GITHUB_BLOB_TREE_RE.match(stripped)
    if not match:
        return url, None, None
    owner, repo, kind, ref, rest = match.groups()
    if repo.endswith(".git"):
        repo = repo[:-4]
    clone_url = f"https://github.com/{owner}/{repo}.git"
    subdir: str | None = None
    if rest:
        cleaned = rest.strip("/")
        if kind == "blob":
            if cleaned == "SKILL.md":
                cleaned = ""
            elif cleaned.endswith("/SKILL.md"):
                cleaned = cleaned[: -len("/SKILL.md")].strip("/")
        subdir = cleaned or None
    return clone_url, ref or None, subdir


def _discover_skill_subdirs(clone_dir: Path, max_depth: int = 4) -> list[str]:
    """Safely scan ``clone_dir`` for nested directories containing a regular SKILL.md."""
    root = clone_dir.resolve()
    found: list[str] = []
    for current_root, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current_root)
        rel_dir = current_path.relative_to(root)
        depth = len(rel_dir.parts)
        if depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git" and not (current_path / d).is_symlink()
            )
        if depth == 0:
            continue
        if "SKILL.md" in filenames:
            skill_md = current_path / "SKILL.md"
            if skill_md.is_symlink() or not skill_md.is_file():
                continue
            try:
                if not skill_md.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            found.append(rel_dir.as_posix())
    return sorted(found)


def _derive_name_from_git_url(url: str, subdir: str | None = None) -> str:
    if subdir:
        return Path(subdir).name
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    if ":" in tail and url.startswith("git@"):
        tail = tail.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-4]
    return tail


def _clone_git_repo(url: str, dest: Path, ref: str | None = None) -> str:
    """Shallow-clone a git repo with hooks disabled and no submodules. Returns HEAD SHA."""
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "protocol.ext.allow=never",
        "clone",
        "--depth",
        "1",
        "--no-recurse-submodules",
    ]
    if ref and ref.strip():
        clean_ref = ref.strip()
        if clean_ref.startswith("-") or any(c in clean_ref for c in ("\x00", "\n", "\r")):
            raise SkillStoreError("Invalid git ref.", status_code=400, code="invalid_ref")
        cmd.extend(["--branch", clean_ref])
    cmd.extend(["--", url, os.fspath(dest)])
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SkillStoreError(
            f"Git clone timed out after {_GIT_TIMEOUT_SECONDS}s.",
            status_code=504,
            code="git_timeout",
        ) from exc
    except OSError as exc:
        raise SkillStoreError(f"Failed to execute git: {exc}", status_code=500, code="git_error") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise SkillStoreError(f"Git clone failed: {detail}", status_code=400, code="git_clone_failed")
    try:
        rev = subprocess.run(
            ["git", "-C", os.fspath(dest), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SkillStoreError(f"Failed to read git commit SHA: {exc}", status_code=500, code="git_error") from exc
    if rev.returncode != 0:
        raise SkillStoreError("Could not determine git HEAD commit SHA.", status_code=400, code="git_error")
    return rev.stdout.strip()


def _resolve_git_source_dir(clone_dir: Path, subdir: str | None) -> Path:
    root = clone_dir.resolve()
    if not subdir:
        return root
    candidate = (root / subdir).resolve()
    if not candidate.is_relative_to(root):
        raise SkillStoreError("Subdir escapes cloned repository.", status_code=400, code="path_traversal")
    if not candidate.is_dir():
        raise SkillStoreError(f"Subdir not found in repository: {subdir}", status_code=400, code="invalid_source")
    return candidate


def _replace_skill_dir(staging_dir: Path, target_dir: Path) -> None:
    """Replace ``target_dir`` with ``staging_dir`` safely."""
    backup_dir: Path | None = None
    if target_dir.exists() or target_dir.is_symlink():
        backup_dir = target_dir.parent / f".{target_dir.name}.bak-{os.getpid()}"
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        target_dir.rename(backup_dir)
    try:
        staging_dir.rename(target_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            backup_dir.rename(target_dir)
        raise
    if backup_dir is not None and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def install_git(
    state_dir: Path | str,
    *,
    url: str,
    ref: str | None = None,
    subdir: str | None = None,
    name: str | None = None,
    tags: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    clean_url = _validate_git_url(url)
    parsed_url, parsed_ref, parsed_subdir = _parse_github_url(clean_url)
    clean_url = parsed_url
    clean_subdir = _validate_subdir(subdir)
    clean_ref = (ref or "").strip() or None
    if clean_ref is None and parsed_ref is not None:
        clean_ref = parsed_ref
    if clean_subdir is None and parsed_subdir is not None:
        clean_subdir = _validate_subdir(parsed_subdir)
    explicit_name = (name or "").strip()
    if explicit_name:
        safe_name = _validate_name(explicit_name)
        _reject_canonical(safe_name)
    norm_tags = _normalize_tags(tags)

    tmp_dir = Path(tempfile.mkdtemp(prefix="aihead-skill-git-"))
    try:
        clone_dir = tmp_dir / "repo"
        commit_sha = _clone_git_repo(clean_url, clone_dir, ref=clean_ref)
        if clean_subdir is None:
            root = clone_dir.resolve()
            root_skill = root / "SKILL.md"
            has_root_skill = (
                root_skill.is_file()
                and not root_skill.is_symlink()
                and root_skill.resolve().is_relative_to(root)
            )
            if has_root_skill:
                src_dir = root
            else:
                candidates = _discover_skill_subdirs(clone_dir, max_depth=4)
                if len(candidates) == 1:
                    clean_subdir = candidates[0]
                    src_dir = _resolve_git_source_dir(clone_dir, clean_subdir)
                elif len(candidates) > 1:
                    matches = (
                        [c for c in candidates if Path(c).name == explicit_name]
                        if explicit_name
                        else []
                    )
                    if len(matches) == 1:
                        clean_subdir = matches[0]
                        src_dir = _resolve_git_source_dir(clone_dir, clean_subdir)
                    else:
                        raise SkillStoreError(
                            f"Multiple skills found; specify subdir: {', '.join(candidates)}",
                            status_code=400,
                            code="multiple_skills",
                        )
                else:
                    src_dir = _resolve_git_source_dir(clone_dir, None)
        else:
            src_dir = _resolve_git_source_dir(clone_dir, clean_subdir)
        if not explicit_name:
            safe_name = _validate_name(_derive_name_from_git_url(clean_url, clean_subdir))
            _reject_canonical(safe_name)
        now = _now_iso()

        with file_lock(_lock_path(state_dir), shared=False):
            registry = _load_registry_unlocked(state_dir)
            skills_map = registry.setdefault("skills", {})
            if safe_name in skills_map:
                raise SkillStoreError(
                    f"Skill '{safe_name}' already exists.",
                    status_code=409,
                    code="already_exists",
                )
            root = installed_root(state_dir)
            root.mkdir(parents=True, exist_ok=True)
            skill_dir = _safe_installed_dir(state_dir, safe_name)
            try:
                _safe_copy_tree(src_dir, skill_dir)
            except Exception:
                if skill_dir.exists():
                    shutil.rmtree(skill_dir, ignore_errors=True)
                raise
            text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
            desc = _extract_description(text)
            entry = {
                "name": safe_name,
                "description": desc,
                "origin": "git",
                "origin_path": None,
                "origin_url": clean_url,
                "origin_ref": clean_ref,
                "origin_subdir": clean_subdir,
                "commit": commit_sha,
                "sha256": None,
                "synced_at": now,
                "enabled": bool(enabled),
                "tags": norm_tags,
                "created_at": now,
                "updated_at": now,
            }
            skills_map[safe_name] = entry
            _save_registry_unlocked(state_dir, registry)
            return _format_entry(state_dir, safe_name, entry)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _is_unsafe_archive_member_path(member_name: str) -> bool:
    if not member_name or "\x00" in member_name:
        return True
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return True
    parts = norm.split("/")
    return any(p == ".." for p in parts)


def _copy_bounded(src, dst, max_file_bytes: int, remaining_total_bytes: int) -> int:
    """Copy bytes from ``src`` to ``dst`` while enforcing per-file and total byte caps."""
    copied = 0
    chunk_size = 64 * 1024
    while True:
        chunk = src.read(chunk_size)
        if not chunk:
            break
        copied += len(chunk)
        if copied > max_file_bytes or copied > remaining_total_bytes:
            raise SkillStoreError(
                "Archive exceeds maximum allowed size.",
                status_code=400,
                code="file_too_large",
            )
        dst.write(chunk)
    return copied


def _safe_extract_zip(archive_file: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    total_bytes = 0
    file_count = 0
    with zipfile.ZipFile(archive_file, "r") as zf:
        for info in zf.infolist():
            if _is_unsafe_archive_member_path(info.filename):
                raise SkillStoreError(
                    f"Unsafe path in zip archive: {info.filename!r}",
                    status_code=400,
                    code="zip_slip",
                )
            # Reject symlinks encoded in unix external_attr
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise SkillStoreError(
                    f"Symlinks are not allowed in zip archive: {info.filename!r}",
                    status_code=400,
                    code="zip_slip",
                )
            target = (dest_root / info.filename).resolve()
            if not target.is_relative_to(dest_root):
                raise SkillStoreError(
                    f"Zip entry escapes extraction directory: {info.filename!r}",
                    status_code=400,
                    code="zip_slip",
                )
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            if file_count > _MAX_SKILL_FILES * 2:
                raise SkillStoreError("Archive contains too many files.", status_code=400, code="too_many_files")
            remaining = _MAX_TOTAL_BYTES - total_bytes
            if info.file_size > _MAX_FILE_BYTES or info.file_size > remaining:
                raise SkillStoreError("Archive exceeds maximum allowed size.", status_code=400, code="file_too_large")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                total_bytes += _copy_bounded(src, dst, _MAX_FILE_BYTES, remaining)


def _safe_extract_tar(archive_file: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    total_bytes = 0
    file_count = 0
    with tarfile.open(archive_file, "r:*") as tf:
        for member in tf:
            if _is_unsafe_archive_member_path(member.name):
                raise SkillStoreError(
                    f"Unsafe path in tar archive: {member.name!r}",
                    status_code=400,
                    code="tar_slip",
                )
            if member.issym() or member.islnk() or not (member.isreg() or member.isdir()):
                raise SkillStoreError(
                    f"Unsupported entry type in tar archive: {member.name!r}",
                    status_code=400,
                    code="tar_slip",
                )
            target = (dest_root / member.name).resolve()
            if not target.is_relative_to(dest_root):
                raise SkillStoreError(
                    f"Tar entry escapes extraction directory: {member.name!r}",
                    status_code=400,
                    code="tar_slip",
                )
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            if file_count > _MAX_SKILL_FILES * 2:
                raise SkillStoreError("Archive contains too many files.", status_code=400, code="too_many_files")
            remaining = _MAX_TOTAL_BYTES - total_bytes
            if member.size > _MAX_FILE_BYTES or member.size > remaining:
                raise SkillStoreError("Archive exceeds maximum allowed size.", status_code=400, code="file_too_large")
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            with extracted, open(target, "wb") as dst:
                total_bytes += _copy_bounded(extracted, dst, _MAX_FILE_BYTES, remaining)


def _locate_skill_root(extracted_dir: Path) -> Path:
    if (extracted_dir / "SKILL.md").is_file() and not (extracted_dir / "SKILL.md").is_symlink():
        return extracted_dir
    entries = [p for p in extracted_dir.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        if (entries[0] / "SKILL.md").is_file() and not (entries[0] / "SKILL.md").is_symlink():
            return entries[0]
    raise SkillStoreError(
        "Archive must contain SKILL.md at root or inside a single top-level directory.",
        status_code=400,
        code="missing_skill_md",
    )


def _extract_archive_to_dir(archive_file: Path, dest_dir: Path, filename_hint: str = "") -> None:
    lower_name = (filename_hint or archive_file.name).lower()
    if lower_name.endswith(".zip") or zipfile.is_zipfile(archive_file):
        _safe_extract_zip(archive_file, dest_dir)
        return
    if lower_name.endswith((".tar.gz", ".tgz", ".tar")) or tarfile.is_tarfile(archive_file):
        _safe_extract_tar(archive_file, dest_dir)
        return
    raise SkillStoreError(
        "Unsupported archive format. Use .zip, .tar.gz, .tgz, or .tar.",
        status_code=400,
        code="unsupported_archive",
    )


def install_archive(
    state_dir: Path | str,
    *,
    archive_path: str | Path | None = None,
    archive_base64: str | None = None,
    filename: str | None = None,
    name: str | None = None,
    tags: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="aihead-skill-arch-"))
    try:
        origin_path: str | None = None
        if archive_path and str(archive_path).strip():
            src = Path(archive_path).expanduser()
            if src.is_symlink():
                raise SkillStoreError("Archive path must not be a symlink.", status_code=400, code="path_traversal")
            if not src.is_file():
                raise SkillStoreError(f"Archive file does not exist: {src}", status_code=400, code="invalid_source")
            if src.stat().st_size > _MAX_TOTAL_BYTES:
                raise SkillStoreError("Archive exceeds maximum allowed size.", status_code=400, code="file_too_large")
            raw_bytes = src.read_bytes()
            origin_path = str(src.resolve())
            filename_hint = filename or src.name
        elif archive_base64 and str(archive_base64).strip():
            b64 = str(archive_base64).strip()
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                raise SkillStoreError("Invalid base64 archive payload.", status_code=400, code="invalid_archive") from exc
            if len(raw_bytes) > _MAX_TOTAL_BYTES:
                raise SkillStoreError("Archive exceeds maximum allowed size.", status_code=400, code="file_too_large")
            filename_hint = filename or "skill.zip"
        else:
            raise SkillStoreError(
                "Either archive_path or archive_base64 is required.",
                status_code=400,
                code="invalid_source",
            )

        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        archive_file = tmp_dir / "payload"
        archive_file.write_bytes(raw_bytes)
        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _extract_archive_to_dir(archive_file, extract_dir, filename_hint=filename_hint)
        skill_root = _locate_skill_root(extract_dir)

        default_name = skill_root.name if skill_root != extract_dir else Path(filename_hint).stem
        if default_name.endswith(".tar"):
            default_name = default_name[:-4]
        safe_name = _validate_name((name or "").strip() or default_name)
        _reject_canonical(safe_name)
        norm_tags = _normalize_tags(tags)
        now = _now_iso()

        with file_lock(_lock_path(state_dir), shared=False):
            registry = _load_registry_unlocked(state_dir)
            skills_map = registry.setdefault("skills", {})
            if safe_name in skills_map:
                raise SkillStoreError(
                    f"Skill '{safe_name}' already exists.",
                    status_code=409,
                    code="already_exists",
                )
            root = installed_root(state_dir)
            root.mkdir(parents=True, exist_ok=True)
            skill_dir = _safe_installed_dir(state_dir, safe_name)
            try:
                _safe_copy_tree(skill_root, skill_dir)
            except Exception:
                if skill_dir.exists():
                    shutil.rmtree(skill_dir, ignore_errors=True)
                raise
            text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
            desc = _extract_description(text)
            entry = {
                "name": safe_name,
                "description": desc,
                "origin": "archive",
                "origin_path": origin_path,
                "origin_url": None,
                "origin_ref": None,
                "origin_subdir": None,
                "commit": None,
                "sha256": sha256_hex,
                "synced_at": now,
                "enabled": bool(enabled),
                "tags": norm_tags,
                "created_at": now,
                "updated_at": now,
            }
            skills_map[safe_name] = entry
            _save_registry_unlocked(state_dir, registry)
            return _format_entry(state_dir, safe_name, entry)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def sync_skill(state_dir: Path | str, name: str) -> dict[str, Any]:
    """Re-fetch a git/local/archive skill and update its pinned commit/sha256 & synced_at."""
    safe_name = _validate_name(name)
    _reject_canonical(safe_name)

    with file_lock(_lock_path(state_dir), shared=True):
        registry = _load_registry_unlocked(state_dir)
        entry = registry.get("skills", {}).get(safe_name)
        if not isinstance(entry, dict):
            raise SkillStoreError(f"Skill not found: {safe_name}", status_code=404, code="not_found")
        origin = entry.get("origin", "inline")
        origin_url = entry.get("origin_url")
        origin_ref = entry.get("origin_ref")
        origin_subdir = entry.get("origin_subdir")
        origin_path = entry.get("origin_path")

    if origin == "inline":
        raise SkillStoreError(
            "Inline skills cannot be synced.",
            status_code=400,
            code="not_syncable",
        )
    if origin == "archive" and not origin_path:
        raise SkillStoreError(
            "Uploaded archive skills without a local path cannot be synced.",
            status_code=400,
            code="not_syncable",
        )

    root = installed_root(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".sync-", dir=os.fspath(root)))
    try:
        new_commit: str | None = None
        new_sha256: str | None = None
        if origin == "git":
            if not origin_url:
                raise SkillStoreError("Skill is missing origin_url.", status_code=400, code="not_syncable")
            clean_url = _validate_git_url(origin_url)
            clean_subdir = _validate_subdir(origin_subdir)
            clone_dir = tmp_dir / "repo"
            new_commit = _clone_git_repo(clean_url, clone_dir, ref=origin_ref)
            src_dir = _resolve_git_source_dir(clone_dir, clean_subdir)
        elif origin == "local":
            if not origin_path:
                raise SkillStoreError("Skill is missing origin_path.", status_code=400, code="not_syncable")
            src_dir = Path(origin_path)
            if src_dir.is_symlink() or not src_dir.is_dir():
                raise SkillStoreError(
                    f"Source directory is no longer available: {origin_path}",
                    status_code=400,
                    code="invalid_source",
                )
        elif origin == "archive":
            src_file = Path(origin_path)
            if src_file.is_symlink() or not src_file.is_file():
                raise SkillStoreError(
                    f"Archive file is no longer available: {origin_path}",
                    status_code=400,
                    code="invalid_source",
                )
            if src_file.stat().st_size > _MAX_TOTAL_BYTES:
                raise SkillStoreError(
                    "Archive exceeds maximum allowed size.",
                    status_code=400,
                    code="file_too_large",
                )
            raw_bytes = src_file.read_bytes()
            new_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            extract_dir = tmp_dir / "extracted"
            extract_dir.mkdir(parents=True, exist_ok=True)
            _extract_archive_to_dir(src_file, extract_dir, filename_hint=src_file.name)
            src_dir = _locate_skill_root(extract_dir)
        else:
            raise SkillStoreError(
                f"Skill origin '{origin}' does not support sync.",
                status_code=400,
                code="not_syncable",
            )

        staging_dir = tmp_dir / "staging"
        _safe_copy_tree(src_dir, staging_dir)
        text = (staging_dir / "SKILL.md").read_text(encoding="utf-8")
        desc = _extract_description(text)
        now = _now_iso()

        with file_lock(_lock_path(state_dir), shared=False):
            registry = _load_registry_unlocked(state_dir)
            skills_map = registry.get("skills", {})
            current = skills_map.get(safe_name)
            if not isinstance(current, dict):
                raise SkillStoreError(f"Skill not found: {safe_name}", status_code=404, code="not_found")
            target_dir = _safe_installed_dir(state_dir, safe_name)
            _replace_skill_dir(staging_dir, target_dir)
            current["description"] = desc
            if new_commit is not None:
                current["commit"] = new_commit
            if new_sha256 is not None:
                current["sha256"] = new_sha256
            current["synced_at"] = now
            current["updated_at"] = now
            skills_map[safe_name] = current
            _save_registry_unlocked(state_dir, registry)
            return _format_entry(state_dir, safe_name, current)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def push_skill_to_host(
    state_dir: Path | str,
    name: str,
    target_skills_dir: Path | str,
) -> dict[str, Any]:
    """Explicitly copy an installed third-party skill into a host harness skills directory.

    Reuses existing name and safe-tree checks; never executes code.
    """
    safe_name = _validate_name(name)
    src_dir = _safe_installed_dir(state_dir, safe_name)
    if not src_dir.is_dir() or src_dir.is_symlink():
        raise SkillStoreError(f"Skill not found: {safe_name}", status_code=404, code="not_found")
    dest_root = Path(target_skills_dir).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_root / safe_name
    if dest_dir.is_symlink():
        raise SkillStoreError(
            f"Refusing to overwrite symlink destination: {dest_dir}",
            status_code=400,
            code="unsafe_destination",
        )
    staging = Path(tempfile.mkdtemp(prefix=f".push-{safe_name}-", dir=dest_root))
    try:
        staging_skill = staging / safe_name
        _safe_copy_tree(src_dir, staging_skill)
        _replace_skill_dir(staging_skill, dest_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"name": safe_name, "destination": str(dest_dir), "status": "synced"}
