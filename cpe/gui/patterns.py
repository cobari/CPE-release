"""Shared local pattern search and presentation for GUI and MCP clients.

Reuses the existing matcher engine, pattern file loader, and export serializers to
provide structured candidate rows with unchanged canonical JSONL records.
"""

from __future__ import annotations

from typing import Any

from cpe.cancellation import Checkpoint
from cpe.export import csv_out, jsonl
from cpe.export.deferred import DeferredResultRecord
from cpe.gui.service import (
    Library,
    RowBudget,
    Text,
    crosses_break,
    edge_flags,
    matched_span,
    pattern_reasons,
    pattern_references,
)
from cpe.local.search import _source_mappers
from cpe.match.dsl import DslError, Pattern, Slot
from cpe.match.engine import (
    Settings,
    clause_delimiters,
    match_batches,
    prepare_pattern,
)
from cpe.match.pattern_file import PatternFileError, PatternSpec, from_mapping, loads
from cpe.match.result import Result
from cpe.normalize.options import NormalizationError


def _is_pair_like(pattern: Pattern) -> bool:
    """True if pattern has exactly two fixed terms and one internal slot."""
    return (
        len(pattern.fixed) == 2
        and len(pattern.between) == 1
        and isinstance(pattern.between[0], Slot)
    )


def search(
    library: Library,
    *,
    expression: str = "",
    pattern_content: bytes | None = None,
    checkpoint: Checkpoint = None,
    inline_id: str = "mcp-pattern",
    include_records: bool = True,
    defer_records: bool = False,
    references_only: bool = False,
    budget: RowBudget | None = None,
) -> dict[str, Any]:
    """Search local texts using an inline DSL expression or TOML pattern content.

    Exactly one of ``expression`` or ``pattern_content`` must be supplied.
    Returns a dict with ``mode="pattern"``, ``likely`` rows, and ``less`` rows.
    """
    if references_only and include_records:
        raise ValueError("References exclude canonical records")
    expr_clean = expression.strip()
    has_expr = bool(expr_clean)
    has_content = pattern_content is not None

    if not has_expr and not has_content:
        return {"error": "empty"}
    if has_expr and has_content:
        return {"error": "bad_request"}

    if checkpoint:
        checkpoint()

    specs: list[PatternSpec]
    if has_expr:
        try:
            spec = from_mapping({"id": inline_id, "expr": expr_clean}, "<expression>")
            specs = [spec]
        except (DslError, PatternFileError):
            return {"error": "bad_pattern"}
    else:
        assert pattern_content is not None
        if not pattern_content.strip():
            return {"error": "empty"}
        try:
            specs = loads(pattern_content, "MCP pattern file")
        except (DslError, PatternFileError, UnicodeDecodeError):
            return {"error": "bad_pattern"}
        if not specs:
            return {"error": "bad_pattern"}

    settings = library.settings
    options = settings.normalization

    try:
        prepared_specs = [prepare_pattern(spec, options) for spec in specs]
        # Cache second fixed literals from prepared patterns to detect skips_nearer.
        spec_seconds: dict[str, set[str]] = {
            spec.id: set(prepared.pattern.fixed[1].options)
            for spec, prepared in zip(specs, prepared_specs, strict=True)
            if _is_pair_like(spec.pattern)
        }
        likely: list[dict[str, Any]] = []
        less: list[dict[str, Any]] = []
        candidates = library.pattern_candidates(prepared_specs, checkpoint)
        inputs = (text.matcher_input(settings) for text in candidates)
        for index, results in match_batches(
            inputs, specs, prepared_specs, settings, checkpoint
        ):
            if references_only:
                references = pattern_references(
                    candidates[index], results, settings, spec_seconds, checkpoint
                )
                for result, row in zip(results, references, strict=True):
                    row["pattern_id"] = result.pattern_id
                    (less if row["reasons"] else likely).append(row)
            else:
                _render_batch(
                    candidates[index],
                    results,
                    settings,
                    spec_seconds,
                    include_records,
                    checkpoint,
                    likely,
                    less,
                    defer_records=defer_records,
                    budget=budget,
                )
            del results
    except NormalizationError:
        return {"error": "normalization"}
    except PatternFileError:
        return {"error": "bad_pattern"}

    if checkpoint:
        checkpoint()

    return {
        "mode": "pattern",
        "patterns": [
            {"id": spec.id, "canonical": spec.pattern.canonical()} for spec in specs
        ],
        "likely": likely,
        "less": less,
    }


