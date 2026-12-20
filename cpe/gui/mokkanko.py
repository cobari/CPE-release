"""Present Nabunken Mokkanko KWIC references without evidence grades."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.mokkanko.search import (
    MAX_QUERY_CHARS,
    PAGE_ITEMS,
    MokkankoCapReached,
    MokkankoClient,
    MokkankoError,
)


def search_mokkanko(
    request: dict[str, Any],
    client: MokkankoClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "mokkanko_query",
        lambda term: client.search(term, checkpoint),
        cap_error=MokkankoCapReached,
        source_error=MokkankoError,
        checkpoint=checkpoint,
        forbidden='|{}()@?*"',
        max_chars=MAX_QUERY_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        raw = f"{item.before}{item.matched}{item.after}"
        reasons = (
            ["candidate_reference"]
            if query in raw
            else ["candidate_reference", "editorial_marker_match"]
        )
        title = f"{item.site} · {item.tablet_id}" if item.site else item.tablet_id
        rows.append(
            reference_row(
                row_id=f"mokkanko:{item.tablet_id}:{index}",
                text_id=f"mokkanko:{item.tablet_id}",
                title=title,
                link=item.url,
                segment=mark_occurrences(raw, [query]),
                reasons=reasons,
                citation={
                    "mokkanko_source": item.source,
                    "mokkanko_site": item.site,
                    "mokkanko_type": item.type_code,
                    "mokkanko_dimensions": item.dimensions,
                },
            )
        )
    return single_term_response(
        rows,
        {
            "name": "mokkanko",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
