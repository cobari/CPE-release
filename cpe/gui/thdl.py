"""Show THDL search excerpts as attributed references without match grades."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.thdl.search import CORPUS, PAGE_ITEMS, ThdlCapReached, ThdlClient, ThdlError


def search_thdl(
    request: dict[str, Any],
    client: ThdlClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "thdl_query",
        lambda term: client.search(term, checkpoint),
        cap_error=ThdlCapReached,
        source_error=ThdlError,
        checkpoint=checkpoint,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"thdl:{CORPUS}:{item.file_id}#{index}",
            text_id=f"thdl:{CORPUS}:{item.file_id}",
            title=item.title,
            link=item.url,
            segment=mark_occurrences(item.snippet, [query]),
            edges=snippet_edges(item.truncated, marked=False),
            citation={"thdl_reference": item.reference, "thdl_file": item.file_id},
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "thdl",
            "corpus": CORPUS,
            "phrase": query,
            "total": fetched.total,
            "items": len(rows),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="likely",
    )
