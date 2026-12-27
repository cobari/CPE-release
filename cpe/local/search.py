"""One-box word search over local texts (spec 14.2): no DSL, no slots."""

from __future__ import annotations

import bisect
import csv
import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, overload

from cpe.backend import native
from cpe.cancellation import Checkpoint
from cpe.export.csv_out import (
    _CONTEXT_EDGES,
    ContextEdges,
    TextView,
    _context_bounds,
    _display_escape,
    escape,
    excel_safe,
    is_clean_display,
    render_marked,
    shown,
    text_view,
)
from cpe.export.deferred import DeferredOccurrenceRecord, HitDetail
from cpe.export.run_file import (
    LOCAL_ITKC,
    inputs_section,
    normalization_section,
    settings_section,
)
from cpe.export.safe import (
    check_input_collisions,
    check_outputs,
    check_prefix,
    staged,
)
from cpe.itkc import regex_worker
from cpe.itkc.query import (
    And,
    Leaf,
    Near,
    Node,
    Not,
    Or,
    QueryError,
    Regex,
    Term,
    near_spans_match,
    parse,
    positive_leaves,
)
from cpe.local.txt import InputError, LocalText, read_inputs, text_options
from cpe.match import segment as seg
from cpe.match.engine import (
    Settings,
    check_variants,
    clause_delimiters,
    sentence_delimiters,
)
from cpe.normalize.options import Options, normalize
from cpe.normalize.text import NormalizedText, RunSpanCursor
from cpe.version import cpe_version

SEARCH_VERSION = "cpe-search/1"
SORT_RULE = "input order, then segment start (spec 14.2)"
# Column contract of spec 14.2 "CSV"; differs on purpose from the match CSV.
COLUMNS = (
    "result_id",
    "context_status",
    "match_status",
    "review_status",
    "run_id",
    "source",
    "text_id",
    "query",
    "context_before",
    "segment",
    "context_after",
    "hit_count",
    "offset_start",
    "offset_end",
    "title",
    "link",
    "link_status",
    "grade",
    "evidence",
    "boundary_mode",
    "boundary_start",
    "boundary_end",
    "normalization",
)


@dataclass(frozen=True)
class SearchOutputs:
    csv: Path
    jsonl: Path
    run: Path


@dataclass(frozen=True, slots=True)
class DisplayOccurrence:
    """Compact hit coordinates returned by `search_text(..., display_only=True)`."""

    text_id: str
    norm_start: int
    norm_end: int
    src_start: int
    src_end: int
    boundary_start: str
    boundary_end: str
    hit_src_spans: tuple[tuple[int, int], ...]
    segment_index: int | None = field(default=None, compare=False, repr=False)


def normalize_query(node: Node, options: Options) -> Node:
    """Terms and phrases get the text's per-code-point steps (spec 14.2).

    Regular expressions are applied as written to the normalized text.
    """
    if isinstance(node, Term):
        text = options.literal(node.text)
        if not text:
            raise QueryError(f"term {node.text!r} is empty after normalization")
        return Term(text)
    if isinstance(node, Regex):
        return node
    if isinstance(node, Not):
        return Not(normalize_query(node.child, options))
    if isinstance(node, And | Or):
        return replace(
            node, children=tuple(normalize_query(c, options) for c in node.children)
        )
    left, right = (
        normalize_query(node.left, options),
        normalize_query(node.right, options),
    )
    assert isinstance(left, Term | Regex) and isinstance(right, Term | Regex)
    return Near(left, right, node.dist)


def _segments(
    text: LocalText, normalized: NormalizedText, settings: Settings, mode: str
) -> list[seg.Segment]:
    delimiters = (
        sentence_delimiters(settings, text.full_stop, text.halfwidth_punctuation)
        if mode == "sentence"
        else clause_delimiters(settings, text.punctuation, text.halfwidth_punctuation)
    )
    return seg.split(
        normalized.text, delimiters, text.boundary_start, text.boundary_end
    )


def long_warning(segments: Sequence[seg.Segment], settings: Settings) -> bool:
    lengths = [s.end - s.start for s in segments]
    return (
        bool(lengths) and sum(lengths) / len(lengths) > settings.long_segment_threshold
    )


def _collect_regex_leaves(node: Node) -> list[Regex]:
    found: list[Regex] = []
    seen: set[Regex] = set()
    stack: list[Node] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, Regex):
            if current not in seen:
                seen.add(current)
                found.append(current)
        elif isinstance(current, Not):
            stack.append(current.child)
        elif isinstance(current, Near):
            stack.extend((current.right, current.left))
        elif isinstance(current, (And, Or)):
            stack.extend(reversed(current.children))
    return found


def candidate_term_groups(node: Node) -> tuple[tuple[str, ...], ...]:
    """All required disjunctive literal groups; empty when a regex is present.

    Regex failure is observable even when no literal could match.
    """
    if _collect_regex_leaves(node):
        return ()
    return _required_term_groups(node)


def _dedupe_groups(groups: Sequence[tuple[str, ...]]) -> tuple[tuple[str, ...], ...]:
    if len(groups) <= 1:
        return tuple(groups)
    seen: set[frozenset[str]] = set()
    unique: list[tuple[str, ...]] = []
    unique_sets: list[frozenset[str]] = []
    for group in groups:
        term_set = frozenset(group)
        if term_set in seen:
            continue
        seen.add(term_set)
        unique.append(group)
        unique_sets.append(term_set)
    if len(unique) <= 1:
        return tuple(unique)
    # Drop any group strictly subsumed by another required group: whenever a
    # smaller required group holds, every superset group also holds.
    if len(unique) <= 32:
        return tuple(
            group
            for idx, (group, term_set) in enumerate(
                zip(unique, unique_sets, strict=True)
            )
            if not any(
                other_idx != idx and other_set < term_set
                for other_idx, other_set in enumerate(unique_sets)
            )
        )
    singletons = {group[0] for group in unique if len(group) == 1}
    if not singletons:
        return tuple(unique)
    return tuple(
        group
        for group in unique
        if len(group) == 1 or not any(term in singletons for term in group)
    )


def _required_term_groups(node: Node) -> tuple[tuple[str, ...], ...]:
    """Required literal disjunction groups for every segment where `node` is true.

    Follows `evaluate` in cpe/itkc/query.py: a Term is true only with a span in
    the segment, And only when every child is, Or only when some child is, and
    NEAR only when both leaves have spans. Not and Regex can be true with no
    term present, so they give no bound (`()`). If `evaluate` changes, a segment
    it accepts without satisfying every returned group would silently drop out
    of the search.
    """
    if isinstance(node, Term):
        return ((node.text,),)
    if isinstance(node, Near):
        near_groups = [
            (leaf.text,) for leaf in (node.left, node.right) if isinstance(leaf, Term)
        ]
        return _dedupe_groups(near_groups)
    if isinstance(node, And):
        collected: list[tuple[str, ...]] = []
        for child in node.children:
            collected.extend(_required_term_groups(child))
        return _dedupe_groups(collected)
    if isinstance(node, Or):
        branch_groups = [_required_term_groups(child) for child in node.children]
        if not branch_groups or any(not groups for groups in branch_groups):
            return ()
        branch_sets = [
            {frozenset(group) for group in groups} for groups in branch_groups
        ]
        shared_sets = set.intersection(*branch_sets)
        out: list[tuple[str, ...]] = [
            group for group in branch_groups[0] if frozenset(group) in shared_sets
        ]
        remaining = [
            [group for group in groups if frozenset(group) not in shared_sets]
            for groups in branch_groups
        ]
        if all(remaining):
            # Union one smallest remaining group per branch to keep Or reduction
            # linear instead of expanding the Cartesian product across branches.
            terms: list[str] = []
            for groups in remaining:
                smallest = min(groups, key=len)
                terms.extend(smallest)
            out.append(tuple(dict.fromkeys(terms)))
        return _dedupe_groups(out)
    return ()


def _groups_before_regex(node: Node) -> tuple[tuple[str, ...], ...]:
    """Required literal groups that `node` checks before any regex can run.

    Follows the left-to-right order of `_probe_next_regex_slot`. A literal after
    the first regex must not be returned: skipping a text for lacking it would
    also skip the regex there, and its failure would no longer be reported.
    """
    if not _collect_regex_leaves(node):
        return _required_term_groups(node)
    if isinstance(node, And):
        collected: list[tuple[str, ...]] = []
        for child in node.children:
            collected.extend(_groups_before_regex(child))
            if _collect_regex_leaves(child):
                break
        return _dedupe_groups(collected)
    if isinstance(node, Near) and isinstance(node.left, Term):
        return ((node.left.text,),)
    return ()


@dataclass(frozen=True, slots=True)
class _SlotLeaf:
    slot: int


@dataclass(frozen=True, slots=True)
class _SlotNot:
    child: _SlotNode


@dataclass(frozen=True, slots=True)
class _SlotAnd:
    children: tuple[_SlotNode, ...]


@dataclass(frozen=True, slots=True)
class _SlotOr:
    children: tuple[_SlotNode, ...]


