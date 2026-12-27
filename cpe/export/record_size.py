"""Byte counts for compact UTF-8 JSON records without building their arrays.

The parity cases in tests/test_deferred_records.py compare these sizes with
the canonical encoders. Field lists account for punctuation once per shape.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from json.encoder import encode_basestring
from typing import TYPE_CHECKING

from cpe.export import jsonl
from cpe.match.result import (
    Boundary,
    BoundaryRange,
    MappedBoundaries,
    OpenSlotHit,
    Result,
)

if TYPE_CHECKING:
    from cpe.export.deferred import DeferredOccurrenceRecord


def _object(fields: str) -> int:
    # ASCII field names, one colon and two quotes per key, commas and braces.
    return 1 + sum(len(key) + 4 for key in fields.split())


_RESULT = _object(
    "schema result_id kind pattern_id pattern source text_id mode segment evidence "
    "context_status grade editorial_boundaries long_segment_warning fixed slots "
    "open_slot alt_count ambiguous adjacency joined_notes joined_annotations "
    "indeterminate_reason review_status"
)
_OCCURRENCE = _object(
    "schema result_id kind query source text_id mode segment evidence context_status "
    "grade editorial_boundaries long_segment_warning hits review_status"
)
_SEGMENT = _object("norm src src_deleted boundary_start boundary_end")
_FIXED = _object("literal norm src src_exact src_deleted")
_SLOT = _object("name norm src src_exact src_deleted")
_HIT = _object("text norm src src_exact src_deleted joined_notes joined_annotations")
_OPEN = _object("name b_start ends observed_end truncated representatives b_end_status")
_BOUNDARY = _object("norm src exact")
_REPRESENTATIVE = _object("norm src exact selected_by rules")
_JOINED = _object("norm src")
_ADJACENCY = _object("slot kind")


StringSize = Callable[[str], int]


def string_bytes(value: str) -> int:
    return len(encode_basestring(value).encode("utf-8"))


def snapshot_strings() -> StringSize:
    # A snapshot repeats pattern text and labels across rows. Only the current
    # preparation may hold these references, including private query literals.
    return lru_cache(maxsize=128)(string_bytes)


def _boolean(value: bool) -> int:
    return 4 if value else 5


def _array(count: int) -> int:
    return 2 + max(count - 1, 0)


def _pair(start: int, end: int) -> int:
    return 3 + len(str(start)) + len(str(end))


def _deleted(spans: tuple[tuple[int, int], ...]) -> int:
    if not spans:
        return 2
    return _array(len(spans)) + sum(_pair(start, end) for start, end in spans)


def _joined(spans: tuple[tuple[int, int, int], ...]) -> int:
    if not spans:
        return 2
    return _array(len(spans)) + sum(
        _JOINED + len(str(norm)) + _pair(start, end) for norm, start, end in spans
    )


def _boundary(value: Boundary) -> int:
    return (
        _BOUNDARY + len(str(value.norm)) + len(str(value.src)) + _boolean(value.exact)
    )


def _digits(start: int, stop: int) -> int:
    """Total decimal digits in a nonnegative half-open range."""
    width = len(str(start))
    power = 10**width
    total = 0
    while start < stop:
        end = min(power, stop)
        total += (end - start) * width
        start = end
        power *= 10
        width += 1
    return total


def _open_slot(hit: OpenSlotHit, measure: StringSize) -> int:
    ends = hit.ends
    size = (
        _OPEN
        + measure(hit.name)
        + _boundary(hit.b_start)
        + _boundary(hit.observed_end)
        + _boolean(hit.truncated)
        + measure(hit.b_end_status)
        + _array(len(ends))
        + _array(len(hit.representatives))
    )
    if isinstance(ends, BoundaryRange) and ends.positions.step == 1:
        # Run lengths can be large. Count changes of decimal width instead
        # of iterating over every exact endpoint in the range.
        start, stop = ends.positions.start, ends.positions.stop
        size += len(ends) * (_BOUNDARY + _boolean(True))
        size += _digits(start, stop) + _digits(start + ends.offset, stop + ends.offset)
    elif isinstance(ends, MappedBoundaries):
        # A false exactness flag costs one more byte than true.
        size += len(ends) * (_BOUNDARY + _boolean(True))
        size += _digits(ends.positions.start, ends.positions.stop)
        size += ends.mapping.source_digits + ends.mapping.inexact_count
    else:
        size += sum(_boundary(end) for end in ends)
    for rep in hit.representatives:
        size += _REPRESENTATIVE - _BOUNDARY + _boundary(rep.end)
        size += measure(rep.selected_by) + _array(len(rep.rules))
        size += sum(map(measure, rep.rules))
    return size


def result_size(
    result: Result, result_id: str, measure: StringSize = string_bytes
) -> int:
    segment = result.segment
    src = result.segment_src
    size = (
        _RESULT
        + string_bytes(result_id)
        + sum(
            map(
                measure,
                (
                    jsonl.SCHEMA,
                    result.kind,
                    result.pattern_id,
                    result.pattern,
                    result.source,
                    result.text_id,
                    result.mode,
                    result.evidence,
                    result.context_status,
                    result.grade,
                    result.review_status,
                    segment.boundary_start,
                    segment.boundary_end,
                ),
            )
        )
        + _SEGMENT
        + _pair(segment.start, segment.end)
        + _pair(src.start, src.end)
        + _deleted(src.deleted)
        + _boolean(result.editorial_boundaries)
        + _boolean(result.long_segment_warning)
        + _array(len(result.fixed))
        + _array(len(result.slots))
        + (_open_slot(result.open_slot, measure) if result.open_slot else len("null"))
        + len(str(result.alt_count))
        + _boolean(result.ambiguous)
        + _joined(result.joined_notes)
        + _joined(result.joined_annotations)
        + (
            len("null")
            if result.indeterminate_reason is None
            else measure(result.indeterminate_reason)
        )
    )
    adjacency = result.adjacency
    size += (
        len("null")
        if adjacency is None
        else (_ADJACENCY + measure(adjacency.slot) + measure(adjacency.kind))
    )
    for fixed in result.fixed:
        size += _FIXED + measure(fixed.literal)
        size += _pair(fixed.start, fixed.end) + _pair(fixed.src.start, fixed.src.end)
        size += 3 + _boolean(fixed.src_exact[0]) + _boolean(fixed.src_exact[1])
        size += _deleted(fixed.src.deleted)
    for slot in result.slots:
        size += _SLOT + measure(slot.name)
        size += _pair(slot.start, slot.end) + _pair(slot.src.start, slot.src.end)
        size += 3 + _boolean(slot.src_exact[0]) + _boolean(slot.src_exact[1])
        size += _deleted(slot.src.deleted)
    return size


def occurrence_size(
    record: DeferredOccurrenceRecord, measure: StringSize = string_bytes
) -> int:
    size = (
        _OCCURRENCE
        + string_bytes(record.result_id)
        + sum(
            map(
                measure,
                (
                    record.schema,
                    "occurrence",
                    record.query,
                    "local",
                    record.text_id,
                    record.mode,
                    record.evidence,
                    record.context_status,
                    "record_candidate",
                    "unreviewed",
                    record.boundary_start,
                    record.boundary_end,
                ),
            )
        )
        + _SEGMENT
        + _pair(record.norm_start, record.norm_end)
        + _pair(record.src_start, record.src_end)
        + _deleted(record.src_deleted)
        + _boolean(record.editorial_boundaries)
        + _boolean(record.long_segment_warning)
    )
    if record.hits_detail is None:
        assert record.hits_norm is not None
        count = len(record.hits_norm)
        if count == 0:
            return size + 2
        if record.hit_text is not None:
            text_bytes = count * measure(record.hit_text)
        else:
            assert record.hit_texts is not None
            text_bytes = sum(measure(text) for text in record.hit_texts)
        if record.hits_norm is record.hit_src_spans:
            span_bytes = 2 * sum(_pair(start, end) for start, end in record.hits_norm)
        else:
            span_bytes = sum(_pair(ns, ne) for ns, ne in record.hits_norm) + sum(
                _pair(ss, se) for ss, se in record.hit_src_spans
            )
        return (
            size
            + _array(count)
            + count * (_HIT + len("[true,true][][][]"))
            + text_bytes
            + span_bytes
        )
    size += _array(len(record.hits_detail))
    for (
        text,
        ns,
        ne,
        ss,
        se,
        left,
        right,
        deleted,
        notes,
        joined_annotations,
    ) in record.hits_detail:
        size += _HIT + measure(text) + _pair(ns, ne) + _pair(ss, se)
        size += 3 + _boolean(left) + _boolean(right)
        size += _deleted(deleted) + _joined(notes) + _joined(joined_annotations)
    return size
