"""Present diary articles as references without grading or dating excerpts."""

from __future__ import annotations

from typing import Any

from cpe._archive_page import FORBIDDEN, MAX_CHARS
from cpe.cancellation import Checkpoint
from cpe.cyberseodang.adapter import mark_occurrences
from cpe.diary.search import PAGE_ITEMS, DiaryCapReached, DiaryClient, DiaryError
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges


def search_diary(
    request: dict[str, Any],
    client: DiaryClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "diary_query",
        lambda term: client.search(term, checkpoint),
        cap_error=DiaryCapReached,
        source_error=DiaryError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
        forbidden=FORBIDDEN,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = [
        reference_row(
            row_id=f"diary:{item.record_id}:{index}",
            text_id=f"diary:{item.record_id}",
            title=item.title,
            link=item.url,
            segment=mark_occurrences(item.snippet, [query]),
            edges=snippet_edges(item.truncated, marked=False),
            citation={"diary_id": item.record_id, "diary_section": "GS"},
        )
        for index, item in enumerate(fetched.items, 1)
    ]
    return single_term_response(
        rows,
        {
            "name": "diary",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.snippet) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
            "section": "GS",
        },
        bucket="less",
    )
