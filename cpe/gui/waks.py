"""Present waks.aks.ac.kr old-book and manuscript hits as candidate references."""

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
from cpe.waks.search import (
    FORBIDDEN,
    MAX_CHARS,
    PAGE_ITEMS,
    PROVIDER,
    SECTION,
    WaksCapReached,
    WaksClient,
    WaksError,
)


def search_waks(
    request: dict[str, Any],
    client: WaksClient,
    checkpoint: Checkpoint = None,
) -> dict[str, Any]:
    query, fetched, failure = run_single_term_search(
        request,
        "waks_query",
        lambda term: client.search(term, checkpoint),
        cap_error=WaksCapReached,
        source_error=WaksError,
        checkpoint=checkpoint,
        forbidden=FORBIDDEN,
        max_chars=MAX_CHARS,
    )
    if failure is not None:
        return failure
    assert fetched is not None
    rows = []
    for index, item in enumerate(fetched.items, 1):
        if item.exact_match:
            reasons = ["found_in_text"]
        elif item.compat_only:
            reasons = ["waks_compat"]
        else:
            reasons = ["candidate_reference"]
        if item.has_hangul:
            reasons.append("waks_mixed_script")
        citation = {
            "waks_id": item.service_id,
            "waks_project": item.project,
            "waks_institution": item.institution,
            "waks_book": item.book,
            "waks_author": item.author,
            "waks_contact": item.contact,
            "waks_provider": PROVIDER,
        }
        edges = snippet_edges(
            item.truncated, marked=True, omitted_before=item.omitted_before
        )
        if edges:
            edges["edges"]["segment_start_mark"] = item.omitted_before
        prefix = "…" if item.omitted_before else ""
        suffix = "…" if item.truncated else ""
        rows.append(
            reference_row(
                row_id=f"waks:{item.service_id}:{index}",
                text_id=f"waks:{item.service_id}",
                title=item.title,
                link=item.url,
                segment=prefix + mark_occurrences(item.snippet, [query]) + suffix,
                reasons=reasons,
                edges=edges,
                citation={key: value for key, value in citation.items() if value},
            )
        )
    return single_term_response(
        rows,
        {
            "name": "waks",
            "phrase": query,
            "provider": PROVIDER,
            "section": SECTION,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.snippet) for item in fetched.items),
            "mixed_items": sum(item.has_hangul for item in fetched.items),
            "compat_items": sum(item.compat_only for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
        bucket="less",
    )
