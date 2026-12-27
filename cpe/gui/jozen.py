"""Present Jodo-shu Zensho line references without copying text or notes."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.jozen.search import (
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    PROVIDER,
    JozenCapReached,
    JozenClient,
    JozenError,
)


def search_jozen(
    request: dict[str, Any],
    client: JozenClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "jozen_query",
        lambda term: client.search(term, checkpoint),
        cap_error=JozenCapReached,
        source_error=JozenError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        citation = {"jozen_line": item.line}
        if item.author_volume:
            citation["jozen_author_volume"] = item.author_volume
        rows.append(
            reference_row(
                row_id=f"jozen:{item.line}:{index}",
                text_id=f"jozen:{item.line}",
                title=item.title,
                link=item.url,
                citation=citation,
            )
        )
    return single_term_response(
        rows,
        {
            "name": "jozen",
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