@dataclass(frozen=True, slots=True)
class _SlotNear:
    left: int
    right: int
    dist: int


_SlotNode = _SlotLeaf | _SlotNot | _SlotAnd | _SlotOr | _SlotNear

_PROBE_FALSE = -1
_PROBE_TRUE = -2


@dataclass(frozen=True, slots=True)
class CompiledQuery:
    """Reusable slot-indexed query plan and literal prefilter groups."""

    compiled: _SlotNode
    slot_leaves: tuple[Leaf, ...]
    slot_terms: tuple[str | None, ...]
    positive_slots: tuple[int, ...]
    has_regex: bool
    single_positive_term: bool
    required_groups: tuple[tuple[str, ...], ...]


def compile_query(tree: Node) -> CompiledQuery:
    """Compile a parsed query once for reuse across every candidate text."""
    compiled_node, slot_leaves, slot_terms, positive_slots, has_regex = _compile_query(
        tree
    )
    single_positive_term = (
        len(positive_slots) == 1 and slot_terms[positive_slots[0]] is not None
    )
    required_groups = _groups_before_regex(tree)
    return CompiledQuery(
        compiled_node,
        tuple(slot_leaves),
        tuple(slot_terms),
        tuple(positive_slots),
        has_regex,
        single_positive_term,
        required_groups,
    )


def _compile_query(
    tree: Node,
) -> tuple[_SlotNode, list[Leaf], list[str | None], tuple[int, ...], bool]:
    """Assign each unique leaf in `tree` an integer slot index once per search."""
    leaf_to_slot: dict[Leaf, int] = {}
    slot_leaves: list[Leaf] = []
    slot_terms: list[str | None] = []
    has_regex = False

    def register(leaf: Leaf) -> int:
        nonlocal has_regex
        slot = leaf_to_slot.get(leaf)
        if slot is None:
            slot = len(slot_leaves)
            leaf_to_slot[leaf] = slot
            slot_leaves.append(leaf)
            if isinstance(leaf, Term):
                slot_terms.append(leaf.text)
            else:
                slot_terms.append(None)
                has_regex = True
        return slot

    def compile_node(node: Node) -> _SlotNode:
        if isinstance(node, Term | Regex):
            return _SlotLeaf(register(node))
        if isinstance(node, Not):
            return _SlotNot(compile_node(node.child))
        if isinstance(node, And):
            return _SlotAnd(tuple(compile_node(child) for child in node.children))
        if isinstance(node, Or):
            return _SlotOr(tuple(compile_node(child) for child in node.children))
        return _SlotNear(register(node.left), register(node.right), node.dist)

    compiled = compile_node(tree)
    positive_slots = tuple(
        dict.fromkeys(leaf_to_slot[leaf] for leaf in positive_leaves(tree))
    )
    return compiled, slot_leaves, slot_terms, positive_slots, has_regex


@dataclass(frozen=True, slots=True)
class _NoteBarriers:
    positions: Sequence[int]
    checkpoint: Checkpoint

    def __call__(self, start: int, end: int) -> bool:
        index = bisect.bisect_right(self.positions, start)
        return index >= len(self.positions) or self.positions[index] >= end


def _doc_allowed_fn(
    barriers: Sequence[int], checkpoint: Checkpoint = None
) -> _NoteBarriers | None:
    return _NoteBarriers(barriers, checkpoint) if barriers else None


def _near_in_segment(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
    dist: int,
    allowed: Callable[[int, int], bool] | None,
) -> bool:
    """Compare ordered, individually allowed leaf hits in document coordinates."""
    if not isinstance(allowed, _NoteBarriers):
        return near_spans_match(left, right, dist, allowed)
    barriers = allowed.positions
    checkpoint = allowed.checkpoint
    i = j = steps = 0
    while i < len(left) and j < len(right):
        if checkpoint and steps % 1024 == 0:
            checkpoint()
        steps += 1
        if left[i][0] > right[j][0]:
            left, right = right, left
            i, j = j, i
        start, end = left[i]
        later = right[j][0]
        if later - end > dist:
            i += 1
            continue
        # Neither leaf crosses a barrier (spec 14.2). Both starts must lie
        # on the same side of the last barrier at or before the later start.
        boundary = bisect.bisect_right(barriers, later)
        if not boundary or barriers[boundary - 1] <= start:
            return True
        # No earlier hit before that barrier can pair with any remaining hit.
        i = bisect.bisect_left(left, (barriers[boundary - 1], 0), i + 1)
    return False


def _allowed_for_segment(
    barriers: Sequence[int],
    doc_allowed: _NoteBarriers | None,
    seg_start: int,
    seg_end: int,
) -> _NoteBarriers | None:
    """Return `doc_allowed` only if a barrier falls strictly inside the segment."""
    if doc_allowed is None:
        return None
    index = bisect.bisect_right(barriers, seg_start)
    if index < len(barriers) and barriers[index] < seg_end:
        return doc_allowed
    return None


def _term_spans_in_segment(
    doc_text: str,
    term: str,
    seg_start: int,
    seg_end: int,
    allowed: Callable[[int, int], bool] | None,
) -> list[tuple[int, int]]:
    """Find occurrences of `term` in `[seg_start, seg_end)` using document coords."""
    found: list[tuple[int, int]] = []
    term_len = len(term)
    pos = doc_text.find(term, seg_start, seg_end)
    if allowed is None or term_len <= 1:
        while pos != -1:
            found.append((pos, pos + term_len))
            pos = doc_text.find(term, pos + 1, seg_end)
    else:
        while pos != -1:
            end = pos + term_len
            if allowed(pos, end):
                found.append((pos, end))
            pos = doc_text.find(term, pos + 1, seg_end)
    return found


_SegmentHits = tuple[int, seg.Segment, list[tuple[int, int]]]
_SAMPLE_CHARS = 1024
_BATCH_CHARS = 32768
_BATCH_SEGMENTS = 512


def _native_literals(
    tree: Node, text: str, segment_count: int
) -> tuple[str, tuple[str, int] | None] | None:
    # Sparse lookups skip almost all segments with str.find. Encoding even
    # one full batch can cost more than those jumps across the whole text.
    if len(text) < 4096:
        return None
    if isinstance(tree, Term):
        minimum = 16 if segment_count * 64 >= len(text) else 64
        if (
            0 < len(tree.text) <= 64
            and text.count(tree.text, 0, _SAMPLE_CHARS) >= minimum
        ):
            return tree.text, None
        return None
    if not (
        isinstance(tree, Near)
        and isinstance(tree.left, Term)
        and isinstance(tree.right, Term)
        and tree.dist >= 0
    ):
        return None
    left, right = tree.left.text, tree.right.text
    if not (0 < len(left) <= 64 and 0 < len(right) <= 64):
        return None
    counts = (text.count(left, 0, _SAMPLE_CHARS), text.count(right, 0, _SAMPLE_CHARS))
    # Leapfrog jumps help rare conjuncts among many short segments. A single
    # long segment can instead hold two dense runs separated by a note.
    if min(counts) < 4 and (
        segment_count * _SAMPLE_CHARS > len(text) or max(counts) < 16
    ):
        return None
    # NEAR accepts up to 1,000 decimal digits. A distance beyond the whole
    # text cannot change the result and may exceed a native integer.
    return left, (right, min(len(text), tree.dist))


def _native_segments(
    doc_text: str,
    term: str,
    near: tuple[str, int] | None,
    segments: Sequence[seg.Segment],
    barriers: Sequence[int],
    checkpoint: Checkpoint,
    *,
    include_hits: bool,
) -> Iterator[_SegmentHits]:
    """Batch normalized coordinates without caching another copy of the corpus."""
    assert native is not None
    literal = term.encode("utf-32-le", "surrogatepass")
    partner = None
    if near is not None:
        if term not in doc_text or near[0] not in doc_text:
            return
        partner = (near[0].encode("utf-32-le", "surrogatepass"), near[1])
    first = 0
    while first < len(segments):
        if checkpoint:
            checkpoint()
        start = segments[first].start
        stop = min(first + _BATCH_SEGMENTS, len(segments))
        if segments[stop - 1].end > start + _BATCH_CHARS:
            # A long segment stays whole. Rust checks cancellation inside it.
            stop = bisect.bisect_right(
                segments, start + _BATCH_CHARS, first + 1, stop, key=lambda s: s.end
            )
        end = segments[stop - 1].end
        bounds = [(s.start, s.end) for s in segments[first:stop]]
        internal = barriers[
            bisect.bisect_right(barriers, start) : bisect.bisect_left(barriers, end)
        ]
        encoded = doc_text[start:end].encode("utf-32-le", "surrogatepass")
        for index, hits in native.literal_segments(
            encoded,
            bounds,
            internal,
            literal,
            partner,
            checkpoint,
            include_hits=include_hits,
        ):
            if checkpoint:
                checkpoint()
            yield first + index, segments[first + index], hits
        first = stop


