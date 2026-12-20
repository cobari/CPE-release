"""Match result records (spec section 10)."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol, overload

from cpe import backend
from cpe.match.segment import Segment
from cpe.normalize.text import NormalizedText, SourceSpan


@dataclass(frozen=True, slots=True, weakref_slot=True)
class FixedHit:
    literal: str
    start: int
    end: int
    src: SourceSpan
    src_exact: tuple[bool, bool] = (True, True)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class SlotHit:
    name: str
    start: int
    end: int
    src: SourceSpan
    src_exact: tuple[bool, bool] = (True, True)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Boundary:
    """A normalized boundary and its source position (spec 1.7)."""

    norm: int
    src: int
    exact: bool = True


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Representative:
    end: Boundary
    selected_by: str
    rules: tuple[str, ...]


class _BoundarySequence(Sequence[Boundary]):
    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Sequence) and not isinstance(
            other, (str, bytes, bytearray)
        ):
            return len(self) == len(other) and all(
                a == b for a, b in zip(self, other, strict=True)
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self))


@dataclass(frozen=True, eq=False, slots=True, weakref_slot=True)
class BoundaryRange(_BoundarySequence):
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
        return _BoundarySequence.__eq__(self, other)

    __hash__ = _BoundarySequence.__hash__


class _EndMap(Protocol):
    source_digits: int
    inexact_count: int
    storage_bytes: int

    def at(self, position: int) -> tuple[int, bool]: ...

    def columns(self, first: int, last: int) -> tuple[list[int], list[bool]]: ...


@dataclass(frozen=True, slots=True, eq=False)
class MappedBoundaries(_BoundarySequence):
    """An immutable slice of source offsets for non-linear ends (spec 1.7)."""

    positions: range
    mapping: _EndMap

    def __len__(self) -> int:
        return len(self.positions)

    @overload
    def __getitem__(self, index: int) -> Boundary: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[Boundary, ...]: ...

    def __getitem__(self, index: int | slice) -> Boundary | tuple[Boundary, ...]:
        if isinstance(index, slice):
            return tuple(
                Boundary(p, *self.mapping.at(p)) for p in self.positions[index]
            )
        p = self.positions[index]
        return Boundary(p, *self.mapping.at(p))

    def __iter__(self) -> Iterator[Boundary]:
        for p in self.positions:
            yield Boundary(p, *self.mapping.at(p))

    def __deepcopy__(self, memo: dict[int, object]) -> MappedBoundaries:
        return self

    def __reduce__(self) -> tuple[object, ...]:
        # A receiving process can use the Python engine with no extension.
        return tuple, (tuple(self),)


def mapped_boundaries(norm: NormalizedText, ends: range) -> MappedBoundaries | None:
    extension = backend.native
    if (
        extension is None
        or ends.step != 1
        or not ends
        or ends[0] <= 0
        or ends[-1] > 0xFFFFFFFF
    ):
        return None
    first, last = ends[0], ends[-1]
    starts = norm._unit_starts
    runs = norm._run_spans
    # Copy only the contributing offsets. A single small search result must
    # never keep a large normalized text or its source index alive.
    if starts is not None and starts.itemsize == 4:
        data = memoryview(starts)[first - 1 : last].tobytes()
        mapping = extension.EndMap.units(first, data, norm.is_exact(last))
    elif (
        runs is not None
        and runs._norm_starts.itemsize == runs._src_starts.itemsize == 4
    ):
        positions = runs._norm_starts
        lo = bisect_right(positions, first - 1) - 1
        hi = bisect_right(positions, last - 1)
        mapping = extension.EndMap.runs(
            first,
            last,
            memoryview(positions)[lo:hi].tobytes(),
            memoryview(runs._src_starts)[lo:hi].tobytes(),
        )
    else:
        return None
    return MappedBoundaries(ends, mapping)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class OpenSlotHit:
    name: str
    b_start: Boundary
    ends: Sequence[Boundary]
    observed_end: Boundary
    truncated: bool
    representatives: tuple[Representative, ...]
    b_end_status: str = "open"


@dataclass(frozen=True, slots=True, weakref_slot=True)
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
