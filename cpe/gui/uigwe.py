"""Present NMK original-text references without assigning a sentence or grade."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    recorded_year,
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.uigwe.search import (
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    UigweCapReached,
    UigweClient,
    UigweError,
)


def search_uigwe(
    request: dict[str, Any],
    client: UigweClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "uigwe_query",
        lambda term: client.search(term, checkpoint),
        cap_error=UigweCapReached,
        source_error=UigweError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
        forbidden=FORBIDDEN,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"uigwe:{item.content_id}:{index}",
            text_id=f"uigwe:{item.content_id}",
            title=item.title,
            link=item.url,
            era=recorded_year(item.date),
            segment=mark_occurrences(item.snippet, [query]),
            reasons=["found_in_text"] if query in item.snippet else None,
            edges=snippet_edges(item.truncated, marked=False),
            citation={
                "uigwe_book": item.book_id,
                "uigwe_section": item.content_id,
                **({"uigwe_date": item.date} if item.date else {}),
            },
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "uigwe",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.snippet) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
            "search_condition": "c",
        },
        bucket="less",
    )
