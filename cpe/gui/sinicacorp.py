"""Present Academia Sinica Old and Middle Chinese KWIC references."""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import (
    reference_row,
    run_single_term_search,
    single_term_response,
)
from cpe.gui.service import snippet_edges
from cpe.sinicacorp.search import (
    COLLECTIONS,
    DEFAULT_COLLECTION,
    FORBIDDEN,
    MAX_CHARS,
    MAX_SNIPPET,
    PAGE_ITEMS,
    PROVIDER,
    Item,
    SinicacorpCapReached,
    SinicacorpClient,
    SinicacorpError,
)


def _excerpt(item: Item) -> tuple[str, bool, bool]:
    """One contiguous window around the keyword, and which edges are cuts."""
    text = item.snippet
    if len(text) <= MAX_SNIPPET:
        return text, False, False
    size = MAX_SNIPPET - 2  # Leaves room for an ellipsis at each cut edge.
    lead = max(0, size - len(item.keyword)) // 2
    start = max(0, min(len(text) - size, len(item.before) - lead))
    return text[start : start + size], start > 0, start + size < len(text)


def search_sinicacorp(
    request: dict[str, Any],
    client: SinicacorpClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    collection = request.get("collection", DEFAULT_COLLECTION)
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        return {"error": "sinicacorp_collection"}
    query, fetched, failure = run_single_term_search(
        request,
        "sinicacorp_query",
        lambda term: client.search(term, checkpoint, collection=collection),
        cap_error=SinicacorpCapReached,
        source_error=SinicacorpError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
        error_map={
            "search_encoding": "sinicacorp_encoding",
            "search_collection": "sinicacorp_collection",
        },
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for item in fetched.items:
        text, cut_before, cut_after = _excerpt(item)
        segment = (
            ("…" if cut_before else "")
            + mark_occurrences(text, [query])
            + ("…" if cut_after else "")
        )
        # The cells are an excerpt already, so both sides are labelled as omitted
        # whether or not CPE cut them.
        edges = snippet_edges(True, marked=cut_after, omitted_before=True)
        edges["edges"]["segment_start_mark"] = cut_before
        # Graded on the shown window only: a claim about text outside it could
        # not be checked by the reader.
        reasons = ["found_in_text" if query in text else "candidate_reference"]
        if item.has_replacement:
            reasons.append("sinicacorp_replacement")
        citation = {
            "sinicacorp_collection": item.collection,
            "sinicacorp_work": item.work,
            "sinicacorp_chapter": item.chapter,
            "sinicacorp_passage": item.passage_id,
            "sinicacorp_provider": PROVIDER,
        }
        rows.append(
            reference_row(
                row_id=f"sinicacorp:{collection}:{item.passage_id}:{item.row_number}",
                text_id=f"sinicacorp:{collection}:{item.passage_id}",
                title=item.title,
                link=item.url,
                segment=segment,
                reasons=reasons,
                edges=edges,
                citation={k: v for k, v in citation.items() if v},
            )
        )
    return single_term_response(
        rows,
        {
            "name": "sinicacorp",
            "collection": collection,
            "phrase": query,
            "provider": PROVIDER,
            "items": len(rows),
            "total": fetched.total,
            "replacement_items": sum(i.has_replacement for i in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