def _render_batch(
    text: Text,
    results: list[Result],
    settings: Settings,
    spec_seconds: dict[str, set[str]],
    include_records: bool,
    checkpoint: Checkpoint,
    likely: list[dict[str, Any]],
    less: list[dict[str, Any]],
    *,
    defer_records: bool = False,
    budget: RowBudget | None = None,
) -> None:
    # Pre-collect fixed hits per (pattern_id, text_id, segment.start, segment.end)
    # to keep 【】 highlight markers uniform across placements in the same segment.
    paired: dict[tuple[str, str, int, int], set[tuple[int, int]]] = {}
    for result in results:
        key = (
            result.pattern_id,
            result.text_id,
            result.segment.start,
            result.segment.end,
        )
        paired.setdefault(key, set()).update(
            (hit.src.start, hit.src.end) for hit in result.fixed
        )

    rendered: dict[
        tuple[str, str, int, int], tuple[str, str, str, csv_out.ContextEdges]
    ] = {}

    marks = clause_delimiters(
        settings, text.local.punctuation, text.local.halfwidth_punctuation
    )
    view: csv_out.TextView | None = None
    no_escape = False
    src_start_fn = None
    src_end_fn = None
    first_names: dict[str, str | None] = {}
    for result in results:
        if checkpoint:
            checkpoint()

        if view is None:
            view = text.view
            no_escape = csv_out.has_no_escape_chars(view.reference)
            _, src_start_fn, src_end_fn = _source_mappers(view.normalized)
        key = (
            result.pattern_id,
            result.text_id,
            result.segment.start,
            result.segment.end,
        )

        if key not in rendered:
            before, after, edges = csv_out.context_with_edges(
                view,
                result.segment.start,
                result.segment.end,
                result.segment_src.start,
                result.segment_src.end,
                no_escape=no_escape,
                src_start_fn=src_start_fn,
                src_end_fn=src_end_fn,
            )
            rendered[key] = (
                before,
                csv_out.segment_display(
                    result,
                    view.reference,
                    frozenset(paired[key]),
                    view.hidden,
                    paired_includes_fixed=True,
                    no_escape=no_escape,
                ),
                after,
                edges,
            )
        before, segment_shown, after, edges = rendered[key]

        reasons = pattern_reasons(
            result, text, spec_seconds.get(result.pattern_id), marks
        )

        # Slot A: first internal slot of the pattern (canonical csv_out logic),
        # reused from the single pass that formats result.slots.
        first_name = first_names.get(result.pattern)
        if result.pattern not in first_names:
            first_name = csv_out.first_internal_slot(result.pattern)
            first_names[result.pattern] = first_name
        a_shown = ""
        slots_shown: list[dict[str, str]] = []
        matched_first = False
        for hit in result.slots:
            value = csv_out.shown(
                view.reference,
                hit.src.start,
                hit.src.end,
                view.hidden,
                no_linebreaks=no_escape,
            )
            if not matched_first and first_name is not None and hit.name == first_name:
                a_shown = value
                matched_first = True
            slots_shown.append({"name": hit.name, "value": value})

        # Slot B: open slot representative candidates
        b_shown: list[str] = []
        if result.open_slot is not None:
            b_start = result.open_slot.b_start.src
            b_shown = [
                csv_out.shown(
                    view.reference,
                    b_start,
                    rep.end.src,
                    view.hidden,
                    no_linebreaks=no_escape,
                )
                for rep in result.open_slot.representatives
            ]
            slots_shown.append(
                {
                    "name": result.open_slot.name,
                    "value": " · ".join(b_shown),
                }
            )

        row: dict[str, Any] = {
            "id": result.result_id,
            "text_id": result.text_id,
            "pattern_id": result.pattern_id,
            "pattern": result.pattern,
            "title": text.title,
            "link": text.link,
            "era": text.era,
            "kind": result.kind,
            "before": before,
            "segment": segment_shown,
            "after": after,
            "edges": edge_flags(
                edges,
                result.segment.boundary_start,
                result.segment.boundary_end,
                crosses=crosses_break(view.reference, matched_span(result)),
            ),
            "a": a_shown,
            "b": b_shown,
            "slots": slots_shown,
            "reasons": reasons,
        }
        if include_records:
            row["record"] = (
                DeferredResultRecord(result)
                if defer_records
                else jsonl.to_record(result)
            )

        if budget:
            budget.add(row)
        if reasons:
            less.append(row)
        else:
            likely.append(row)
