"""Present CSID's transcription-search references without invented excerpts."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.csid.search import PAGE_ITEMS, CsidCapReached, CsidClient, CsidError
from cpe.gui.search_support import (
    recorded_year,
    reference_row,
    run_single_term_search,
    single_term_response,
)


def search_csid(
    request: dict[str, Any],
    client: CsidClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "csid_query",
        lambda term: client.search(term, checkpoint),
        cap_error=CsidCapReached,
        source_error=CsidError,
        checkpoint=checkpoint,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"csid:{item.record_id}:{item.rubbing_id}:{index}",
            text_id=f"csid:{item.record_id}:{item.rubbing_id}",
            title=item.title,
            link=item.url,
            era=recorded_year(item.date),
            citation={
                "csid_dynasty": item.dynasty,
                "csid_date": item.date,
                "csid_kind": item.kind,
                "csid_number": item.number,
            },
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "csid",
            "phrase": query,
            "items": len(rows),
            "pages": fetched.pages,
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
            "metadata_only": True,
        },
        bucket="less",
    )
