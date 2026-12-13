"""Present Juyan Han Slips references without evidence grades."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import recorded_year, single_term
from cpe.gui.service import snippet_edges
from cpe.woodslip.search import (
    PAGE_ITEMS,
    WoodslipCapReached,
    WoodslipClient,
    WoodslipError,
)


def search_woodslip(
    request: dict[str, Any],
    client: WoodslipClient,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    query, error = single_term(request, "woodslip_query")
    if error:
        return {"error": error}
    try:
        fetched = client.search(query, checkpoint)
    except WoodslipCapReached:
        return {"error": "source_cap"}
    except WoodslipError as error:
        return {
            "error": (
                "woodslip_query" if str(error) == "search_query" else "source_failed"
            )
        }
    if checkpoint:
        checkpoint()
    rows = [
        {
            "id": f"woodslip:{item.reg_id}:{index}",
            "text_id": f"woodslip:{item.reg_id}",
            "title": item.title,
            "link": item.url,
            "era": recorded_year(item.citation.get("era", "")),
            "kind": "occurrence",
            "before": "",
            "after": "",
            "segment": mark_occurrences(item.transcription, [query]),
            **snippet_edges(False, marked=False),
            "a": "",
            "b": [],
            "reasons": ["candidate_reference"],
            "citation": {
                f"woodslip_{key}": value for key, value in item.citation.items()
            },
        }
        for index, item in enumerate(fetched.items, 1)
    ]
    return {
        "mode": "words",
        "likely": [],
        "less": rows,
        "source": {
            "name": "woodslip",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "excerpt_items": sum(bool(item.transcription) for item in fetched.items),
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
    }
