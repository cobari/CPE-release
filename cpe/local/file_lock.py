"""Nonblocking file locks released by the OS when a process exits."""

from __future__ import annotations

import errno
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

_WIN_BUSY_ERRORS = frozenset({32, 33})  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_BUSY_ERRNOS = frozenset(
    code
    for code in (
        errno.EACCES,
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EDEADLK if sys.platform == "win32" else None,
    )
    if code is not None
)


class FileBusyError(OSError):
    """Another handle owns this resource's advisory lock."""


def _is_lock_busy(error: OSError) -> bool:
    """Whether an OS error indicates lock contention rather than I/O failure."""
    winerror = getattr(error, "winerror", None)
    if winerror in _WIN_BUSY_ERRORS:
        return True
    if error.errno in _BUSY_ERRNOS:
        return True
    return (
        isinstance(error, PermissionError) and error.errno is None and winerror is None
    )


@contextmanager
def exclusive(path: Path, *, create: bool = True) -> Iterator[None]:
    # Keep the lock file's inode: unlinking it lets a second process lock a new
    # file while an earlier waiter still holds the previous one open.
    if path.is_symlink():
        raise FileBusyError("lock path is a symlink")
    mode = "a+b" if create else "r+b"
    with path.open(mode) as stream:
        try:
            # On Windows a byte-range lock held by another process can refuse this
            # write; without the guard it would escape as a raw PermissionError
            # instead of the busy signal callers handle.
            if stream.seek(0, 2) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if _is_lock_busy(error):
                raise FileBusyError("resource is locked") from error
            raise
        try:
            yield
        except BaseException as failure:
            # The block's exception is what the caller must see; an unlock error
            # raised here would replace it. Closing the stream below still
            # releases the lock, so the unlock error becomes a note instead.
            try:
                _unlock(stream)
            except OSError as error:
                failure.add_note(f"releasing the lock also failed: {error}")
            raise
        _unlock(stream)


def _unlock(stream: IO[bytes]) -> None:
    stream.seek(0)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
