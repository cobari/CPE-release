"""Backtracking pattern matcher (spec sections 4, 5, 6, 8)."""

from __future__ import annotations

import bisect
import heapq
import itertools
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from cpe.cancellation import Checkpoint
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
)
from cpe.normalize.options import NormalizationError, Options
from cpe.normalize.text import NormalizedText, SourceSpan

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

    _segments: dict[frozenset[str], tuple[seg.Segment, ...]] = field(
        default_factory=dict, compare=False, repr=False, hash=False
    )

    _segment_means: dict[frozenset[str], float] = field(
        default_factory=dict, compare=False, repr=False, hash=False
    )

    _segment_maxes: dict[frozenset[str], int] = field(
        default_factory=dict, compare=False, repr=False, hash=False
    )

    def _ensure_segment_stats(self, delimiters: frozenset[str]) -> None:
        if delimiters in self._segment_means:
            return
        segments = self.segments(delimiters)
        if not segments:
            self._segment_means[delimiters] = 0
            self._segment_maxes[delimiters] = 0
            return
        total = 0
        maximum = 0
        for item in segments:
            length = item.end - item.start
            total += length
            if length > maximum:
                maximum = length
        self._segment_means[delimiters] = total / len(segments)
        self._segment_maxes[delimiters] = maximum

    def mean_segment_length(self, delimiters: frozenset[str]) -> float:
        self._ensure_segment_stats(delimiters)
        return self._segment_means[delimiters]

    def max_segment_length(self, delimiters: frozenset[str]) -> int:
        self._ensure_segment_stats(delimiters)
        return self._segment_maxes[delimiters]

    def segments(self, delimiters: frozenset[str]) -> tuple[seg.Segment, ...]:
        """Reuse segmentation only within this unchanged text and edge policy."""
        if delimiters not in self._segments:
            self._segments[delimiters] = tuple(
                seg.split(
                    self.normalized.text,
                    delimiters,
                    self.boundary_start,
                    self.boundary_end,
                )
            )
        return self._segments[delimiters]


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


_CACHE_SEGMENT_THRESHOLD = 4096


@dataclass
class _Search:
    """One pattern's search of one segment; branches share the budget (spec 8.1)."""

    segment: seg.Segment
    branch: _Branch
    segment_src: SourceSpan | None = None
    states: int = 0
    found: list[Result] = field(default_factory=list)
    positions: dict[tuple[str, ...], tuple[list[int], list[tuple[int, str]], bool]] = (
        field(default_factory=dict)
    )
    seen_options: set[tuple[str, ...]] = field(default_factory=set)


@dataclass(frozen=True)
class _EdgeLiterals:
    single: frozenset[str]
    longer: dict[str, tuple[str, ...]]

    @classmethod
    def prepare(cls, literals: Sequence[str], edge: int) -> _EdgeLiterals:
        longer: dict[str, list[str]] = {}
        for literal in literals:
            if len(literal) > 1:
                longer.setdefault(literal[edge], []).append(literal)
        return cls(
            frozenset(literal for literal in literals if len(literal) == 1),
            {key: tuple(values) for key, values in longer.items()},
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
    )


def _segment_start(segment: seg.Segment) -> int:
    return segment.start


