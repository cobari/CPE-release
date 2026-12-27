"""Backtracking pattern matcher (spec sections 4, 5, 6, 8)."""

from __future__ import annotations

import bisect
import heapq
import itertools
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from typing import Any

from cpe.cancellation import Checkpoint
from cpe.match import placement
from cpe.match import segment as seg
from cpe.match.dsl import Fixed, Gap, Pattern, Slot
from cpe.match.pattern_file import (
    Diagnostic,
    Heuristics,
    PatternFileError,
    PatternSpec,
)
from cpe.match.result import (
    Adjacency,
    Boundary,
    BoundaryRange,
    FixedHit,
    OpenSlotHit,
    Representative,
    Result,
    SlotHit,
    mapped_boundaries,
)
from cpe.normalize.options import NormalizationError, Options
from cpe.normalize.text import NormalizedText, RunSpanCursor, SourceSpan

KIND_ORDER = {"matched": 0, "adjacent": 1, "indeterminate": 2}


@dataclass(frozen=True)
class Settings:
    sentence_delimiters: frozenset[str] = seg.SENTENCE_DELIMITERS
    clause_delimiters: frozenset[str] = seg.CLAUSE_DELIMITERS
    state_limit: int = 100_000
    result_limit: int = 200
    long_segment_threshold: int = 200
    # Applied to fixed and `not` literals; the caller normalizes the text with
    # the same options (spec 2.6).
    normalization: Options = field(default_factory=Options)

    def __post_init__(self) -> None:
        table = self.normalization.variants
        if table is None:
            return
        delimiters = self.sentence_delimiters | self.clause_delimiters
        for key, value in table.map.items():
            # Spec 2.7: a mapping that adds, moves or removes a delimiter would
            # make boundary provenance claim punctuation the source lacks.
            if key in delimiters or any(char in delimiters for char in value):
                raise NormalizationError(
                    f"variant {key!r} -> {value!r} involves a delimiter"
                )

    def to_mapping(self) -> dict[str, Any]:
        """Serialize settings with sorted delimiters and plain variant mappings."""
        return {
            "sentence_delimiters": sorted(self.sentence_delimiters),
            "clause_delimiters": sorted(self.clause_delimiters),
            "state_limit": self.state_limit,
            "result_limit": self.result_limit,
            "long_segment_threshold": self.long_segment_threshold,
            "normalization": self.normalization.to_mapping(),
        }


@dataclass(frozen=True)
class _SegmentIndex:
    segments: tuple[seg.Segment, ...]
    starts: tuple[int, ...]

    @cached_property
    def lengths(self) -> tuple[float, int]:
        # Publish both values together. Concurrent searches can ask for the
        # maximum as soon as the mean is visible.
        if not self.segments:
            return 0.0, 0
        total = maximum = 0
        for item in self.segments:
            length = item.end - item.start
            total += length
            if length > maximum:
                maximum = length
        return total / len(self.segments), maximum


@dataclass(frozen=True)
class TextInput:
    text_id: str
    normalized: NormalizedText
    range: seg.Range = "excerpt"
    # Text-edge evidence comes from the manifest, never from the range (spec 3.3):
    # a complete volume can still start or end mid-sentence.
    boundary_start: seg.TextEdge = "truncated"
    boundary_end: seg.TextEdge = "truncated"
    # How the text uses U+3001 (spec 3.7): under "pause" it separates clauses.
    punctuation: seg.Punctuation = "modern"
    # How the text uses U+3002 (spec 3.8): under "reading" it does not end a
    # sentence, so a pattern can span it.
    full_stop: seg.FullStop = "sentence"
    # Whether halfwidth . ? ! , ; : are punctuation in this text (spec 3.9).
    halfwidth: bool = False

    # A replacement can change the text or its edge policy. Keep cached
    # segmentation out of the constructor so dataclasses.replace drops it.
    _indexes: dict[frozenset[str], _SegmentIndex] = field(
        default_factory=dict, init=False, compare=False, repr=False, hash=False
    )

    def reuse_segments(
        self,
        delimiters: frozenset[str],
        segments: tuple[seg.Segment, ...],
        starts: tuple[int, ...],
    ) -> None:
        """Seed a split made from this exact normalized text and edge policy."""
        self._indexes.setdefault(delimiters, _SegmentIndex(segments, starts))

    def _index(self, delimiters: frozenset[str]) -> _SegmentIndex:
        index = self._indexes.get(delimiters)
        if index is None:
            split = tuple(
                seg.split(
                    self.normalized.text,
                    delimiters,
                    self.boundary_start,
                    self.boundary_end,
                )
            )
            index = self._indexes.setdefault(
                delimiters, _SegmentIndex(split, tuple(item.start for item in split))
            )
        return index

    def mean_segment_length(self, delimiters: frozenset[str]) -> float:
        return self._index(delimiters).lengths[0]

    def max_segment_length(self, delimiters: frozenset[str]) -> int:
        return self._index(delimiters).lengths[1]

    def segments(self, delimiters: frozenset[str]) -> tuple[seg.Segment, ...]:
        return self._index(delimiters).segments

    def segment_starts(self, delimiters: frozenset[str]) -> tuple[int, ...]:
        """Cached parallel start offsets matching `self.segments(delimiters)`."""
        return self._index(delimiters).starts


