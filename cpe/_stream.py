"""Stdlib-only UTF-8 line emission shared by CLI and GUI entry points."""

from __future__ import annotations

from typing import Any


def _is_tty(stream: Any) -> bool:
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except OSError:
        return False


def emit_line(text: str, stream: Any) -> None:
    """Write one line as UTF-8 when redirected under legacy code pages."""
    if stream is None:
        return
    buffer = getattr(stream, "buffer", None)
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
    line = text + "\n"
    if buffer is not None and not _is_tty(stream) and encoding not in ("utf-8", "utf8"):
        stream.flush()
        buffer.write(line.encode("utf-8", errors="replace"))
        buffer.flush()
        return
    try:
        stream.write(line)
        stream.flush()
    except UnicodeEncodeError:
        stream.flush()
        if buffer is not None:
            buffer.write(line.encode("utf-8", errors="replace"))
            buffer.flush()
        else:
            fallback = getattr(stream, "encoding", None) or "utf-8"
            stream.write(line.encode(fallback, errors="replace").decode(fallback))
            stream.flush()