def _safe_prefilter_depth(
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


def _containing_ordered(
    text: str,
    fixed: Sequence[Fixed],
    min_lows: Sequence[int],
    segments: Sequence[seg.Segment],
    checkpoint: Checkpoint = None,
) -> Iterator[int]:
    """Indices, ascending, of segments holding `fixed[0..d]` in non-overlapping order.

    Every omitted segment has no chain `p_0, ..., p_d` inside `[segment.start,
    segment.end)` with `p_j >= p_{j-1} + len(opt_{j-1}) + min_lows[j-1]`.
    `upcoming` stores each option's first occurrence at or after a position
    `<= segment.start` (or `-1` if none, `-2` if not queried yet). Clamping
    queries to `segment.end` keeps that invariant across non-overlapping segments.
    """
    if not segments:
        return
    upcoming: list[list[int]] = [[-2] * len(element.options) for element in fixed]
    index = 0
    num_segments = len(segments)
    num_fixed = len(fixed)
    while index < num_segments:
        segment = segments[index]
        seg_start = segment.start
        seg_end = segment.end
        search_start = seg_start
        nearest = -1
        for elem_idx in range(num_fixed):
            options = fixed[elem_idx].options
            elem_upcoming = upcoming[elem_idx]
            query_start = search_start if search_start < seg_end else seg_end
            best_end = -1
            elem_nearest = -1
            for opt_idx, literal in enumerate(options):
                pos = elem_upcoming[opt_idx]
                if pos == -2 or (0 <= pos < query_start):
                    pos = elem_upcoming[opt_idx] = text.find(literal, query_start)
                if pos < 0:
                    continue
                if search_start < seg_end and pos + len(literal) <= seg_end:
                    end_pos = pos + len(literal)
                    if best_end < 0 or end_pos < best_end:
                        best_end = end_pos
                elif elem_nearest < 0 or pos < elem_nearest:
                    elem_nearest = pos
            if best_end < 0:
                nearest = elem_nearest
                break
            if elem_idx + 1 < num_fixed:
                search_start = best_end + min_lows[elem_idx]
        else:
            yield index
            index += 1
            continue
        if nearest < 0:
            return
        if checkpoint:
            checkpoint()
        index = max(
            index + 1,
            bisect.bisect_right(segments, nearest, key=_segment_start) - 1,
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
    segments: Iterable[seg.Segment]
    if is_window:
        size = pattern.scope.window
        assert size is not None
        window_depth = _safe_prefilter_depth(
            pattern, prepared, size, settings.state_limit, window=True
        )
        # No window can match or hit a budget when a budget-safe fixed element
        # is completely absent from the text.
        if window_depth > 0 and any(
            all(norm.text.find(opt) < 0 for opt in pattern.fixed[i].options)
            for i in range(1, window_depth + 1)
        ):
            return []
        anchors = itertools.groupby(
            _occurrences(norm.text, pattern.fixed[0].options), key=lambda hit: hit[0]
        )
        segments = (
            seg.window(position, size, len(norm.text), text.boundary_end)
            for position, _ in anchors
        )
    else:
        delimiters = (
            sentence_delimiters(settings, text.full_stop, text.halfwidth)
            if pattern.scope.mode == "sentence"
            else clause_delimiters(settings, text.punctuation, text.halfwidth)
        )
        split = text.segments(delimiters)
        max_len = text.max_segment_length(delimiters)
        prefilter_depth = _safe_prefilter_depth(
            pattern, prepared, max_len, settings.state_limit, window=False
        )
        # Skip segments missing fixed elements within the budget-safe depth:
        # missing fixed[0] always returns [], and missing fixed[j] (j <= depth)
        # cannot exceed state_limit before level j.
        if prefilter_depth == 0:
            indices = seg.containing(
                norm.text, pattern.fixed[0].options, split, checkpoint
            )
        else:
            indices = _containing_ordered(
                norm.text,
                pattern.fixed[: prefilter_depth + 1],
                prepared.min_lows,
                split,
                checkpoint,
            )
        segments = (split[index] for index in indices)

    matcher = _Matcher(spec, prepared, text, settings, long_warning)
    matcher.checkpoint = checkpoint
    check_per_segment = num_fixed > 1 and (is_window or prefilter_depth < num_fixed - 1)
    results: list[Result] = []
    for segment in segments:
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
        results.extend(matcher.search(segment, prepared.branches))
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
        self.barriers = self.norm.sorted_barriers
        self.long_warning = long_warning
        self.canonical = prepared.canonical

    def search(self, segment: seg.Segment, branches: Sequence[_Branch]) -> list[Result]:
        search = _Search(segment, branches[0])
        if self.pattern.scope.mode == "window":
            firsts = self._in_range_direct(0, segment.start, segment.start, segment)
        else:
            firsts = self._in_range_direct(0, segment.start, segment.end, segment)
            if firsts and self.prepared.first_options_reused:
                options = self.pattern.fixed[0].options
                search.positions[options] = (
                    [position for position, _ in firsts],
                    firsts,
                    len(firsts) <= self.settings.state_limit,
                )
        if not firsts:
            return []
        try:
            for branch in branches:
                search.branch = branch
                self._count(search, len(firsts))
                for position, literal in firsts:
                    if self._crosses(position, position, position + len(literal)):
                        continue
                    self._extend(search, [(position, literal)])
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
        found = _occurrences(
            self.norm.text,
            self.pattern.fixed[index].options,
            max(low, segment.start),
            high,
            segment.end,
        )
        # One extra candidate is enough to trigger the existing segment budget;
        # materializing the full occurrence list would bypass that memory guard.
        return list(itertools.islice(found, self.settings.state_limit + 1))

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
            hits = list(
                itertools.islice(
                    _occurrences(
                        self.norm.text,
                        options,
                        segment.start,
                        segment.end,
                        segment.end,
                    ),
                    limit + 1,
                )
            )
            cached = (
                [position for position, _ in hits],
                hits,
                len(hits) <= limit,
            )
            search.positions[options] = cached
        starts, hits, complete = cached
        if not hits:
            return []
        # A truncated cache is complete only for positions strictly before its
        # last hit (because multiple alt options may share that position).
        if not complete and high >= starts[-1]:
            return self._in_range_direct(index, low, high, segment)
        lo = bisect.bisect_left(starts, low)
        hi = bisect.bisect_right(starts, high)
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
        index = bisect.bisect_right(self.barriers, max(anchor, start))
        return index < len(self.barriers) and self.barriers[index] < end

    def _extend(self, search: _Search, initial_placed: list[tuple[int, str]]) -> None:
        pattern = self.pattern
        num_fixed = len(pattern.fixed)
        stack: list[list[tuple[int, str]]] = [initial_placed]
        while stack:
            placed = stack.pop()
            if len(placed) == num_fixed:
                self._complete(search, placed)
                continue
            index = len(placed)
            previous_end = placed[-1][0] + len(placed[-1][1])
            element = search.branch.between[index - 1]
            low, high = _distance_range(element)
            candidates = self._in_range(
                index, previous_end + low, previous_end + high, search
            )
            self._count(search, len(candidates))
            anchor = placed[0][0]
            for position, literal in reversed(candidates):
                if isinstance(element, Slot) and _contains_any(
                    self.norm.text[previous_end:position], element.nots
                ):
                    continue
                if self._crosses(anchor, previous_end - 1, position + len(literal)):
                    continue
                stack.append([*placed, (position, literal)])

    def _complete(self, search: _Search, placed: list[tuple[int, str]]) -> None:
        pattern = self.pattern
        segment = search.segment
        branch = search.branch
        b = placed[-1][0] + len(placed[-1][1])
        open_slot = None
        kind = branch.kind
        reason = None
        if pattern.open_slot is not None:
            ends, observed, could_extend = self._tail(b, segment)
            if not ends:
                truncated_edge = segment.boundary_end == "truncated"
                if branch.kind == "adjacent" and not branch.require_tail:
                    pass
                elif truncated_edge and could_extend:
                    kind, reason = "indeterminate", "empty_tail_truncated"
                else:
                    return
            if kind != "indeterminate":
                open_slot = self._open_slot_hit(b, ends, observed, segment)
        if len(search.found) >= self.settings.result_limit:
            raise _BudgetExceeded("result_budget")
        search.found.append(
            self._result(kind, search, placed, branch, open_slot, reason)
        )

    def _tail(self, b: int, segment: seg.Segment) -> tuple[range, int, bool]:
        """E as a contiguous range, the observed end, and whether more text could help.

        E is contiguous because every bound in spec 4.4 is an upper bound on `e`
        except `b + min`: a forbidden literal inside `N[b:e]` stays inside every
        longer slot, and a barrier in `[b, e)` stays in every longer one.
        """
        open_slot = self.pattern.open_slot
        assert open_slot is not None
        text = self.norm.text
        t = segment.end
        barrier_index = bisect.bisect_left(self.barriers, b)
        first_barrier = (
            self.barriers[barrier_index] if barrier_index < len(self.barriers) else None
        )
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
            found = text.find(literal, b, t)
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
        self, b: int, ends: range, observed: int, segment: seg.Segment
    ) -> OpenSlotHit:
        open_slot = self.pattern.open_slot
        assert open_slot is not None
        norm = self.norm
        representatives = tuple(
            Representative(self._end(e), selected_by, rules)
            for e, selected_by, rules in _representatives(
                norm.text,
                b,
                ends,
                segment.end,
                self.prepared,
                self.clauses,
            )
        )
        b_start = Boundary(b, norm.src_start(b), norm.is_exact(b))
        return OpenSlotHit(
            name=open_slot.name,
            b_start=b_start,
            ends=self._endpoints(ends),
            # An empty observable range maps like b_start (spec 1.7 "Roles"):
            # mapping it as an end could put it before b_start in the source.
            observed_end=b_start if observed == b else self._end(observed),
            truncated=segment.boundary_end == "truncated" and observed == segment.end,
            representatives=representatives,
        )

    def _endpoints(self, ends: range) -> BoundaryRange | tuple[Boundary, ...]:
        norm = self.norm
        if (
            len(ends) > 1
            and ends[0] > 0
            and (norm._identity_spans or norm._strict_units)
        ):
            # In strictly increasing unit spans, equal outer deltas prove
            # that no deletion separates any two candidate endpoints.
            offset = norm.src_end(ends[0]) - ends[0]
            if norm.src_end(ends[-1]) - ends[-1] == offset:
                return BoundaryRange(ends, offset)
        return tuple(self._end(e) for e in ends)

    def _end(self, position: int) -> Boundary:
        norm = self.norm
        return Boundary(position, norm.src_end(position), norm.is_exact(position))

    def _result(
        self,
        kind: str,
        search: _Search,
        placed: list[tuple[int, str]],
        branch: _Branch,
        open_slot: OpenSlotHit | None,
        reason: str | None,
    ) -> Result:
        norm = self.norm
        fixed = tuple(
            FixedHit(
                literal,
                p,
                p + len(literal),
                norm.src_span(p, p + len(literal)),
                (norm.is_exact(p), norm.is_exact(p + len(literal))),
            )
            for p, literal in placed
        )
        slots = []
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
                        norm.src_span(start, end),
                        (norm.is_exact(start), norm.is_exact(end)),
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
        if search.segment_src is None:
            search.segment_src = self.norm.src_span(segment.start, segment.end)
        # Recorded edges stay factual; grading uses the lowered edges (spec 3.5).
        graded = seg.effective(segment) if self.long_warning else segment
        context = seg.context_status(graded)
        mode = self.pattern.scope.mode
        return Result(
            kind=kind,
            pattern_id=self.spec.id,
            pattern=self.canonical,
            text_id=self.text.text_id,
            mode=mode,
            segment=segment,
            segment_src=search.segment_src,
            evidence=seg.evidence(graded, self.text.range),
            context_status=context,
            grade=seg.grade(kind, context, mode),
            editorial_boundaries="editorial"
            in (segment.boundary_start, segment.boundary_end),
            long_segment_warning=self.long_warning,
            **fields,  # type: ignore[arg-type]
        )


def _distance_range(element: Slot | Gap | None) -> tuple[int, int]:
    if element is None:
        return 0, 0
    if isinstance(element, Slot):
        return element.min, element.max
    return 0, element.max


def _contains_any(text: str, literals: Sequence[str]) -> bool:
    return any(literal in text for literal in literals)


def _representatives(
    text: str,
    b: int,
    ends: range,
    t: int,
    prepared: PreparedPattern,
    clause_delimiters: frozenset[str],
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

    clause_hits: list[int] = []
    conn_hits: list[int] = []
    part_hits: list[int] = []
    # At most two ends can already be taken when a rule selects its next end.
    clause_left = 3 if (clause_delimiters and "clause_boundary" in order) else 0
    conn_left = 3 if ((conn_single or conn_longer) and "connective" in order) else 0
    part_left = 3 if ((part_single or part_longer) and "final_particle" in order) else 0
    unsatisfied = (clause_left > 0) + (conn_left > 0) + (part_left > 0)

    if unsatisfied:
        for end in ends:
            if end < t and (clause_left or conn_left):
                following = text[end]
                if clause_left and following in clause_delimiters:
                    clause_hits.append(end)
                    clause_left -= 1
                    if clause_left == 0:
                        unsatisfied -= 1
                if conn_left:
                    if following in conn_single:
                        conn_hits.append(end)
                        conn_left -= 1
                        if conn_left == 0:
                            unsatisfied -= 1
                    elif conn_longer:
                        opens = conn_longer.get(following)
                        if opens is not None and text.startswith(opens, end, t):
                            conn_hits.append(end)
                            conn_left -= 1
                            if conn_left == 0:
                                unsatisfied -= 1
            if part_left and end > b:
                preceding = text[end - 1]
                if preceding in part_single:
                    part_hits.append(end)
                    part_left -= 1
                    if part_left == 0:
                        unsatisfied -= 1
                elif part_longer:
                    closes = part_longer.get(preceding)
                    if closes is not None and text.endswith(closes, b, end):
                        part_hits.append(end)
                        part_left -= 1
                        if part_left == 0:
                            unsatisfied -= 1
            if unsatisfied == 0:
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
    maximum = ends[-1]
    if len(selected) < 3 and maximum not in selected:
        selected[maximum] = "max_end"
    output: list[tuple[int, str, tuple[str, ...]]] = []
    for e in sorted(selected):
        rules: list[str] = []
        following = text[e] if e < t else ""
        preceding = text[e - 1] if e > b else ""
        for rule in order:
            if rule == "clause_boundary":
                if following and following in clause_delimiters:
                    rules.append(rule)
            elif rule == "connective":
                if following and (
                    following in conn_single
                    or (
                        conn_longer
                        and (opens := conn_longer.get(following)) is not None
                        and text.startswith(opens, e, t)
                    )
                ):
                    rules.append(rule)
            elif rule == "final_particle":
                if preceding and (
                    preceding in part_single
                    or (
                        part_longer
                        and (closes := part_longer.get(preceding)) is not None
                        and text.endswith(closes, b, e)
                    )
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
