"""Local host qualification for durable Cockpit reminders (v1 scope).

Remote/Core host mutation is deliberately not emulated here.  Callers must
qualify the selected host before reading or writing reminder state; unqualified
hosts are reported as unavailable instead of falling back to local files.
"""
from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from herdr_master.cockpit.fs_lock import file_lock
from herdr_master.cockpit.reminders import (
    HOST_OP_SCHEMA,
    LOCK_FILENAME,
    REMINDER_FILENAME,
    ReminderHostCapability,
    Unqualified,
)

HOST_OP_SCHEMA_NAME = "ReminderHostOpV1"


def canonical_scope(
    *, host: str, core_identity: str, project_root: str | Path
) -> tuple[str, str, str]:
    return (
        str(host).strip().lower(),
        str(core_identity).strip(),
        str(Path(project_root).resolve()),
    )


def probe(directory: str | Path) -> dict[str, Any]:
    """Self-test advisory locking and same-directory atomic replacement."""
    root = Path(directory)
    orchestration = root / ".orchestration"
    try:
        orchestration.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(orchestration, 0o700)
        except OSError:
            pass
        lock_path = orchestration / LOCK_FILENAME
        lock_ok = False
        replace_ok = False
        try:
            with file_lock(lock_path, shared=True):
                pass
            with file_lock(lock_path, shared=False):
                pass
            lock_ok = True
        except Exception:
            lock_ok = False
        try:
            fd, name = tempfile.mkstemp(
                prefix=".cockpit-reminder-probe.", dir=os.fspath(orchestration)
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(b"probe\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                target = orchestration / f".{REMINDER_FILENAME}.probe"
                os.replace(name, target)
                name = ""
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
                replace_ok = True
            finally:
                if name:
                    try:
                        os.unlink(name)
                    except FileNotFoundError:
                        pass
        except Exception:
            replace_ok = False
    except Exception:
        lock_ok = False
        replace_ok = False
    return {
        "schema": HOST_OP_SCHEMA,
        "version": 1,
        "platform": platform.platform(),
        "lock_ok": bool(lock_ok),
        "replace_ok": bool(replace_ok),
        "capabilities": {"transact": False, "local_in_process": True},
    }


def qualify(
    project_root: str | Path, *, expected_scope: tuple[str, str, str] | None = None
) -> ReminderHostCapability:
    directory = Path(project_root)
    result = probe(directory)
    host = platform.node().strip().lower()
    core_identity = os.environ.get("HC_CORE_IDENTITY", host)
    scope = expected_scope or canonical_scope(
        host=host, core_identity=core_identity, project_root=directory
    )
    probe_with_identity = dict(result)
    probe_with_identity.setdefault("host", host)
    probe_with_identity.setdefault("core_identity", core_identity)
    return ReminderHostCapability.qualify(probe_with_identity, scope=scope)


def main(argv: list[str] | None = None) -> int:
    args = list(argv or [])
    if len(args) == 2 and args[0] == "probe":
        root = Path(args[1])
        result = probe(root)
        print(json.dumps(result, sort_keys=True))
        return 0
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError("ReminderHostOpV1 request is too large")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("ReminderHostOpV1 request must be an object")
        if (
            request.get("schema") != HOST_OP_SCHEMA
            or type(request.get("version")) is not int
            or request.get("version") != 1
            or request.get("op") != "probe"
        ):
            raise ValueError("unsupported operation")
        root_value = request.get("project_root")
        if not isinstance(root_value, str) or not root_value.strip():
            raise ValueError("project_root must be a non-empty string")
        root = Path(root_value)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("project_root must be an existing absolute directory")
        result = probe(root)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "schema": HOST_OP_SCHEMA,
                    "version": 1,
                    "error": str(exc) or exc.__class__.__name__,
                },
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
