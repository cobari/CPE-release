"""Present CanD search headings without redisplaying edited poetry."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from typing import Any

from cpe.cand.search import DISPLAY_ITEMS, CandCapReached, CandClient, CandError
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)


def search_cand(
    request: dict[str, Any],
    client: CandClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "cand_query",
        lambda term: client.search(term, checkpoint),
        cap_error=CandCapReached,
        source_error=CandError,
        checkpoint=checkpoint,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"cand:{sha256(item.reference.encode('utf-8')).hexdigest()}:{index}",
            text_id=f"cand:{sha256(item.reference.encode('utf-8')).hexdigest()}",
            title=item.reference,
            link=item.url,
            citation={"cand_collection": item.collection},
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "cand",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "display_items": DISPLAY_ITEMS,
            "metadata_only": True,
        },
        bucket="less",
    )
