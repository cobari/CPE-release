"""Replace a file without leaving a partial or empty one behind."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_TRIES = 8


def _is_windows() -> bool:
    return sys.platform == "win32"


def replace_file(temporary: Path, path: Path) -> None:
    """Move temporary over path, waiting out a brief Windows sharing violation.

    A scanner, an indexer or another reader can hold the target open for a
    moment, and Windows then refuses the replacement.
    """
    for attempt in range(_TRIES):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if not _is_windows() or attempt == _TRIES - 1:
                raise
            time.sleep(min(0.05, 0.01 * (attempt + 1)))


def write_text(path: Path, content: str, *, prefix: str = "") -> None:
    """Write content beside path and move it into place.

    A crash mid-write leaves the old file. Text that UTF-8 cannot hold, such as
    a lone surrogate, raises OSError like any other failed write, so callers
    that report a failed save need no second case.
    """
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as error:
        raise OSError(f"{path}: text cannot be written as UTF-8") from error
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
