"""Segments, boundary provenance, evidence and grades (spec sections 3 and 9)."""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from cpe.backend import native
from cpe.cancellation import Checkpoint

Provenance = Literal["verified", "editorial", "inferred", "truncated"]
Range = Literal["whole_work", "volume", "excerpt"]

SENTENCE_DELIMITERS = frozenset("。！？")
CLAUSE_DELIMITERS = SENTENCE_DELIMITERS | frozenset("，；：")
# Halfwidth forms a text may declare as punctuation (spec 3.9): . ? ! like 。？！ and
# , ; : like ，；：. U+FF61 ｡ is the halfwidth form of 。 itself.
HALFWIDTH_FULL_STOPS = frozenset(".｡")
HALFWIDTH_SENTENCE = HALFWIDTH_FULL_STOPS | frozenset("?!")
HALFWIDTH_CLAUSE = HALFWIDTH_SENTENCE | frozenset(",;:")
# Closing quotation marks: directly after a delimiter they close the segment before
# it (spec 3.2); anywhere else they are segment text.
CLOSING_QUOTES = frozenset("」』”’")


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Segment:
    """A normalized span `[start, end)` and the provenance of each edge."""

    start: int
    end: int
    boundary_start: Provenance
    boundary_end: Provenance


TextEdge = Literal["verified", "truncated"]
Punctuation = Literal["modern", "pause"]
FullStop = Literal["sentence", "reading"]
IDEOGRAPHIC_COMMA = chr(0x3001)
FULL_STOP = chr(0x3002)


# Bounded: wire and MCP callers choose delimiter sets freely, and an unbounded
# cache would keep a compiled pattern for every distinct set for the life of the
# process. A run uses a handful of sets (sentence and clause, per punctuation
# convention), well under the bound, so eviction only costs a recompile.
@lru_cache(maxsize=64)
def _boundary_pattern(delimiters: frozenset[str]) -> re.Pattern[str]:
    delim_chars = "".join(re.escape(c) for c in sorted(delimiters))
    trail_chars = "".join(re.escape(c) for c in sorted(delimiters | CLOSING_QUOTES))
    return re.compile(f"[{delim_chars}][{trail_chars}]*")


@lru_cache(maxsize=64)
def _native_segmenter(delimiters: frozenset[str]) -> Any:
    assert native is not None
    return native.Segmenter(
        [ord(c) for c in "".join(delimiters)], [ord(c) for c in CLOSING_QUOTES]
    )


_SPLIT_CHUNK = 65536


def _native_split(
    text: str, delimiters: frozenset[str], text_start: TextEdge
) -> tuple[list[Segment], int]:
    splitter = _native_segmenter(delimiters)
    segments: list[Segment] = []
    pending = 0
    for base in range(0, len(text), _SPLIT_CHUNK):
        # UTF-32LE preserves one unit per Python code point. Bound transient
        # copies independently of book length and carry the unfinished start.
        chunk = text[base : base + _SPLIT_CHUNK].encode("utf-32-le", "surrogatepass")
        packed, pending = splitter.split(chunk, base, pending)
        offsets = iter(memoryview(packed).cast("Q"))
        for start, end in zip(offsets, offsets, strict=True):
            segments.append(
                Segment(
                    start, end, text_start if start == 0 else "editorial", "editorial"
                )
            )
    return segments, pending


def split(
    text: str,
    delimiters: frozenset[str],
    text_start: TextEdge = "truncated",
    text_end: TextEdge = "truncated",
) -> list[Segment]:
    """Maximal non-empty runs of non-delimiter code points (spec 3.2, 3.3).

    A closing quotation mark right after a delimiter, or after such a mark, is
    part of the boundary like the delimiter: in `乎？」子曰` the next segment
    starts at 子, not at 」.
    """
    if not text:
        return []
    if not delimiters:
        return [Segment(0, len(text), text_start, text_end)]
    # Regex avoids transcoding on short texts and has a fast search for a
    # single delimiter. Larger multi-delimiter scans benefit from batching.
    if native is not None and len(text) >= 1024 and len(delimiters) > 1:
        # A few substring probes avoid transcoding unpunctuated books.
        # Never scan the whole input once for each member of a large set.
        if len(delimiters) <= 16 and all(
            len(char) == 1 and char not in text for char in delimiters
        ):
            return [Segment(0, len(text), text_start, text_end)]
        segments, start = _native_split(text, delimiters, text_start)
    else:
        segments = []
        start = 0
        for match in _boundary_pattern(delimiters).finditer(text):
            end = match.start()
            if end > start:
                segments.append(
                    Segment(
                        start,
                        end,
                        text_start if start == 0 else "editorial",
                        "editorial",
                    )
                )
            start = match.end()
    if start < len(text):
        segments.append(
            Segment(
                start,
                len(text),
                text_start if start == 0 else "editorial",
                text_end,
            )
        )
    return segments


