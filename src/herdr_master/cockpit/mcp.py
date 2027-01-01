"""Cockpit MCP (Model Context Protocol) JSON-RPC 2.0 over HTTP server module.

Zero external dependencies: pure stdlib implementation of MCP Streamable HTTP
dispatch, Docker-first endpoint resolution, and path-traversal-safe skill
discovery for CockpitServer.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .fs_lock import file_lock

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVER_NAME = "aihead-cockpit"
MCP_SERVER_VERSION = "1.0.0"
MCP_URL_ENV = "AIHEAD_COCKPIT_MCP_URL"
MCP_TOKEN_ENV = "AIHEAD_COCKPIT_MCP_TOKEN"
MCP_SKILL_ROOTS_ENV = "AIHEAD_COCKPIT_SKILL_ROOTS"
SUPPORTED_MCP_HARNESSES: tuple[str, ...] = (
    "claude",
    "codex",
    "opencode",
    "kilo",
    "hermes",
    "agy",
    "pi",
)

# JSON-RPC 2.0 standard error codes
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SKILL_URI_PREFIX = "cockpit://skills/"
_SKILL_URI_SUFFIX = "/SKILL.md"
_EXPERT_URI_PREFIX = "cockpit://experts/"

# Strictly user-owned local skill roots eligible for local skill listing/uninstallation.
# Built-in/package/system skill directories are intentionally excluded.
LOCAL_SKILL_ROOT_RELATIVES: tuple[tuple[str, ...], ...] = (
    (".pi", "agent", "skills"),
    (".agents", "skills"),
    (".hermes", "skills"),
    (".gemini", "config", "skills"),
    (".gemini", "antigravity-cli", "skills"),
    (".config", "opencode", "skills"),
    (".config", "kilo", "skills"),
    (".claude", "skills"),
)

# Legacy AiHead skill directory aliases eligible alongside bundled canonical skills.
LEGACY_AIHEAD_SKILL_NAMES: frozenset[str] = frozenset({"herdr-master"})


def aihead_owned_skill_names() -> frozenset[str]:
    """Return skill directory names owned/installed by AiHead-Orchestrator.

    Includes bundled skills from ``skill_resources._skills_root()``,
    ``CANONICAL_SKILLS``, and any legacy AiHead skill alias (e.g.
    ``herdr-master``). Third-party/user skills are never included.
    """
    names: set[str] = set(LEGACY_AIHEAD_SKILL_NAMES)
    try:
        from herdr_master.core import skill_resources

        names.update(skill_resources.CANONICAL_SKILLS)
        skills_root = skill_resources._skills_root()
        if skills_root.is_dir():
            for entry in skills_root.iterdir():
                try:
                    safe = validate_skill_name(entry.name)
                except ValueError:
                    continue
                if entry.is_dir() and (entry / "SKILL.md").is_file():
                    names.add(safe)
    except Exception:
        try:
            from herdr_master.core.catalog import CANONICAL_SKILLS

            names.update(CANONICAL_SKILLS)
        except Exception:
            pass
    return frozenset(names)


def _is_junction(path: Path) -> bool:
    """Return True if path is a Windows directory junction (Python 3.12+)."""
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def _normalize_mcp_url(raw_url: str, *, preserve_explicit_path: bool = False) -> str:
    """Validate and normalize an HTTP(S) URL to a clean MCP endpoint URL."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("MCP URL must be a non-empty string")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid MCP URL: {raw_url!r}")
    path = parsed.path.rstrip("/")
    if not path:
        path = "/mcp"
    elif not preserve_explicit_path and not path.endswith("/mcp"):
        path = f"{path}/mcp"
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def resolve_mcp_endpoint(
    *,
    override_url: str | None = None,
    remote_cockpit_url: str | None = None,
    local_port: int = 7420,
    local_host: str = "127.0.0.1",
) -> dict[str, str]:
    """Resolve the active MCP endpoint using Docker-first precedence.

    Precedence:
      1. Explicit override (`override_url`, or `AIHEAD_COCKPIT_MCP_URL` when `override_url` is None)
      2. Docker / Central Cockpit (`remote_cockpit_url`)
      3. Local bundled sidecar fallback (`http://<local_host>:<local_port>/mcp`)
    """
    effective_override = (
        override_url if override_url is not None else os.environ.get(MCP_URL_ENV)
    )
    if isinstance(effective_override, str) and effective_override.strip():
        return {
            "url": _normalize_mcp_url(effective_override, preserve_explicit_path=True),
            "mode": "override",
        }

    if isinstance(remote_cockpit_url, str) and remote_cockpit_url.strip():
        return {
            "url": _normalize_mcp_url(remote_cockpit_url, preserve_explicit_path=False),
            "mode": "docker_central",
        }

    port = int(local_port)
    if port <= 0 or port > 65535:
        raise ValueError(f"Invalid local_port: {local_port!r}")
    host = (local_host or "127.0.0.1").strip()
    if host in {"0.0.0.0", "::", ""}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return {
        "url": f"http://{host}:{port}/mcp",
        "mode": "local_sidecar",
    }


def validate_skill_name(name: str) -> str:
    """Validate a skill directory name, rejecting traversal or control chars."""
    if not isinstance(name, str):
        raise ValueError("Skill name must be a string")
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ".." in cleaned
        or not _SAFE_NAME_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid skill name: {name!r}")
    return cleaned


def _extract_skill_description(content: str) -> str:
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


