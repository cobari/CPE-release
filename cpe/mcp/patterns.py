"""Backward-compatible MCP entry point for shared local pattern searches."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.gui.patterns import search as shared_search
from cpe.gui.service import Library


def search(
    library: Library,
    *,
    expression: str = "",
    pattern_content: bytes | None = None,
    checkpoint: Checkpoint = None,
    include_records: bool = True,
    defer_records: bool = False,
    references_only: bool = False,
) -> dict[str, Any]:
    answer = shared_search(
        library,
        expression=expression,
        pattern_content=pattern_content,
        checkpoint=checkpoint,
        inline_id="mcp-pattern",
        include_records=include_records,
        defer_records=defer_records,
        references_only=references_only,
    )
    patterns = answer.pop("patterns", ())
    # File order includes patterns with no hits. A host can withhold the
    # researcher-supplied labels while still identifying each pattern.
    numbers = {p["id"]: i for i, p in enumerate(patterns, start=1)}
    for group in ("likely", "less"):
        for row in answer.get(group, []):
            identifier = row.pop("pattern_id", None)
            if len(numbers) > 1:
                row["pattern_number"] = numbers[identifier]
            row.pop("pattern", None)
    return answer
