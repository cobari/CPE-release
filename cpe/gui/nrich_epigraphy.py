"""Map the NRICH epigraphy list to candidate references and availability flags."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.nrich.epigraphy import (
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    NrichEpigraphyCapReached,
    NrichEpigraphyClient,
    NrichEpigraphyError,
)


def search_nrich_epigraphy(
    request: dict[str, Any],
    client: NrichEpigraphyClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "nrich_epigraphy_query",
        lambda term: client.search(term, checkpoint),
        cap_error=NrichEpigraphyCapReached,
        source_error=NrichEpigraphyError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        citation = {"nrich_epigraphy_period": item.period}
        if item.has_transcription:
            citation["nrich_epigraphy_transcription"] = "[판독]"
        if item.has_interpretation:
            citation["nrich_epigraphy_interpretation"] = "[해석]"
        rows.append(
            reference_row(
                row_id=f"nrich_epigraphy:{item.record_id}:{index}",
                text_id=f"nrich_epigraphy:{item.record_id}",
                title=item.title,
                link=item.url,
                citation=citation,
            )
        )
    return single_term_response(
        rows,
        {
            "name": "nrich_epigraphy",
            "phrase": query,
            "provider": "국립문화유산연구원",
            "items": len(rows),
            "total": fetched.total,
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
            "metadata_only": True,
        },
        bucket="less",
    )