def _default_skill_root_entries(
    project_root: Path | None = None,
    *,
    state_dir: Path | None = None,
) -> list[tuple[Path, str]]:
    """Return existing default ``(root, source)`` pairs in discovery priority order."""
    candidates: list[tuple[Path, str]] = []
    env_roots = os.environ.get(MCP_SKILL_ROOTS_ENV, "").strip()
    if env_roots:
        for raw in env_roots.split(os.pathsep):
            if raw.strip():
                candidates.append((Path(raw.strip()).expanduser(), "custom"))
    if state_dir is not None:
        candidates.append((Path(state_dir) / "skills" / "installed", "third_party"))
    else:
        candidates.append(
            (Path.home() / ".herdr-master" / "cockpit" / "skills" / "installed", "third_party")
        )
    if project_root is not None:
        candidates.extend(
            [
                (project_root / ".agents" / "skills", "project"),
                (project_root / ".claude" / "skills", "project"),
                (project_root / ".gemini" / "skills", "project"),
            ]
        )
    home = Path.home()
    candidates.extend(
        [
            (home / ".agents" / "skills", "user"),
            (home / ".gemini" / "antigravity-cli" / "skills", "user"),
            (home / ".gemini" / "config" / "skills", "user"),
            (home / ".claude" / "skills", "user"),
        ]
    )
    # Canonical bundled skills root (source checkout skills/ or wheel herdr_master/_skills).
    try:
        from herdr_master.core import skill_resources

        candidates.append((skill_resources._skills_root(), "bundled"))
    except Exception:
        pass

    seen: set[Path] = set()
    existing: list[tuple[Path, str]] = []
    for root, source in candidates:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        existing.append((resolved, source))
    return existing


def default_skill_roots(project_root: Path | None = None) -> list[Path]:
    """Return existing default skill root directories in discovery priority order."""
    return [root for root, _ in _default_skill_root_entries(project_root)]


