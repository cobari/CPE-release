"""Present regional records with their contributing institutions."""

from __future__ import annotations

from typing import Any

from cpe._archive_page import FORBIDDEN, MAX_CHARS
from cpe.cancellation import Checkpoint
from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.regional.search import (
    PAGE_ITEMS,
    RegionalCapReached,
    RegionalClient,
    RegionalError,
)


def search_regional(
    request: dict[str, Any],
    client: RegionalClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "regional_query",
        lambda term: client.search(term, checkpoint),
        cap_error=RegionalCapReached,
        source_error=RegionalError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
        forbidden=FORBIDDEN,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        text_id = f"regional:{item.archive}:{item.record_id}"
        citation = {
            "regional_id": item.record_id,
            "regional_institution": item.institution,
            "regional_type": item.record_type,
            "regional_category": item.category,
            "regional_author": item.author,
        }
        rows.append(
            reference_row(
                row_id=f"{text_id}:{index}",
                text_id=text_id,
                title=item.title,
                link=item.url,
                segment=mark_occurrences(item.snippet, [query]),
                edges=snippet_edges(item.truncated, marked=False),
                citation={key: value for key, value in citation.items() if value},
            )
        )
    return single_term_response(
        rows,
        {
            "name": "regional",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.snippet) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