def _term_segments(
    doc_text: str,
    term: str,
    segments: Sequence[seg.Segment],
    segment_starts: Sequence[int] | None,
    barriers: Sequence[int],
    doc_allowed: _NoteBarriers | None,
    checkpoint: Checkpoint,
    *,
    include_hits: bool,
) -> Iterator[_SegmentHits]:
    needs_barrier = doc_allowed is not None and len(term) > 1
    for index in seg.containing(
        doc_text, (term,), segments, checkpoint, starts=segment_starts
    ):
        if checkpoint:
            checkpoint()
        segment = segments[index]
        allowed = (
            _allowed_for_segment(barriers, doc_allowed, segment.start, segment.end)
            if needs_barrier
            else None
        )
        if not include_hits:
            # containing() already located a full occurrence. Only an
            # internal barrier can invalidate all of them (spec 14.2).
            if allowed is None or _literal_present(
                doc_text, segment.start, segment.end, allowed, checkpoint, term
            ):
                yield index, segment, []
            continue
        found = _term_spans_in_segment(
            doc_text, term, segment.start, segment.end, allowed
        )
        if found:
            yield index, segment, found


def _literal_present(
    text: str,
    start: int,
    end: int,
    allowed: _NoteBarriers | None,
    checkpoint: Checkpoint,
    left: str,
    right: str | None = None,
    distance: int = 0,
) -> bool:
    """Find one term or pair wholly inside a barrier-free interval (spec 14.2)."""
    barriers = allowed.positions if allowed else ()
    boundary = bisect.bisect_right(barriers, start)
    steps = 0
    while start < end:
        if checkpoint and steps % 1024 == 0:
            checkpoint()
        steps += 1
        stop = min(end, barriers[boundary]) if boundary < len(barriers) else end
        a = text.find(left, start, stop)
        if a >= 0:
            if right is None:
                return True
            b = text.find(right, start, stop)
            while a >= 0 and b >= 0:
                if checkpoint and steps % 1024 == 0:
                    checkpoint()
                steps += 1
                # Skip every earlier start too far away to reach even the
                # nearest partner. Overlapping terms and equal starts qualify.
                if b - a - len(left) > distance:
                    a = text.find(left, b - distance - len(left), stop)
                elif a - b - len(right) > distance:
                    b = text.find(right, a - distance - len(right), stop)
                else:
                    return True
        start = stop
        boundary += 1
    return False


class _SegmentState:
    """Reusable per-segment slot cache; avoids closure and dict churn per segment."""

    __slots__ = (
        "doc_text",
        "slot_leaves",
        "slot_terms",
        "_empty_slots",
        "slots",
        "seg_start",
        "seg_end",
        "allowed",
        "body",
        "include_hits",
        "checkpoint",
    )

    def __init__(
        self,
        doc_text: str,
        slot_leaves: Sequence[Leaf],
        slot_terms: Sequence[str | None],
        n_slots: int,
        include_hits: bool,
        checkpoint: Checkpoint,
    ) -> None:
        self.doc_text = doc_text
        self.slot_leaves = slot_leaves
        self.slot_terms = slot_terms
        self._empty_slots: list[list[tuple[int, int]] | None] = [None] * n_slots
        self.slots: list[list[tuple[int, int]] | None] = [None] * n_slots
        self.seg_start = 0
        self.seg_end = 0
        self.allowed: _NoteBarriers | None = None
        self.body: str | None = None
        self.include_hits = include_hits
        self.checkpoint = checkpoint

    def reset(
        self,
        seg_start: int,
        seg_end: int,
        allowed: _NoteBarriers | None,
    ) -> None:
        self.seg_start = seg_start
        self.seg_end = seg_end
        self.allowed = allowed
        self.body = None
        self.slots[:] = self._empty_slots

    def load_slots(
        self,
        seg_start: int,
        seg_end: int,
        allowed: _NoteBarriers | None,
        seg_slots: list[list[tuple[int, int]] | None] | None,
    ) -> None:
        self.seg_start = seg_start
        self.seg_end = seg_end
        self.allowed = allowed
        self.body = None
        if seg_slots is None:
            self.slots[:] = self._empty_slots
        else:
            self.slots = seg_slots

    def spans(self, slot: int) -> list[tuple[int, int]]:
        cached = self.slots[slot]
        if cached is not None:
            return cached
        term = self.slot_terms[slot]
        if term is not None:
            found = _term_spans_in_segment(
                self.doc_text, term, self.seg_start, self.seg_end, self.allowed
            )
        else:
            body = self.body
            if body is None:
                body = self.doc_text[self.seg_start : self.seg_end]
                self.body = body
            leaf = self.slot_leaves[slot]
            assert isinstance(leaf, Regex)
            try:
                raw = regex_worker.spans(leaf.pattern, body)
            except regex_worker.WorkerStartError:
                raise
            except (OSError, EOFError, TimeoutError, ValueError) as error:
                raise QueryError(str(error)) from None
            seg_start = self.seg_start
            allowed = self.allowed
            if allowed is None:
                found = [(seg_start + s, seg_start + e) for s, e in raw]
            else:
                found = [
                    (ds, de)
                    for s, e in raw
                    if allowed(ds := seg_start + s, de := seg_start + e)
                ]
        self.slots[slot] = found
        return found

    def literal_present(
        self, term: str, partner: str | None = None, distance: int = 0
    ) -> bool:
        return _literal_present(
            self.doc_text,
            self.seg_start,
            self.seg_end,
            self.allowed,
            self.checkpoint,
            term,
            partner,
            distance,
        )

    def term_near_regex(self, term: str, regex_slot: int, distance: int) -> bool:
        # The guarded worker still evaluates the regex. Only look for a
        # literal in the allowed neighborhood of each nonempty regex hit.
        barriers = self.allowed.positions if self.allowed else ()
        reach = len(term) + distance
        unchecked = self.seg_start
        for i, (a, b) in enumerate(self.spans(regex_slot)):
            if self.checkpoint and i % 1024 == 0:
                self.checkpoint()
            lo, hi = max(unchecked, a - reach), min(self.seg_end, b + reach)
            if barriers:
                boundary = bisect.bisect_right(barriers, a)
                if boundary:
                    lo = max(lo, barriers[boundary - 1])
                if boundary < len(barriers):
                    hi = min(hi, barriers[boundary])
            if self.doc_text.find(term, lo, hi) >= 0:
                return True
            # The worker's spans are ordered. Keep overlapping windows from
            # repeatedly searching the same failed starts at a wide distance.
            unchecked = max(unchecked, hi - len(term) + 1)
        return False


def _probe_next_regex_slot(node: _SlotNode, state: _SegmentState, batch: bool) -> int:
    """Return a Boolean sentinel or the next required regex slot in evaluation order."""
    if isinstance(node, _SlotLeaf):
        term = state.slot_terms[node.slot]
        if term is not None and not state.include_hits:
            matched = state.literal_present(term)
        else:
            if batch and term is None and state.slots[node.slot] is None:
                return node.slot
            matched = bool(state.spans(node.slot))
        return _PROBE_TRUE if matched else _PROBE_FALSE
    if isinstance(node, _SlotNot):
        res = _probe_next_regex_slot(node.child, state, batch)
        if res >= 0:
            return res
        return _PROBE_FALSE if res == _PROBE_TRUE else _PROBE_TRUE
    if isinstance(node, _SlotAnd):
        for child in node.children:
            res = _probe_next_regex_slot(child, state, batch)
            if res != _PROBE_TRUE:
                return res
        return _PROBE_TRUE
    if isinstance(node, _SlotOr):
        for child in node.children:
            res = _probe_next_regex_slot(child, state, batch)
            if res != _PROBE_FALSE:
                return res
        return _PROBE_FALSE

    left, right = state.slot_terms[node.left], state.slot_terms[node.right]
    if not state.include_hits and left is not None and right is not None:
        matched = state.literal_present(left, right, node.dist)
        return _PROBE_TRUE if matched else _PROBE_FALSE
    if batch and left is None and state.slots[node.left] is None:
        return node.left
    if not state.include_hits and left is not None:
        # Do not start the right regex worker when its left operand failed.
        if not state.literal_present(left):
            return _PROBE_FALSE
    elif not state.spans(node.left):
        return _PROBE_FALSE
    if batch and right is None and state.slots[node.right] is None:
        return node.right
    if not state.include_hits and left is not None:
        matched = state.term_near_regex(left, node.right, node.dist)
    elif not state.include_hits and right is not None:
        matched = state.term_near_regex(right, node.left, node.dist)
    else:
        matched = _near_in_segment(
            state.spans(node.left), state.spans(node.right), node.dist, state.allowed
        )
    return _PROBE_TRUE if matched else _PROBE_FALSE


PrecomputedRegex = tuple[
    list[bool | None], dict[int, list[list[tuple[int, int]] | None]]
]


