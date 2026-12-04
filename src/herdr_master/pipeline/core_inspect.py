"""Display-only Core inspection terminals. No pane placement and no approval source."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import tempfile
from pathlib import Path

INSPECT_TYPES = ("Plan", "Update", "Info", "Q")
MAX_INSPECT_BYTES = 1024 * 1024
_VIEWS = {"Q": "question", "Plan": "plan", "Update": "update", "Info": "info"}
_NAMES = {"Q": "Q", "Plan": "Plan", "Update": "Update", "Info": "Info"}


def inspection_argv(
    script: Path, file: Path, parent: str, kind: str, request_id: str, tag: str,
) -> list[str]:
    """Fixed helper argv. Never includes --answer and never launches herdr or Ovis."""
    if kind not in INSPECT_TYPES:
        raise ValueError(f"type must be one of {', '.join(INSPECT_TYPES)}")
    if not parent.strip() or not request_id.strip() or not tag.strip():
        raise ValueError("parent, request id, and tag are required")
    argv = [
        str(script), "--file", str(file), "--to", parent, "--tag", tag,
        "--tab-id", request_id, "--type", kind, "--backend", "core",
        "--display-only",
    ]
    if "--answer" in argv:
        raise ValueError("inspection argv must not include --answer")
    return argv


def inspection_name(kind: str, request_id: str) -> str:
    if kind not in INSPECT_TYPES:
        raise ValueError(f"type must be one of {', '.join(INSPECT_TYPES)}")
    return f"{_NAMES[kind]}-{request_id}"


def inspection_labels(
    kind: str, request_id: str, extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Free-form hints a herdr-app mod can see. hc does not interpret them."""
    if kind not in INSPECT_TYPES or not request_id.strip():
        raise ValueError("type and request id are required")
    labels = {
        "herdr.role": "inspector",
        "herdr.task": request_id,
        "aihead.view": _VIEWS[kind],
        "aihead.request": request_id,
    }
    if extra:
        labels.update(extra)
    if labels.get("herdr.role") != "inspector":
        raise ValueError("inspection role is fixed")
    return labels


def owned_file(path: Path, limit: int = MAX_INSPECT_BYTES) -> tuple[Path, bytes]:
    """Read one absolute, owned, regular file. Refuse symlinks and traversal."""
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise ValueError("path must be absolute and canonical")
    real = Path(os.path.realpath(path))
    if real != path:
        raise ValueError("path must not contain symlinks")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("file must be a regular file owned by the caller")
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("file is too large")
    return real, content


def private_snapshot(content: bytes) -> Path:
    """Write already-read bytes to a new 0600 file in a 0700 directory."""
    directory = Path(tempfile.mkdtemp(prefix="aihead-inspect-"))
    os.chmod(directory, 0o700)
    path = directory / "snapshot.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        written = os.write(fd, content)
        if written != len(content):
            raise ValueError("inspection snapshot was not fully written")
        os.fsync(fd)
    finally:
        os.close(fd)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("inspection snapshot is not a private regular file")
    return path


def _parent_generation(parent: dict, parent_id: str) -> int:
    created = parent.get("created_ms")
    if (
        parent.get("address") != parent_id
        or parent.get("state") != "live"
        or type(created) is not int
        or created < 0
    ):
        raise ValueError("Core parent is absent or replaced")
    return created


def remove_snapshot(path: Path | None) -> None:
    """Remove one private snapshot and its directory. Never follow symlinks."""
    if path is None:
        return
    directory = path.parent
    if path.name != "snapshot.md" or not directory.name.startswith("aihead-inspect-"):
        raise ValueError("refusing to remove a non-snapshot path")
    if path.is_symlink() or directory.is_symlink():
        raise ValueError("refusing to remove a symlink snapshot")
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    try:
        directory.rmdir()
    except FileNotFoundError:
        pass


async def start_core_inspection(file: Path, kind: str) -> dict:
    """Start the existing helper under the live $HC_TERMINAL_ID. Does not place a pane."""
    from herdr_master.core import skill_resources
    from herdr_master.herdr import core_client

    parent_id = os.environ.get("HC_TERMINAL_ID", "").strip()
    if not parent_id:
        raise ValueError("HC_TERMINAL_ID is required")
    target, content = owned_file(file)
    digest = hashlib.sha256(content).hexdigest()
    parent = await core_client.request(
        "terminal.get", {"terminal": parent_id}, timeout=10.0,
    )
    if not isinstance(parent, dict):
        raise ValueError("Core parent is absent or replaced")
    generation = _parent_generation(parent, parent_id)
    snapshot = private_snapshot(content)
    address = None
    verified = False
    try:
        request_id = secrets.token_hex(8)
        script = skill_resources.get_herdr_ask_script()
        argv = inspection_argv(
            script, snapshot, parent_id, kind, request_id,
            f"aihead {kind} {request_id} {digest}",
        )
        argv.append("--consume-snapshot")
        if str(target) in argv:
            raise ValueError("inspection argv must not reopen the caller path")
        identity = await core_client.terminal_run(
            argv,
            cwd=str(snapshot.parent),
            name=inspection_name(kind, request_id),
            labels=inspection_labels(kind, request_id),
            parent=parent_id,
            no_parent=False,
            wait=False,
            timeout=10.0,
        )
        if isinstance(identity, dict) and isinstance(identity.get("address"), str):
            address = identity.get("address")
        if (
            not isinstance(identity, dict)
            or identity.get("state") != "live"
            or identity.get("parent") != parent_id
            or not isinstance(address, str)
            or not address.strip()
        ):
            raise ValueError("inspection terminal is not live under the coordinator")
        try:
            parent_after = await core_client.request(
                "terminal.get", {"terminal": parent_id}, timeout=10.0,
            )
        except Exception as exc:
            raise ValueError("Core parent is absent or replaced") from exc
        if (
            not isinstance(parent_after, dict)
            or _parent_generation(parent_after, parent_id) != generation
        ):
            raise ValueError("Core parent is absent or replaced")
        verified = True
        return {
            "request_id": request_id,
            "terminal_id": address,
            "type": kind,
            "file": str(target),
            "digest": digest,
            "state": "live",
            "placed": False,
        }
    finally:
        if not verified:
            if isinstance(address, str) and address.strip():
                try:
                    await core_client.terminal_kill(address)
                finally:
                    remove_snapshot(snapshot)
            else:
                remove_snapshot(snapshot)
