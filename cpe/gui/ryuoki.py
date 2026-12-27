"""Present Ryukyu archive catalogue references without original-text claims."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.gui.search_support import (
    recorded_year,
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.ryuoki.search import (
    COLLECTIONS,
    DEFAULT_COLLECTION,
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    PROVIDER,
    RyuokiCapReached,
    RyuokiClient,
    RyuokiError,
)


def search_ryuoki(
    request: dict[str, Any],
    client: RyuokiClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    collection = request.get("collection", DEFAULT_COLLECTION)
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        return {"error": "ryuoki_collection"}
    query, fetched, failure = run_single_term_search(
        request,
        "ryuoki_query",
        lambda term: client.search(term, checkpoint, collection=collection),
        cap_error=RyuokiCapReached,
        source_error=RyuokiError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"ryuoki:{item.record_id}:{index}",
            text_id=f"ryuoki:{item.record_id}",
            title=item.title,
            link=item.url,
            era=recorded_year(item.year),
            citation={f"ryuoki_{key}": value for key, value in item.citation.items()},
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "ryuoki",
            "collection": collection,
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
