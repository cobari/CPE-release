"""Present DILA temple gazetteer page references in the desktop and MCP."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.fosizhi.search import (
    LICENSE_URL,
    MAX_ITEMS,
    MAX_QUERY_CHARS,
    PROJECT_URL,
    FosizhiCapReached,
    FosizhiClient,
    FosizhiError,
)
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)


def search_fosizhi(
    request: dict[str, Any],
    client: FosizhiClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "fosizhi_query",
        lambda term: client.search(term, checkpoint),
        cap_error=FosizhiCapReached,
        source_error=FosizhiError,
        checkpoint=checkpoint,
        forbidden='|{}()@?*"',
        max_chars=MAX_QUERY_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        reason = "found_in_text" if item.excerpt else "fosizhi_excerpt_unverified"
        rows.append(
            reference_row(
                row_id=f"fosizhi:{item.book}:{item.page}:{index}",
                text_id=f"fosizhi:{item.book}",
                title=f"{item.title} · {item.page}",
                link=item.url,
                segment=mark_occurrences(item.excerpt, [query]),
                reasons=[reason],
            )
        )
    return single_term_response(
        rows,
        {
            "name": "fosizhi",
            "phrase": query,
            "items": len(rows),
            "response_items": fetched.response_items,
            "books": fetched.books,
            "occurrences": fetched.occurrences,
            "first_response_only": True,
            "item_limit": MAX_ITEMS,
            "project_url": PROJECT_URL,
            "license_url": LICENSE_URL,
        },
        bucket="less",
    )