def _batch_slot_across_docs(
    slot: int,
    leaf: Regex,
    pairs: Sequence[tuple[int, int]],
    doc_texts: Sequence[str],
    segments_list: Sequence[Sequence[seg.Segment]],
    barriers_list: Sequence[Sequence[int]],
    doc_allowed_list: Sequence[_NoteBarriers | None],
    caches_list: Sequence[dict[int, list[list[tuple[int, int]] | None]]],
    n_slots: int,
    checkpoint: Checkpoint,
) -> None:
    bodies = [
        doc_texts[doc_idx][
            segments_list[doc_idx][seg_idx].start : segments_list[doc_idx][seg_idx].end
        ]
        for doc_idx, seg_idx in pairs
    ]
    try:
        batch = regex_worker.spans_batch(leaf.pattern, bodies, checkpoint=checkpoint)
    except (InterruptedError, regex_worker.WorkerStartError):
        raise
    except (OSError, EOFError, TimeoutError, ValueError, RuntimeError) as error:
        raise QueryError(str(error)) from None
    for (doc_idx, seg_idx), raw in zip(pairs, batch, strict=True):
        seg_item = segments_list[doc_idx][seg_idx]
        seg_start = seg_item.start
        seg_allowed = _allowed_for_segment(
            barriers_list[doc_idx], doc_allowed_list[doc_idx], seg_start, seg_item.end
        )
        caches = caches_list[doc_idx]
        seg_slots = caches.get(seg_idx)
        if seg_slots is None:
            seg_slots = [None] * n_slots
            caches[seg_idx] = seg_slots
        if seg_allowed is None:
            seg_slots[slot] = [(seg_start + s, seg_start + e) for s, e in raw]
        else:
            seg_slots[slot] = [
                (ds, de)
                for s, e in raw
                if seg_allowed(ds := seg_start + s, de := seg_start + e)
            ]


def _candidate_segments(
    doc_text: str,
    required_groups: Sequence[Sequence[str]],
    segments: Sequence[seg.Segment],
    segment_starts: Sequence[int] | None,
    checkpoint: Checkpoint,
) -> Iterable[int]:
    """Indices, ascending, of the segments that can still match the query.

    A segment left out fails a literal that is checked before any regex runs
    (`_groups_before_regex`), so leaving it out can hide neither a match nor a
    regex failure or timeout.
    """
    if not required_groups:
        return range(len(segments))
    return seg.containing_all(
        doc_text, required_groups, segments, checkpoint, starts=segment_starts
    )


def precompute_regex_window(
    compiled: CompiledQuery,
    items: Sequence[tuple[NormalizedText, Sequence[seg.Segment]]],
    checkpoint: Checkpoint = None,
    *,
    include_hits: bool,
) -> list[PrecomputedRegex]:
    """Run demand-driven regex batch waves across a bounded window of texts."""
    compiled_node = compiled.compiled
    slot_leaves = compiled.slot_leaves
    slot_terms = compiled.slot_terms
    positive_slots = compiled.positive_slots
    n_slots = len(slot_leaves)

    doc_texts: list[str] = []
    segments_list: list[Sequence[seg.Segment]] = []
    barriers_list: list[Sequence[int]] = []
    doc_allowed_list: list[_NoteBarriers | None] = []
    states: list[_SegmentState] = []
    outcomes_list: list[list[bool | None]] = []
    caches_list: list[dict[int, list[list[tuple[int, int]] | None]]] = []
    active: list[tuple[int, int]] = []

    for doc_idx, (normalized, segments) in enumerate(items):
        barriers = normalized.sorted_barriers
        doc_text = normalized.text
        doc_texts.append(doc_text)
        segments_list.append(segments)
        barriers_list.append(barriers)
        doc_allowed_list.append(_doc_allowed_fn(barriers, checkpoint))
        states.append(
            _SegmentState(
                doc_text, slot_leaves, slot_terms, n_slots, include_hits, checkpoint
            )
        )
        outcomes_list.append([False] * len(segments))
        caches_list.append({})
        active.extend(
            (doc_idx, seg_idx)
            for seg_idx in _candidate_segments(
                doc_text, compiled.required_groups, segments, None, checkpoint
            )
        )

    while active:
        pending: dict[int, list[tuple[int, int]]] = {}
        for doc_idx, seg_idx in active:
            if checkpoint:
                checkpoint()
            segment = segments_list[doc_idx][seg_idx]
            seg_start = segment.start
            seg_end = segment.end
            seg_allowed = _allowed_for_segment(
                barriers_list[doc_idx], doc_allowed_list[doc_idx], seg_start, seg_end
            )
            caches = caches_list[doc_idx]
            seg_slots = caches.get(seg_idx)
            if seg_slots is None:
                seg_slots = [None] * n_slots
                caches[seg_idx] = seg_slots
            state = states[doc_idx]
            state.load_slots(seg_start, seg_end, seg_allowed, seg_slots)
            probed = _probe_next_regex_slot(compiled_node, state, True)
            if probed >= 0:
                pending.setdefault(probed, []).append((doc_idx, seg_idx))
            else:
                matched = probed == _PROBE_TRUE
                outcomes_list[doc_idx][seg_idx] = matched
                if not matched:
                    caches.pop(seg_idx, None)
        if not pending:
            break
        for slot, pairs in pending.items():
            leaf = slot_leaves[slot]
            assert isinstance(leaf, Regex)
            _batch_slot_across_docs(
                slot,
                leaf,
                pairs,
                doc_texts,
                segments_list,
                barriers_list,
                doc_allowed_list,
                caches_list,
                n_slots,
                checkpoint,
            )
        active = sorted(pair for pairs in pending.values() for pair in pairs)

    for slot in positive_slots:
        if slot_terms[slot] is None:
            leaf = slot_leaves[slot]
            assert isinstance(leaf, Regex)
            missing = [
                (doc_idx, seg_idx)
                for doc_idx, outcomes in enumerate(outcomes_list)
                for seg_idx, matched in enumerate(outcomes)
                if matched
                and (
                    (seg_cache := caches_list[doc_idx].get(seg_idx)) is None
                    or seg_cache[slot] is None
                )
            ]
            if missing:
                _batch_slot_across_docs(
                    slot,
                    leaf,
                    missing,
                    doc_texts,
                    segments_list,
                    barriers_list,
                    doc_allowed_list,
                    caches_list,
                    n_slots,
                    checkpoint,
                )

    return list(zip(outcomes_list, caches_list, strict=True))


def _identity_pos(pos: int) -> int:
    return pos


def _source_mappers(
    normalized: NormalizedText,
) -> tuple[bool, Callable[[int], int], Callable[[int], int]]:
    """Hoist `src_start`/`src_end` dispatch once per `search_text` call."""
    if normalized._identity_spans:
        return True, _identity_pos, _identity_pos
    text_len = len(normalized.text)
    runs = normalized._run_spans
    if runs is not None:
        norm_starts = runs._norm_starts
        src_starts = runs._src_starts
        if len(norm_starts) == 1:
            offset = src_starts[0]
            if offset == 0:
                return True, _identity_pos, _identity_pos

            def shift(pos: int, _offset: int = offset) -> int:
                return pos + _offset

            return False, shift, shift
        cursor = RunSpanCursor(runs)
        return False, cursor.src_start, cursor.src_end
    starts = normalized._unit_starts
    if starts is not None:
        end_fallback = starts[-1] + 1 if starts else 0
        start_fallback = starts[0] if starts else 0

        def unit_src_start(pos: int) -> int:
            return starts[pos] if pos < text_len else end_fallback

        def unit_src_end(pos: int) -> int:
            return starts[pos - 1] + 1 if pos > 0 else start_fallback

        return False, unit_src_start, unit_src_end
    spans = normalized.spans
    end_fallback = spans[-1][1] if spans else 0
    start_fallback = spans[0][0] if spans else 0

    def general_src_start(pos: int) -> int:
        return spans[pos][0] if pos < text_len else end_fallback

    def general_src_end(pos: int) -> int:
        return spans[pos - 1][1] if pos > 0 else start_fallback

    return False, general_src_start, general_src_end


def _full_record(
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    mode: str,
    segment: seg.Segment,
    warned: bool,
    found: Sequence[tuple[int, int]],
    *,
    cursor: RunSpanCursor | None = None,
) -> dict[str, Any]:
    # Spec 3.5 applies to the grading of word-search records as well.
    graded = seg.effective(segment) if warned else segment
    src = (
        cursor.src_span(segment.start, segment.end)
        if cursor is not None
        else normalized.src_span(segment.start, segment.end)
    )
    return {
        "schema": "cpe.occurrence/1",
        "result_id": "",
        "kind": "occurrence",
        "query": query,
        "source": "local",
        "text_id": text.text_id,
        "mode": mode,
        "segment": {
            "norm": [segment.start, segment.end],
            "src": [src.start, src.end],
            "src_deleted": [list(span) for span in src.deleted],
            "boundary_start": segment.boundary_start,
            "boundary_end": segment.boundary_end,
        },
        "evidence": seg.evidence(graded, text.range),
        "context_status": seg.context_status(graded),
        "grade": "record_candidate",
        "editorial_boundaries": "editorial"
        in (segment.boundary_start, segment.boundary_end),
        "long_segment_warning": warned,
        "hits": [_hit(normalized, start, end, cursor=cursor) for start, end in found],
        "review_status": "unreviewed",
    }


