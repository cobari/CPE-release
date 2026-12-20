"""Present Juyan Han Slips references without evidence grades."""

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
from cpe.woodslip.search import (
    PAGE_ITEMS,
    WoodslipCapReached,
    WoodslipClient,
    WoodslipError,
)


def search_woodslip(
    request: dict[str, Any],
    client: WoodslipClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "woodslip_query",
        lambda term: client.search(term, checkpoint),
        cap_error=WoodslipCapReached,
        source_error=WoodslipError,
        checkpoint=checkpoint,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"woodslip:{item.reg_id}:{index}",
            text_id=f"woodslip:{item.reg_id}",
            title=item.title,
            link=item.url,
            era=recorded_year(item.citation.get("era", "")),
            segment=mark_occurrences(item.transcription, [query]),
            edges=snippet_edges(False, marked=False),
            citation={f"woodslip_{key}": value for key, value in item.citation.items()},
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "woodslip",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.transcription) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
