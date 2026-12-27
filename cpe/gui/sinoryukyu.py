"""Display NTU source references and distinguish provider-expanded spellings."""

from __future__ import annotations

from typing import Any

from cpe._archive_page import FORBIDDEN
from cpe._ntu import MAX_CHARS, PAGE_ITEMS, PROVIDER
from cpe.cancellation import Checkpoint
from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.sinoryukyu.search import (
    COLLECTIONS,
    SinoryukyuCapReached,
    SinoryukyuClient,
    SinoryukyuError,
)


def search_sinoryukyu(
    request: dict[str, Any],
    client: SinoryukyuClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    collection = request.get("collection", "all")
    if collection not in COLLECTIONS:
        return {"error": "sinoryukyu_collection"}
    query, fetched, failure = run_single_term_search(
        request,
        "sinoryukyu_query",
        lambda term: client.search(term, checkpoint, collection=collection),
        cap_error=SinoryukyuCapReached,
        source_error=SinoryukyuError,
        checkpoint=checkpoint,
        max_chars=MAX_CHARS,
        forbidden=FORBIDDEN,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        excerpt = item.snippet
        reasons = None
        if query in excerpt.text:
            reasons = ["found_in_text"]
        elif item.variant_only:
            reasons = ["sinoryukyu_variant"]
        rows.append(
            reference_row(
                row_id=f"sinoryukyu:{item.file_id}:{index}",
                text_id=f"sinoryukyu:{item.file_id}",
                title=item.title,
                link=item.url,
                segment=mark_occurrences(excerpt.text, [query]),
                reasons=reasons,
                edges=snippet_edges(
                    excerpt.omitted_after,
                    marked=False,
                    omitted_before=excerpt.omitted_before,
                ),
                citation={
                    "sinoryukyu_id": item.file_id,
                    "sinoryukyu_source": item.source,
                    "sinoryukyu_date": item.date,
                },
            )
        )
    return single_term_response(
        rows,
        {
            "name": "sinoryukyu",
            "collection": collection,
            "phrase": query,
            "provider": PROVIDER,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(i.snippet.text) for i in fetched.items),
            "variant_items": sum(i.variant_only for i in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