class _RemovalCursor:
    """Monotonic start-only scan over a sorted removal index (overlap-safe)."""

    __slots__ = ("_positions", "_items", "_n", "_ptr")

    def __init__(
        self, positions: Sequence[int], items: tuple[tuple[int, int, int], ...]
    ) -> None:
        self._positions = positions
        self._items = items
        self._n = len(positions)
        self._ptr = 0

    def between(self, start: int, end: int) -> tuple[tuple[int, int, int], ...]:
        if end - start <= 1:
            return ()
        positions = self._positions
        n = self._n
        ptr = self._ptr
        if ptr > 0 and positions[ptr - 1] > start:
            ptr = bisect.bisect_right(positions, start)
        else:
            while ptr < n and positions[ptr] <= start:
                ptr += 1
        self._ptr = ptr
        end_ptr = ptr
        while end_ptr < n and positions[end_ptr] < end:
            end_ptr += 1
        if end_ptr == ptr:
            return ()
        return self._items[ptr:end_ptr]


def _deferred_record(
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    mode: str,
    segment: seg.Segment,
    warned: bool,
    found: Sequence[tuple[int, int]],
    *,
    shared_term: str | None = None,
    fast_identity: bool = False,
    cursor: RunSpanCursor | None = None,
    result_id: str = "",
    segment_index: int | None = None,
    doc_text: str | None = None,
    has_notes: bool | None = None,
    has_annos: bool | None = None,
    all_exact: bool | None = None,
    grade_cache: dict[tuple[str, str], tuple[str, str, bool]] | None = None,
    note_cursor: _RemovalCursor | None = None,
    anno_cursor: _RemovalCursor | None = None,
) -> DeferredOccurrenceRecord:
    boundary_key = (segment.boundary_start, segment.boundary_end)
    if grade_cache is not None:
        cached = grade_cache.get(boundary_key)
        if cached is not None:
            evidence, context_status, editorial = cached
        else:
            graded = seg.effective(segment) if warned else segment
            evidence = seg.evidence(graded, text.range)
            context_status = seg.context_status(graded)
            editorial = "editorial" in boundary_key
            grade_cache[boundary_key] = (evidence, context_status, editorial)
    else:
        graded = seg.effective(segment) if warned else segment
        evidence = seg.evidence(graded, text.range)
        context_status = seg.context_status(graded)
        editorial = "editorial" in boundary_key
    if doc_text is None:
        doc_text = normalized.text
    if fast_identity:
        found_tuple = tuple(found)
        if not found_tuple:
            return DeferredOccurrenceRecord(
                query=query,
                text_id=text.text_id,
                mode=mode,
                norm_start=segment.start,
                norm_end=segment.end,
                src_start=segment.start,
                src_end=segment.end,
                src_deleted=(),
                boundary_start=segment.boundary_start,
                boundary_end=segment.boundary_end,
                evidence=evidence,
                context_status=context_status,
                editorial_boundaries=editorial,
                long_segment_warning=warned,
                hit_src_spans=(),
                hits_norm=(),
                hit_text=None,
                result_id=result_id,
                segment_index=segment_index,
                hit_texts=None,
            )
        hit_texts = (
            None
            if shared_term is not None
            else tuple(doc_text[start:end] for start, end in found_tuple)
        )
        return DeferredOccurrenceRecord(
            query=query,
            text_id=text.text_id,
            mode=mode,
            norm_start=segment.start,
            norm_end=segment.end,
            src_start=segment.start,
            src_end=segment.end,
            src_deleted=(),
            boundary_start=segment.boundary_start,
            boundary_end=segment.boundary_end,
            evidence=evidence,
            context_status=context_status,
            editorial_boundaries=editorial,
            long_segment_warning=warned,
            hit_src_spans=found_tuple,
            hits_norm=found_tuple,
            hit_text=shared_term,
            result_id=result_id,
            segment_index=segment_index,
            hit_texts=hit_texts,
        )
    if cursor is not None:
        seg_src_start, seg_src_end, seg_deleted = cursor.src_span_tuple(
            segment.start, segment.end
        )
        run_offset = cursor.single_run_offset(segment.start, segment.end)
    else:
        src = normalized.src_span(segment.start, segment.end)
        seg_src_start, seg_src_end, seg_deleted = src.start, src.end, src.deleted
        run_offset = None
    if not found:
        return DeferredOccurrenceRecord(
            query=query,
            text_id=text.text_id,
            mode=mode,
            norm_start=segment.start,
            norm_end=segment.end,
            src_start=seg_src_start,
            src_end=seg_src_end,
            src_deleted=seg_deleted,
            boundary_start=segment.boundary_start,
            boundary_end=segment.boundary_end,
            evidence=evidence,
            context_status=context_status,
            editorial_boundaries=editorial,
            long_segment_warning=warned,
            hit_src_spans=(),
            hits_norm=(),
            hit_text=None,
            result_id=result_id,
            segment_index=segment_index,
            hit_texts=None,
        )
    if has_notes is None:
        has_notes = bool(normalized.notes)
    if has_annos is None:
        has_annos = bool(normalized.annotations)
    if all_exact is None:
        all_exact = normalized.all_boundaries_exact
    hit_src_list: list[tuple[int, int]] = []
    hits_detail: list[HitDetail] = []
    all_compact = all_exact
    for start, end in found:
        if run_offset is not None and 0 <= start < end <= len(doc_text):
            h_start = start + run_offset
            h_end = end + run_offset
            h_deleted: tuple[tuple[int, int], ...] = ()
        elif cursor is not None:
            h_start, h_end, h_deleted = cursor.src_span_tuple(start, end)
        else:
            h_src = normalized.src_span(start, end)
            h_start, h_end, h_deleted = h_src.start, h_src.end, h_src.deleted
        hit_src_list.append((h_start, h_end))
        ex_s = True if all_exact else normalized.is_exact(start)
        ex_e = True if all_exact else normalized.is_exact(end)
        if not has_notes or end - start <= 1:
            notes: tuple[tuple[int, int, int], ...] = ()
        elif note_cursor is not None:
            notes = note_cursor.between(start, end)
        else:
            notes = normalized.removals_between("notes", start, end)
        if not has_annos or end - start <= 1:
            annos: tuple[tuple[int, int, int], ...] = ()
        elif anno_cursor is not None:
            annos = anno_cursor.between(start, end)
        else:
            annos = normalized.removals_between("annotations", start, end)
        if all_compact and (not ex_s or not ex_e or h_deleted or notes or annos):
            all_compact = False
        hits_detail.append(
            (
                shared_term if shared_term is not None else doc_text[start:end],
                start,
                end,
                h_start,
                h_end,
                ex_s,
                ex_e,
                h_deleted,
                notes,
                annos,
            )
        )
    hit_src_tuple = tuple(hit_src_list)
    if all_compact:
        hits_norm_tuple = tuple(found)
        hit_texts = (
            None
            if shared_term is not None
            else tuple(detail[0] for detail in hits_detail)
        )
        return DeferredOccurrenceRecord(
            query=query,
            text_id=text.text_id,
            mode=mode,
            norm_start=segment.start,
            norm_end=segment.end,
            src_start=seg_src_start,
            src_end=seg_src_end,
            src_deleted=seg_deleted,
            boundary_start=segment.boundary_start,
            boundary_end=segment.boundary_end,
            evidence=evidence,
            context_status=context_status,
            editorial_boundaries=editorial,
            long_segment_warning=warned,
            hit_src_spans=hit_src_tuple,
            hits_norm=hits_norm_tuple,
            hit_text=shared_term,
            result_id=result_id,
            segment_index=segment_index,
            hit_texts=hit_texts,
        )
    return DeferredOccurrenceRecord(
        query=query,
        text_id=text.text_id,
        mode=mode,
        norm_start=segment.start,
        norm_end=segment.end,
        src_start=seg_src_start,
        src_end=seg_src_end,
        src_deleted=seg_deleted,
        boundary_start=segment.boundary_start,
        boundary_end=segment.boundary_end,
        evidence=evidence,
        context_status=context_status,
        editorial_boundaries=editorial,
        long_segment_warning=warned,
        hit_src_spans=hit_src_tuple,
        hits_detail=tuple(hits_detail),
        result_id=result_id,
        segment_index=segment_index,
    )


