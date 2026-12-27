"""CSV output (plan section 9, spec section 11)."""

from __future__ import annotations

import bisect
import csv
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from cpe.match import segment as seg
from cpe.match.dsl import Slot, parse
from cpe.match.result import Result
from cpe.normalize.text import NormalizedText

Spans = Sequence[tuple[int, int]]

# Common spreadsheet formula/control introducers. A leading tab inside a quoted
# field is the CSV-only text guard; JSONL and source files remain unchanged. This
# reduces a known CSV-injection class but is not a claim that every spreadsheet
# application is safe after import.
FORMULA_PREFIXES = (
    "=",
    "+",
    "-",
    "@",
    "\t",
    "\r",
    "\n",
    "\x00",
    "\ufeff",
    "＝",
    "＋",
    "－",
    "＠",
)
_FORMULA_AFTER_SPACE = ("=", "+", "-", "@", "＝", "＋", "－", "＠")
_LEADING_CONTROL_CHARS = "\x00\ufeff"
_DANGEROUS_FIRST_CHARS = frozenset(FORMULA_PREFIXES) | frozenset(_LEADING_CONTROL_CHARS)
# All 29 Unicode code points where str.isspace() is True, precomputed so
# excel_safe and CSV writers avoid per-cell .isspace() calls.
_UNICODE_WHITESPACE = frozenset(
    "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_EXCEL_GUARD_CHARS = _DANGEROUS_FIRST_CHARS | _UNICODE_WHITESPACE


def excel_safe(value: str) -> str:
    """Prefix a CSV cell when a spreadsheet could read it as a formula.

    Leading whitespace/control characters are preserved, but a formula
    introducer after them is still guarded, including the fullwidth variants
    listed by OWASP. Dangerous cells get a leading tab inside a quoted CSV field.
    The returned value never strips or otherwise rewrites the stored text. Empty
    cells and the display ellipsis (`…`) are untouched. The guard is applied only
    by CSV writers and is not a universal spreadsheet safety claim.
    """
    if not value or value[0] not in _EXCEL_GUARD_CHARS:
        return value
    index = 0
    while index < len(value) and (
        value[index].isspace() or value[index] in _LEADING_CONTROL_CHARS
    ):
        index += 1
    first = value[index : index + 1]
    if value.startswith(FORMULA_PREFIXES) or (first and first in _FORMULA_AFTER_SPACE):
        return "\t" + value
    return value


COLUMNS = (
    "result_id",
    "context_status",
    "match_status",
    "review_status",
    "run_id",
    "source",
    "text_id",
    "pattern_id",
    "pattern",
    "context_before",
    "segment",
    "context_after",
    "slot_A",
    "slot_B_candidates",
    "b_end_status",
    "b_start",
    "b_observed_end",
    "b_truncated",
    "alt_count",
    "offset_start",
    "offset_end",
    "title",
    "author",
    "author_birth",
    "link",
    "link_status",
    "grade",
    "evidence",
    "boundary_mode",
    "boundary_start",
    "boundary_end",
    "normalization",
)


MARKUP = "【】〖〗\\"
_DISPLAY_ESCAPE_RE = re.compile(r"[\r\n\\【】〖〗]")


def display(text: str) -> str:
    """Text as shown to the researcher: line breaks are layout, not shown."""
    if "\r" in text:
        text = text.replace("\r", "")
    if "\n" in text:
        text = text.replace("\n", "")
    return text


def _display_escape(text: str) -> str:
    if _DISPLAY_ESCAPE_RE.search(text) is None:
        return text
    return escape(display(text))


def has_no_escape_chars(reference: str) -> bool:
    """True when `reference` contains no line breaks or source markup characters."""
    return _DISPLAY_ESCAPE_RE.search(reference) is None


def hidden_spans(normalized: NormalizedText) -> tuple[tuple[int, int], ...]:
    """Source spans never shown: notes and attached annotations, markers included.

    They are not running text (researcher decision, spec 11); offsets stay source
    positions, so a reader still finds them in the reference text.
    """
    found = (*normalized.notes, *normalized.annotations)
    return tuple(sorted((start, end) for _, start, end in found))


def _hidden_range(hidden: Spans, start: int, end: int) -> tuple[int, int]:
    """Slice bounds `(first, last)` of `hidden` spans overlapping `[start, end)`."""
    if not hidden or start >= end:
        return 0, 0
    first = bisect.bisect_right(hidden, (start, start))
    while first > 0 and hidden[first - 1][1] > start:
        first -= 1
    last = bisect.bisect_left(hidden, (end, 0))
    return first, last


def shown(
    reference: str,
    start: int,
    end: int,
    hidden: Spans = (),
    *,
    no_linebreaks: bool = False,
) -> str:
    """`reference[start:end]` as shown: hidden spans and line breaks left out.

    `hidden` must be sorted and non-overlapping, as `hidden_spans` returns it.
    """
    if start >= end:
        return ""
    if not hidden:
        return reference[start:end] if no_linebreaks else display(reference[start:end])
    first, last = _hidden_range(hidden, start, end)
    if first >= last:
        return reference[start:end] if no_linebreaks else display(reference[start:end])
    parts: list[str] = []
    cursor = start
    for span_start, span_end in hidden[first:last]:
        if span_end <= cursor or span_start >= end:
            continue
        if span_start > cursor:
            parts.append(reference[cursor:span_start])
        cursor = min(span_end, end)
    if cursor < end:
        parts.append(reference[cursor:end])
    joined = "".join(parts)
    return joined if no_linebreaks else display(joined)


@dataclass(frozen=True)
class TextView:
    """One text as the CSV shows it: source, sentences and hidden spans."""

    reference: str
    normalized: NormalizedText
    # Sentence segments of the whole normalized text (spec 3.2, with the text's
    # full-stop role, 3.8), whatever the run's scope: context is read by sentence.
    sentences: tuple[seg.Segment, ...]
    hidden: tuple[tuple[int, int], ...]
    # Sentence starts, kept beside `sentences` so each result's context lookup
    # does not rebuild the list.
    starts: tuple[int, ...]
    # Provenance of the obtained text edges. Context must show an ellipsis when
    # it reaches a truncated text edge even if the last sentence has punctuation.
    text_start: seg.TextEdge
    text_end: seg.TextEdge


def text_view(
    reference: str,
    normalized: NormalizedText,
    sentence_delimiters: frozenset[str],
    text_start: seg.TextEdge,
    text_end: seg.TextEdge,
    *,
    sentences: tuple[seg.Segment, ...] | None = None,
    starts: tuple[int, ...] | None = None,
) -> TextView:
    if sentences is None:
        sentences = tuple(
            seg.split(normalized.text, sentence_delimiters, text_start, text_end)
        )
        starts = None
    return TextView(
        reference,
        normalized,
        sentences,
        hidden_spans(normalized),
        tuple(sentence.start for sentence in sentences) if starts is None else starts,
        text_start,
        text_end,
    )


@dataclass(frozen=True)
class ContextEdges:
    """Where the context of a segment stops, for screens that draw their own edges.

    ``start_edge``/``end_edge``: the context reaches a truncated start/end of the
    obtained text, which is exactly when ``context`` adds `…` to a non-empty
    ``before``/``after``. ``omitted_before``/``omitted_after``: whole sentences
    of the text lie beyond the shown context and are left out of it.
    """

    start_edge: bool = False
    end_edge: bool = False
    omitted_before: bool = False
    omitted_after: bool = False


def is_clean_display(view: TextView) -> bool:
    """True when `view.reference` has no hidden spans, line breaks, or markup chars."""
    return not view.hidden and _DISPLAY_ESCAPE_RE.search(view.reference) is None


# Indexed by start_edge | (end_edge << 1) | (omitted_before << 2)
# | (omitted_after << 3).
_CONTEXT_EDGES: tuple[ContextEdges, ...] = tuple(
    ContextEdges(
        start_edge=bool(mask & 1),
        end_edge=bool(mask & 2),
        omitted_before=bool(mask & 4),
        omitted_after=bool(mask & 8),
    )
    for mask in range(16)
)


def _context_bounds(
    view: TextView,
    norm_start: int,
    norm_end: int,
    src_start: int,
    src_end: int,
    *,
    segment_index: int | None = None,
    src_start_fn: Callable[[int], int] | None = None,
    src_end_fn: Callable[[int], int] | None = None,
) -> tuple[int, int, ContextEdges] | None:
    sentences = view.sentences
    if not sentences:
        return None
    norm = view.normalized
    starts = view.starts
    if (
        segment_index is not None
        and 0 <= segment_index < len(sentences)
        and sentences[segment_index].start == norm_start
        and sentences[segment_index].end == norm_end
    ):
        first = last = segment_index
    else:
        first = max(bisect.bisect_right(starts, norm_start) - 1, 0)
        if first + 1 >= len(starts) or norm_end <= starts[first + 1]:
            last = first
        else:
            last = max(
                bisect.bisect_right(starts, max(norm_start, norm_end - 1)) - 1, 0
            )
    opening_index = max(first - 1, 0)
    opening = sentences[opening_index]
    after_closing = min(last + 2, len(sentences))
    closing = sentences[after_closing - 1]
    mapped_begin = (
        src_start_fn(opening.start)
        if src_start_fn is not None
        else norm.src_start(opening.start)
    )
    begin = min(mapped_begin, src_start)
    stop = (
        sentences[after_closing].start
        if after_closing < len(sentences)
        else len(norm.text)
    )
    mapped_finish = src_end_fn(stop) if src_end_fn is not None else norm.src_end(stop)
    finish = max(mapped_finish, src_end)
    start_edge = opening.boundary_start == "truncated" or (
        view.text_start == "truncated" and begin <= 0
    )
    end_edge = closing.boundary_end == "truncated" or (
        view.text_end == "truncated" and stop >= len(norm.text)
    )
    omitted_before = opening_index > 0
    omitted_after = after_closing < len(sentences)
    edges = _CONTEXT_EDGES[
        int(start_edge)
        | (int(end_edge) << 1)
        | (int(omitted_before) << 2)
        | (int(omitted_after) << 3)
    ]
    return begin, finish, edges


def context(
    view: TextView, norm_start: int, norm_end: int, src_start: int, src_end: int
) -> tuple[str, str]:
    before, after, _ = context_with_edges(
        view, norm_start, norm_end, src_start, src_end
    )
    return before, after


def context_with_edges(
    view: TextView,
    norm_start: int,
    norm_end: int,
    src_start: int,
    src_end: int,
    *,
    no_escape: bool = False,
    segment_index: int | None = None,
    src_start_fn: Callable[[int], int] | None = None,
    src_end_fn: Callable[[int], int] | None = None,
) -> tuple[str, str, ContextEdges]:
    """Source text before and after a segment, one sentence each way (spec 11).

    Before: from the start of the sentence preceding the one that holds the
    segment start, up to the segment. After: from the segment end through the
    sentence following the one that holds its last code point, with the
    boundary after it (delimiter and closing quotation marks, spec 3.2). Only
    text the source holds is shown: at an edge of the obtained text there is
    nothing more, and a truncated edge gets `…`.
    """
    bounds = _context_bounds(
        view,
        norm_start,
        norm_end,
        src_start,
        src_end,
        segment_index=segment_index,
        src_start_fn=src_start_fn,
        src_end_fn=src_end_fn,
    )
    if bounds is None:
        return "", "", _CONTEXT_EDGES[0]
    begin, finish, edges = bounds
    if not view.hidden:
        if no_escape:
            before = view.reference[begin:src_start]
            after = view.reference[src_end:finish]
        else:
            before = _display_escape(view.reference[begin:src_start])
            after = _display_escape(view.reference[src_end:finish])
    elif no_escape:
        before = shown(
            view.reference, begin, src_start, view.hidden, no_linebreaks=True
        )
        after = shown(view.reference, src_end, finish, view.hidden, no_linebreaks=True)
    else:
        before = escape(shown(view.reference, begin, src_start, view.hidden))
        after = escape(shown(view.reference, src_end, finish, view.hidden))
    if before and edges.start_edge:
        before = "…" + before
    if after and edges.end_edge:
        after = after + "…"
    return before, after, edges


def row(
    result: Result,
    reference: str,
    run_id: str,
    title: str,
    normalization: str,
    paired: frozenset[tuple[int, int]] = frozenset(),
    hidden: Spans = (),
    around: tuple[str, str] = ("", ""),
    *,
    marked_segment: str | None = None,
) -> dict[str, str]:
    open_slot = result.open_slot
    values: dict[str, str] = {column: "" for column in COLUMNS}
    values.update(
        result_id=result.result_id,
        context_status=result.context_status,
        match_status=result.kind,
        review_status=result.review_status,
        run_id=run_id,
        source=result.source,
        text_id=result.text_id,
        pattern_id=result.pattern_id,
        pattern=result.pattern,
        context_before=around[0],
        segment=(
            segment_display(result, reference, paired, hidden)
            if marked_segment is None
            else marked_segment
        ),
        context_after=around[1],
        alt_count=str(result.alt_count),
        title=title,
        grade=result.grade,
        evidence=result.evidence,
        boundary_mode=result.mode,
        boundary_start=result.segment.boundary_start,
        boundary_end=result.segment.boundary_end,
        normalization=normalization,
    )
    # spec 11: the first internal slot of the pattern. On an `adjacent` row that
    # slot can be the one the diagnostic left out, so slots[0] would be the next.
    name = first_internal_slot(result.pattern)
    first = next((hit for hit in result.slots if hit.name == name), None)
    if first is not None:
        values["slot_A"] = shown(reference, first.src.start, first.src.end, hidden)
    if result.fixed:
        values["offset_start"] = str(result.fixed[0].src.start)
        values["offset_end"] = str(result.fixed[-1].src.end)
    if open_slot is not None:
        b = open_slot.b_start.src
        values.update(
            slot_B_candidates="|".join(
                shown(reference, b, rep.end.src, hidden)
                for rep in open_slot.representatives
            ),
            b_end_status=open_slot.b_end_status,
            b_start=str(b),
            b_observed_end=str(open_slot.observed_end.src),
            b_truncated="true" if open_slot.truncated else "false",
        )
    return values


def segment_display(
    result: Result,
    reference: str,
    paired: frozenset[tuple[int, int]] = frozenset(),
    hidden: Spans = (),
    *,
    paired_includes_fixed: bool = False,
    no_escape: bool = False,
) -> str:
    """Source text of the segment with every search term marked (spec 11)."""
    start, end = result.segment_src.start, result.segment_src.end
    strong: Collection[tuple[int, int]]
    if paired_includes_fixed or all(
        (hit.src.start, hit.src.end) in paired for hit in result.fixed
    ):
        strong = paired
    else:
        strong = set(paired) | {(hit.src.start, hit.src.end) for hit in result.fixed}
    literals = pattern_literals(result.pattern)
    text = mark_terms(
        reference, start, end, strong, literals, hidden, no_escape=no_escape
    )
    if result.segment.boundary_start == "truncated":
        text = "…" + text
    if result.segment.boundary_end == "truncated":
        text = text + "…"
    return text


def render_marked(
    reference: str,
    start: int,
    end: int,
    marks: Sequence[tuple[int, int, str, str]],
    hidden: Spans = (),
    *,
    no_escape: bool = False,
    hidden_bounds: tuple[int, int] | None = None,
) -> str:
    """Render `reference[start:end]` with sorted non-overlapping marked spans.

    Each mark is `(span_start, span_end, opening, closing)`. Hidden spans and
    line breaks are left out, and source markup characters are escaped while
    walking `hidden` once across all slices.
    """
    if not marks:
        if start >= end:
            return ""
        if not hidden:
            return (
                reference[start:end]
                if no_escape
                else _display_escape(reference[start:end])
            )
        if no_escape:
            return shown(reference, start, end, hidden, no_linebreaks=True)
        return escape(shown(reference, start, end, hidden))
    low = min(start, marks[0][0])
    high = max(end, marks[-1][1])
    if hidden:
        if hidden_bounds is not None and low == start and high == end:
            first, last = hidden_bounds
        else:
            first, last = _hidden_range(hidden, low, high)
    else:
        first = last = 0
    if first >= last:
        parts: list[str] = []
        cursor = start
        if no_escape or _DISPLAY_ESCAPE_RE.search(reference, low, high) is None:
            for span_start, span_end, opening, closing in marks:
                if span_start > cursor:
                    parts.append(reference[cursor:span_start])
                parts.append(opening)
                if span_end > span_start:
                    parts.append(reference[span_start:span_end])
                parts.append(closing)
                cursor = span_end
            if end > cursor:
                parts.append(reference[cursor:end])
        else:
            for span_start, span_end, opening, closing in marks:
                if span_start > cursor:
                    parts.append(_display_escape(reference[cursor:span_start]))
                parts.append(opening)
                if span_end > span_start:
                    parts.append(_display_escape(reference[span_start:span_end]))
                parts.append(closing)
                cursor = span_end
            if end > cursor:
                parts.append(_display_escape(reference[cursor:end]))
        return "".join(parts)

    parts = []
    hidden_index = first

    def emit(slice_start: int, slice_end: int) -> None:
        nonlocal hidden_index
        if slice_start >= slice_end:
            return
        while hidden_index < last and hidden[hidden_index][1] <= slice_start:
            hidden_index += 1
        cursor = slice_start
        index = hidden_index
        while index < last:
            h_start, h_end = hidden[index]
            if h_start >= slice_end:
                break
            if h_end > cursor:
                if h_start > cursor:
                    parts.append(
                        reference[cursor:h_start]
                        if no_escape
                        else _display_escape(reference[cursor:h_start])
                    )
                cursor = h_end if h_end < slice_end else slice_end
            index += 1
        if cursor < slice_end:
            parts.append(
                reference[cursor:slice_end]
                if no_escape
                else _display_escape(reference[cursor:slice_end])
            )
        while hidden_index < last and hidden[hidden_index][1] <= slice_end:
            hidden_index += 1

    cursor = start
    for span_start, span_end, opening, closing in marks:
        emit(cursor, span_start)
        parts.append(opening)
        emit(span_start, span_end)
        parts.append(closing)
        cursor = span_end
    emit(cursor, end)
    return "".join(parts)


def mark_terms(
    reference: str,
    start: int,
    end: int,
    strong: Collection[tuple[int, int]],
    literals: Sequence[str],
    hidden: Spans = (),
    *,
    no_escape: bool = False,
) -> str:
    """`reference[start:end]` with search terms marked (spec 11).

    【】 marks the `strong` spans: terms that belong to a placement. 〖〗 marks,
    one level lower, other occurrences of the pattern's literals spelled as
    written; an occurrence overlapping a strong span is not shown, so a strong
    mark is never widened by a literal that no placement uses. Overlapping spans
    of one level share a bracket, touching ones (以爲) keep their own. Source
    characters that are themselves markup, 【 】 〖 〗 and the backslash, are
    shown preceded by a backslash so they cannot be read as marks. `hidden`
    spans (notes, attached annotations) and line breaks are left out, and so
    is any occurrence inside a hidden span.
    """
    strong_spans = _merge(span for span in strong if start <= span[0] < end)
    hidden_bounds = _hidden_range(hidden, start, end) if hidden else (0, 0)
    first_hidden, last_hidden = hidden_bounds
    weak: set[tuple[int, int]] = set()
    if literals:
        overlaps: Sequence[tuple[int, int]]
        if first_hidden >= last_hidden:
            overlaps = strong_spans
        elif strong_spans:
            overlaps = _merge([*strong_spans, *hidden[first_hidden:last_hidden]])
        else:
            # hidden_spans() guarantees hidden is already sorted and non-overlapping.
            overlaps = hidden[first_hidden:last_hidden]
        gaps: list[tuple[int, int]] = []
        cursor = start
        for o_start, o_end in overlaps:
            if o_end <= cursor:
                continue
            if o_start >= end:
                break
            if o_start > cursor:
                gaps.append((cursor, o_start))
            if o_end > cursor:
                cursor = o_end
        if cursor < end:
            gaps.append((cursor, end))
        for literal in literals:
            lit_len = len(literal)
            for gap_start, gap_end in gaps:
                if gap_end - gap_start < lit_len:
                    continue
                index = reference.find(literal, gap_start, gap_end)
                while index >= 0:
                    weak.add((index, index + lit_len))
                    index = reference.find(literal, index + 1, gap_end)
    marks: list[tuple[int, int, str, str]] = [
        (s, e, "【", "】") for s, e in strong_spans
    ]
    if weak:
        marks.extend((s, e, "〖", "〗") for s, e in _merge(weak))
        marks.sort()
    return render_marked(
        reference,
        start,
        end,
        marks,
        hidden,
        no_escape=no_escape,
        hidden_bounds=hidden_bounds,
    )


def _merge(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for span_start, span_end in sorted(spans):
        if merged and span_start < merged[-1][1]:
            prev_start, prev_end = merged[-1]
            if span_end > prev_end:
                merged[-1] = (prev_start, span_end)
        else:
            merged.append((span_start, span_end))
    return merged


def escape(text: str) -> str:
    """Source markup characters preceded by a backslash (spec 11)."""
    # Escape existing backslashes before inserting new ones.
    if "\\" in text:
        text = text.replace("\\", "\\\\")
    if "【" in text:
        text = text.replace("【", "\\【")
    if "】" in text:
        text = text.replace("】", "\\】")
    if "〖" in text:
        text = text.replace("〖", "\\〖")
    if "〗" in text:
        text = text.replace("〗", "\\〗")
    return text


@lru_cache(maxsize=256)
def first_internal_slot(pattern: str) -> str | None:
    """Name of the pattern's first internal slot, or None without one."""
    return next(
        (
            element.name
            for element in parse(pattern).between
            if isinstance(element, Slot)
        ),
        None,
    )


@lru_cache(maxsize=256)
def pattern_literals(pattern: str) -> tuple[str, ...]:
    """Every option of every fixed element, from the parsed expression.

    Parsing (not splitting on spaces) keeps `not` literals and other slot
    syntax out of the search terms.
    """
    return tuple(option for fixed in parse(pattern).fixed for option in fixed.options)


def write(
    path: Path,
    results: Iterable[Result],
    views: Mapping[str, TextView],
    titles: Mapping[str, str],
    run_id: str,
    normalization: str,
    normalizations: Mapping[str, str] | None = None,
) -> None:
    results = list(results)
    # Fixed spans of every placement per pattern and segment, so each row can
    # tell terms that belong to some placement from stray occurrences.
    paired: dict[tuple[str, str, int, int], set[tuple[int, int]]] = {}
    for result in results:
        key = (
            result.text_id,
            result.pattern_id,
            result.segment.start,
            result.segment.end,
        )
        paired.setdefault(key, set()).update(
            (hit.src.start, hit.src.end) for hit in result.fixed
        )
    rows = []
    previous_key = None
    around = ("", "")
    marked = ""
    for result in results:
        view = views[result.text_id]
        segment_key = (
            result.text_id,
            result.pattern_id,
            result.segment.start,
            result.segment.end,
        )
        # Consecutive placements share the union of their marked spans. Use
        # exact source bounds and edge labels even when normalized bounds agree.
        render_key = (segment_key, result.segment, result.segment_src, result.pattern)
        if render_key != previous_key:
            paired_spans = frozenset(paired[segment_key])
            around = context(
                view,
                result.segment.start,
                result.segment.end,
                result.segment_src.start,
                result.segment_src.end,
            )
            marked = segment_display(
                result,
                view.reference,
                paired_spans,
                view.hidden,
                paired_includes_fixed=True,
            )
            previous_key = render_key
        rows.append(
            row(
                result,
                view.reference,
                run_id,
                titles.get(result.text_id, ""),
                (normalizations or {}).get(result.text_id, normalization),
                hidden=view.hidden,
                around=around,
                marked_segment=marked,
            )
        )
    # utf-8-sig writes the BOM that lets Excel detect UTF-8 (plan 9).
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=COLUMNS,
            lineterminator="\n",
            quoting=csv.QUOTE_ALL,
        )
        writer.writeheader()
        writer.writerows(
            {column: excel_safe(value) for column, value in row.items()} for row in rows
        )
