"""Batch native placement candidates without transferring source text or records."""

from __future__ import annotations

import bisect
import sys
from collections.abc import Iterable, Iterator
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol, cast

from cpe import backend
from cpe.cancellation import Checkpoint
from cpe.match.pattern_file import RULE_IDS
from cpe.match.segment import Segment
from cpe.normalize.text import NormalizedText

if TYPE_CHECKING:
    from cpe.match.engine import PreparedPattern, Settings

# Branch number, ordered (position, alternative) hits, inclusive B upper bound,
# observed B end, the empty_tail_truncated flag and representatives (spec 4 and 6).
Proposals = list[tuple[int, int, int]]
Placement = tuple[int, list[tuple[int, int]], int, int, bool, Proposals | None]
Outcome = tuple[str | None, list[Placement]]
Candidate = tuple[Segment, int | None]


class Plan(Protocol):
    def scan(
        self,
        text: bytes,
        segments: list[tuple[int, int, bool]],
        barriers: tuple[int, ...],
        limits: tuple[int, int],
        checkpoint: Checkpoint,
        clauses: str = "",
    ) -> list[Outcome]: ...


@lru_cache(maxsize=128)
def rule_labels(
    order: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Expand each rule mask once per configured order (spec 6.2)."""
    names = (*order, "max_end")
    masks = tuple(
        tuple(name for i, name in enumerate(names) if mask & (1 << i))
        for mask in range(1 << len(names))
    )
    return names, masks


@lru_cache(maxsize=64)
def _clause_characters(clauses: frozenset[str]) -> str:
    # Batches with unpaired surrogates use Python and cannot reach this scan.
    return "".join(c for c in clauses if len(c) == 1 and not 0xD800 <= ord(c) <= 0xDFFF)


def compile_plan(prepared: PreparedPattern) -> Plan | None:
    extension = backend.native
    if extension is None:
        return None
    pattern = prepared.pattern
    # DSL bounds are unbounded Python integers. No in-memory string can reach
    # a position beyond sys.maxsize, even when the literal bound is larger.
    branches = [
        (
            [
                (min(lo, sys.maxsize), min(hi, sys.maxsize), forbidden)
                for (lo, hi), forbidden in zip(branch.ranges, branch.nots, strict=True)
            ],
            branch.require_tail,
        )
        for branch in prepared.branches
    ]
    slot = pattern.open_slot
    tail = (
        (min(slot.min, sys.maxsize), min(slot.max, sys.maxsize), slot.nots)
        if slot is not None
        else None
    )
    rules = prepared.heuristics
    config = None
    if slot is not None:
        if not 1 <= len(rules.order) <= len(RULE_IDS) or any(
            rule not in RULE_IDS for rule in rules.order
        ):
            return None
        config = (rules.order, rules.connectives, rules.final_particles)
    return cast(
        Plan,
        extension.PlacementPlan(
            [element.options for element in pattern.fixed],
            branches,
            tail,
            pattern.scope.mode == "window",
            config,
        ),
    )


def _batches(
    segments: Iterable[Candidate], capacity: int
) -> Iterator[list[tuple[Segment, int]]]:
    batch: list[tuple[Segment, int]] = []
    for segment, first in segments:
        # A single large segment remains atomic. Avoid copying the whole span
        # between two sparse hits at opposite ends of a large document.
        if batch and (
            len(batch) >= capacity
            or segment.end - batch[0][1] > 65536
            or segment.start - batch[-1][0].end > 4096
        ):
            yield batch
            batch = []
        batch.append((segment, segment.start if first is None else first))
    if batch:
        yield batch


def scan(
    plan: Plan,
    segments: Iterable[Candidate],
    normalized: NormalizedText,
    settings: Settings,
    prepared: PreparedPattern,
    checkpoint: Checkpoint,
    clauses: frozenset[str],
) -> Iterator[tuple[tuple[Segment, int], Outcome | None]]:
    limits = (
        min(settings.state_limit, sys.maxsize),
        min(settings.result_limit, sys.maxsize),
    )
    barriers = normalized.sorted_barriers
    delimiters = _clause_characters(clauses)
    fixed = prepared.pattern.fixed
    simple = len(fixed[0].options) == 1 and (
        len(fixed) == 1 or (len(fixed) == 2 and prepared.max_spans[0] <= 256)
    )
    # Bound transient hit tuples independently of the retained result count.
    capacity = min(256, max(1, 65536 // (len(fixed) * max(1, limits[1]))))
    for batch in _batches(segments, capacity):
        left, right = batch[0][1], batch[-1][0].end
        # Sample near the first possible anchor. Probing a whole book just
        # to choose a backend can cost as much as a sparse substring search.
        # Both backends still search the complete eligible segment.
        if (
            simple
            and len(batch) == 1
            and right - left >= 2048
            and (
                prepared.pattern.scope.mode == "window"
                or normalized.text.find(fixed[0].options[0], left + 1, left + 2048) < 0
            )
        ):
            yield batch[0], None
            continue
        bounds = [(start, s.end, s.boundary_end == "truncated") for s, start in batch]
        selected = (
            barriers[
                bisect.bisect_left(barriers, left) : bisect.bisect_right(
                    barriers, right
                )
            ]
            if barriers
            else ()
        )
        # A borrowed Python str can retain a second UTF-8 copy for the lifetime
        # of the corpus. Keep the conversion local to this bounded batch.
        try:
            encoded = normalized.text[left:right].encode("utf-8")
        except UnicodeEncodeError:
            # Preserve in-memory Python strings containing lone surrogates.
            # Replacing one could create a false match or change a boundary.
            for candidate in batch:
                yield candidate, None
            continue
        outcomes = plan.scan(encoded, bounds, selected, limits, checkpoint, delimiters)
        yield from zip(batch, outcomes, strict=True)