@overload
def search_text(
    tree: Node,
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    settings: Settings,
    mode: str = "sentence",
    checkpoint: Checkpoint = None,
    segments: Sequence[seg.Segment] | None = None,
    *,
    segment_starts: Sequence[int] | None = None,
    warn_long: bool | None = None,
    display_only: Literal[False] = False,
    defer_records: Literal[False] = False,
    result_id_start: int | None = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> list[dict[str, Any]]: ...


@overload
def search_text(
    tree: Node,
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    settings: Settings,
    mode: str = "sentence",
    checkpoint: Checkpoint = None,
    segments: Sequence[seg.Segment] | None = None,
    *,
    segment_starts: Sequence[int] | None = None,
    warn_long: bool | None = None,
    display_only: Literal[True],
    defer_records: bool = False,
    result_id_start: int | None = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> list[DisplayOccurrence]: ...


@overload
def search_text(
    tree: Node,
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    settings: Settings,
    mode: str = "sentence",
    checkpoint: Checkpoint = None,
    segments: Sequence[seg.Segment] | None = None,
    *,
    segment_starts: Sequence[int] | None = None,
    warn_long: bool | None = None,
    display_only: Literal[False] = False,
    defer_records: Literal[True],
    result_id_start: int | None = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> list[DeferredOccurrenceRecord]: ...


@overload
def search_text(
    tree: Node,
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    settings: Settings,
    mode: str = "sentence",
    checkpoint: Checkpoint = None,
    segments: Sequence[seg.Segment] | None = None,
    *,
    segment_starts: Sequence[int] | None = None,
    warn_long: bool | None = None,
    display_only: bool,
    defer_records: bool = False,
    result_id_start: int | None = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> (
    list[dict[str, Any]] | list[DisplayOccurrence] | list[DeferredOccurrenceRecord]
): ...


def search_text(
    tree: Node,
    query: str,
    text: LocalText,
    normalized: NormalizedText,
    settings: Settings,
    mode: str = "sentence",
    checkpoint: Checkpoint = None,
    segments: Sequence[seg.Segment] | None = None,
    *,
    segment_starts: Sequence[int] | None = None,
    warn_long: bool | None = None,
    display_only: bool = False,
    defer_records: bool = False,
    result_id_start: int | None = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> list[dict[str, Any]] | list[DisplayOccurrence] | list[DeferredOccurrenceRecord]:
    """One record per segment of `text` that satisfies the query (spec 14.2).

    `segments`, when given, must be `_segments(text, normalized, settings, mode)`;
    a caller that already split the text passes it to avoid splitting twice.
    `segment_starts`, when given alongside `segments`, must be the parallel
    sequence of `segment.start` offsets so segment skipping bisects integers
    directly. `warn_long`, when given, is the caller's already-computed
    `long_warning(segments, settings)` result, so the segments are not rescanned.
    """
    if segments is None:
        segments = _segments(text, normalized, settings, mode)
        segment_starts = None
    warned = (
        False
        if display_only
        else (long_warning(segments, settings) if warn_long is None else warn_long)
    )
    text_id = text.text_id
    term = tree.text if isinstance(tree, Term) else None
    term_matches = _segment_hits(
        tree,
        normalized,
        segments,
        segment_starts,
        checkpoint,
        include_hits=True,
        compiled=compiled,
        precomputed_regex=precomputed_regex,
    )
    is_sentence = mode == "sentence"
    if display_only:
        identity_spans, to_src_start, to_src_end = _source_mappers(normalized)
        display_records: list[DisplayOccurrence] = []
        for seg_index, segment, found in term_matches:
            seg_start = segment.start
            seg_end = segment.end
            rec_seg_index = seg_index if is_sentence else None
            if identity_spans:
                display_records.append(
                    DisplayOccurrence(
                        text_id,
                        seg_start,
                        seg_end,
                        seg_start,
                        seg_end,
                        segment.boundary_start,
                        segment.boundary_end,
                        tuple(found),
                        rec_seg_index,
                    )
                )
            else:
                if not found:
                    hit_src: tuple[tuple[int, int], ...] = ()
                elif len(found) == 1:
                    a, b = found[0]
                    hit_src = ((to_src_start(a), to_src_end(b)),)
                else:
                    hit_src = tuple(
                        [(to_src_start(a), to_src_end(b)) for a, b in found]
                    )
                display_records.append(
                    DisplayOccurrence(
                        text_id,
                        seg_start,
                        seg_end,
                        to_src_start(seg_start),
                        to_src_end(seg_end),
                        segment.boundary_start,
                        segment.boundary_end,
                        hit_src,
                        rec_seg_index,
                    )
                )
        return display_records
    if defer_records:
        doc_text = normalized.text
        has_notes = bool(normalized.notes)
        has_annos = bool(normalized.annotations)
        all_exact = normalized.all_boundaries_exact
        fast_identity = normalized._identity_spans and not has_notes and not has_annos
        run_cursor = (
            RunSpanCursor(normalized._run_spans)
            if normalized._run_spans is not None and not fast_identity
            else None
        )
        note_cursor = (
            _RemovalCursor(*normalized._removal_index["notes"]) if has_notes else None
        )
        anno_cursor = (
            _RemovalCursor(*normalized._removal_index["annotations"])
            if has_annos
            else None
        )
        grade_cache: dict[tuple[str, str], tuple[str, str, bool]] = {}
        deferred_records: list[DeferredOccurrenceRecord] = []
        for idx, (seg_index, segment, found) in enumerate(term_matches):
            deferred_records.append(
                _deferred_record(
                    query,
                    text,
                    normalized,
                    mode,
                    segment,
                    warned,
                    found,
                    shared_term=term,
                    fast_identity=fast_identity,
                    cursor=run_cursor,
                    result_id=(
                        f"r{result_id_start + idx:06d}"
                        if result_id_start is not None
                        else ""
                    ),
                    segment_index=seg_index if is_sentence else None,
                    doc_text=doc_text,
                    has_notes=has_notes,
                    has_annos=has_annos,
                    all_exact=all_exact,
                    grade_cache=grade_cache,
                    note_cursor=note_cursor,
                    anno_cursor=anno_cursor,
                )
            )
        return deferred_records
    run_cursor = (
        RunSpanCursor(normalized._run_spans)
        if normalized._run_spans is not None
        else None
    )
    full_records: list[dict[str, Any]] = []
    for _, segment, found in term_matches:
        full_records.append(
            _full_record(
                query,
                text,
                normalized,
                mode,
                segment,
                warned,
                found,
                cursor=run_cursor,
            )
        )
    return full_records


def reference_segments(
    tree: Node,
    normalized: NormalizedText,
    segments: Sequence[seg.Segment],
    *,
    segment_starts: Sequence[int] | None = None,
    checkpoint: Checkpoint = None,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> Iterator[seg.Segment]:
    """Yield matching segments without constructing withheld occurrence records."""
    for _, segment, _ in _segment_hits(
        tree,
        normalized,
        segments,
        segment_starts,
        checkpoint,
        include_hits=False,
        compiled=compiled,
        precomputed_regex=precomputed_regex,
    ):
        yield segment


def _segment_hits(
    tree: Node,
    normalized: NormalizedText,
    segments: Sequence[seg.Segment],
    segment_starts: Sequence[int] | None,
    checkpoint: Checkpoint,
    *,
    include_hits: bool,
    compiled: CompiledQuery | None = None,
    precomputed_regex: PrecomputedRegex | None = None,
) -> Iterator[_SegmentHits]:
    barriers = normalized.sorted_barriers
    doc_allowed = _doc_allowed_fn(barriers, checkpoint)
    doc_text = normalized.text
    # For a single reference-only literal, containing() already establishes
    # presence. Avoid transcoding a large segment for a second scan.
    if (
        precomputed_regex is None
        and native is not None
        and (include_hits or not isinstance(tree, Term))
    ):
        plan = _native_literals(tree, doc_text, len(segments))
        if plan is not None:
            yield from _native_segments(
                doc_text,
                plan[0],
                plan[1],
                segments,
                barriers,
                checkpoint,
                include_hits=include_hits,
            )
            return
    if precomputed_regex is None and isinstance(tree, Term):
        yield from _term_segments(
            doc_text,
            tree.text,
            segments,
            segment_starts,
            barriers,
            doc_allowed,
            checkpoint,
            include_hits=include_hits,
        )
        return

    query_plan = compile_query(tree) if compiled is None else compiled
    compiled_node = query_plan.compiled
    slot_leaves = query_plan.slot_leaves
    slot_terms = query_plan.slot_terms
    positive_slots = query_plan.positive_slots
    has_regex = query_plan.has_regex
    single_positive_term = query_plan.single_positive_term
    n_slots = len(slot_leaves)
    state = _SegmentState(
        doc_text, slot_leaves, slot_terms, n_slots, include_hits, checkpoint
    )
    if precomputed_regex is not None:
        use_batch = True
        outcomes, caches = precomputed_regex
    else:
        use_batch = (
            bool(segments)
            and has_regex
            and regex_worker.spans is regex_worker._ORIG_SPANS
        )
        caches = {}
        outcomes = []
    if use_batch and precomputed_regex is None:
        outcomes, caches = precompute_regex_window(
            query_plan,
            [(normalized, segments)],
            checkpoint,
            include_hits=include_hits,
        )[0]

    visited = (
        [index for index, matched in enumerate(outcomes) if matched]
        if use_batch
        else _candidate_segments(
            doc_text, query_plan.required_groups, segments, segment_starts, checkpoint
        )
    )
    for seg_index in visited:
        segment = segments[seg_index]
        if checkpoint:
            checkpoint()
        seg_start = segment.start
        seg_end = segment.end
        seg_allowed = _allowed_for_segment(barriers, doc_allowed, seg_start, seg_end)
        if use_batch:
            state.load_slots(
                seg_start, seg_end, seg_allowed, caches.pop(seg_index, None)
            )
        else:
            state.reset(seg_start, seg_end, seg_allowed)
            if _probe_next_regex_slot(compiled_node, state, False) != _PROBE_TRUE:
                continue
        if not include_hits:
            # Positive regexes still run on matched segments even when OR
            # short-circuited. A failed worker must remain a query error.
            if has_regex and not use_batch:
                for slot in positive_slots:
                    if slot_terms[slot] is None:
                        state.spans(slot)
            yield seg_index, segment, []
            continue
        if not positive_slots:
            found: list[tuple[int, int]] = []
        elif single_positive_term:
            found = state.spans(positive_slots[0])
        elif len(positive_slots) == 1:
            raw_spans = state.spans(positive_slots[0])
            found = raw_spans if len(raw_spans) <= 1 else sorted(set(raw_spans))
        else:
            span_set: set[tuple[int, int]] = set()
            for slot in positive_slots:
                span_set.update(state.spans(slot))
            found = sorted(span_set)
        yield seg_index, segment, found


def _hit(
    normalized: NormalizedText,
    start: int,
    end: int,
    *,
    cursor: RunSpanCursor | None = None,
) -> dict[str, Any]:
    src = (
        cursor.src_span(start, end)
        if cursor is not None
        else normalized.src_span(start, end)
    )
    return {
        "text": normalized.text[start:end],
        "norm": [start, end],
        "src": [src.start, src.end],
        "src_exact": [normalized.is_exact(start), normalized.is_exact(end)],
        "src_deleted": [list(span) for span in src.deleted],
        # Notes joined inside the hit (notes = "join"); empty under a barrier.
        "joined_notes": [
            {"norm": q, "src": [s, e]}
            for q, s, e in normalized.removals_between("notes", start, end)
        ],
        "joined_annotations": [
            {"norm": q, "src": [s, e]}
            for q, s, e in normalized.removals_between("annotations", start, end)
        ],
    }


def _write_jsonl(stream: Any, records: Sequence[dict[str, Any]]) -> None:
    for record in records:
        stream.write(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        )


def search_files(
    query: str,
    inputs: Sequence[Path],
    prefix: Path,
    run_id: str,
    settings: Settings | None = None,
    mode: str = "sentence",
    *,
    force: bool = False,
) -> tuple[list[dict[str, Any]], SearchOutputs]:
    settings = settings or Settings()
    options = settings.normalization
    check_prefix(prefix)
    outputs = SearchOutputs(
        prefix.with_name(prefix.name + ".csv"),
        prefix.with_name(prefix.name + ".jsonl"),
        prefix.with_name(prefix.name + ".run.json"),
    )
    check_input_collisions([outputs.csv, outputs.jsonl, outputs.run], inputs)
    check_outputs([outputs.csv, outputs.jsonl, outputs.run], force=force)
    tree = normalize_query(parse(query), options)
    compiled_query = None if isinstance(tree, Term) else compile_query(tree)
    texts = read_inputs(inputs)
    ids = [text.text_id for text in texts]
    if len(set(ids)) != len(ids):
        raise InputError("duplicate text_id among inputs")
    for text in texts:
        if text.text_type != "original":
            raise InputError(f"{text.path}: text_type {text.text_type!r} not matched")
    check_variants(
        settings,
        [
            (text.punctuation, text.full_stop, text.halfwidth_punctuation)
            for text in texts
        ],
    )
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    views: dict[str, TextView] = {}
    normalizations: dict[str, str] = {}
    use_window = (
        compiled_query is not None
        and compiled_query.has_regex
        and regex_worker.spans is regex_worker._ORIG_SPANS
    )
    max_items = regex_worker._BATCH_MAX_ITEMS
    max_chars = regex_worker._BATCH_MAX_CHARS
    window: list[
        tuple[
            LocalText, NormalizedText, Sequence[seg.Segment], Sequence[int] | None, bool
        ]
    ] = []
    window_items = 0
    window_chars = 0

    def _emit_file(
        item_text: LocalText,
        item_norm: NormalizedText,
        item_segs: Sequence[seg.Segment],
        item_starts: Sequence[int] | None,
        item_warn: bool,
        precomputed_regex: PrecomputedRegex | None = None,
    ) -> None:
        found = search_text(
            tree,
            query,
            item_text,
            item_norm,
            settings,
            mode,
            segments=item_segs,
            segment_starts=item_starts,
            warn_long=item_warn,
            compiled=compiled_query,
            precomputed_regex=precomputed_regex,
        )
        if found:
            records.extend(found)
        else:
            # Only the CSV rows of a text's own records read its view. Keeping
            # the others holds every searched text's normalization until the end.
            del views[item_text.text_id]

    def _flush_window() -> None:
        nonlocal window_items, window_chars
        assert compiled_query is not None
        precomputed = precompute_regex_window(
            compiled_query,
            [(item_norm, item_segs) for _, item_norm, item_segs, _, _ in window],
            None,
            include_hits=True,
        )
        for (item_text, item_norm, item_segs, item_starts, item_warn), pre in zip(
            window, precomputed, strict=True
        ):
            _emit_file(item_text, item_norm, item_segs, item_starts, item_warn, pre)
        window.clear()
        window_items = 0
        window_chars = 0

    for text in texts:
        opts = text_options(text, options)
        normalizations[text.text_id] = opts.name
        normalized = normalize(text.reference, opts)
        view = text_view(
            text.reference,
            normalized,
            sentence_delimiters(settings, text.full_stop, text.halfwidth_punctuation),
            text.boundary_start,
            text.boundary_end,
        )
        views[text.text_id] = view
        segments = (
            list(view.sentences)
            if mode == "sentence"
            else _segments(text, normalized, settings, mode)
        )
        segment_starts = view.starts if mode == "sentence" else None
        warn = long_warning(segments, settings)
        if warn:
            warnings.append(text.text_id)
        if use_window:
            seg_count = len(segments)
            char_count = len(normalized.text)
            if seg_count == 0 or seg_count >= max_items or char_count >= max_chars:
                if window:
                    _flush_window()
                _emit_file(text, normalized, segments, segment_starts, warn)
            else:
                if window and (
                    window_items + seg_count > max_items
                    or window_chars + char_count > max_chars
                ):
                    _flush_window()
                window.append((text, normalized, segments, segment_starts, warn))
                window_items += seg_count
                window_chars += char_count
        else:
            _emit_file(text, normalized, segments, segment_starts, warn)
    if window:
        _flush_window()
    for rank, record in enumerate(records, start=1):
        record["result_id"] = f"r{rank:06d}"
    titles = {text.text_id: text.title for text in texts}
    run = {
        "schema": "cpe.search-run/1",
        "run_id": run_id,
        "cpe_version": cpe_version(),
        "engine_version": SEARCH_VERSION,
        "mode": mode,
        "query": query,
        "inputs": inputs_section(texts),
        "normalization": normalization_section(options),
        "settings": settings_section(settings),
        "not_applicable": ["patterns", "heuristics", "state_limit", "result_limit"],
        "sort_rule": SORT_RULE,
        "counts": {"occurrence": len(records)},
        "long_segment_warnings": [{"text_id": text_id} for text_id in warnings],
        "itkc": LOCAL_ITKC,
    }
    run_text = json.dumps(run, ensure_ascii=False, indent=2) + "\n"
    # Each output is streamed into its staged temporary file, and targets are
    # replaced only after every writer returns cleanly.
    with staged([outputs.jsonl, outputs.csv, outputs.run], force=force) as (
        jsonl_path,
        csv_path,
        run_path,
    ):
        with jsonl_path.open("w", encoding="utf-8", newline="") as stream:
            _write_jsonl(stream, records)
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=COLUMNS,
                lineterminator="\n",
                quoting=csv.QUOTE_ALL,
            )
            writer.writeheader()
            formatters: dict[str, OccurrenceDisplayFormatter] = {}
            for record in records:
                text_id = record["text_id"]
                formatter = formatters.get(text_id)
                if formatter is None:
                    formatter = OccurrenceDisplayFormatter(views[text_id])
                    formatters[text_id] = formatter
                writer.writerow(
                    {
                        column: excel_safe(value)
                        for column, value in csv_row(
                            record,
                            views,
                            titles,
                            run_id,
                            normalizations.get(text_id, options.name),
                            _formatter=formatter,
                        ).items()
                    }
                )
        with run_path.open("w", encoding="utf-8", newline="") as stream:
            stream.write(run_text)
    return records, outputs


def csv_row(
    record: dict[str, Any],
    views: dict[str, TextView],
    titles: dict[str, str],
    run_id: str,
    normalization: str,
    *,
    _formatter: OccurrenceDisplayFormatter | None = None,
) -> dict[str, str]:
    before, text, after, _ = (
        _formatter(record)
        if _formatter is not None
        else occurrence_display(record, views[record["text_id"]])
    )
    start, end = record["segment"]["src"]
    return {
        "result_id": record["result_id"],
        "context_status": record["context_status"],
        "match_status": record["kind"],
        "review_status": record["review_status"],
        "run_id": run_id,
        "source": record["source"],
        "text_id": record["text_id"],
        "query": record["query"],
        "context_before": before,
        "segment": text,
        "context_after": after,
        "hit_count": str(len(record["hits"])),
        "offset_start": str(start),
        "offset_end": str(end),
        "title": titles.get(record["text_id"], ""),
        "link": "",
        "link_status": "",
        "grade": record["grade"],
        "evidence": record["evidence"],
        "boundary_mode": record["mode"],
        "boundary_start": record["segment"]["boundary_start"],
        "boundary_end": record["segment"]["boundary_end"],
        "normalization": normalization,
    }


def _merge_marks(
    spans: Sequence[tuple[int, int]],
) -> list[tuple[int, int, str, str]]:
    marks: list[tuple[int, int, str, str]] = []
    for s, e in spans:
        # Spec 14.2: touching spans share one bracket, unlike the match CSV (11).
        if marks and s <= marks[-1][1]:
            prev_s, prev_e, opening, closing = marks[-1]
            if e > prev_e:
                marks[-1] = (prev_s, e, opening, closing)
        else:
            marks.append((s, e, "【", "】"))
    return marks


def _format_clean_spans(
    reference: str,
    start: int,
    end: int,
    spans: Sequence[tuple[int, int]] | Sequence[list[int]],
) -> str | None:
    """Single-pass clean hit formatter matching `render_marked` cursor semantics."""
    if not spans:
        return reference[start:end] if start < end else ""
    first_s, first_e = spans[0]
    if first_s < start or first_e < first_s or first_e > end:
        return None
    cur_s, cur_e = first_s, first_e
    parts: list[str] = []
    cursor = start
    for idx in range(1, len(spans)):
        s, e = spans[idx]
        if s < cur_s or s < start or e < s or e > end:
            return None
        # Spec 14.2: touching or overlapping spans share one bracket.
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
            continue
        if cur_s > cursor:
            parts.append(reference[cursor:cur_s])
        parts.append("【")
        if cur_e > cur_s:
            parts.append(reference[cur_s:cur_e])
        parts.append("】")
        cursor = cur_e
        cur_s, cur_e = s, e
    if cur_s > cursor:
        parts.append(reference[cursor:cur_s])
    parts.append("【")
    if cur_e > cur_s:
        parts.append(reference[cur_s:cur_e])
    parts.append("】")
    if end > cur_e:
        parts.append(reference[cur_e:end])
    return "".join(parts)


class OccurrenceDisplayFormatter:
    """Per-document word-hit display formatter hoisting cleanliness and offsets."""

    __slots__ = (
        "view",
        "reference",
        "hidden",
        "_has_hidden",
        "_clean",
        "_identity",
        "_src_start",
        "_src_end",
        "_sentences",
        "_n_sentences",
        "_norm_len",
        "_text_start_truncated",
        "_text_end_truncated",
    )

    def __init__(self, view: TextView) -> None:
        self.view = view
        self.reference = view.reference
        self.hidden = view.hidden
        self._has_hidden = bool(view.hidden)
        self._clean = is_clean_display(view)
        self._identity, self._src_start, self._src_end = _source_mappers(
            view.normalized
        )
        self._sentences = view.sentences
        self._n_sentences = len(view.sentences)
        self._norm_len = len(view.normalized.text)
        self._text_start_truncated = view.text_start == "truncated"
        self._text_end_truncated = view.text_end == "truncated"

    def __call__(
        self, record: dict[str, Any] | DisplayOccurrence | DeferredOccurrenceRecord
    ) -> tuple[str, str, str, ContextEdges]:
        reference = self.reference
        clean = self._clean
        text: str | None
        if isinstance(record, (DisplayOccurrence, DeferredOccurrenceRecord)):
            start = record.src_start
            end = record.src_end
            norm_start = record.norm_start
            norm_end = record.norm_end
            boundary_start = record.boundary_start
            boundary_end = record.boundary_end
            segment_index = record.segment_index
            hit_spans = record.hit_src_spans
            n_hits = len(hit_spans)
            if n_hits == 0 and clean:
                text = reference[start:end] if start < end else ""
            elif n_hits == 1:
                hs, he = hit_spans[0]
                if clean and start <= hs <= he <= end:
                    text = (
                        f"{reference[start:hs]}【{reference[hs:he]}】"
                        f"{reference[he:end]}"
                    )
                else:
                    text = render_marked(
                        reference, start, end, ((hs, he, "【", "】"),), self.hidden
                    )
            else:
                text = (
                    _format_clean_spans(reference, start, end, hit_spans)
                    if clean
                    else None
                )
                if text is None:
                    text = render_marked(
                        reference, start, end, _merge_marks(hit_spans), self.hidden
                    )
        else:
            seg_info = record["segment"]
            start, end = seg_info["src"]
            norm_start, norm_end = seg_info["norm"]
            boundary_start = seg_info["boundary_start"]
            boundary_end = seg_info["boundary_end"]
            segment_index = None
            hits = record["hits"]
            n_hits = len(hits)
            if n_hits == 0 and clean:
                text = reference[start:end] if start < end else ""
            elif n_hits == 1:
                hs, he = hits[0]["src"]
                if clean and start <= hs <= he <= end:
                    text = (
                        f"{reference[start:hs]}【{reference[hs:he]}】"
                        f"{reference[he:end]}"
                    )
                else:
                    text = render_marked(
                        reference, start, end, ((hs, he, "【", "】"),), self.hidden
                    )
            else:
                text = (
                    _format_clean_spans(
                        reference, start, end, [hit["src"] for hit in hits]
                    )
                    if clean
                    else None
                )
                if text is None:
                    marks: list[tuple[int, int, str, str]] = []
                    for hit in hits:
                        s, e = hit["src"]
                        # Spec 14.2: touching spans share one bracket (unlike CSV 11).
                        if marks and s <= marks[-1][1]:
                            prev_s, prev_e, opening, closing = marks[-1]
                            if e > prev_e:
                                marks[-1] = (prev_s, e, opening, closing)
                        else:
                            marks.append((s, e, "【", "】"))
                    text = render_marked(reference, start, end, marks, self.hidden)
        n_sentences = self._n_sentences
        if (
            segment_index is not None
            and 0 <= segment_index < n_sentences
            and (seg_item := self._sentences[segment_index]).start == norm_start
            and seg_item.end == norm_end
        ):
            sentences = self._sentences
            opening_index = segment_index - 1 if segment_index > 0 else 0
            opening_seg = sentences[opening_index]
            after_closing = (
                segment_index + 2 if segment_index + 2 < n_sentences else n_sentences
            )
            closing_seg = sentences[after_closing - 1]
            stop = (
                sentences[after_closing].start
                if after_closing < n_sentences
                else self._norm_len
            )
            if self._identity:
                begin = opening_seg.start if opening_seg.start < start else start
                finish = stop if stop > end else end
            else:
                mapped_begin = self._src_start(opening_seg.start)
                begin = mapped_begin if mapped_begin < start else start
                mapped_finish = self._src_end(stop)
                finish = mapped_finish if mapped_finish > end else end
            start_edge = opening_seg.boundary_start == "truncated" or (
                self._text_start_truncated and begin <= 0
            )
            end_edge = closing_seg.boundary_end == "truncated" or (
                self._text_end_truncated and stop >= self._norm_len
            )
            edges = _CONTEXT_EDGES[
                int(start_edge)
                | (int(end_edge) << 1)
                | (int(opening_index > 0) << 2)
                | (int(after_closing < n_sentences) << 3)
            ]
            bounds: tuple[int, int, ContextEdges] | None = (begin, finish, edges)
        else:
            bounds = _context_bounds(
                self.view,
                norm_start,
                norm_end,
                start,
                end,
                segment_index=segment_index,
                src_start_fn=self._src_start,
                src_end_fn=self._src_end,
            )
        if bounds is None:
            before = ""
            after = ""
            edges = _CONTEXT_EDGES[0]
        else:
            begin, finish, edges = bounds
            if clean:
                before = reference[begin:start]
                after = reference[end:finish]
            elif not self._has_hidden:
                before = _display_escape(reference[begin:start])
                after = _display_escape(reference[end:finish])
            else:
                hidden = self.hidden
                before = escape(shown(reference, begin, start, hidden))
                after = escape(shown(reference, end, finish, hidden))
            if before and edges.start_edge:
                before = "…" + before
            if after and edges.end_edge:
                after = after + "…"
        if boundary_start == "truncated":
            text = "…" + text
        if boundary_end == "truncated":
            text = text + "…"
        return before, text, after, edges


def occurrence_display(
    record: dict[str, Any] | DisplayOccurrence | DeferredOccurrenceRecord,
    view: TextView,
) -> tuple[str, str, str, ContextEdges]:
    """Render a word hit with the context flags from the same source bounds."""
    return OccurrenceDisplayFormatter(view)(record)
