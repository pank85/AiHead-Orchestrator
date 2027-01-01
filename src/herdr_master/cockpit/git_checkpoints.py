"""Lightweight git checkpoint, diff, and rollback helpers for Cockpit."""

from __future__ import annotations

import re
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CHECKPOINT_PREFIX = "refs/aihead/checkpoints/"
MAX_DIFF_BYTES = 50 * 1024
_GIT_TIMEOUT = 15.0
_LABEL_SAFE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_BAD_REF_CHARS = ("..", "~", "^", ":", "?", "*", "[", "\\", "\x00", " ", "\t", "\n", "\r")


class GitCheckpointError(ValueError):
    """Raised when a git checkpoint/diff/rollback request is invalid or fails."""


def _run_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise GitCheckpointError("git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitCheckpointError(f"git {args[0]} timed out") from exc


def _validate_repo(cwd: str | Path) -> Path:
    if not isinstance(cwd, (str, Path)) or not str(cwd).strip():
        raise GitCheckpointError("cwd must be a non-empty path")
    repo = Path(cwd).expanduser().resolve()
    if not repo.exists() or not repo.is_dir():
        raise GitCheckpointError(f"Directory does not exist: {repo}")
    res = _run_git(repo, ["rev-parse", "--show-toplevel"])
    if res.returncode != 0:
        raise GitCheckpointError(f"Not a git repository: {repo}")
    toplevel = res.stdout.strip()
    return Path(toplevel).resolve() if toplevel else repo


def _validate_base_ref(base_ref: str) -> str:
    ref = (base_ref or "HEAD").strip()
    if not ref or ref.startswith("-") or any(ch in ref for ch in ("\x00", "\n", "\r")):
        raise GitCheckpointError(f"Invalid git ref: {base_ref!r}")
    return ref


def _validate_checkpoint_ref(ref: str) -> str:
    if not isinstance(ref, str) or not ref.startswith(CHECKPOINT_PREFIX):
        raise GitCheckpointError(
            f"Checkpoint ref must start with {CHECKPOINT_PREFIX!r}"
        )
    suffix = ref[len(CHECKPOINT_PREFIX) :]
    if not suffix or any(bad in ref for bad in _BAD_REF_CHARS):
        raise GitCheckpointError(f"Invalid checkpoint ref: {ref!r}")
    return ref


def _sanitize_label(label: str) -> str:
    slug = _LABEL_SAFE_RE.sub("-", (label or "").strip()).strip("-._")
    return slug[:32]


def create_checkpoint(cwd: str | Path, label: str = "") -> dict[str, Any]:
    """Create a lightweight checkpoint ref without modifying the active branch."""
    repo = _validate_repo(cwd)
    clean_label = (label or "").strip() if isinstance(label, str) else ""

    stash_args = ["stash", "create"]
    if clean_label:
        stash_args.append(clean_label)
    stash_res = _run_git(repo, stash_args)
    if stash_res.returncode != 0:
        raise GitCheckpointError(
            stash_res.stderr.strip() or "git stash create failed"
        )

    stash_sha = stash_res.stdout.strip()
    dirty = bool(stash_sha)
    if dirty:
        sha = stash_sha
    else:
        head_res = _run_git(repo, ["rev-parse", "HEAD"])
        if head_res.returncode != 0 or not head_res.stdout.strip():
            raise GitCheckpointError(
                head_res.stderr.strip() or "Repository has no HEAD commit"
            )
        sha = head_res.stdout.strip()

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rand = secrets.token_hex(3)
    slug = _sanitize_label(clean_label)
    ref_id = f"{ts}-{rand}-{slug}" if slug else f"{ts}-{rand}"
    ref = f"{CHECKPOINT_PREFIX}{ref_id}"

    upd = _run_git(repo, ["update-ref", ref, sha])
    if upd.returncode != 0:
        raise GitCheckpointError(upd.stderr.strip() or f"Failed to create ref {ref}")

    return {
        "ref": ref,
        "sha": sha,
        "label": clean_label,
        "dirty": dirty,
        "cwd": str(repo),
    }


def list_checkpoints(cwd: str | Path) -> list[dict[str, str]]:
    """List saved checkpoint refs in the repository, newest first."""
    repo = _validate_repo(cwd)
    fmt = "%(refname)\t%(objectname:short)\t%(objectname)\t%(creatordate:iso-strict)\t%(subject)"
    res = _run_git(
        repo,
        ["for-each-ref", "--sort=-creatordate", f"--format={fmt}", CHECKPOINT_PREFIX],
    )
    if res.returncode != 0:
        raise GitCheckpointError(res.stderr.strip() or "Failed to list checkpoints")

    items: list[dict[str, str]] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 4)
        if len(parts) < 5:
            continue
        ref, short_sha, sha, created_at, subject = parts
        items.append(
            {
                "ref": ref,
                "short_sha": short_sha,
                "sha": sha,
                "created_at": created_at,
                "subject": subject,
            }
        )
    return items


def get_diff(
    cwd: str | Path,
    base_ref: str = "HEAD",
    max_bytes: int = MAX_DIFF_BYTES,
) -> dict[str, Any]:
    """Return changed files (--stat and --name-status) and truncated unified diff."""
    repo = _validate_repo(cwd)
    ref = _validate_base_ref(base_ref)

    stat_res = _run_git(repo, ["diff", "--stat", ref, "--"])
    if stat_res.returncode != 0:
        raise GitCheckpointError(stat_res.stderr.strip() or f"git diff failed for {ref}")

    ns_res = _run_git(repo, ["diff", "--name-status", ref, "--"])
    files: list[dict[str, str]] = []
    if ns_res.returncode == 0:
        for line in ns_res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2:
                files.append({"status": parts[0].strip(), "path": parts[1].strip()})

    diff_res = _run_git(repo, ["diff", ref, "--"])
    raw_diff = diff_res.stdout or ""
    raw_bytes = raw_diff.encode("utf-8", errors="replace")
    truncated = len(raw_bytes) > max_bytes
    if truncated:
        diff_text = raw_bytes[:max_bytes].decode("utf-8", errors="ignore")
    else:
        diff_text = raw_diff

    return {
        "cwd": str(repo),
        "base_ref": ref,
        "stat": stat_res.stdout.strip(),
        "files": files,
        "diff": diff_text,
        "truncated": truncated,
    }


def rollback_to_checkpoint(cwd: str | Path, ref: str) -> dict[str, Any]:
    """Restore working tree files from a validated checkpoint ref."""
    repo = _validate_repo(cwd)
    valid_ref = _validate_checkpoint_ref(ref)

    verify = _run_git(repo, ["rev-parse", "--verify", "--quiet", valid_ref])
    if verify.returncode != 0 or not verify.stdout.strip():
        raise GitCheckpointError(f"Checkpoint ref not found: {valid_ref}")

    checkout = _run_git(repo, ["checkout", valid_ref, "--", "."])
    if checkout.returncode != 0:
        raise GitCheckpointError(
            checkout.stderr.strip() or f"Failed to restore from {valid_ref}"
        )

    return {
        "cwd": str(repo),
        "ref": valid_ref,
        "sha": verify.stdout.strip(),
        "restored": True,
    }
