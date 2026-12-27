"""Present NTU's comparison results as references to the search form."""

from __future__ import annotations

from typing import Any

from cpe._archive_page import FORBIDDEN
from cpe._ntu import MAX_CHARS, PAGE_ITEMS, PROVIDER
from cpe.cancellation import Checkpoint
from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.huidian.search import (
    SEARCH_URL,
    HuidianCapReached,
    HuidianClient,
    HuidianError,
)


def search_huidian(
    request: dict[str, Any],
    client: HuidianClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "huidian_query",
        lambda term: client.search(term, checkpoint),
        cap_error=HuidianCapReached,
        source_error=HuidianError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
        forbidden=FORBIDDEN,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        excerpt = item.snippet
        rows.append(
            reference_row(
                row_id=f"huidian:{item.record_id}:{index}",
                text_id=f"huidian:{item.record_id}",
                title=f"{item.heading} {item.record_id}".strip(),
                link=SEARCH_URL,
                segment=mark_occurrences(excerpt.text, [query]),
                reasons=["found_in_text"] if query in excerpt.text else None,
                edges=snippet_edges(
                    excerpt.omitted_after,
                    marked=False,
                    omitted_before=excerpt.omitted_before,
                ),
                citation={
                    "huidian_id": item.record_id,
                    "huidian_heading": item.heading,
                    "huidian_date": item.date,
                },
            )
        )
    return single_term_response(
        rows,
        {
            "name": "huidian",
            "phrase": query,
            "provider": PROVIDER,
            "items": len(rows),
            "total": fetched.total,
            "huidian_total": fetched.huidian_total,
            "zeli_total": fetched.zeli_total,
            "excerpt_items": sum(bool(i.snippet.text) for i in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
