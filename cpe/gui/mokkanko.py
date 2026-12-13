"""Present Nabunken Mokkanko KWIC references without evidence grades."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cpe.cyberseodang.adapter import mark_occurrences
from cpe.gui.search_support import single_term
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
    query, error = single_term(request, "mokkanko_query", forbidden='|{}()@?*"')
    if error:
        return {"error": error}
    if len(query) > MAX_QUERY_CHARS:
        return {"error": "mokkanko_query"}
    try:
        fetched = client.search(query, checkpoint)
    except MokkankoCapReached:
        return {"error": "source_cap"}
    except MokkankoError as error:
        return {
            "error": (
                "mokkanko_query" if str(error) == "search_query" else "source_failed"
            )
        }
    if checkpoint:
        checkpoint()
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
            {
                "id": f"mokkanko:{item.tablet_id}:{index}",
                "text_id": f"mokkanko:{item.tablet_id}",
                "title": title,
                "link": item.url,
                "era": None,
                "kind": "occurrence",
                "before": "",
                "after": "",
                "segment": mark_occurrences(raw, [query]),
                "a": "",
                "b": [],
                "reasons": reasons,
                "citation": {
                    "mokkanko_source": item.source,
                    "mokkanko_site": item.site,
                    "mokkanko_type": item.type_code,
                    "mokkanko_dimensions": item.dimensions,
                },
            }
        )
    return {
        "mode": "words",
        "likely": [],
        "less": rows,
        "source": {
            "name": "mokkanko",
            "phrase": query,
            "items": len(rows),
            "total": fetched.total,
            "first_page_only": True,
            "page_items": PAGE_ITEMS,
        },
    }