def containing(
    text: str,
    literals: Sequence[str],
    segments: Sequence[Segment],
    checkpoint: Checkpoint = None,
    *,
    starts: Sequence[int] | None = None,
) -> Iterator[int]:
    """Indices, ascending, of the segments holding a whole occurrence of a literal.

    `segments` must be sorted and non-overlapping, as `split` returns them.
    Every index left out belongs to a segment where `text.find(literal,
    segment.start, segment.end)` is -1 for each literal. Callers rely on that
    equivalence to skip segments without changing results; a segment holding
    only part of an occurrence, cut by its end, is rightly left out.
    `checkpoint` runs before each jump over segments, so the wait for
    cancellation is bounded by one search per literal, not by a segment count.
    `starts`, when provided, must be the parallel sequence of `segment.start`
    offsets so jumps bisect integers directly without a key callback.
    """
    if not segments or not literals:
        return
    segment_starts: Sequence[int] | None = starts
    # Each literal's first occurrence at or after the start of an earlier
    # segment (-1: none). Segment starts only grow, so an entry not behind the
    # current start is still the first occurrence at or after it.
    upcoming = [text.find(literal) for literal in literals]
    index = 0
    num_segments = len(segments)
    while index < num_segments:
        segment = segments[index]
        seg_start = segment.start
        seg_end = segment.end
        nearest = -1
        for slot, literal in enumerate(literals):
            position = upcoming[slot]
            if 0 <= position < seg_start:
                position = upcoming[slot] = text.find(literal, seg_start)
            if position < 0:
                continue
            # Later occurrences end later, so if the first one is cut by the
            # segment end, none of this literal fits in the segment.
            if position + len(literal) <= seg_end:
                break
            if nearest < 0 or position < nearest:
                nearest = position
        else:
            if nearest < 0:
                return
            if checkpoint:
                checkpoint()
            if segment_starts is None:
                segment_starts = [item.start for item in segments]
            # No literal starts in [segment.start, nearest), so no segment that
            # ends at or before `nearest` holds one; resume at the segment
            # starting at or before it, or the next one if that is this one.
            index = max(
                index + 1,
                bisect.bisect_right(segment_starts, nearest, index + 1) - 1,
            )
            continue
        yield index
        index += 1


@dataclass(slots=True)
class _GroupState:
    literals: tuple[str, ...]
    lengths: tuple[int, ...]
    upcoming: list[int]
    single: str | None
    single_len: int


