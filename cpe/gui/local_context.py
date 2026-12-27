"""A bounded verbatim excerpt around one matched passage of a local text.

The desktop window and the MCP server both read excerpts here, so the same row
gives the same characters and positions in either.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cpe.gui.service import Library

DEFAULT_LOCAL_CONTEXT_RADIUS = 1_200
MAX_LOCAL_CONTEXT_RADIUS = 20_000


def matched_span(record: Any) -> tuple[str, int, int] | None:
    """The text ID and source range of a canonical record, or None without one."""
    if not isinstance(record, Mapping):
        return None
    text_id = record.get("text_id")
    segment = record.get("segment")
    src = segment.get("src") if isinstance(segment, Mapping) else None
    if (
        not isinstance(text_id, str)
        or not text_id
        or not isinstance(src, list)
        or len(src) != 2
        or type(src[0]) is not int
        or type(src[1]) is not int
    ):
        return None
    return text_id, src[0], src[1]


def excerpt(
    library: Library,
    source_id: str,
    span: tuple[str, int, int],
    searched_sha256: str | None,
    before_chars: int,
    after_chars: int,
) -> dict[str, Any]:
    """Read the passage and its surroundings from the text that was searched.

    ``searched_sha256`` is the hash the text had when the search ran. A text that
    changed since then answers ``local_context_stale``: its old positions would
    cut out a passage the search never returned.
    """
    text_id, start, end = span
    text = library.texts_by_id.get(text_id)
    if text is None or (
        searched_sha256 is not None and searched_sha256 != text.local.sha256
    ):
        return {"error": "local_context_stale"}
    reference = text.local.reference
    if start < 0 or end < start or end > len(reference):
        return {"error": "local_context_stale"}
    window_start = max(0, start - before_chars)
    window_end = min(len(reference), end + after_chars)
    return {
        "source_id": source_id,
        "text_id": text.local.text_id,
        "title": text.title,
        "work_source": text.local.source,
        "edition": text.local.edition,
        "era": text.era,
        "before_text": reference[window_start:start],
        "match_text": reference[start:end],
        "after_text": reference[end:window_end],
        "window_start": window_start,
        "window_end": window_end,
        "match_start": start,
        "match_end": end,
        "total_chars": len(reference),
        "has_more_before": window_start > 0,
        "has_more_after": window_end < len(reference),
    }
