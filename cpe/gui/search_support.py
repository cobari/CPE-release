"""Shared input and date contracts for reference-only source connections."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

from cpe.itkc.query import QueryError, Term, parse

_T = TypeVar("_T")


# Codes a source raises after its answer arrived; any other one means it did not.
_RECEIVED = {
    "search_layout": "source_layout",
    "search_result_layout": "source_layout",
    "search_large": "source_large",
}


def single_term(
    request: dict[str, Any], source_error: str, forbidden: str = ""
) -> tuple[str, str | None]:
    """Accept one unquoted literal without sending provider-dependent syntax."""
    if request.get("mode") != "words":
        return "", source_error
    query = request.get("query")
    if not isinstance(query, str):
        return "", "bad_query"
    query = query.strip()
    if not query:
        return "", "empty"
    if any(char.isspace() or char in forbidden for char in query):
        return "", source_error
    try:
        tree = parse(query)
    except QueryError:
        return "", "bad_query"
    if not isinstance(tree, Term) or tree.text != query:
        return "", source_error
    return query, None


def undecoded(*texts: str) -> list[str]:
    """The reason label for a row whose text lost characters while decoding."""
    return ["undecoded_characters"] if any("\ufffd" in text for text in texts) else []


def recorded_year(label: str) -> dict[str, Any] | None:
    """Use only an explicit leading four-digit year, retaining the source label.

    Regnal years, ranges, unknown dates and negative years are not converted.
    A parenthesized qualifier may accompany an explicit year. This parses a
    metadata format, not a classical reading or a calendar conversion.
    """
    match = re.fullmatch(r"([1-9][0-9]{3})(?:\s*\([^()]+\))?", label.strip())
    if not match:
        return None
    return {
        "kind": "source_date",
        "label": label,
        "year": int(match[1]),
        "from": None,
        "to": None,
    }


def run_single_term_search(
    request: dict[str, Any],
    query_error: str,
    fetch: Callable[[str], _T],
    *,
    cap_error: type[Exception],
    source_error: type[Exception],
    checkpoint: Callable[[], None] | None = None,
    forbidden: str = "",
    max_chars: int | None = None,
    validate: Callable[[str], str | None] | None = None,
    error_map: Mapping[str, str] | None = None,
) -> tuple[str, _T | None, dict[str, Any] | None]:
    """Validate one term, execute ``fetch``, map cap/source errors, and checkpoint."""
    term, error = single_term(request, query_error, forbidden)
    if error:
        return "", None, {"error": error}
    if max_chars is not None and len(term) > max_chars:
        error = query_error
        return "", None, {"error": error}
    if validate is not None:
        error = validate(term)
        if error:
            return "", None, {"error": error}
    try:
        fetched = fetch(term)
    except cap_error:
        return "", None, {"error": "source_cap"}
    except source_error as exc:
        code = str(exc)
        if error_map and code in error_map:
            error = error_map[code]
        elif code == "search_query":
            error = query_error
        else:
            error = _RECEIVED.get(code, "source_failed")
        return "", None, {"error": error}
    if checkpoint:
        checkpoint()
    return term, fetched, None


def reference_row(
    *,
    row_id: str,
    text_id: str,
    title: str,
    link: str,
    era: dict[str, Any] | None = None,
    segment: str = "",
    edges: Mapping[str, Any] | None = None,
    reasons: list[str] | None = None,
    matched_field: str | None = None,
    citation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one occurrence-shaped reference row with shared defaults."""
    row: dict[str, Any] = {
        "id": row_id,
        "text_id": text_id,
        "title": title,
        "link": link,
        "era": era,
        "kind": "occurrence",
        "before": "",
        "segment": segment,
        "after": "",
        "a": "",
        "b": [],
        "reasons": ["candidate_reference"] if reasons is None else list(reasons),
    }
    if edges:
        row.update(edges)
    if matched_field is not None:
        row["matched_field"] = matched_field
    if citation is not None:
        row["citation"] = citation
    return row


def single_term_response(
    rows: list[dict[str, Any]],
    source: dict[str, Any],
    *,
    bucket: str = "likely",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one words-mode response placing ``rows`` in ``likely`` or ``less``."""
    response: dict[str, Any] = {
        "mode": "words",
        "likely": rows if bucket == "likely" else [],
        "less": rows if bucket == "less" else [],
        "source": source,
    }
    if extra:
        response.update(extra)
    return response
