"""Match result records (spec section 10)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import overload

from cpe.match.segment import Segment
from cpe.normalize.text import SourceSpan


@dataclass(frozen=True)
class FixedHit:
    literal: str
    start: int
    end: int
    src: SourceSpan
    src_exact: tuple[bool, bool] = (True, True)


@dataclass(frozen=True)
class SlotHit:
    name: str
    start: int
    end: int
    src: SourceSpan
    src_exact: tuple[bool, bool] = (True, True)


@dataclass(frozen=True)
class Boundary:
    """A normalized boundary and its source position (spec 1.7)."""

    norm: int
    src: int
    exact: bool = True


@dataclass(frozen=True)
class Representative:
    end: Boundary
    selected_by: str
    rules: tuple[str, ...]


@dataclass(frozen=True)
class BoundaryRange(Sequence[Boundary]):
    """Exact consecutive endpoints without retaining a source document."""

    positions: range
    offset: int

    def __len__(self) -> int:
        return len(self.positions)

    @overload
    def __getitem__(self, index: int) -> Boundary: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[Boundary, ...]: ...

    def __getitem__(self, index: int | slice) -> Boundary | tuple[Boundary, ...]:
        if isinstance(index, slice):
            return tuple(Boundary(p, p + self.offset) for p in self.positions[index])
        position = self.positions[index]
        return Boundary(position, position + self.offset)

    def __iter__(self) -> Iterator[Boundary]:
        for position in self.positions:
            yield Boundary(position, position + self.offset)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BoundaryRange):
            return self.positions == other.positions and (
                not self.positions or self.offset == other.offset
            )
        if isinstance(other, Sequence) and not isinstance(
            other, (str, bytes, bytearray)
        ):
            return len(self) == len(other) and all(
                a == b for a, b in zip(self, other, strict=True)
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self))


@dataclass(frozen=True)
class OpenSlotHit:
    name: str
    b_start: Boundary
    ends: Sequence[Boundary]
    observed_end: Boundary
    truncated: bool
    representatives: tuple[Representative, ...]
    b_end_status: str = "open"


@dataclass(frozen=True)
class Adjacency:
    slot: str
    kind: str  # "source" or "normalized" (spec 5.4)


@dataclass
class Result:
    kind: str  # "matched", "adjacent" or "indeterminate"
    pattern_id: str
    pattern: str
    text_id: str
    mode: str
    segment: Segment
    segment_src: SourceSpan
    evidence: str
    context_status: str
    grade: str
    editorial_boundaries: bool
    fixed: tuple[FixedHit, ...] = ()
    slots: tuple[SlotHit, ...] = ()
    open_slot: OpenSlotHit | None = None
    adjacency: Adjacency | None = None
    indeterminate_reason: str | None = None
    long_segment_warning: bool = False
    alt_count: int = 0
    result_id: str = ""
    source: str = "local"
    review_status: str = "unreviewed"
    # (normalized removal position, source start, source end) per note (spec 2.5).
    joined_notes: tuple[tuple[int, int, int], ...] = field(default=())
    joined_annotations: tuple[tuple[int, int, int], ...] = field(default=())

    @property
    def ambiguous(self) -> bool:
        return self.alt_count > 0

    @property
    def anchor(self) -> int:
        """`p1`, or the segment start for a result without placement (spec 8.6)."""
        return self.fixed[0].start if self.fixed else self.segment.start
