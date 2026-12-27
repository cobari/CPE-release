"""Present the Kanbun-filtered Jurin search as page references."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.jurin.search import (
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    PROVIDER,
    JurinCapReached,
    JurinClient,
    JurinError,
)


def search_jurin(
    request: dict[str, Any],
    client: JurinClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "jurin_query",
        lambda term: client.search(term, checkpoint),
        cap_error=JurinCapReached,
        source_error=JurinError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"jurin:{item.key}:{index}",
            text_id=f"jurin:{item.key}",
            title=item.title,
            link=item.url,
            citation={
                "jurin_key": item.key,
                "jurin_author": item.author,
                "jurin_date": item.date,
                "jurin_location": item.location,
            },
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "jurin",
            "phrase": query,
            "provider": PROVIDER,
            "items": len(rows),
            "total": fetched.total,
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
            "metadata_only": True,
        },
        bucket="less",
    )