def containing_all(
    text: str,
    groups: Sequence[Sequence[str]],
    segments: Sequence[Segment],
    checkpoint: Checkpoint = None,
    *,
    starts: Sequence[int] | None = None,
) -> Iterator[int]:
    """Indices, ascending, of segments holding a whole occurrence from every group.

    `segments` must be sorted and non-overlapping, as `split` returns them.
    A segment index is yielded if and only if for every group in `groups` there
    is a literal in that group with `text.find(literal, seg.start, seg.end) >= 0`.
    Failing groups move to the front of the check order so the rarest group
    drives leapfrog jumps across non-matching segments.
    `checkpoint` runs before each jump over segments so cancellation stays
    bounded. `starts`, when provided, must be the parallel sequence of
    `segment.start` offsets so jumps bisect integers directly.
    """
    if not segments:
        return
    if not groups:
        yield from range(len(segments))
        return
    cleaned = [tuple(dict.fromkeys(group)) for group in groups]
    if any(not group for group in cleaned):
        return
    if len(cleaned) == 1:
        yield from containing(text, cleaned[0], segments, checkpoint, starts=starts)
        return

    find = text.find
    bisect_right = bisect.bisect_right
    # Check smaller groups first during initialization so an absent singleton
    # short-circuits before scanning multi-literal disjunctions.
    order: list[_GroupState] = []
    for literals in sorted(cleaned, key=len):
        if len(literals) == 1:
            lit = literals[0]
            pos = find(lit)
            if pos < 0:
                return
            order.append(_GroupState(literals, (len(lit),), [pos], lit, len(lit)))
        else:
            upcoming = [find(lit) for lit in literals]
            if all(pos < 0 for pos in upcoming):
                return
            order.append(
                _GroupState(
                    literals,
                    tuple(len(lit) for lit in literals),
                    upcoming,
                    None,
                    0,
                )
            )

    segment_starts: Sequence[int] | None = starts
    num_segments = len(segments)
    num_groups = len(order)
    index = 0
    while index < num_segments:
        segment = segments[index]
        seg_start = segment.start
        seg_end = segment.end
        for g_pos in range(num_groups):
            group = order[g_pos]
            single = group.single
            if single is not None:
                upcoming = group.upcoming
                pos = upcoming[0]
                if pos < seg_start:
                    pos = find(single, seg_start)
                    if pos < 0:
                        return
                    upcoming[0] = pos
                if pos + group.single_len <= seg_end:
                    continue
                # A match cut by `seg_end` cannot fit in this segment or any
                # later segment (all later segments start at or after `seg_end`).
                if pos < seg_end:
                    pos = find(single, seg_end)
                    if pos < 0:
                        return
                    upcoming[0] = pos
                nearest = pos
            else:
                literals = group.literals
                lengths = group.lengths
                upcoming = group.upcoming
                nearest = -1
                matched = False
                for slot in range(len(literals)):
                    pos = upcoming[slot]
                    if pos < 0:
                        continue
                    if pos < seg_start:
                        pos = upcoming[slot] = find(literals[slot], seg_start)
                        if pos < 0:
                            continue
                    if pos + lengths[slot] <= seg_end:
                        matched = True
                        break
                    if pos < seg_end:
                        pos = upcoming[slot] = find(literals[slot], seg_end)
                        if pos < 0:
                            continue
                    if nearest < 0 or pos < nearest:
                        nearest = pos
                if matched:
                    continue
                if nearest < 0:
                    return
            if g_pos > 0:
                order.insert(0, order.pop(g_pos))
            if checkpoint:
                checkpoint()
            if segment_starts is None:
                segment_starts = [item.start for item in segments]
            target = bisect_right(segment_starts, nearest, index + 1) - 1
            if target <= index:
                index += 1
            elif segments[target].end <= nearest:
                index = target + 1
            else:
                index = target
            break
        else:
            yield index
            index += 1


def window(
    anchor: int, size: int, text_length: int, text_end: TextEdge = "truncated"
) -> Segment:
    """The window anchored at a first-fixed-element position (spec 3.4)."""
    if anchor + size > text_length:
        return Segment(anchor, text_length, "inferred", text_end)
    return Segment(anchor, anchor + size, "inferred", "inferred")


def effective(segment: Segment) -> Segment:
    """Edges used for grading in a long-segment text (spec 3.5).

    Only `editorial` edges become `inferred`; `truncated` must survive, otherwise a
    cut excerpt edge would be graded as a window instead of a snippet.
    """

    def lower(edge: Provenance) -> Provenance:
        return "inferred" if edge == "editorial" else edge

    return Segment(
        segment.start,
        segment.end,
        lower(segment.boundary_start),
        lower(segment.boundary_end),
    )


Evidence = Literal["S1", "S2", "S3"]
Context = Literal["full", "snippet", "window"]


def evidence(segment: Segment, range_: Range) -> Evidence:
    edges = (segment.boundary_start, segment.boundary_end)
    if any(edge in ("truncated", "inferred") for edge in edges):
        return "S1"
    return "S2" if range_ == "excerpt" else "S3"


def context_status(segment: Segment) -> Context:
    edges = (segment.boundary_start, segment.boundary_end)
    if "truncated" in edges:
        return "snippet"
    if "inferred" in edges:
        return "window"
    return "full"


def grade(kind: str, context: Context, mode: str) -> str:
    """Grade by result kind and context (spec 9.3)."""
    if kind == "indeterminate":
        return "indeterminate"
    if kind == "adjacent":
        return "adjacent_fixed"
    if context == "snippet":
        return "snippet_pattern"
    if context == "window":
        return "window_pattern"
    if mode == "sentence":
        return "sentence_pattern"
    if mode == "clause":
        return "clause_pattern"
    # A window never has context "full" (spec 3.4); reaching here means the
    # window edges were built wrongly, and emitting a sentence grade would
    # claim more than the evidence.
    raise ValueError(f"context 'full' is impossible in mode {mode!r}")
