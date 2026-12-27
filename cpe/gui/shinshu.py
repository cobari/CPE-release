"""Present Hongwanji citations without exposing returned text or grading hits."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.shinshu.search import (
    FORM_URL,
    LOCATION_LIMIT,
    MAX_CHARS,
    WORKS,
    ShinshuCapReached,
    ShinshuClient,
    ShinshuError,
)


def search_shinshu(
    request: dict[str, Any],
    client: ShinshuClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "shinshu_query",
        lambda term: client.search(term, checkpoint),
        cap_error=ShinshuCapReached,
        source_error=ShinshuError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for item in fetched.items:
        text_id = f"shinshu:{item.title[:2]}:{item.locator}"
        rows.append(
            reference_row(
                row_id=text_id,
                text_id=text_id,
                title=item.title,
                link=FORM_URL,
                citation={
                    "shinshu_edition": item.edition,
                    "shinshu_location": item.locator,
                },
            )
        )
    return single_term_response(
        rows,
        {
            "name": "shinshu",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "work_count": len(WORKS),
            "location_limit": LOCATION_LIMIT,
            "metadata_only": True,
        },
        bucket="less",
    )
