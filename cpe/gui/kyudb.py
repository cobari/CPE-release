"""Present references from one Kyujanggak collection without evidence grades."""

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
from cpe.kyudb.search import (
    COLLECTIONS,
    PAGE_ITEMS,
    KyudbCapReached,
    KyudbClient,
    KyudbError,
)


def search_kyudb(
    request: dict[str, Any],
    client: KyudbClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    collection = request.get("collection", "GMS")
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        return {"error": "kyudb_collection"}
    query, fetched, failure = run_single_term_search(
        request,
        "kyudb_query",
        lambda term: client.search(term, checkpoint, collection=collection),
        cap_error=KyudbCapReached,
        source_error=KyudbError,
        checkpoint=checkpoint,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        # Preserve saved GMS identities. In the other groups the same book
        # code can refer to several volumes or series.
        text_id = f"kyudb:{item.book_id}"
        citation = {f"kyudb_{key}": value for key, value in item.citation.items()}
        citation["kyudb_collection"] = collection
        if item.day_id:
            text_id = f"kyudb:{collection}:{item.book_id}:{item.day_id}"
            citation["kyudb_item_cd"] = item.item_cd
        elif collection != "GMS":
            text_id = f"kyudb:{collection}:{item.item_cd}:{item.book_id}:{item.vol_no}"
            citation.update(kyudb_item_cd=item.item_cd, kyudb_volume=item.vol_no)
        rows.append(
            reference_row(
                row_id=f"{text_id}:{index}",
                text_id=text_id,
                title=item.title,
                link=item.url,
                era=recorded_year(item.citation.get("date", "")),
                segment=mark_occurrences(item.snippet, [query]),
                edges=snippet_edges(
                    item.truncated, marked=False, omitted_before=item.omitted_before
                ),
                citation=citation,
            )
        )
    return single_term_response(
        rows,
        {
            "name": "kyudb",
            "collection": collection,
            "item_codes": sorted(
                {item.item_cd for item in fetched.items if item.item_cd}
            ),
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.snippet) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
