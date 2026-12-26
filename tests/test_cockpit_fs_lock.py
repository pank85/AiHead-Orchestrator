"""Unit tests for cross-platform advisory file locking and Windows-safe auth/stt stores."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from herdr_master.cockpit import fs_lock
from herdr_master.cockpit.auth import CockpitAuthStore
from herdr_master.cockpit.stt import STTSecretsStore


def test_posix_file_lock_exclusive_and_release_on_exception(tmp_path: Path):
    import fcntl

    lock_file = tmp_path / "nested" / ".test.lock"
    with fs_lock.file_lock(lock_file):
        assert lock_file.exists()
        # A second independent fd cannot acquire a non-blocking exclusive lock while held.
        other_fd = os.open(lock_file, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other_fd)

    # After context exit, lock is released.
    other_fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other_fd, fcntl.LOCK_UN)
    finally:
        os.close(other_fd)

    # Lock is also released if the body raises.
    with pytest.raises(RuntimeError, match="boom"):
        with fs_lock.file_lock(lock_file, shared=True):
            raise RuntimeError("boom")

    other_fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other_fd, fcntl.LOCK_UN)
    finally:
        os.close(other_fd)


def test_windows_msvcrt_lock_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, int, int]] = []
    fake_msvcrt = SimpleNamespace(
        LK_LOCK=1,
        LK_UNLCK=0,
        locking=lambda fd, mode, nbytes: calls.append(("locking", mode, nbytes)),
    )
    monkeypatch.setattr(fs_lock, "_IS_WINDOWS", True)
    monkeypatch.setattr(fs_lock, "msvcrt", fake_msvcrt, raising=False)

    lock_file = tmp_path / ".win.lock"
    with fs_lock.file_lock(lock_file):
        assert calls == [("locking", 1, 1)]
    assert calls == [("locking", 1, 1), ("locking", 0, 1)]

    calls.clear()
    with pytest.raises(ValueError, match="err"):
        with fs_lock.file_lock(lock_file, shared=True):
            raise ValueError("err")
    assert calls == [("locking", 1, 1), ("locking", 0, 1)]


def test_auth_and_stt_have_no_top_level_fcntl_and_guard_fchmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cockpit_dir = Path(__file__).resolve().parents[1] / "src" / "herdr_master" / "cockpit"
    for filename in ("auth.py", "stt.py"):
        tree = ast.parse((cockpit_dir / filename).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "fcntl" for alias in node.names), filename
            if isinstance(node, ast.ImportFrom):
                assert node.module != "fcntl", filename

    # Simulate an OS without os.fchmod (like Windows).
    monkeypatch.delattr(os, "fchmod", raising=False)
    auth_store = CockpitAuthStore(tmp_path / "auth")
    setup = auth_store.setup_totp("tester")
    assert setup["secret"]
    assert auth_store.totp_enabled() is True

    stt_store = STTSecretsStore(tmp_path / "stt")
    stt_store.set_api_key("sk-test-key")
    assert stt_store.get_stored_api_key() == "sk-test-key"
    stt_store.clear_api_key()
    assert stt_store.get_stored_api_key() is None
