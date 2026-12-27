"""Local records of unexpected failures."""

from __future__ import annotations

import logging
import sys
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOG = logging.getLogger("cpe")
_MAX_LOG_BYTES = 256 * 1024


def log_failure(where: str) -> None:
    """Record the current exception's type and code location.

    Its message is left out: it can hold a search word, source text, a file name
    or a key, and an MCP host keeps the server's standard error.
    """
    error = sys.exc_info()[1]
    if error is None:
        return
    _LOG.error(
        "%s: %s\n%s",
        where,
        type(error).__qualname__,
        "".join(traceback.format_tb(error.__traceback__)).rstrip(),
    )


def log_to_file(path: Path) -> None:
    """Send CPE's error records to a small file; a window has no standard error."""
    handler = RotatingFileHandler(
        path, maxBytes=_MAX_LOG_BYTES, backupCount=1, encoding="utf-8", delay=True
    )
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    _LOG.addHandler(handler)
