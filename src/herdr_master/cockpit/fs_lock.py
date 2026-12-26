"""Cross-platform advisory file locking (POSIX fcntl.flock / Windows msvcrt.locking)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_IS_WINDOWS = os.name == "nt"

if _IS_WINDOWS:
    import msvcrt  # type: ignore[import-not-found]

    fcntl = None  # type: ignore[assignment]
else:
    msvcrt = None  # type: ignore[assignment]
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX platforms
        fcntl = None  # type: ignore[assignment]


def _lock_fd(fd: int, *, shared: bool) -> None:
    if _IS_WINDOWS:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    elif fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
    else:
        raise RuntimeError("Advisory file locking is unavailable on this platform")


def _unlock_fd(fd: int) -> None:
    try:
        if _IS_WINDOWS:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def file_lock(lock_path: str | Path, *, shared: bool = False) -> Iterator[None]:
    """Acquire an advisory lock on ``lock_path`` for the duration of the context.

    Uses ``fcntl.flock`` (shared or exclusive) on POSIX and ``msvcrt.locking``
    (exclusive 1-byte range lock at offset 0) on Windows.
    """
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(os.fspath(path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        _lock_fd(fd, shared=shared)
        locked = True
        yield
    finally:
        if locked:
            _unlock_fd(fd)
        os.close(fd)