def default_local_skill_roots(home: Path | None = None) -> list[Path]:
    """Return existing user-owned local skill roots (excluding built-in/system dirs)."""
    base = home if home is not None else Path.home()
    seen: set[Path] = set()
    existing: list[Path] = []
    for parts in LOCAL_SKILL_ROOT_RELATIVES:
        candidate = base.joinpath(*parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        existing.append(resolved)
    return existing


def _resolve_local_skill_roots(
    roots: Iterable[Path | str] | None = None,
) -> list[Path]:
    """Resolve allowed local skill roots to canonical existing directories."""
    if roots is None:
        return default_local_skill_roots()
    seen: set[Path] = set()
    existing: list[Path] = []
    for raw in roots:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        existing.append(resolved)
    return existing


def list_local_skills(
    roots: Iterable[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """List AiHead-owned local skill entries across allowed local skill roots.

    Returns entries of the form ``{name, root, path, is_symlink}``.
    Only skills owned/installed by AiHead-Orchestrator (bundled canonical skills
    plus legacy aliases like ``herdr-master``) are returned. Unrelated user
    skills and built-in/system skill directories are strictly excluded.
    """
    owned_norm = {n.casefold() for n in aihead_owned_skill_names()}
    discovered: list[dict[str, Any]] = []
    for root in _resolve_local_skill_roots(roots):
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                name = validate_skill_name(entry.name)
            except ValueError:
                continue
            if name.casefold() not in owned_norm:
                continue
            is_symlink = entry.is_symlink()
            is_junction = _is_junction(entry)
            is_link = is_symlink or is_junction
            if is_link:
                # Include symlinks/junctions pointing to directories (or broken links),
                # skip symlinks to plain regular files.
                if entry.exists() and not entry.is_dir():
                    continue
            elif not entry.is_dir():
                continue
            entry_path = root / name
            discovered.append(
                {
                    "name": name,
                    "root": str(root),
                    "path": str(entry_path),
                    "is_symlink": is_link,
                }
            )
    return discovered


def uninstall_local_skills(
    paths_or_names: Iterable[str | Path],
    confirm: bool = False,
    *,
    roots: Iterable[Path | str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Safely uninstall AiHead-owned local skills from allowed user skill roots.

    Guardrails:
      * Requires ``confirm=True`` (raises ``ValueError`` otherwise).
      * Only removes skills owned/installed by AiHead-Orchestrator (bundled
        canonical skills plus legacy aliases like ``herdr-master``). Any
        unrelated user skill is rejected with an error and never touched.
      * Every target must resolve to a direct child inside an allowed user skill root
        (rejects path traversal, relative paths, non-direct children, and symlinks
        escaping the root via parent traversal).
      * For symlinks: calls ``unlink()`` ONLY — never deletes the target directory.
      * For regular directories: removes only that directory inside the allowed root.
    """
    if confirm is not True:
        raise ValueError("Confirmation required (confirm=True) to uninstall local skills")
    if isinstance(paths_or_names, (str, bytes, Path)):
        raise ValueError("paths_or_names must be an iterable of skill paths or names")

    owned_norm = {n.casefold() for n in aihead_owned_skill_names()}
    allowed_roots = _resolve_local_skill_roots(roots)
    allowed_roots_by_norm = {
        os.path.normcase(str(r)): r for r in allowed_roots
    }

    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_targets: set[str] = set()

    def _remove_direct_child(raw_input: str, root: Path, name: str) -> None:
        target = root / name
        if name.casefold() not in owned_norm:
            errors.append(
                {
                    "input": raw_input,
                    "path": str(target),
                    "error": f"Skill {name!r} is not owned by AiHead-Orchestrator",
                }
            )
            return
        norm_target = os.path.normcase(str(target))
        if norm_target in seen_targets:
            skipped.append(
                {"input": raw_input, "path": str(target), "reason": "duplicate"}
            )
            return
        seen_targets.add(norm_target)

        is_symlink = target.is_symlink()
        is_junction = _is_junction(target)
        is_link = is_symlink or is_junction
        if not is_link and not target.exists():
            skipped.append(
                {"input": raw_input, "path": str(target), "reason": "not_found"}
            )
            return

        if is_link:
            try:
                if is_junction and not is_symlink:
                    os.rmdir(target)
                else:
                    target.unlink()
            except OSError as exc:
                errors.append({"input": raw_input, "path": str(target), "error": str(exc)})
                return
            removed.append(
                {
                    "name": name,
                    "root": str(root),
                    "path": str(target),
                    "is_symlink": True,
                    "action": "unlinked",
                }
            )
            return

        if not target.is_dir():
            skipped.append(
                {"input": raw_input, "path": str(target), "reason": "not_a_skill_directory"}
            )
            return

        # Re-verify that the regular directory's resolved path stays a direct child of root.
        try:
            resolved_target = target.resolve(strict=True)
        except OSError as exc:
            errors.append({"input": raw_input, "path": str(target), "error": str(exc)})
            return
        if os.path.normcase(str(resolved_target.parent)) != os.path.normcase(
            str(root)
        ) or os.path.normcase(resolved_target.name) != os.path.normcase(name):
            errors.append(
                {
                    "input": raw_input,
                    "path": str(target),
                    "error": "Resolved target escapes allowed user skill root",
                }
            )
            return

        try:
            shutil.rmtree(target)
        except OSError as exc:
            errors.append({"input": raw_input, "path": str(target), "error": str(exc)})
            return
        removed.append(
            {
                "name": name,
                "root": str(root),
                "path": str(target),
                "is_symlink": False,
                "action": "removed",
            }
        )

    for item in paths_or_names:
        if not isinstance(item, (str, Path)):
            errors.append({"input": repr(item), "error": "Invalid skill identifier"})
            continue
        raw_str = str(item).strip()
        if not raw_str or "\x00" in raw_str:
            errors.append({"input": raw_str, "error": "Invalid empty or null-byte path"})
            continue

        is_path_like = (
            "/" in raw_str
            or "\\" in raw_str
            or raw_str.startswith("~")
            or raw_str in {".", ".."}
            or ".." in raw_str
        )

        if not is_path_like:
            try:
                safe_name = validate_skill_name(raw_str)
            except ValueError as exc:
                errors.append({"input": raw_str, "error": str(exc)})
                continue
            if safe_name.casefold() not in owned_norm:
                errors.append(
                    {
                        "input": raw_str,
                        "error": f"Skill {safe_name!r} is not owned by AiHead-Orchestrator",
                    }
                )
                continue
            matched_any = False
            for root in allowed_roots:
                candidate = root / safe_name
                if candidate.is_symlink() or _is_junction(candidate) or candidate.exists():
                    matched_any = True
                    _remove_direct_child(raw_str, root, safe_name)
            if not matched_any:
                skipped.append({"input": raw_str, "reason": "not_found"})
            continue

        # Path-like input: strictly validate no traversal and direct child of an allowed root.
        # Allow backslash separators on Windows (os.sep == "\\"), reject on POSIX.
        normalized_parts = raw_str.replace("\\", "/").split("/")
        candidate_raw = Path(raw_str)
        if (
            ".." in candidate_raw.parts
            or ".." in normalized_parts
            or (os.sep != "\\" and "\\" in raw_str)
        ):
            errors.append(
                {"input": raw_str, "error": "Path traversal is not allowed"}
            )
            continue

        expanded = candidate_raw.expanduser()
        if not expanded.is_absolute():
            errors.append(
                {"input": raw_str, "error": "Relative skill paths are not allowed"}
            )
            continue

        try:
            safe_name = validate_skill_name(expanded.name)
        except ValueError:
            errors.append(
                {"input": raw_str, "error": "Invalid skill directory name"}
            )
            continue

        # Check that no parent component itself is a symlink escaping into/out of root,
        # and that the canonical parent is strictly one of the allowed user skill roots.
        try:
            parent_resolved = expanded.parent.resolve(strict=True)
        except OSError:
            errors.append(
                {"input": raw_str, "error": "Skill parent directory is not an allowed user skill root"}
            )
            continue

        canonical_root = allowed_roots_by_norm.get(
            os.path.normcase(str(parent_resolved))
        )
        if canonical_root is None:
            errors.append(
                {"input": raw_str, "error": "Path is outside allowed user skill roots"}
            )
            continue

        _remove_direct_child(raw_str, canonical_root, safe_name)

    return {"removed": removed, "skipped": skipped, "errors": errors}


@dataclass(frozen=True)
class DiscoveredSkill:
    name: str
    description: str
    path: Path
    root: Path
    line_count: int
    source: str = "user"

    @property
    def uri(self) -> str:
        return f"{_SKILL_URI_PREFIX}{self.name}{_SKILL_URI_SUFFIX}"

    def to_metadata(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "uri": self.uri,
            "line_count": self.line_count,
            "source": self.source,
        }


class SkillDiscovery:
    """Read-only, path-traversal-safe scanner for SKILL.md directories."""

    def __init__(
        self,
        roots: Iterable[Path | str] | None = None,
        *,
        project_root: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self._explicit_roots = (
            [Path(r).expanduser() for r in roots] if roots is not None else None
        )
        self._project_root = project_root
        self._state_dir = Path(state_dir) if state_dir is not None else None

    def _root_entries(self) -> list[tuple[Path, str]]:
        if self._explicit_roots is not None:
            out: list[tuple[Path, str]] = []
            seen: set[Path] = set()
            for root in self._explicit_roots:
                try:
                    resolved = root.resolve()
                except OSError:
                    continue
                if resolved in seen or not resolved.is_dir():
                    continue
                seen.add(resolved)
                out.append((resolved, "custom"))
            return out
        return _default_skill_root_entries(self._project_root, state_dir=self._state_dir)

    def roots(self) -> list[Path]:
        return [root for root, _ in self._root_entries()]

    @staticmethod
    def _safe_skill_file(root: Path, name: str) -> Path | None:
        try:
            root_resolved = root.resolve()
        except OSError:
            return None
        skill_dir = root_resolved / name
        if skill_dir.is_symlink():
            try:
                if not skill_dir.resolve().is_relative_to(root_resolved):
                    return None
            except OSError:
                return None
        if not skill_dir.is_dir():
            return None
        skill_file = skill_dir / "SKILL.md"
        if skill_file.is_symlink():
            try:
                if not skill_file.resolve().is_relative_to(root_resolved):
                    return None
            except OSError:
                return None
        try:
            resolved_file = skill_file.resolve()
        except OSError:
            return None
        if not resolved_file.is_relative_to(root_resolved):
            return None
        if not resolved_file.is_file():
            return None
        return resolved_file

    def discover(self) -> list[DiscoveredSkill]:
        found: dict[str, DiscoveredSkill] = {}
        for root, source in self._root_entries():
            try:
                entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                try:
                    name = validate_skill_name(entry.name)
                except ValueError:
                    continue
                if name in found:
                    continue
                if source == "third_party":
                    from herdr_master.cockpit import skills_store

                    effective_state_dir = (
                        self._state_dir
                        if self._state_dir is not None
                        else (Path.home() / ".herdr-master" / "cockpit")
                    )
                    if not skills_store.is_skill_enabled(effective_state_dir, name):
                        continue
                skill_file = self._safe_skill_file(root, name)
                if skill_file is None:
                    continue
                try:
                    text = skill_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                found[name] = DiscoveredSkill(
                    name=name,
                    description=_extract_skill_description(text),
                    path=skill_file,
                    root=root,
                    line_count=len(text.splitlines()),
                    source=source,
                )
        return sorted(found.values(), key=lambda item: item.name.lower())

    def list_skills(self) -> list[dict[str, Any]]:
        return [item.to_metadata() for item in self.discover()]

    @staticmethod
    def _safe_overlay_file(root: Path, skill_dir: Path, subdir: str, name: str) -> Path | None:
        safe_key = validate_skill_name(name)
        try:
            root_resolved = root.resolve()
        except OSError:
            return None
        candidate = skill_dir / subdir / f"{safe_key}.md"
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
            return None
        return resolved

    @staticmethod
    def _safe_subpath_file(root: Path, skill_dir: Path, subpath: str) -> Path:
        raw = subpath.replace("\\", "/").strip()
        if not raw or raw.startswith("/") or "\x00" in raw:
            raise ValueError(f"Invalid skill subpath: {subpath!r}")
        parts = [p for p in raw.split("/") if p]
        if not parts or any(p in {".", ".."} for p in parts):
            raise ValueError(f"Path traversal rejected in skill subpath: {subpath!r}")
        try:
            root_resolved = root.resolve()
            skill_resolved = skill_dir.resolve()
        except OSError as exc:
            raise FileNotFoundError(f"Skill directory unavailable: {skill_dir}") from exc
        if not skill_resolved.is_relative_to(root_resolved):
            raise ValueError(f"Skill directory escapes root: {skill_dir}")
        cur = skill_resolved
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Symlink rejected in skill subpath: {subpath!r}")
        try:
            resolved = cur.resolve()
        except OSError as exc:
            raise FileNotFoundError(f"Skill subpath not found: {subpath!r}") from exc
        if not resolved.is_relative_to(skill_resolved) or not resolved.is_relative_to(root_resolved):
            raise ValueError(f"Path traversal rejected in skill subpath: {subpath!r}")
        if not resolved.is_file():
            raise FileNotFoundError(f"Skill subpath not found: {subpath!r}")
        return resolved

    def read_skill(
        self,
        name: str,
        *,
        harness: str | None = None,
        backend: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        safe_name = validate_skill_name(name)
        safe_backend = (
            validate_skill_name(backend.strip().lower())
            if isinstance(backend, str) and backend.strip()
            else "core"
        )
        safe_harness = (
            validate_skill_name(harness.strip().lower())
            if isinstance(harness, str) and harness.strip()
            else None
        )
        for root, source in self._root_entries():
            skill_file = self._safe_skill_file(root, safe_name)
            if skill_file is None:
                continue
            if source == "third_party":
                from . import skills_store

                effective_state_dir = (
                    self._state_dir
                    if self._state_dir is not None
                    else Path.home() / ".herdr-master" / "cockpit"
                )
                if not skills_store.is_skill_enabled(effective_state_dir, safe_name):
                    continue
            if path is not None and path.strip():
                target = self._safe_subpath_file(root, skill_file.parent, path)
                rel_path = target.resolve().relative_to(skill_file.parent.resolve()).as_posix()
                content = target.read_text(encoding="utf-8")
                return {
                    "name": safe_name,
                    "path": rel_path,
                    "uri": f"{_SKILL_URI_PREFIX}{safe_name}{_SKILL_URI_SUFFIX}",
                    "content": content,
                    "line_count": len(content.splitlines()),
                    "source": source,
                }
            text = skill_file.read_text(encoding="utf-8")
            description = _extract_skill_description(text)
            parts = [text.rstrip()]
            if safe_backend is not None:
                overlay = self._safe_overlay_file(root, skill_file.parent, "backends", safe_backend)
                overlay_text = overlay.read_text(encoding="utf-8").strip() if overlay else ""
                if not overlay_text and safe_backend == "core":
                    try:
                        from herdr_master.core import skill_resources

                        if safe_name in skill_resources.CANONICAL_SKILLS:
                            overlay_text = skill_resources.load_core_backend_overlay(safe_name).strip()
                    except Exception:
                        pass
                if overlay_text:
                    parts.append(overlay_text)
            if safe_harness is not None:
                overlay = self._safe_overlay_file(root, skill_file.parent, "harnesses", safe_harness)
                overlay_text = overlay.read_text(encoding="utf-8").strip() if overlay else ""
                if not overlay_text:
                    try:
                        from herdr_master.core import skill_resources

                        if safe_name in skill_resources.CANONICAL_SKILLS:
                            ov_path = skill_resources.get_harness_overlay(safe_name, safe_harness)
                            if ov_path is not None:
                                overlay_text = ov_path.read_text(encoding="utf-8").strip()
                    except Exception:
                        pass
                if overlay_text:
                    parts.append(overlay_text)
            composed = "\n\n".join(p for p in parts if p)
            if len(parts) > 1:
                composed += "\n"
            else:
                composed = text
            return {
                "name": safe_name,
                "description": description,
                "uri": f"{_SKILL_URI_PREFIX}{safe_name}{_SKILL_URI_SUFFIX}",
                "content": composed,
                "line_count": len(composed.splitlines()),
                "source": source,
            }
        raise FileNotFoundError(f"Skill {safe_name!r} not found")


_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "skills_list",
        "description": "List available Cockpit skills (metadata only for progressive disclosure).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "skills_read",
        "description": "Read the full SKILL.md content of a named skill (optionally composed with backend/harness overlays), or a specific file inside the skill directory via 'path'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill directory name."},
                "path": {"type": "string", "description": "Optional relative subpath inside the skill directory (e.g. 'references/guide.md')."},
                "backend": {"type": "string", "description": "Optional backend overlay (e.g. 'core')."},
                "harness": {"type": "string", "description": "Optional harness overlay (e.g. 'claude')."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "experts_list",
        "description": "List saved Cockpit experts (metadata only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Optional search query."},
                "tag": {"type": "string", "description": "Optional tag filter."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "experts_get",
        "description": "Get full details and instructions for a named Cockpit expert.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Expert slug/id or name."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "inbox_list",
        "description": "List Cockpit inbox items.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "inbox_post",
        "description": "Post a question, update, or blocker to the Cockpit inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["question", "update", "blocker"],
                    "default": "update",
                },
                "options": {
                    "type": "array",
                    "description": "Optional choices for question items.",
                },
                "recommended": {"type": "string"},
                "terminal": {"type": "string", "description": "Source terminal address."},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "plans_list",
        "description": "List Cockpit plans.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "plan_post",
        "description": "Post a plan to Cockpit for review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string", "description": "Markdown plan body."},
                "terminal": {"type": "string", "description": "Source terminal address."},
                "persona": {"type": "string"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "tasks_list",
        "description": "List tasks from the Cockpit task ledger.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "tasks_add",
        "description": "Add a task to the Cockpit task ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "objective": {"type": "string"},
                "info": {"type": "string"},
                "origin": {"type": "string", "default": "manual"},
                "status": {"type": "string", "default": "pending"},
            },
            "required": ["objective"],
            "additionalProperties": False,
        },
    },
    {
        "name": "tasks_delete",
        "description": "Delete a task from the Cockpit task ledger by task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_add",
        "description": "Store a cross-harness memory drawer (max 16 KB, deduplicated, rejects secrets).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "title": {"type": "string", "default": ""},
                "wing": {"type": "string", "default": "general"},
                "room": {"type": "string", "default": "notes"},
                "source": {"type": "string", "default": ""},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_search",
        "description": "Search cross-harness memory drawers using FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "wing": {"type": "string"},
                "room": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_get",
        "description": "Retrieve a single memory drawer by id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "drawer_id": {"type": "string"},
            },
            "required": ["drawer_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_list_rooms",
        "description": "List wings and rooms with drawer counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wing": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete a memory drawer by id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "drawer_id": {"type": "string"},
            },
            "required": ["drawer_id"],
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, *, data: Any = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


class CockpitMCPDispatcher:
    """MCP JSON-RPC 2.0 dispatcher backed by Cockpit stores and services."""

    def __init__(
        self,
        *,
        skills: SkillDiscovery | None = None,
        experts_store: Any = None,
        task_store: Any = None,
        memory_store: Any = None,
        state_dir: Path | str | None = None,
        services_getter: Callable[[], Any] | None = None,
        experts_service_resolver: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.skills = skills if skills is not None else SkillDiscovery()
        self.experts_store = experts_store
        self.task_store = task_store
        if memory_store is not None:
            self.memory_store = memory_store
        elif state_dir is not None:
            from .memory import SqliteMemoryStore

            self.memory_store = SqliteMemoryStore(Path(state_dir) / "memory")
        else:
            self.memory_store = None
        self._services_getter = services_getter
        self._experts_service_resolver = experts_service_resolver

    def _services(self) -> Any:
        return self._services_getter() if self._services_getter is not None else None

    async def _experts_service(self) -> Any:
        if self._experts_service_resolver is not None:
            return await self._experts_service_resolver()
        return None

    @staticmethod
    def tool_names() -> list[str]:
        return [tool["name"] for tool in _TOOL_DEFINITIONS]

    async def handle_message(self, payload: Any) -> dict[str, Any] | None:
        """Dispatch a single JSON-RPC 2.0 message.

        Returns a JSON-RPC response dict, or None for notifications (no id).
        """
        if not isinstance(payload, Mapping):
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Request must be a JSON object")

        has_id = "id" in payload
        req_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0":
            return _jsonrpc_error(req_id, JSONRPC_INVALID_REQUEST, "jsonrpc must be '2.0'")

        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(req_id, JSONRPC_INVALID_REQUEST, "method must be a non-empty string")

        params = payload.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, Mapping):
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "params must be an object")

        # Notifications do not receive a JSON-RPC response body.
        if method == "notifications/initialized" or (
            method.startswith("notifications/") and not has_id
        ):
            return None

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                    },
                }
                return _jsonrpc_result(req_id, result)

            if method == "ping":
                return _jsonrpc_result(req_id, {})

            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": list(_TOOL_DEFINITIONS)})

            if method == "tools/call":
                result = await self._handle_tool_call(params)
                return _jsonrpc_result(req_id, result)

            if method == "resources/list":
                result = await self._handle_resources_list()
                return _jsonrpc_result(req_id, result)

            if method == "resources/read":
                result = await self._handle_resources_read(params)
                return _jsonrpc_result(req_id, result)

            return _jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")
        except _RPCError as exc:
            return _jsonrpc_error(req_id, exc.code, str(exc))
        except Exception as exc:
            return _jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, str(exc))

    async def _list_experts_dicts(
        self, *, q: str | None = None, tag: str | None = None, include_instructions: bool = False
    ) -> list[dict[str, Any]]:
        svc = await self._experts_service()
        if svc is not None:
            experts = await svc.list_experts(q=q, tag=tag)
        elif self.experts_store is not None:
            experts = self.experts_store.list_experts(q=q, tag=tag)
        else:
            return []
        return [
            item.to_dict(include_instructions=include_instructions)
            if hasattr(item, "to_dict")
            else dict(item)
            for item in experts
        ]

    async def _get_expert_dict(self, name: str) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        cleaned = name.strip()
        svc = await self._experts_service()
        if svc is not None:
            try:
                expert = await svc.get_expert(cleaned)
                return expert.to_dict(include_instructions=True) if hasattr(expert, "to_dict") else dict(expert)
            except Exception:
                # Fallback: allow lookup by display name (case-insensitive) if slug lookup failed.
                for item in await svc.list_experts():
                    item_dict = item.to_dict(include_instructions=True) if hasattr(item, "to_dict") else dict(item)
                    if str(item_dict.get("name", "")).lower() == cleaned.lower():
                        return item_dict
                raise
        if self.experts_store is not None:
            try:
                expert = self.experts_store.get_expert(cleaned)
                return expert.to_dict(include_instructions=True)
            except Exception:
                # Fallback: allow lookup by display name (case-insensitive) if slug lookup failed.
                for item in self.experts_store.list_experts():
                    if getattr(item, "name", "").lower() == cleaned.lower():
                        return item.to_dict(include_instructions=True)
                raise
        raise FileNotFoundError(f"Expert {cleaned!r} not found")

    async def _handle_resources_list(self) -> dict[str, Any]:
        resources: list[dict[str, Any]] = []
        for skill in self.skills.discover():
            resources.append(
                {
                    "uri": skill.uri,
                    "name": f"skill:{skill.name}",
                    "description": skill.description,
                    "mimeType": "text/markdown",
                }
            )
        for expert in await self._list_experts_dicts(include_instructions=False):
            expert_id = str(expert.get("id") or expert.get("name") or "").strip()
            if not expert_id:
                continue
            resources.append(
                {
                    "uri": f"{_EXPERT_URI_PREFIX}{expert_id}",
                    "name": f"expert:{expert_id}",
                    "description": str(expert.get("description") or expert.get("name") or ""),
                    "mimeType": "application/json",
                }
            )
        return {"resources": resources}

    async def _handle_resources_read(self, params: Mapping[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            raise _RPCError(JSONRPC_INVALID_PARAMS, "uri must be a non-empty string")
        uri = uri.strip()

        if uri.startswith(_SKILL_URI_PREFIX) and uri.endswith(_SKILL_URI_SUFFIX):
            raw_name = uri[len(_SKILL_URI_PREFIX) : -len(_SKILL_URI_SUFFIX)]
            try:
                skill = self.skills.read_skill(raw_name)
            except (ValueError, FileNotFoundError) as exc:
                raise _RPCError(JSONRPC_INVALID_PARAMS, str(exc)) from exc
            return {
                "contents": [
                    {
                        "uri": skill["uri"],
                        "mimeType": "text/markdown",
                        "text": skill["content"],
                    }
                ]
            }

        if uri.startswith(_EXPERT_URI_PREFIX):
            raw_name = uri[len(_EXPERT_URI_PREFIX) :]
            if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
                raise _RPCError(JSONRPC_INVALID_PARAMS, f"Invalid expert URI: {uri!r}")
            try:
                expert = await self._get_expert_dict(raw_name)
            except Exception as exc:
                raise _RPCError(JSONRPC_INVALID_PARAMS, str(exc)) from exc
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(expert, ensure_ascii=False, indent=2),
                    }
                ]
            }

        raise _RPCError(JSONRPC_INVALID_PARAMS, f"Unsupported resource URI: {uri!r}")

    async def _handle_tool_call(self, params: Mapping[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _RPCError(JSONRPC_INVALID_PARAMS, "Tool name must be a non-empty string")
        args = params.get("arguments")
        if args is None:
            args = {}
        elif not isinstance(args, Mapping):
            raise _RPCError(JSONRPC_INVALID_PARAMS, "Tool arguments must be an object")

        if name not in self.tool_names():
            raise _RPCError(JSONRPC_INVALID_PARAMS, f"Unknown tool: {name}")

        try:
            data = await self._call_tool(name, args)
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }

        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "structuredContent": data,
            "isError": False,
        }

    async def _call_tool(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if name == "skills_list":
            return {"skills": self.skills.list_skills()}

        if name == "skills_read":
            skill_name = args.get("name")
            if not isinstance(skill_name, str):
                raise ValueError("name must be a string")
            subpath = args.get("path")
            backend = args.get("backend")
            harness = args.get("harness")
            if subpath is not None and not isinstance(subpath, str):
                raise ValueError("path must be a string")
            if backend is not None and not isinstance(backend, str):
                raise ValueError("backend must be a string")
            if harness is not None and not isinstance(harness, str):
                raise ValueError("harness must be a string")
            return self.skills.read_skill(
                skill_name, harness=harness, backend=backend, path=subpath
            )

        if name == "experts_list":
            q = args.get("q")
            tag = args.get("tag")
            if q is not None and not isinstance(q, str):
                raise ValueError("q must be a string")
            if tag is not None and not isinstance(tag, str):
                raise ValueError("tag must be a string")
            return {"experts": await self._list_experts_dicts(q=q, tag=tag)}

        if name == "experts_get":
            expert_name = args.get("name")
            if not isinstance(expert_name, str):
                raise ValueError("name must be a string")
            return {"expert": await self._get_expert_dict(expert_name)}

        if name == "inbox_list":
            svc = self._require_services()
            return await svc.list_inbox()

        if name == "inbox_post":
            svc = self._require_services()
            title = args.get("title")
            body = args.get("body")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("title must be a non-empty string")
            if not isinstance(body, str) or not body.strip():
                raise ValueError("body must be a non-empty string")
            kind = args.get("kind") or "update"
            payload: dict[str, Any] = {
                "title": title.strip(),
                "body": body.strip(),
                "kind": kind,
            }
            if args.get("options") is not None:
                payload["options"] = args["options"]
            if args.get("recommended") is not None:
                payload["recommended"] = args["recommended"]
            if args.get("terminal") is not None:
                payload["source_terminal"] = args["terminal"]
            item = await svc.create_inbox(payload)
            return {"item": item}

        if name == "plans_list":
            svc = self._require_services()
            return await svc.list_plans()

        if name == "plan_post":
            svc = self._require_services()
            title = args.get("title")
            content = args.get("content")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("title must be a non-empty string")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content must be a non-empty string")
            payload = {
                "title": title.strip(),
                "plan": content,
            }
            if args.get("terminal") is not None:
                payload["source_terminal"] = args["terminal"]
            if args.get("persona") is not None:
                payload["persona"] = args["persona"]
            plan = await svc.create_plan(payload)
            return {"plan": plan}

        if name == "tasks_list":
            if self.task_store is None:
                raise RuntimeError("Task store unavailable")
            svc = self._services()
            if svc is not None and hasattr(svc, "list_tasks_async"):
                tasks = await svc.list_tasks_async(self.task_store)
            else:
                tasks = self.task_store.list()
            return {"tasks": tasks}

        if name == "tasks_add":
            if self.task_store is None:
                raise RuntimeError("Task store unavailable")
            objective = args.get("objective")
            if not isinstance(objective, str) or not objective.strip():
                raise ValueError("objective must be a non-empty string")
            info = args.get("info")
            if info is not None and not isinstance(info, str):
                raise ValueError("info must be a string")
            origin = args.get("origin") or "manual"
            if not isinstance(origin, str):
                raise ValueError("origin must be a string")
            status = args.get("status") or "pending"
            if not isinstance(status, str):
                raise ValueError("status must be a string")
            svc = self._services()
            if svc is not None and hasattr(svc, "record_task_async"):
                task = await svc.record_task_async(
                    self.task_store,
                    objective.strip(),
                    session_address=None,
                    origin=origin,
                    status=status,
                    info=info.strip() if isinstance(info, str) and info.strip() else None,
                )
            else:
                task = self.task_store.record(
                    objective.strip(),
                    session_address=None,
                    origin=origin,
                    status=status,
                    info=info.strip() if isinstance(info, str) and info.strip() else None,
                )
            return {"task": task}

        if name == "tasks_delete":
            if self.task_store is None:
                raise RuntimeError("Task store unavailable")
            task_id = args.get("task_id")
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValueError("task_id must be a non-empty string")
            svc = self._services()
            if svc is not None and hasattr(svc, "delete_task_async"):
                deleted = await svc.delete_task_async(self.task_store, task_id.strip())
            else:
                deleted = self.task_store.delete(task_id.strip())
            if not deleted:
                raise FileNotFoundError(f"Task {task_id.strip()!r} not found")
            return {"deleted": task_id.strip()}

        if name == "memory_add":
            store = self._require_memory_store()
            content = args.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content must be a non-empty string")
            tags = args.get("tags")
            if tags is not None and not isinstance(tags, list):
                raise ValueError("tags must be a list of strings")
            drawer = store.add_drawer(
                content=content,
                title=str(args.get("title") or ""),
                wing=str(args.get("wing") or "general"),
                room=str(args.get("room") or "notes"),
                source=str(args.get("source") or "mcp"),
                tags=tags,
            )
            return {"drawer": drawer}

        if name == "memory_search":
            store = self._require_memory_store()
            query = str(args.get("query") or "")
            wing = args.get("wing")
            room = args.get("room")
            limit = args.get("limit", 20)
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise ValueError("limit must be an integer")
            drawers = store.search_drawers(
                query,
                wing=str(wing) if isinstance(wing, str) and wing.strip() else None,
                room=str(room) if isinstance(room, str) and room.strip() else None,
                limit=limit,
            )
            return {"drawers": drawers}

        if name == "memory_get":
            store = self._require_memory_store()
            drawer_id = args.get("drawer_id")
            if not isinstance(drawer_id, str) or not drawer_id.strip():
                raise ValueError("drawer_id must be a non-empty string")
            drawer = store.get_drawer(drawer_id.strip())
            if drawer is None:
                raise FileNotFoundError(f"Memory drawer {drawer_id.strip()!r} not found")
            return {"drawer": drawer}

        if name == "memory_list_rooms":
            store = self._require_memory_store()
            wing = args.get("wing")
            rooms = store.list_rooms(
                wing=str(wing) if isinstance(wing, str) and wing.strip() else None
            )
            return {"rooms": rooms}

        if name == "memory_delete":
            store = self._require_memory_store()
            drawer_id = args.get("drawer_id")
            if not isinstance(drawer_id, str) or not drawer_id.strip():
                raise ValueError("drawer_id must be a non-empty string")
            deleted = store.delete_drawer(drawer_id.strip())
            if not deleted:
                raise FileNotFoundError(f"Memory drawer {drawer_id.strip()!r} not found")
            return {"deleted": drawer_id.strip()}

        raise ValueError(f"Unknown tool: {name}")

    def _require_memory_store(self) -> Any:
        if self.memory_store is None:
            from .memory import SqliteMemoryStore

            self.memory_store = SqliteMemoryStore()
        return self.memory_store

    def _require_services(self) -> Any:
        svc = self._services()
        if svc is None:
            raise RuntimeError("Cockpit services unavailable")
        return svc


class _RPCError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


# --- Phase 2: Harness MCP Auto-Wiring & Non-Destructive Config Registration ---


def _normalize_harness(harness: str) -> str:
    if not isinstance(harness, str):
        raise ValueError("harness must be a string")
    cleaned = harness.strip().lower()
    if cleaned not in SUPPORTED_MCP_HARNESSES:
        raise ValueError(
            f"Unsupported harness {harness!r}; expected one of: {', '.join(SUPPORTED_MCP_HARNESSES)}"
        )
    return cleaned


def build_mcp_env(
    endpoint_url: str,
    *,
    token: str | None = None,
    token_env_var: str = MCP_TOKEN_ENV,
) -> dict[str, str]:
    """Build environment variables for a launched harness to reach Cockpit MCP."""
    normalized_url = _normalize_mcp_url(endpoint_url, preserve_explicit_path=True)
    env: dict[str, str] = {MCP_URL_ENV: normalized_url}
    if isinstance(token, str) and token.strip():
        env[token_env_var] = token.strip()
    return env


def build_mcp_server_entry(
    harness: str,
    endpoint_url: str,
    *,
    token_env_var: str = MCP_TOKEN_ENV,
) -> dict[str, Any]:
    """Build a harness-specific MCP server config entry referencing an env var token.

    Raw bearer tokens are intentionally NOT embedded in config entries so they
    are never persisted to disk or leaked into logs/UI.
    """
    h = _normalize_harness(harness)
    normalized_url = _normalize_mcp_url(endpoint_url, preserve_explicit_path=True)
    if h == "codex":
        return {
            "url": normalized_url,
            "bearer_token_env_var": token_env_var,
        }
    if h in {"opencode", "kilo"}:
        return {
            "type": "remote",
            "url": normalized_url,
            "headers": {"Authorization": f"Bearer {{env:{token_env_var}}}"},
            "enabled": True,
        }
    if h in {"claude", "agy"}:
        return {
            "type": "http",
            "url": normalized_url,
            "headers": {"Authorization": f"Bearer ${{{token_env_var}}}"},
        }
    # hermes, pi
    return {
        "url": normalized_url,
        "headers": {"Authorization": f"Bearer ${{{token_env_var}}}"},
    }


def harness_mcp_config_path(
    harness: str,
    *,
    home: Path | None = None,
    project_root: Path | None = None,
) -> tuple[Path, str, str]:
    """Return ``(config_path, format, servers_key)`` for a supported harness."""
    h = _normalize_harness(harness)
    base = home if home is not None else Path.home()
    if h == "claude":
        return base / ".claude.json", "json", "mcpServers"
    if h == "agy":
        return base / ".gemini" / "antigravity" / "mcp_config.json", "json", "mcpServers"
    if h == "hermes":
        return base / ".hermes" / "mcp.json", "json", "mcpServers"
    if h == "pi":
        return base / ".pi" / "agent" / "mcp.json", "json", "mcpServers"
    if h == "opencode":
        root = project_root if project_root is not None else (base / ".config" / "opencode")
        return root / "opencode.json", "json", "mcp"
    if h == "kilo":
        root = project_root if project_root is not None else (base / ".config" / "kilo")
        return root / "kilo.json", "json", "mcp"
    # codex
    return base / ".codex" / "config.toml", "toml", "mcp_servers"


def merge_mcp_config_dict(
    existing: Mapping[str, Any] | None,
    *,
    servers_key: str,
    server_name: str,
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    """Non-destructively merge an MCP server entry into an existing JSON config dict."""
    merged: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    existing_servers = merged.get(servers_key)
    if isinstance(existing_servers, Mapping):
        servers_copy: dict[str, Any] = dict(existing_servers)
    else:
        servers_copy = {}
    servers_copy[server_name] = dict(entry)
    merged[servers_key] = servers_copy
    return merged


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``path`` via a sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _upsert_codex_toml_section(
    existing_text: str,
    *,
    server_name: str,
    endpoint_url: str,
    token_env_var: str,
) -> str:
    """Non-destructively insert or update ``[mcp_servers.<server_name>]`` in TOML text."""
    header = f"[mcp_servers.{server_name}]"
    new_block = (
        f"{header}\n"
        f'url = {json.dumps(endpoint_url)}\n'
        f'bearer_token_env_var = {json.dumps(token_env_var)}\n'
    )
    if not existing_text.strip():
        return new_block

    pattern = re.compile(
        rf"(?ms)^{re.escape(header)}\s*\n.*?(?=^\[|\Z)"
    )
    if pattern.search(existing_text):
        return pattern.sub(new_block, existing_text, count=1)

    sep = "" if existing_text.endswith("\n\n") else ("\n" if existing_text.endswith("\n") else "\n\n")
    return f"{existing_text}{sep}{new_block}"


def register_harness_mcp_config(
    harness: str,
    endpoint_url: str,
    *,
    home: Path | None = None,
    project_root: Path | None = None,
    server_name: str = MCP_SERVER_NAME,
    token_env_var: str = MCP_TOKEN_ENV,
) -> dict[str, Any]:
    """Non-destructively register Cockpit's MCP server in a harness config file.

    Preserves all unrelated top-level keys and existing MCP server entries.
    Writes atomically via temp file + ``os.replace``. Never persists raw tokens.
    """
    h = _normalize_harness(harness)
    normalized_url = _normalize_mcp_url(endpoint_url, preserve_explicit_path=True)
    config_path, fmt, servers_key = harness_mcp_config_path(
        h, home=home, project_root=project_root
    )
    entry = build_mcp_server_entry(h, normalized_url, token_env_var=token_env_var)

    lock_path = config_path.with_name(f"{config_path.name}.mcp.lock")
    with file_lock(lock_path):
        if fmt == "json":
            existing: dict[str, Any] = {}
            if config_path.exists():
                raw = config_path.read_text(encoding="utf-8")
                if raw.strip():
                    loaded = json.loads(raw)
                    if not isinstance(loaded, dict):
                        raise ValueError(f"Expected JSON object in {config_path}")
                    existing = loaded
            merged = merge_mcp_config_dict(
                existing,
                servers_key=servers_key,
                server_name=server_name,
                entry=entry,
            )
            _atomic_write_text(config_path, json.dumps(merged, indent=2) + "\n")
        else:
            existing_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
            updated = _upsert_codex_toml_section(
                existing_text,
                server_name=server_name,
                endpoint_url=normalized_url,
                token_env_var=token_env_var,
            )
            _atomic_write_text(config_path, updated)

    return {
        "harness": h,
        "config_path": str(config_path),
        "format": fmt,
        "server_name": server_name,
        "servers_key": servers_key,
        "url": normalized_url,
        "registered": True,
    }


def build_launch_mcp_wiring(
    *,
    harness: str,
    override_url: str | None = None,
    remote_cockpit_url: str | None = None,
    local_port: int = 7420,
    local_host: str = "127.0.0.1",
    token: str | None = None,
    auto_register: bool = False,
    home: Path | None = None,
    project_root: Path | None = None,
    server_name: str = MCP_SERVER_NAME,
    token_env_var: str = MCP_TOKEN_ENV,
    redact_token: bool = False,
) -> dict[str, Any]:
    """Resolve endpoint (Docker-first) and build MCP wiring for a launched harness."""
    h = _normalize_harness(harness)
    endpoint = resolve_mcp_endpoint(
        override_url=override_url,
        remote_cockpit_url=remote_cockpit_url,
        local_port=local_port,
        local_host=local_host,
    )
    entry = build_mcp_server_entry(h, endpoint["url"], token_env_var=token_env_var)
    env = build_mcp_env(
        endpoint["url"],
        token=None if redact_token else token,
        token_env_var=token_env_var,
    )
    config_path: str | None = None
    registered = False
    if auto_register:
        reg = register_harness_mcp_config(
            h,
            endpoint["url"],
            home=home,
            project_root=project_root,
            server_name=server_name,
            token_env_var=token_env_var,
        )
        config_path = reg["config_path"]
        registered = True
    else:
        path, _, _ = harness_mcp_config_path(h, home=home, project_root=project_root)
        config_path = str(path)

    return {
        "harness": h,
        "url": endpoint["url"],
        "mode": endpoint["mode"],
        "server_name": server_name,
        "token_env_var": token_env_var,
        "token_configured": bool(isinstance(token, str) and token.strip()),
        "env": env,
        "entry": entry,
        "config_path": config_path,
        "registered": registered,
    }
