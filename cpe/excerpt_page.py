"""Page bounds and excerpt identities shared by CBETA and NDL."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from cpe.http import SourceError
from cpe.local.txt import LocalText


def check_start(start: int, error: type[RuntimeError]) -> None:
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise error("invalid start")


@dataclass(frozen=True)
class ExcerptPage:
    total: int
    count: int
    texts: list[LocalText]
    eras: dict[str, dict[str, Any]]


def parse_excerpt_page(
    items: object,
    total: object,
    *,
    start: int,
    limit: int,
    unit: Literal["book", "result"],
    error: type[SourceError],
    texts_for: Callable[[dict[str, Any]], list[LocalText]],
    era_for: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> ExcerptPage:
    """Validate provider counts before expanding each item to zero or more texts."""
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise error(f"{unit}s must be a list of objects", code="source_layout")
    count = len(items)
    if (
        isinstance(total, bool)
        or not isinstance(total, int)
        or total < count
        or (count and start + count > total)
        or count > limit
        or (start < total and not count)
    ):
        raise error("invalid result counts", code="source_layout")
    texts: list[LocalText] = []
    eras: dict[str, dict[str, Any]] = {}
    seen_items: set[str] = set()
    seen_ids: set[str] = set()
    for item in items:
        found = texts_for(item)
        if not found:
            continue
        # Both adapters append the original excerpt index after the final "#".
        # A repeated item can have disjoint indices when empty excerpts differ.
        item_id = found[0].text_id.rsplit("#", 1)[0]
        if item_id in seen_items:
            raise error(f"duplicate {unit} identity", code="source_layout")
        seen_items.add(item_id)
        era = era_for(item)
        for text in found:
            if text.text_id in seen_ids:
                raise error(f"duplicate {unit} identity", code="source_layout")
            seen_ids.add(text.text_id)
            texts.append(text)
            if era is not None:
                eras[text.text_id] = era
    return ExcerptPage(total, count, texts, eras)