class _BudgetExceeded(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


@dataclass
class _Branch:
    """The normal branch, or one diagnostic branch with its slot made adjacent."""

    kind: str
    between: tuple[Slot | Gap | None, ...]
    diagnostic: Diagnostic | None = None
    require_tail: bool = True
    ranges: tuple[tuple[int, int], ...] = ()
    nots: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        if not self.ranges and self.between:
            self.ranges = tuple(_distance_range(element) for element in self.between)
        if not self.nots and self.between:
            self.nots = tuple(
                element.nots if isinstance(element, Slot) else ()
                for element in self.between
            )


_CACHE_SEGMENT_THRESHOLD = 4096
_EXACT_PAIR = (True, True)


@dataclass
class _Search:
    """One pattern's search of one segment; branches share the budget (spec 8.1)."""

    segment: seg.Segment
    branch: _Branch
    segment_src: SourceSpan | None = None
    segment_meta: tuple[SourceSpan, seg.Evidence, seg.Context, str, bool] | None = None
    states: int = 0
    found: list[Result] = field(default_factory=list)
    positions: dict[tuple[str, ...], tuple[list[int], list[tuple[int, str]], bool]] = (
        field(default_factory=dict)
    )
    seen_options: set[tuple[str, ...]] = field(default_factory=set)
    tails: dict[int, tuple[range, int, bool]] = field(default_factory=dict)
    open_hits: dict[int, OpenSlotHit] = field(default_factory=dict)
    forbidden_pos: dict[str, tuple[int, int]] = field(default_factory=dict)


def _compile_char_class(chars: Iterable[str]) -> re.Pattern[str] | None:
    single = sorted({char for char in chars if len(char) == 1})
    if not single:
        return None
    return re.compile("[" + "".join(re.escape(char) for char in single) + "]")


@lru_cache(maxsize=64)
def _clause_delimiter_re(delimiters: frozenset[str]) -> re.Pattern[str] | None:
    return _compile_char_class(delimiters)


@dataclass(frozen=True)
class _EdgeLiterals:
    single: frozenset[str]
    longer: dict[str, tuple[str, ...]]
    # Single-character edge regex so C-level finditer scans candidates without
    # skipping overlapping multi-character literals or missing hits that extend
    # past `ends` up to `t` / back to `b`.
    edge_re: re.Pattern[str] | None = None

    @classmethod
    def prepare(cls, literals: Sequence[str], edge: int) -> _EdgeLiterals:
        single = frozenset(literal for literal in literals if len(literal) == 1)
        longer_lists: dict[str, list[str]] = {}
        for literal in literals:
            if len(literal) > 1:
                longer_lists.setdefault(literal[edge], []).append(literal)
        longer = {key: tuple(values) for key, values in longer_lists.items()}
        return cls(
            single,
            longer,
            _compile_char_class(single | longer.keys()),
        )


@dataclass(frozen=True)
class PreparedPattern:
    """Pre-normalized pattern, heuristics, and branches reused across texts."""

    pattern: Pattern
    heuristics: Heuristics
    connectives: _EdgeLiterals
    final_particles: _EdgeLiterals
    branches: tuple[_Branch, ...]
    canonical: str
    min_lows: tuple[int, ...] = ()
    max_spans: tuple[int, ...] = ()
    first_options_reused: bool = False
    has_clause_rule: bool = False
    has_connective_rule: bool = False
    has_particle_rule: bool = False

    @cached_property
    def native_plan(self) -> placement.Plan | None:
        try:
            return placement.compile_plan(self)
        except UnicodeEncodeError:
            # A custom variant table can contain Python-only code points.
            return None

    def __getstate__(self) -> dict[str, Any]:
        # A receiving process may use a different backend. A compiled plan
        # belongs only to the process that first matched with this pattern.
        state = vars(self).copy()
        state.pop("native_plan", None)
        return state


def prepare_pattern(spec: PatternSpec, options: Options) -> PreparedPattern:
    """Prepare pattern normalization and branch tables once per run."""
    pattern = normalized_pattern(spec, options)
    heuristics = normalized_heuristics(spec, options)
    branches = [_Branch("matched", pattern.between)]
    for diagnostic in spec.diagnostics:
        between = tuple(
            None if isinstance(s, Slot) and s.name == diagnostic.between_slot else s
            for s in pattern.between
        )
        branches.append(
            _Branch("adjacent", between, diagnostic, diagnostic.require_tail)
        )
    num_between = len(pattern.between)
    min_lows = tuple(
        min(_distance_range(branch.between[i])[0] for branch in branches)
        for i in range(num_between)
    )
    max_spans = tuple(
        max(
            _distance_range(branch.between[i])[1]
            - _distance_range(branch.between[i])[0]
            + 1
            for branch in branches
        )
        for i in range(num_between)
    )
    first_options = pattern.fixed[0].options
    first_options_reused = any(
        element.options == first_options for element in pattern.fixed[1:]
    )
    order_set = frozenset(heuristics.order)
    return PreparedPattern(
        pattern=pattern,
        heuristics=heuristics,
        connectives=_EdgeLiterals.prepare(heuristics.connectives, 0),
        final_particles=_EdgeLiterals.prepare(heuristics.final_particles, -1),
        branches=tuple(branches),
        canonical=spec.pattern.canonical(),
        min_lows=min_lows,
        max_spans=max_spans,
        first_options_reused=first_options_reused,
        has_clause_rule="clause_boundary" in order_set,
        has_connective_rule="connective" in order_set,
        has_particle_rule="final_particle" in order_set,
    )


def safe_prefilter_depth(
    pattern: Pattern,
    prepared: PreparedPattern,
    seg_len: int,
    state_limit: int,
    *,
    window: bool,
) -> int:
    """Largest fixed index `d` whose absence cannot exceed `state_limit`.

    Skipping a segment missing `fixed[j]` (`j <= d`) drops states counted at
    levels `0..j-1` across all branches. That is exact only when those worst-case
    states cannot exceed `state_limit`; otherwise the segment could still emit
    `state_budget`.
    """
    num_fixed = len(pattern.fixed)
    if num_fixed <= 1:
        return 0
    num_branches = len(prepared.branches)
    level_max = (
        len(pattern.fixed[0].options)
        if window
        else seg_len * len(pattern.fixed[0].options)
    )
    prefix_states = level_max
    depth = 0
    for index in range(1, num_fixed):
        if num_branches * prefix_states > state_limit:
            break
        depth = index
        if index + 1 < num_fixed:
            span = min(seg_len, prepared.max_spans[index - 1])
            level_max *= span * len(pattern.fixed[index].options)
            prefix_states += level_max
    return depth


_safe_prefilter_depth = safe_prefilter_depth


def _containing_ordered(
    text: str,
    fixed: Sequence[Fixed],
    min_lows: Sequence[int],
    segments: Sequence[seg.Segment],
    checkpoint: Checkpoint = None,
    *,
    starts: Sequence[int] | None = None,
) -> Iterator[tuple[int, int]]:
    """Yield `(segment_index, first_pos)` for segments holding `fixed[0..d]` in order.

    Every omitted segment has no chain `p_0, ..., p_d` inside `[segment.start,
    segment.end)` with `p_j >= p_{j-1} + len(opt_{j-1}) + min_lows[j-1]`.
    `first_pos` is the earliest start offset of any option in `fixed[0]` that
    fits inside `[segment.start, segment.end)`, so the matcher can start
    scanning `fixed[0]` at `first_pos` without missing any hit.
    `upcoming` stores each option's first occurrence at or after a position
    `<= segment.start` (or `-1` if none, `-2` if not queried yet). Clamping
    queries to `segment.end` keeps that invariant across non-overlapping segments.
    """
    if not segments:
        return
    segment_starts: Sequence[int] | None = starts
    fixed_options = tuple(element.options for element in fixed)
    upcoming: list[list[int]] = [[-2] * len(options) for options in fixed_options]
    index = 0
    num_segments = len(segments)
    num_fixed = len(fixed_options)
    while index < num_segments:
        segment = segments[index]
        seg_start = segment.start
        seg_end = segment.end
        search_start = seg_start
        first_pos = -1
        nearest = -1
        for elem_idx in range(num_fixed):
            options = fixed_options[elem_idx]
            elem_upcoming = upcoming[elem_idx]
            query_start = search_start if search_start < seg_end else seg_end
            best_end = -1
            elem_nearest = -1
            if len(options) == 1:
                literal = options[0]
                pos = elem_upcoming[0]
                if pos == -2 or (0 <= pos < query_start):
                    pos = elem_upcoming[0] = text.find(literal, query_start)
                if pos >= 0:
                    end_pos = pos + len(literal)
                    if search_start < seg_end and end_pos <= seg_end:
                        best_end = end_pos
                        if elem_idx == 0:
                            first_pos = pos
                    else:
                        elem_nearest = pos
            else:
                for opt_idx, literal in enumerate(options):
                    pos = elem_upcoming[opt_idx]
                    if pos == -2 or (0 <= pos < query_start):
                        pos = elem_upcoming[opt_idx] = text.find(literal, query_start)
                    if pos < 0:
                        continue
                    end_pos = pos + len(literal)
                    if search_start < seg_end and end_pos <= seg_end:
                        if best_end < 0 or end_pos < best_end:
                            best_end = end_pos
                        if elem_idx == 0 and (first_pos < 0 or pos < first_pos):
                            first_pos = pos
                    elif elem_nearest < 0 or pos < elem_nearest:
                        elem_nearest = pos
            if best_end < 0:
                nearest = elem_nearest
                break
            if elem_idx + 1 < num_fixed:
                search_start = best_end + min_lows[elem_idx]
        else:
            yield index, first_pos
            index += 1
            continue
        if nearest < 0:
            return
        if checkpoint:
            checkpoint()
        if segment_starts is None:
            segment_starts = [item.start for item in segments]
        index = max(
            index + 1,
            bisect.bisect_right(segment_starts, nearest, index + 1) - 1,
        )


def _segment_can_match(
    text: str,
    pattern: Pattern,
    prepared: PreparedPattern,
    segment: seg.Segment,
    state_limit: int,
    *,
    window: bool,
) -> bool:
    """Whether `segment` holds `fixed[0..depth]` in order within safe depth."""
    seg_start = segment.start
    seg_end = segment.end
    depth = _safe_prefilter_depth(
        pattern, prepared, seg_end - seg_start, state_limit, window=window
    )
    if depth == 0:
        return True
    fixed = pattern.fixed
    best_end = -1
    if window:
        for literal in fixed[0].options:
            end_pos = seg_start + len(literal)
            if end_pos <= seg_end and text.startswith(literal, seg_start, seg_end):
                if best_end < 0 or end_pos < best_end:
                    best_end = end_pos
    else:
        for literal in fixed[0].options:
            pos = text.find(literal, seg_start, seg_end)
            if pos >= 0:
                end_pos = pos + len(literal)
                if best_end < 0 or end_pos < best_end:
                    best_end = end_pos
    if best_end < 0:
        return False
    min_lows = prepared.min_lows
    for elem_idx in range(1, depth + 1):
        search_start = best_end + min_lows[elem_idx - 1]
        if search_start >= seg_end:
            return False
        best_end = -1
        for literal in fixed[elem_idx].options:
            pos = text.find(literal, search_start, seg_end)
            if pos >= 0:
                end_pos = pos + len(literal)
                if best_end < 0 or end_pos < best_end:
                    best_end = end_pos
        if best_end < 0:
            return False
    return True


def _window_segments(
    text: str,
    fixed: Sequence[Fixed],
    min_lows: Sequence[int],
    size: int,
    boundary_end: seg.TextEdge,
    checkpoint: Checkpoint = None,
) -> Iterator[seg.Segment]:
    """Yield window segments whose anchor satisfies `fixed[0..d]` within `size`.

    Uses monotonic per-option upcoming positions and minimum chain offsets so
    a failed later fixed literal jumps straight to the earliest anchor whose
    window can still reach it.
    """
    text_len = len(text)
    if text_len == 0:
        return
    fixed_options = tuple(element.options for element in fixed)
    num_fixed = len(fixed_options)
    min_offsets = [0]
    for i in range(num_fixed - 1):
        min_offsets.append(
            min_offsets[-1] + min(len(opt) for opt in fixed_options[i]) + min_lows[i]
        )
    upcoming: list[list[int]] = [[-2] * len(options) for options in fixed_options]
    cursor = 0
    while cursor < text_len:
        anchor_options = fixed_options[0]
        anchor_upcoming = upcoming[0]
        pos = -1
        for opt_idx, literal in enumerate(anchor_options):
            found = anchor_upcoming[opt_idx]
            if found == -2 or (0 <= found < cursor):
                found = anchor_upcoming[opt_idx] = text.find(literal, cursor)
            if found >= 0 and (pos < 0 or found < pos):
                pos = found
        if pos < 0:
            return
        win_end = pos + size
        prev_end = -1
        for elem_idx in range(1, num_fixed):
            options = fixed_options[elem_idx]
            elem_upcoming = upcoming[elem_idx]
            lb = pos + min_offsets[elem_idx]
            if elem_idx > 1:
                chain_lb = prev_end + min_lows[elem_idx - 1]
                if chain_lb > lb:
                    lb = chain_lb
            best_end = -1
            for opt_idx, literal in enumerate(options):
                found = elem_upcoming[opt_idx]
                if found == -2 or (0 <= found < lb):
                    found = elem_upcoming[opt_idx] = text.find(literal, lb)
                if found >= 0:
                    end_pos = found + len(literal)
                    if best_end < 0 or end_pos < best_end:
                        best_end = end_pos
            if best_end < 0:
                return
            if best_end > win_end:
                next_cursor = best_end - size
                cursor = next_cursor if next_cursor > pos else pos + 1
                if checkpoint:
                    checkpoint()
                break
            prev_end = best_end
        else:
            yield seg.window(pos, size, text_len, boundary_end)
            cursor = pos + 1


def match_text(
    spec: PatternSpec,
    text: TextInput,
    settings: Settings,
    *,
    checkpoint: Checkpoint = None,
    prepared: PreparedPattern | None = None,
) -> list[Result]:
    """All results of one pattern in one text, unsorted and without ids."""
    if prepared is None:
        prepared = prepare_pattern(spec, settings.normalization)
    pattern = prepared.pattern
    norm = text.normalized
    # Missing fixed[0] can never match or hit state_budget; skip segmentation.
    if pattern.fixed and not any(
        option in norm.text for option in pattern.fixed[0].options
    ):
        return []
    long_warning = long_segment_warning(
        spec,
        norm.text,
        settings,
        text.punctuation,
        text.full_stop,
        text.halfwidth,
        prepared=text,
    )
    num_fixed = len(pattern.fixed)
    prefilter_depth = 0
    is_window = pattern.scope.mode == "window"
    segment_items: Iterable[tuple[seg.Segment, int | None]]
    if is_window:
        size = pattern.scope.window
        assert size is not None
        prefilter_depth = _safe_prefilter_depth(
            pattern, prepared, size, settings.state_limit, window=True
        )
        if prefilter_depth > 0:
            segment_items = (
                (window_seg, None)
                for window_seg in _window_segments(
                    norm.text,
                    pattern.fixed[: prefilter_depth + 1],
                    prepared.min_lows,
                    size,
                    text.boundary_end,
                    checkpoint,
                )
            )
        else:
            anchors = itertools.groupby(
                _occurrences(norm.text, pattern.fixed[0].options),
                key=lambda hit: hit[0],
            )
            segment_items = (
                (seg.window(position, size, len(norm.text), text.boundary_end), None)
                for position, _ in anchors
            )
    else:
        delimiters = (
            sentence_delimiters(settings, text.full_stop, text.halfwidth)
            if pattern.scope.mode == "sentence"
            else clause_delimiters(settings, text.punctuation, text.halfwidth)
        )
        split = text.segments(delimiters)
        starts = text.segment_starts(delimiters)
        max_len = text.max_segment_length(delimiters)
        prefilter_depth = _safe_prefilter_depth(
            pattern, prepared, max_len, settings.state_limit, window=False
        )
        # Skip segments missing fixed elements within the budget-safe depth:
        # missing fixed[0] always returns [], and missing fixed[j] (j <= depth)
        # cannot exceed state_limit before level j.
        if prefilter_depth == 0:
            indices = seg.containing(
                norm.text,
                pattern.fixed[0].options,
                split,
                checkpoint,
                starts=starts,
            )
            segment_items = ((split[index], None) for index in indices)
        else:
            matched_segments = _containing_ordered(
                norm.text,
                pattern.fixed[: prefilter_depth + 1],
                prepared.min_lows,
                split,
                checkpoint,
                starts=starts,
            )
            segment_items = (
                (split[index], first_pos) for index, first_pos in matched_segments
            )

    matcher = _Matcher(spec, prepared, text, settings, long_warning)
    matcher.checkpoint = checkpoint
    check_per_segment = num_fixed > 1 and prefilter_depth < num_fixed - 1

    def eligible() -> Iterator[tuple[seg.Segment, int | None]]:
        for segment, first_start in segment_items:
            if checkpoint:
                checkpoint()
            if check_per_segment and not _segment_can_match(
                norm.text,
                pattern,
                prepared,
                segment,
                settings.state_limit,
                window=is_window,
            ):
                continue
            yield segment, first_start

    plan = prepared.native_plan
    if plan is None:
        results = []
        for segment, first_start in eligible():
            results.extend(
                matcher.search(segment, prepared.branches, first_start=first_start)
            )
    else:
        results = matcher.native_results(plan, eligible())
    _set_alt_counts(results)
    return results


def normalized_pattern(spec: PatternSpec, options: Options) -> Pattern:
    """The pattern with fixed and `not` literals normalized like the text (2.6)."""

    def literal(text: str) -> str:
        normalized = options.literal(text)
        if not normalized:
            raise PatternFileError(
                f"{spec.id}: literal {text!r} is empty after normalization"
            )
        return normalized

    def slot(element: Slot | Gap | None) -> Slot | Gap | None:
        if isinstance(element, Slot):
            return replace(element, nots=tuple(literal(n) for n in element.nots))
        return element

    fixed = []
    for element in spec.pattern.fixed:
        options_ = tuple(literal(option) for option in element.options)
        if len(set(options_)) != len(options_):
            raise PatternFileError(
                f"{spec.id}: alternative options become equal after normalization"
            )
        fixed.append(Fixed(options_))
    open_slot = slot(spec.pattern.open_slot)
    assert not isinstance(open_slot, Gap)
    return replace(
        spec.pattern,
        fixed=tuple(fixed),
        between=tuple(slot(element) for element in spec.pattern.between),
        open_slot=open_slot,
    )


def normalized_heuristics(spec: PatternSpec, options: Options) -> Heuristics:
    """Connectives and final particles normalized like the text (spec 2.6)."""

    def strings(values: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(options.literal(value) for value in values)
        if not all(normalized):
            raise PatternFileError(f"{spec.id}: a heuristic string becomes empty")
        return normalized

    heuristics = spec.heuristics
    return replace(
        heuristics,
        connectives=strings(heuristics.connectives),
        final_particles=strings(heuristics.final_particles),
    )


def clause_delimiters(
    settings: Settings, punctuation: seg.Punctuation, halfwidth: bool = False
) -> frozenset[str]:
    """The run's clause delimiters, plus U+3001 for a `pause` text (spec 3.7) and the
    halfwidth forms for a text that declares them (spec 3.9)."""
    found = settings.clause_delimiters
    if punctuation == "pause":
        found = found | {seg.IDEOGRAPHIC_COMMA}
    if halfwidth:
        found = found | seg.HALFWIDTH_CLAUSE
    return found


def sentence_delimiters(
    settings: Settings, full_stop: seg.FullStop, halfwidth: bool = False
) -> frozenset[str]:
    """The run's sentence delimiters, without U+3002 for a `reading` text (3.8).

    U+3002 stays a clause delimiter: a reading mark is still a pause.
    """
    found = settings.sentence_delimiters
    if halfwidth:
        # The halfwidth full stop takes the role the text gives 。 (spec 3.9).
        found = found | seg.HALFWIDTH_SENTENCE
        if full_stop == "reading":
            found = found - seg.HALFWIDTH_FULL_STOPS
    if full_stop == "reading":
        return found - {seg.FULL_STOP}
    return found


def check_variants(
    settings: Settings,
    texts: Iterable[tuple[seg.Punctuation, seg.FullStop, bool]],
) -> None:
    """Reject a variant mapping that touches a delimiter of any input text (2.7).

    A mapping like 甲 -> "." would create a sentence boundary the source does not
    have in a halfwidth text, so every text's actual delimiters are checked:
    punctuation convention (U+3001 for pause), halfwidth marks and the full-stop
    role. Closing quotation marks are not included: their boundary role depends on
    a following delimiter and is a researcher rule (spec 3.2).
    """
    table = settings.normalization.variants
    if table is None:
        return
    seen_configs: set[tuple[seg.Punctuation, seg.FullStop, bool]] = set()
    seen_delimiters: set[frozenset[str]] = set()
    for config in texts:
        if config in seen_configs:
            continue
        seen_configs.add(config)
        punctuation, full_stop, halfwidth = config
        delimiters = clause_delimiters(settings, punctuation, halfwidth) | (
            sentence_delimiters(settings, full_stop, halfwidth)
        )
        if delimiters in seen_delimiters:
            continue
        seen_delimiters.add(delimiters)
        for key, value in table.map.items():
            for char in key + value:
                if char in delimiters:
                    raise NormalizationError(
                        f"variant {key!r} -> {value!r} involves {char!r}, a "
                        "delimiter in this text"
                    )


def long_segment_warning(
    spec: PatternSpec,
    text: str,
    settings: Settings,
    punctuation: seg.Punctuation = "modern",
    full_stop: seg.FullStop = "sentence",
    halfwidth: bool = False,
    *,
    prepared: TextInput | None = None,
) -> bool:
    """Whether the text's mean segment length exceeds the threshold (spec 3.5).

    Depends on the text and the pattern's mode only, not on matches, so a long
    text without any hit is still reported in the run file.
    """
    mode = spec.pattern.scope.mode
    if mode == "window":
        return False
    delimiters = (
        sentence_delimiters(settings, full_stop, halfwidth)
        if mode == "sentence"
        else clause_delimiters(settings, punctuation, halfwidth)
    )
    if prepared is not None:
        return (
            prepared.mean_segment_length(delimiters) > settings.long_segment_threshold
        )
    segments = seg.split(text, delimiters)
    if not segments:
        return False
    mean = sum(s.end - s.start for s in segments) / len(segments)
    return mean > settings.long_segment_threshold


def match_batches(
    inputs: Iterable[TextInput],
    specs: Sequence[PatternSpec],
    prepared: Sequence[PreparedPattern],
    settings: Settings,
    checkpoint: Checkpoint = None,
) -> Iterator[tuple[int, list[Result]]]:
    """Yield nonempty input batches in spec 8.6 order across all patterns."""
    start = 1
    for index, text in enumerate(inputs):
        if checkpoint:
            checkpoint()
        found: list[tuple[int, int, Result]] = []
        for pattern_index, (spec, plan) in enumerate(zip(specs, prepared, strict=True)):
            if checkpoint:
                checkpoint()
            matches = match_text(
                spec, text, settings, checkpoint=checkpoint, prepared=plan
            )
            found.extend((index, pattern_index, result) for result in matches)
            del matches
        if found:
            results = assign_ids(found, start=start)
            del found
            start += len(results)
            yield index, results
            del results


def assign_ids(
    results: Iterable[tuple[int, int, Result]], *, start: int = 1
) -> list[Result]:
    """Sort `(input index, pattern index, result)` and number them (spec 8.6)."""
    ordered = sorted(
        results,
        key=lambda item: (
            item[0],
            item[1],
            item[2].anchor,
            KIND_ORDER[item[2].kind],
            [(f.start, f.end) for f in item[2].fixed],
            (item[2].segment.start, item[2].segment.end),
        ),
    )
    numbered = []
    for rank, (_, _, result) in enumerate(ordered, start=start):
        result.result_id = f"r{rank:06d}"
        numbered.append(result)
    return numbered


def _occurrences(
    text: str,
    options: Sequence[str],
    low: int = 0,
    high: int | None = None,
    end: int | None = None,
) -> Iterator[tuple[int, str]]:
    """Every `(position, literal)`, ascending, alt options in declared order (8.5)."""
    high = len(text) if high is None else high
    end = len(text) if end is None else end
    if low > high or high < 0:
        return
    if len(options) == 1:
        literal = options[0]
        stop = min(end, high + len(literal))
        start = text.find(literal, low, stop)
        while 0 <= start <= high:
            yield start, literal
            start = text.find(literal, start + 1, stop)
        return

    def matches(order: int, literal: str) -> Iterator[tuple[int, int, str]]:
        stop = min(end, high + len(literal))
        start = text.find(literal, low, stop)
        while 0 <= start <= high:
            yield start, order, literal
            start = text.find(literal, start + 1, stop)

    streams = [matches(order, literal) for order, literal in enumerate(options)]
    for position, _, literal in heapq.merge(*streams):
        yield position, literal


def _set_alt_counts(results: list[Result]) -> None:
    keys = [(r.kind, r.anchor) for r in results if r.fixed]
    counts = Counter(keys)
    for result in results:
        if result.fixed:
            result.alt_count = counts[(result.kind, result.anchor)] - 1


class _Matcher:
    checkpoint: Checkpoint = None

    def __init__(
        self,
        spec: PatternSpec,
        prepared: PreparedPattern,
        text: TextInput,
        settings: Settings,
        long_warning: bool,
    ) -> None:
        self.spec = spec
        self.pattern = prepared.pattern
        self.prepared = prepared
        self.text = text
        self.norm = text.normalized
        self.settings = settings
        self.clauses = clause_delimiters(settings, text.punctuation, text.halfwidth)
        self.clause_re = _clause_delimiter_re(self.clauses)
        self.barriers = self.norm.sorted_barriers
        self.has_barriers = bool(self.barriers)
        self.all_exact = self.norm.all_boundaries_exact
        self._cursor = (
            RunSpanCursor(self.norm._run_spans)
            if self.norm._run_spans is not None
            else None
        )
        self.long_warning = long_warning
        self.canonical = prepared.canonical

    def _src_start(self, position: int) -> int:
        if self._cursor is not None:
            return self._cursor.src_start(position)
        return self.norm.src_start(position)

    def _src_end(self, position: int) -> int:
        if self._cursor is not None:
            return self._cursor.src_end(position)
        return self.norm.src_end(position)

    def _src_span(self, start: int, end: int) -> SourceSpan:
        if self._cursor is not None:
            return self._cursor.src_span(start, end)
        return self.norm.src_span(start, end)

    def native_results(
        self, plan: placement.Plan, segments: Iterable[placement.Candidate]
    ) -> list[Result]:
        results: list[Result] = []
        branches = self.prepared.branches
        options = [fixed.options for fixed in self.pattern.fixed]
        slot = self.pattern.open_slot
        for (segment, first), outcome in placement.scan(
            plan,
            segments,
            self.norm,
            self.settings,
            self.prepared,
            self.checkpoint,
            self.clauses,
        ):
            if outcome is None:
                results.extend(self.search(segment, branches, first_start=first))
                continue
            stop, rows = outcome
            if not rows and not stop:
                continue
            search = _Search(segment, branches[0])
            if stop:
                results.append(self._interruption(search, stop))
                continue
            for index, hits, upper, observed, incomplete, proposals in rows:
                branch = branches[index]
                placed = [(pos, options[i][alt]) for i, (pos, alt) in enumerate(hits)]
                tail = None
                if slot is not None and not incomplete:
                    last, literal = placed[-1]
                    start = last + len(literal)
                    tail = search.open_hits.get(start)
                    if tail is None:
                        ends = range(start + slot.min, upper + 1)
                        tail = self._open_slot_hit(
                            start, ends, observed, segment, proposals
                        )
                        search.open_hits[start] = tail
                results.append(
                    self._result(
                        "indeterminate" if incomplete else branch.kind,
                        search,
                        placed,
                        branch,
                        tail,
                        "empty_tail_truncated" if incomplete else None,
                    )
                )
        return results

    def search(
        self,
        segment: seg.Segment,
        branches: Sequence[_Branch],
        *,
        first_start: int | None = None,
    ) -> list[Result]:
        search = _Search(segment, branches[0])
        if self.pattern.scope.mode == "window":
            firsts = self._in_range_direct(0, segment.start, segment.start, segment)
        else:
            start = (
                segment.start
                if first_start is None or first_start < segment.start
                else first_start
            )
            firsts = self._in_range_direct(0, start, segment.end, segment)
            if firsts and self.prepared.first_options_reused:
                options = self.pattern.fixed[0].options
                search.positions[options] = (
                    [position for position, _ in firsts],
                    firsts,
                    len(firsts) <= self.settings.state_limit,
                )
        if not firsts:
            return []
        num_fixed = len(self.pattern.fixed)
        has_barriers = self.has_barriers
        try:
            if num_fixed == 1:
                placed_one: list[tuple[int, str]] = [(0, "")]
                for branch in branches:
                    search.branch = branch
                    self._count(search, len(firsts))
                    for position, literal in firsts:
                        if has_barriers and self._crosses(
                            position, position, position + len(literal)
                        ):
                            continue
                        placed_one[0] = (position, literal)
                        self._complete(search, placed_one)
            elif num_fixed == 2:
                text = self.norm.text
                placed_two: list[tuple[int, str]] = [(0, ""), (0, "")]
                single_query = (
                    len(firsts) == 1
                    and len(branches) == 1
                    and not self.prepared.first_options_reused
                )
                for branch in branches:
                    search.branch = branch
                    self._count(search, len(firsts))
                    low, high = branch.ranges[0]
                    nots = branch.nots[0]
                    for position, literal in firsts:
                        first_end = position + len(literal)
                        if has_barriers and self._crosses(
                            position, position, first_end
                        ):
                            continue
                        if single_query:
                            candidates = self._in_range_direct(
                                1, first_end + low, first_end + high, segment
                            )
                        else:
                            candidates = self._in_range(
                                1, first_end + low, first_end + high, search
                            )
                        self._count(search, len(candidates))
                        if not candidates:
                            continue
                        forbid_limit = (
                            _first_forbidden_end(
                                text,
                                first_end,
                                segment.end,
                                nots,
                                search.forbidden_pos,
                            )
                            if nots
                            else segment.end + 1
                        )
                        placed_two[0] = (position, literal)
                        for pos2, lit2 in candidates:
                            if nots and pos2 >= forbid_limit:
                                break
                            if has_barriers and self._crosses(
                                position, first_end - 1, pos2 + len(lit2)
                            ):
                                continue
                            placed_two[1] = (pos2, lit2)
                            self._complete(search, placed_two)
            else:
                placed: list[tuple[int, str]] = [(0, "")] * num_fixed
                cands: list[list[tuple[int, str]]] = [[] for _ in range(num_fixed)]
                cursors = [0] * num_fixed
                prev_ends = [0] * num_fixed
                for branch in branches:
                    search.branch = branch
                    self._count(search, len(firsts))
                    for position, literal in firsts:
                        if has_barriers and self._crosses(
                            position, position, position + len(literal)
                        ):
                            continue
                        placed[0] = (position, literal)
                        self._extend(search, placed, cands, cursors, prev_ends)
        except _BudgetExceeded as stop:
            # Spec 8.1 and 8.3: the segment is atomic for the pattern. Rows already
            # found by any branch are dropped; committing them would present an
            # unfinished search as complete.
            return [self._interruption(search, stop.reason)]
        return search.found

    def _in_range_direct(
        self, index: int, low: int, high: int, segment: seg.Segment
    ) -> list[tuple[int, str]]:
        """Direct bounded occurrence scan without touching the segment cache."""
        if low < segment.start:
            low = segment.start
        end = segment.end
        if low > high or high < 0 or low >= end:
            return []
        options = self.pattern.fixed[index].options
        # One extra candidate is enough to trigger the existing segment budget;
        # materializing the full occurrence list would bypass that memory guard.
        cap = self.settings.state_limit + 1
        if len(options) == 1:
            literal = options[0]
            stop = high + len(literal)
            if stop > end:
                stop = end
            text = self.norm.text
            hits: list[tuple[int, str]] = []
            pos = text.find(literal, low, stop)
            while 0 <= pos <= high:
                hits.append((pos, literal))
                if len(hits) >= cap:
                    break
                pos = text.find(literal, pos + 1, stop)
            return hits
        found = _occurrences(self.norm.text, options, low, high, end)
        return list(itertools.islice(found, cap))

    def _in_range(
        self, index: int, low: int, high: int, search: _Search
    ) -> list[tuple[int, str]]:
        """Occurrences of element `index` starting in `[low, high]`, inside segment."""
        segment = search.segment
        if low < segment.start:
            low = segment.start
        if low > high or low >= segment.end:
            return []
        options = self.pattern.fixed[index].options
        cached = search.positions.get(options)
        if cached is None:
            # On very long segments, wait until an option tuple is queried more
            # than once so single-hit segments do not pay for a full-segment scan.
            if (
                segment.end - segment.start > _CACHE_SEGMENT_THRESHOLD
                and options not in search.seen_options
            ):
                search.seen_options.add(options)
                return self._in_range_direct(index, low, high, segment)
            limit = self.settings.state_limit
            cap = limit + 1
            if len(options) == 1:
                literal = options[0]
                text = self.norm.text
                end = segment.end
                starts: list[int] = []
                hits: list[tuple[int, str]] = []
                pos = text.find(literal, segment.start, end)
                while pos >= 0:
                    starts.append(pos)
                    hits.append((pos, literal))
                    if len(hits) >= cap:
                        break
                    pos = text.find(literal, pos + 1, end)
            else:
                hits = list(
                    itertools.islice(
                        _occurrences(
                            self.norm.text,
                            options,
                            segment.start,
                            segment.end,
                            segment.end,
                        ),
                        cap,
                    )
                )
                starts = [position for position, _ in hits]
            cached = (starts, hits, len(hits) <= limit)
            search.positions[options] = cached
        starts, hits, complete = cached
        if not hits:
            return []
        # A truncated cache is complete only for positions strictly before its
        # last hit (because multiple alt options may share that position).
        if not complete and high >= starts[-1]:
            return self._in_range_direct(index, low, high, segment)
        lo = bisect.bisect_left(starts, low)
        hi = bisect.bisect_right(starts, high, lo)
        return [] if lo >= hi else hits[lo:hi]

    def _count(self, search: _Search, added: int) -> None:
        previous = search.states
        search.states += added
        if self.checkpoint and previous // 256 != search.states // 256:
            self.checkpoint()
        if search.states > self.settings.state_limit:
            raise _BudgetExceeded("state_budget")

    def _crosses(self, anchor: int, start: int, end: int) -> bool:
        """Whether `[anchor, end)` crosses a barrier at a position in `(start, end)`."""
        if not self.has_barriers:
            return False
        index = bisect.bisect_right(self.barriers, max(anchor, start))
        return index < len(self.barriers) and self.barriers[index] < end

    def _extend(
        self,
        search: _Search,
        placed: list[tuple[int, str]],
        cands: list[list[tuple[int, str]]],
        cursors: list[int],
        prev_ends: list[int],
    ) -> None:
        num_fixed = len(self.pattern.fixed)
        last = num_fixed - 1
        branch = search.branch
        branch_ranges = branch.ranges
        branch_nots = branch.nots
        text = self.norm.text
        has_barriers = self.has_barriers

        anchor, first_literal = placed[0]
        first_end = anchor + len(first_literal)
        low, high = branch_ranges[0]
        first_candidates = self._in_range(1, first_end + low, first_end + high, search)
        self._count(search, len(first_candidates))
        if not first_candidates:
            return
        seg_end = search.segment.end
        forbid_cache = search.forbidden_pos
        forbid_limits = [0] * num_fixed
        forbid_limits[1] = (
            _first_forbidden_end(text, first_end, seg_end, branch_nots[0], forbid_cache)
            if branch_nots[0]
            else seg_end + 1
        )
        cands[1] = first_candidates
        cursors[1] = 0
        prev_ends[1] = first_end
        depth = 1
        while depth >= 1:
            level_cands = cands[depth]
            cursor = cursors[depth]
            nots = branch_nots[depth - 1]
            previous_end = prev_ends[depth]
            forbid_limit = forbid_limits[depth]
            found_valid = False
            pos = 0
            literal = ""
            while cursor < len(level_cands):
                pos, literal = level_cands[cursor]
                cursor += 1
                if nots and pos >= forbid_limit:
                    cursor = len(level_cands)
                    break
                if has_barriers and self._crosses(
                    anchor, previous_end - 1, pos + len(literal)
                ):
                    continue
                found_valid = True
                break
            cursors[depth] = cursor
            if not found_valid:
                depth -= 1
                continue
            placed[depth] = (pos, literal)
            next_depth = depth + 1
            next_prev_end = pos + len(literal)
            next_low, next_high = branch_ranges[depth]
            next_cands = self._in_range(
                next_depth, next_prev_end + next_low, next_prev_end + next_high, search
            )
            self._count(search, len(next_cands))
            if not next_cands:
                continue
            leaf_nots = branch_nots[depth]
            next_limit = (
                _first_forbidden_end(
                    text, next_prev_end, seg_end, leaf_nots, forbid_cache
                )
                if leaf_nots
                else seg_end + 1
            )
            if next_depth == last:
                for leaf_pos, leaf_lit in next_cands:
                    if leaf_nots and leaf_pos >= next_limit:
                        break
                    if has_barriers and self._crosses(
                        anchor, next_prev_end - 1, leaf_pos + len(leaf_lit)
                    ):
                        continue
                    placed[last] = (leaf_pos, leaf_lit)
                    self._complete(search, placed)
            else:
                cands[next_depth] = next_cands
                cursors[next_depth] = 0
                prev_ends[next_depth] = next_prev_end
                forbid_limits[next_depth] = next_limit
                depth = next_depth

    def _complete(self, search: _Search, placed: Sequence[tuple[int, str]]) -> None:
        pattern = self.pattern
        segment = search.segment
        branch = search.branch
        b = placed[-1][0] + len(placed[-1][1])
        open_slot = None
        kind = branch.kind
        reason = None
        if pattern.open_slot is not None:
            tail = search.tails.get(b)
            if tail is None:
                tail = self._tail(b, segment, search)
                search.tails[b] = tail
            ends, observed, could_extend = tail
            if not ends:
                truncated_edge = segment.boundary_end == "truncated"
                if branch.kind == "adjacent" and not branch.require_tail:
                    pass
                elif truncated_edge and could_extend:
                    kind, reason = "indeterminate", "empty_tail_truncated"
                else:
                    return
            if kind != "indeterminate":
                open_slot = search.open_hits.get(b)
                if open_slot is None:
                    open_slot = self._open_slot_hit(b, ends, observed, segment)
                    search.open_hits[b] = open_slot
        if len(search.found) >= self.settings.result_limit:
            raise _BudgetExceeded("result_budget")
        search.found.append(
            self._result(kind, search, placed, branch, open_slot, reason)
        )

    def _tail(
        self, b: int, segment: seg.Segment, search: _Search | None = None
    ) -> tuple[range, int, bool]:
        """E as a contiguous range, the observed end, and whether more text could help.

        E is contiguous because every bound in spec 4.4 is an upper bound on `e`
        except `b + min`: a forbidden literal inside `N[b:e]` stays inside every
        longer slot, and a barrier in `[b, e)` stays in every longer one.
        """
        open_slot = self.pattern.open_slot
        assert open_slot is not None
        text = self.norm.text
        t = segment.end
        if self.has_barriers:
            barrier_index = bisect.bisect_left(self.barriers, b)
            first_barrier = (
                self.barriers[barrier_index]
                if barrier_index < len(self.barriers)
                else None
            )
        else:
            first_barrier = None
        observed = min(b + open_slot.max, t)
        if first_barrier is not None:
            observed = min(observed, first_barrier)
        upper = observed
        forbidden_in_text = False
        for literal in open_slot.nots:
            # find(literal, b, t) returns only occurrences ending by t. One that
            # ends later could neither lower `upper` (never above t) nor make the
            # literal forbidden in this segment, so the search stops at t
            # instead of scanning the rest of the text for every placement.
            found = (
                _next_forbidden(text, literal, b, t, search.forbidden_pos)
                if search is not None
                else text.find(literal, b, t)
            )
            if found >= 0:
                # Ends from found + len(literal) on contain the literal.
                upper = min(upper, found + len(literal) - 1)
                forbidden_in_text = True
        # A barrier exactly at t also blocks extension (spec 4.6): text added
        # after t would lie on the far side of it.
        could_extend = (
            b + open_slot.max > t
            and (first_barrier is None or first_barrier > t)
            and not forbidden_in_text
        )
        return range(b + open_slot.min, upper + 1), observed, could_extend

    def _open_slot_hit(
        self,
        b: int,
        ends: range,
        observed: int,
        segment: seg.Segment,
        proposals: placement.Proposals | None = None,
    ) -> OpenSlotHit:
        open_slot = self.pattern.open_slot
        assert open_slot is not None
        norm = self.norm
        b_start = Boundary(
            b, self._src_start(b), True if self.all_exact else norm.is_exact(b)
        )
        # An empty observable range maps like b_start (spec 1.7 "Roles").
        # Mapping it as an end could put it before b_start in the source.
        observed_end = b_start if observed == b else self._end(observed)
        if proposals is None:
            representatives = tuple(
                Representative(
                    observed_end if e == observed else self._end(e), selected_by, rules
                )
                for e, selected_by, rules in _representatives(
                    norm.text,
                    b,
                    ends,
                    segment.end,
                    self.prepared,
                    self.clauses,
                    clause_re=self.clause_re,
                )
            )
        else:
            names, masks = placement.rule_labels(self.prepared.heuristics.order)
            representatives = tuple(
                Representative(
                    observed_end if e == observed else self._end(e),
                    names[selected],
                    masks[mask],
                )
                for e, selected, mask in proposals
            )
        # The sole possible end is always selected, at least by max_end.
        endpoints = (
            (representatives[0].end,) if len(ends) == 1 else self._endpoints(ends)
        )
        return OpenSlotHit(
            name=open_slot.name,
            b_start=b_start,
            ends=endpoints,
            observed_end=observed_end,
            truncated=segment.boundary_end == "truncated" and observed == segment.end,
            representatives=representatives,
        )

    def _endpoints(self, ends: range) -> Sequence[Boundary]:
        if len(ends) > 1 and ends[0] > 0 and self.all_exact:
            # In strictly increasing unit spans, equal outer deltas prove
            # that no deletion separates any two candidate endpoints.
            offset = self._src_end(ends[0]) - ends[0]
            if self._src_end(ends[-1]) - ends[-1] == offset:
                return BoundaryRange(ends, offset)
        if len(ends) >= 16:
            mapped = mapped_boundaries(self.norm, ends)
            if mapped is not None:
                return mapped
        return tuple(self._end(e) for e in ends)

    def _end(self, position: int) -> Boundary:
        norm = self.norm
        return Boundary(
            position,
            self._src_end(position),
            True if self.all_exact else norm.is_exact(position),
        )

    def _result(
        self,
        kind: str,
        search: _Search,
        placed: Sequence[tuple[int, str]],
        branch: _Branch,
        open_slot: OpenSlotHit | None,
        reason: str | None,
    ) -> Result:
        norm = self.norm
        all_exact = self.all_exact
        fixed_list: list[FixedHit] = []
        if all_exact:
            for p, literal in placed:
                end = p + len(literal)
                fixed_list.append(
                    FixedHit(literal, p, end, self._src_span(p, end), _EXACT_PAIR)
                )
        else:
            for p, literal in placed:
                end = p + len(literal)
                fixed_list.append(
                    FixedHit(
                        literal,
                        p,
                        end,
                        self._src_span(p, end),
                        (norm.is_exact(p), norm.is_exact(end)),
                    )
                )
        fixed = tuple(fixed_list)
        slots: list[SlotHit] = []
        adjacency = None
        for index, element in enumerate(self.pattern.between):
            start, end = fixed[index].end, fixed[index + 1].start
            if branch.between[index] is None and isinstance(element, Slot):
                diagnostic = branch.diagnostic
                assert diagnostic is not None
                source_adjacent = fixed[index].src.end == fixed[index + 1].src.start
                # Spec 10: adjacency describes `adjacent` results only. An
                # empty_tail_truncated record from a diagnostic branch is an
                # indeterminate observation and carries no adjacency claim.
                if kind == "adjacent":
                    adjacency = Adjacency(
                        diagnostic.between_slot,
                        "source" if source_adjacent else "normalized",
                    )
            elif isinstance(element, Slot):
                slots.append(
                    SlotHit(
                        element.name,
                        start,
                        end,
                        self._src_span(start, end),
                        _EXACT_PAIR
                        if all_exact
                        else (norm.is_exact(start), norm.is_exact(end)),
                    )
                )
        coverage_end = (
            open_slot.ends[-1].norm
            if open_slot is not None and open_slot.ends
            else fixed[-1].end
        )
        joined = norm.removals_between("notes", fixed[0].start, coverage_end)
        annotations = norm.removals_between("annotations", fixed[0].start, coverage_end)
        return self._base(
            kind,
            search,
            fixed=fixed,
            slots=tuple(slots),
            open_slot=open_slot,
            adjacency=adjacency,
            indeterminate_reason=reason,
            joined_notes=joined,
            joined_annotations=annotations,
        )

    def _interruption(self, search: _Search, reason: str) -> Result:
        """The single record of a stopped pattern search in a segment (spec 8.7)."""
        return self._base("indeterminate", search, indeterminate_reason=reason)

    def _base(self, kind: str, search: _Search, **fields: object) -> Result:
        segment = search.segment
        mode = self.pattern.scope.mode
        meta = search.segment_meta
        if meta is None:
            segment_src = (
                search.segment_src
                if search.segment_src is not None
                else self._src_span(segment.start, segment.end)
            )
            search.segment_src = segment_src
            # Recorded edges stay factual; grading uses lowered edges (spec 3.5).
            graded = seg.effective(segment) if self.long_warning else segment
            context = seg.context_status(graded)
            meta = (
                segment_src,
                seg.evidence(graded, self.text.range),
                context,
                seg.grade("matched", context, mode),
                "editorial" in (segment.boundary_start, segment.boundary_end),
            )
            search.segment_meta = meta
        segment_src, evidence, context, matched_grade, editorial_boundaries = meta
        return Result(
            kind=kind,
            pattern_id=self.spec.id,
            pattern=self.canonical,
            text_id=self.text.text_id,
            mode=mode,
            segment=segment,
            segment_src=segment_src,
            evidence=evidence,
            context_status=context,
            grade=matched_grade
            if kind == "matched"
            else seg.grade(kind, context, mode),
            editorial_boundaries=editorial_boundaries,
            long_segment_warning=self.long_warning,
            **fields,  # type: ignore[arg-type]
        )


def _distance_range(element: Slot | Gap | None) -> tuple[int, int]:
    if element is None:
        return 0, 0
    if isinstance(element, Slot):
        return element.min, element.max
    return 0, element.max


def _next_forbidden(
    text: str,
    literal: str,
    start: int,
    seg_end: int,
    cache: dict[str, tuple[int, int]],
) -> int:
    """Earliest start >= `start` of `literal` ending by `seg_end`, or -1."""
    cached = cache.get(literal)
    if cached is not None:
        c_start, c_pos = cached
        if start >= c_start:
            if c_pos == -1 or c_pos >= start:
                return c_pos
        else:
            stop = min(c_start + len(literal) - 1, seg_end)
            earlier = text.find(literal, start, stop)
            found = earlier if earlier >= 0 else c_pos
            cache[literal] = (start, found)
            return found
    found = text.find(literal, start, seg_end)
    cache[literal] = (start, found)
    return found


def _first_forbidden_end(
    text: str,
    start: int,
    seg_end: int,
    literals: Sequence[str],
    cache: dict[str, tuple[int, int]],
) -> int:
    """Smallest end > `start` containing any forbidden literal, or `seg_end + 1`."""
    limit = seg_end + 1
    for literal in literals:
        found = _next_forbidden(text, literal, start, seg_end, cache)
        if found >= 0:
            end = found + len(literal)
            if end < limit:
                limit = end
    return limit


def _representatives(
    text: str,
    b: int,
    ends: range,
    t: int,
    prepared: PreparedPattern,
    clause_delimiters: frozenset[str],
    *,
    clause_re: re.Pattern[str] | None = None,
) -> list[tuple[int, str, tuple[str, ...]]]:
    """Up to three representative ends, ascending (spec 6.2)."""
    if not ends:
        return []
    connectives = prepared.connectives
    particles = prepared.final_particles
    conn_single = connectives.single
    conn_longer = connectives.longer
    part_single = particles.single
    part_longer = particles.longer
    order = prepared.heuristics.order
    if len(ends) == 1:
        e = ends.start
        single_rules: list[str] = []
        for rule in order:
            if rule == "clause_boundary":
                if e < t and text[e] in clause_delimiters:
                    single_rules.append(rule)
            elif rule == "connective":
                if e < t:
                    following = text[e]
                    if following in conn_single or (
                        conn_longer
                        and (opens := conn_longer.get(following)) is not None
                        and text.startswith(opens, e, t)
                    ):
                        single_rules.append(rule)
            elif rule == "final_particle":
                if e > b:
                    preceding = text[e - 1]
                    if preceding in part_single or (
                        part_longer
                        and (closes := part_longer.get(preceding)) is not None
                        and text.endswith(closes, b, e)
                    ):
                        single_rules.append(rule)
            elif rule == "segment_end":
                if e == t:
                    single_rules.append(rule)
            else:
                raise KeyError(rule)
        selected_by = single_rules[0] if single_rules else "max_end"
        single_rules.append("max_end")
        return [(e, selected_by, tuple(single_rules))]

    clause_hits: list[int] = []
    conn_hits: list[int] = []
    part_hits: list[int] = []
    start = ends.start
    maximum = ends[-1]
    step = ends.step
    end_stop = maximum + 1
    # At most two ends can already be taken when a rule selects its next end.
    active_clause_re = (
        (
            clause_re
            if clause_re is not None
            else _clause_delimiter_re(clause_delimiters)
        )
        if clause_delimiters and prepared.has_clause_rule
        else None
    )
    conn_re = connectives.edge_re if prepared.has_connective_rule else None
    part_re = particles.edge_re if prepared.has_particle_rule else None
    # Track the highest endpoint checked by each rule in Pass 1 so Pass 2 only
    # re-evaluates a rule at e when that rule stopped early before e.
    clause_checked_to = maximum
    conn_checked_to = maximum
    part_checked_to = maximum

    if active_clause_re is not None:
        clause_stop = end_stop if end_stop < t else t
        if start < clause_stop:
            if step == 1:
                for match in active_clause_re.finditer(text, start, clause_stop):
                    e = match.start()
                    clause_hits.append(e)
                    if len(clause_hits) == 3:
                        clause_checked_to = e
                        break
            else:
                for match in active_clause_re.finditer(text, start, clause_stop):
                    e = match.start()
                    if e not in ends:
                        continue
                    clause_hits.append(e)
                    if len(clause_hits) == 3:
                        clause_checked_to = e
                        break

    if conn_re is not None:
        conn_stop = end_stop if end_stop < t else t
        if start < conn_stop:
            if not conn_longer:
                if step == 1:
                    for match in conn_re.finditer(text, start, conn_stop):
                        e = match.start()
                        conn_hits.append(e)
                        if len(conn_hits) == 3:
                            conn_checked_to = e
                            break
                else:
                    for match in conn_re.finditer(text, start, conn_stop):
                        e = match.start()
                        if e not in ends:
                            continue
                        conn_hits.append(e)
                        if len(conn_hits) == 3:
                            conn_checked_to = e
                            break
            else:
                for match in conn_re.finditer(text, start, conn_stop):
                    e = match.start()
                    if step != 1 and e not in ends:
                        continue
                    following = text[e]
                    if following not in conn_single and not text.startswith(
                        conn_longer[following], e, t
                    ):
                        continue
                    conn_hits.append(e)
                    if len(conn_hits) == 3:
                        conn_checked_to = e
                        break

    if part_re is not None:
        part_start = b if b > start - 1 else start - 1
        if part_start < maximum:
            if not part_longer:
                if step == 1:
                    for match in part_re.finditer(text, part_start, maximum):
                        e = match.end()
                        part_hits.append(e)
                        if len(part_hits) == 3:
                            part_checked_to = e
                            break
                else:
                    for match in part_re.finditer(text, part_start, maximum):
                        e = match.end()
                        if e not in ends:
                            continue
                        part_hits.append(e)
                        if len(part_hits) == 3:
                            part_checked_to = e
                            break
            else:
                for match in part_re.finditer(text, part_start, maximum):
                    e = match.end()
                    if step != 1 and e not in ends:
                        continue
                    preceding = text[e - 1]
                    if preceding not in part_single and not text.endswith(
                        part_longer[preceding], b, e
                    ):
                        continue
                    part_hits.append(e)
                    if len(part_hits) == 3:
                        part_checked_to = e
                        break

    seg_hits = [t] if t in ends else []
    selected: dict[int, str] = {}
    progress = True
    while len(selected) < 3 and progress:
        progress = False
        for rule in order:
            if len(selected) >= 3:
                break
            if rule == "clause_boundary":
                hits = clause_hits
            elif rule == "connective":
                hits = conn_hits
            elif rule == "final_particle":
                hits = part_hits
            elif rule == "segment_end":
                hits = seg_hits
            else:
                raise KeyError(rule)
            for e in hits:
                if e not in selected:
                    selected[e] = rule
                    progress = True
                    break
    if len(selected) < 3 and maximum not in selected:
        selected[maximum] = "max_end"
    output: list[tuple[int, str, tuple[str, ...]]] = []
    for e in sorted(selected):
        rules: list[str] = []
        for rule in order:
            if rule == "clause_boundary":
                if e <= clause_checked_to:
                    if e in clause_hits:
                        rules.append(rule)
                elif e < t and text[e] in clause_delimiters:
                    rules.append(rule)
            elif rule == "connective":
                if e <= conn_checked_to:
                    if e in conn_hits:
                        rules.append(rule)
                elif e < t:
                    following = text[e]
                    if following in conn_single or (
                        conn_longer
                        and (opens := conn_longer.get(following)) is not None
                        and text.startswith(opens, e, t)
                    ):
                        rules.append(rule)
            elif rule == "final_particle":
                if e <= part_checked_to:
                    if e in part_hits:
                        rules.append(rule)
                elif e > b:
                    preceding = text[e - 1]
                    if preceding in part_single or (
                        part_longer
                        and (closes := part_longer.get(preceding)) is not None
                        and text.endswith(closes, b, e)
                    ):
                        rules.append(rule)
            elif rule == "segment_end":
                if e == t:
                    rules.append(rule)
            else:
                raise KeyError(rule)
        if e == maximum:
            rules.append("max_end")
        output.append((e, selected[e], tuple(rules)))
    return output
