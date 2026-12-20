"""How far a result sort reaches, shared by the GUI bridge and the MCP service.

A local folder is matched completely, so a date sort reorders every result. An
online provider returns a bounded first page: re-sorting that page here orders
only the received rows, never the provider's whole result set. Only providers
whose own pre-pagination chronological order was verified (see
docs/research/online-server-sort-audit.md) can return a date-sorted first page.

The GUI uses ``cpe/gui/static/result-state.js`` (``effectivePanelSort``) to order
rows and ``app.js`` (``renderPanelSortScope``) to explain that order. Keep them
in sync with this module so exports and MCP answers never present a bounded
page as the corpus's oldest or newest attestations.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any, Literal, get_args

# The result orders every surface accepts. ``SortOrder`` is the literal type the
# MCP tool schemas expose; ``SORTS`` is derived from it so a new order added to one
# cannot be missing from the other's validation.
SortOrder = Literal["source", "era", "era-desc"]
SORTS: tuple[str, ...] = get_args(SortOrder)
DATE_SORTS = ("era", "era-desc")
# Date kinds that have a catalog label (``sort.date_kind.*``); any other kind is
# reported by code only, without a translated basis phrase.
DATE_KINDS = frozenset(("published", "author_life", "dynasty", "source_date"))

# Provider-side chronological orders. ``supported`` lists only orders verified
# to be applied before pagination over the provider's full result count;
# ``default`` is the order the provider uses when CPE sends no sort parameter.
# Adding an unverified order here makes a first page look like a full-corpus
# chronology.
SERVER_SORTS: dict[str, dict[str, Any]] = {
    "cbeta": {
        "default": "source",
        "supported": ("source", "era", "era-desc"),
        "basis": "dynasty",
    },
    "sillok": {"default": "era", "supported": ("era",), "basis": "annals_order"},
}


def era_year(row: Mapping[str, Any]) -> int | float | None:
    """The row's sortable year, or None when it has no finite numeric year."""
    era = row.get("era")
    if not isinstance(era, Mapping):
        return None
    year = era.get("year")
    if isinstance(year, bool) or not isinstance(year, (int, float)):
        return None
    try:
        return year if math.isfinite(year) else None
    except OverflowError:
        # A provider can supply an integer too large for the UI's numeric type.
        return None


def date_coverage(
    likely: Iterable[Mapping[str, Any]], less: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Count rows with a sortable year per group and name the date kinds seen."""
    counts = {"likely": 0, "less": 0}
    kinds: set[str] = set()
    for group, rows in (("likely", likely), ("less", less)):
        for row in rows:
            if era_year(row) is None:
                continue
            counts[group] += 1
            kind = row["era"].get("kind")
            if isinstance(kind, str) and kind:
                kinds.add(kind)
    return {"dated_counts": counts, "era_kinds": sorted(kinds)}


def server_sort_metadata(source: str, applied: str) -> dict[str, Any]:
    """The ``server_sort`` block an online answer carries for ``source``."""
    spec = SERVER_SORTS[source]
    return {
        "applied": applied,
        "default": spec["default"],
        "supported": list(spec["supported"]),
        "basis": spec["basis"],
    }


def provider_sort(source: str, requested: str) -> str | None:
    """The sort to send in the provider request, or None for the adapter default.

    Only a supported, non-default order is sent; the adapter already applies its
    default without a parameter, and an unsupported order must not be sent at all.
    """
    spec = SERVER_SORTS.get(source)
    if spec is None or requested == spec["default"]:
        return None
    return requested if requested in spec["supported"] else None


def _valid_server_sort(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    if not isinstance(value.get("applied"), str):
        return None
    if not isinstance(value.get("supported"), list):
        return None
    return value


def sort_scope(
    requested: str,
    *,
    local: bool,
    received: int,
    coverage: Mapping[str, Any],
    server_sort: Any = None,
    received_opt_in: bool = False,
) -> dict[str, Any]:
    """Decide which order the received rows get and how far it reaches.

    ``applied`` is the order CPE applies to the received rows (``source`` keeps
    the provider's order). ``scope`` names what that order covers:
    ``local_results`` (every match in a loaded folder), ``provider_order`` (no
    chronology claimed), ``server_full_results`` (the provider sorted its full
    result set before paging, by ``server_sort.applied``) or ``received_sample``
    (CPE sorted only the received rows; ``partial`` is true). ``notice`` is the
    catalog key the GUI shows for the same state, with ``notice_params``.
    """
    if requested not in SORTS:
        raise ValueError("invalid sort")
    if local:
        return {"requested": requested, "applied": requested, "scope": "local_results"}
    dated_counts = dict(coverage.get("dated_counts") or {})
    dated = sum(dated_counts.values())
    kinds = list(coverage.get("era_kinds") or [])
    answer: dict[str, Any] = {
        "requested": requested,
        "applied": "source",
        "scope": "provider_order",
        "partial": False,
        "received": received,
        "dated_counts": dated_counts,
        "era_kinds": kinds,
    }
    server = _valid_server_sort(server_sort)
    if server is not None:
        # A server-sorted panel never offers a local re-sort: its first page is
        # already in the provider's full-result order, and reversing it locally
        # would present the earliest page as the latest attestations.
        applied = server["applied"]
        supported = server["supported"]
        basis = server.get("basis")
        if applied in DATE_SORTS:
            answer["scope"] = "server_full_results"
        if requested == "source":
            if applied != server.get("default") and "source" in supported:
                answer["notice"] = "sort.server_stale_source"
                answer["warning"] = "sort_kept_server_order"
            return answer
        if received == 0:
            return answer
        if applied == requested:
            answer["notice"] = (
                "sort.server_applied_asc"
                if requested == "era"
                else "sort.server_applied_desc"
            )
        elif requested in supported:
            answer["notice"] = (
                "sort.server_available_asc"
                if requested == "era"
                else "sort.server_available_desc"
            )
            answer["warning"] = "sort_kept_source_order"
        else:
            answer["notice"] = "sort.server_asc_only"
            answer["warning"] = "sort_kept_source_order"
        answer["notice_params"] = {"basis": basis}
        return answer
    if requested == "source" or received == 0:
        return answer
    if dated == 0:
        answer["notice"] = "sort.online_no_dates"
        answer["warning"] = "sort_kept_source_order"
        return answer
    params: dict[str, Any] = {"dated": dated, "received": received}
    kind = kinds[0] if len(kinds) == 1 and kinds[0] in DATE_KINDS else None
    if kind is not None:
        params["kind"] = kind
    suffix = "_kind" if kind is not None else ""
    if received_opt_in:
        answer.update(applied=requested, scope="received_sample", partial=True)
        answer["notice"] = "sort.online_partial_active" + suffix
        answer["warning"] = "sort_received_sample_only"
    else:
        answer["notice"] = "sort.online_kept_source" + suffix
        answer["warning"] = "sort_kept_source_order"
        answer["received_sort_available"] = True
    answer["notice_params"] = params
    return answer
