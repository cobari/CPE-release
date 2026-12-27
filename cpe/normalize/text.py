"""Normalized text with its source map (docs/spec/m0-spec.md sections 1 and 2)."""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import overload


class _IdentitySpans(Sequence[tuple[int, int]]):
    """Compact ``((0, 1), (1, 2), ...)`` span sequence without tuple allocation."""

    __slots__ = ("_n",)

    def __init__(self, n: int) -> None:
        self._n = n

    def __len__(self) -> int:
        return self._n

    @overload
    def __getitem__(self, index: int) -> tuple[int, int]: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[tuple[int, int], ...]: ...

    def __getitem__(
        self, index: int | slice
    ) -> tuple[int, int] | tuple[tuple[int, int], ...]:
        if isinstance(index, slice):
            return tuple((i, i + 1) for i in range(*index.indices(self._n)))
        if index < 0:
            index += self._n
        if not 0 <= index < self._n:
            raise IndexError("span index out of range")
        return (index, index + 1)

    def __iter__(self) -> Iterator[tuple[int, int]]:
        return ((i, i + 1) for i in range(self._n))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _IdentitySpans):
            return self._n == other._n
        if isinstance(other, Sequence) and not isinstance(
            other, (str, bytes, bytearray)
        ):
            return len(other) == self._n and all(
                item == (i, i + 1) for i, item in enumerate(other)
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self))

    def __repr__(self) -> str:
        return f"_IdentitySpans({self._n})"


class _UnitSpans(Sequence[tuple[int, int]]):
    """Compact sequence of unit source spans ``(start, start + 1)``."""

    __slots__ = ("_starts", "_strict")

    def __init__(self, starts: array[int], *, strict: bool = False) -> None:
        # Only builders that cannot expand a source character may promise this.
        self._strict = strict
        self._starts = starts

    def __len__(self) -> int:
        return len(self._starts)

    @overload
    def __getitem__(self, index: int) -> tuple[int, int]: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[tuple[int, int], ...]: ...

    def __getitem__(
        self, index: int | slice
    ) -> tuple[int, int] | tuple[tuple[int, int], ...]:
        if isinstance(index, slice):
            return tuple((s, s + 1) for s in self._starts[index])
        start = self._starts[index]
        return (start, start + 1)

    def __iter__(self) -> Iterator[tuple[int, int]]:
        return ((s, s + 1) for s in self._starts)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _UnitSpans):
            return self._starts == other._starts
        if isinstance(other, Sequence) and not isinstance(
            other, (str, bytes, bytearray)
        ):
            return len(other) == len(self._starts) and all(
                item == (s, s + 1) for s, item in zip(self._starts, other, strict=True)
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self))

    def __repr__(self) -> str:
        return f"_UnitSpans(len={len(self._starts)})"


class _RunSpans(Sequence[tuple[int, int]]):
    """Compact strict 1-to-1 source spans encoded as contiguous kept runs."""

    __slots__ = ("_norm_starts", "_src_starts", "_length")

    def __init__(
        self,
        norm_starts: array[int],
        src_starts: array[int],
        length: int,
    ) -> None:
        if len(norm_starts) != len(src_starts):
            raise ValueError("norm_starts and src_starts must have equal length")
        if length < 0:
            raise ValueError("length must be non-negative")
        if length == 0:
            if norm_starts:
                raise ValueError("empty _RunSpans cannot have runs")
        elif not norm_starts or norm_starts[0] != 0:
            raise ValueError("non-empty _RunSpans must start at normalized index 0")
        self._norm_starts = norm_starts
        self._src_starts = src_starts
        self._length = length

    def _src_at(self, index: int) -> int:
        run = bisect_right(self._norm_starts, index) - 1
        return self._src_starts[run] + (index - self._norm_starts[run])

    def __len__(self) -> int:
        return self._length

    @overload
    def __getitem__(self, index: int) -> tuple[int, int]: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[tuple[int, int], ...]: ...

    def __getitem__(
        self, index: int | slice
    ) -> tuple[int, int] | tuple[tuple[int, int], ...]:
        if isinstance(index, slice):
            start, stop, step = index.indices(self._length)
            if step == 1:
                if start >= stop:
                    return ()
                norm_starts = self._norm_starts
                src_starts = self._src_starts
                run_count = len(norm_starts)
                run = bisect_right(norm_starts, start) - 1
                result: list[tuple[int, int]] = []
                pos = start
                while pos < stop:
                    run_end = (
                        norm_starts[run + 1] if run + 1 < run_count else self._length
                    )
                    limit = stop if stop < run_end else run_end
                    offset = src_starts[run] - norm_starts[run]
                    result.extend(
                        (i + offset, i + offset + 1) for i in range(pos, limit)
                    )
                    pos = limit
                    run += 1
                return tuple(result)
            out: list[tuple[int, int]] = []
            for i in range(start, stop, step):
                s = self._src_at(i)
                out.append((s, s + 1))
            return tuple(out)
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError("span index out of range")
        start = self._src_at(index)
        return (start, start + 1)

    def __iter__(self) -> Iterator[tuple[int, int]]:
        norm_starts = self._norm_starts
        src_starts = self._src_starts
        run_count = len(norm_starts)
        length = self._length
        for run in range(run_count):
            ns = norm_starts[run]
            ne = norm_starts[run + 1] if run + 1 < run_count else length
            ss = src_starts[run]
            for s in range(ss, ss + (ne - ns)):
                yield (s, s + 1)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _RunSpans):
            if self._length != other._length:
                return False
            if (
                self._norm_starts == other._norm_starts
                and self._src_starts == other._src_starts
            ):
                return True
            return all(a == b for a, b in zip(self, other, strict=True))
        if isinstance(other, _IdentitySpans):
            if self._length != other._n:
                return False
            if self._length == 0:
                return True
            if len(self._norm_starts) == 1 and self._src_starts[0] == 0:
                return True
            return all(a == b for a, b in zip(self, other, strict=True))
        if isinstance(other, Sequence) and not isinstance(
            other, (str, bytes, bytearray)
        ):
            return len(other) == self._length and all(
                a == b for a, b in zip(self, other, strict=True)
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self))

    def __repr__(self) -> str:
        return f"_RunSpans(len={self._length}, runs={len(self._norm_starts)})"


@dataclass(frozen=True, slots=True, weakref_slot=True)
class SourceSpan:
    """A source span `[start, end)` and the deleted source spans inside it."""

    start: int
    end: int
    deleted: tuple[tuple[int, int], ...] = ()


class RunSpanCursor:
    """Per-search monotonic cursor over an immutable `_RunSpans` instance."""

    __slots__ = (
        "_norm_starts",
        "_src_starts",
        "_length",
        "_n_runs",
        "_run",
        "_run_start",
        "_run_end",
        "_offset",
        "_end_fallback",
        "_start_fallback",
    )

    def __init__(self, runs: _RunSpans) -> None:
        self._norm_starts = runs._norm_starts
        self._src_starts = runs._src_starts
        self._length = runs._length
        self._n_runs = len(runs._norm_starts)
        if self._n_runs:
            self._run = 0
            self._run_start = runs._norm_starts[0]
            self._run_end = runs._norm_starts[1] if self._n_runs > 1 else runs._length
            self._offset = runs._src_starts[0] - self._run_start
            self._end_fallback = runs._src_starts[-1] + (
                runs._length - runs._norm_starts[-1]
            )
            self._start_fallback = runs._src_starts[0]
        else:
            self._run = -1
            self._run_start = 0
            self._run_end = 0
            self._offset = 0
            self._end_fallback = 0
            self._start_fallback = 0

    def _locate(self, pos: int) -> int:
        if self._run_start <= pos < self._run_end:
            return self._run
        norm_starts = self._norm_starts
        n_runs = self._n_runs
        if pos >= self._run_end:
            nxt = self._run + 1
            if nxt < n_runs:
                nxt_end = norm_starts[nxt + 1] if nxt + 1 < n_runs else self._length
                if pos < nxt_end:
                    self._run = nxt
                    self._run_start = norm_starts[nxt]
                    self._run_end = nxt_end
                    self._offset = self._src_starts[nxt] - self._run_start
                    return nxt
            run = bisect_right(norm_starts, pos, nxt) - 1
        else:
            prev = self._run - 1
            if prev >= 0 and pos >= norm_starts[prev]:
                self._run = prev
                self._run_end = self._run_start
                self._run_start = norm_starts[prev]
                self._offset = self._src_starts[prev] - self._run_start
                return prev
            run = bisect_right(norm_starts, pos, 0, self._run) - 1
        self._run = run
        self._run_start = norm_starts[run]
        self._run_end = norm_starts[run + 1] if run + 1 < n_runs else self._length
        self._offset = self._src_starts[run] - self._run_start
        return run

    def src_start(self, position: int) -> int:
        if position < self._length:
            self._locate(position)
            return position + self._offset
        return self._end_fallback

    def src_end(self, position: int) -> int:
        if position > 0:
            p1 = position - 1
            self._locate(p1)
            return p1 + self._offset + 1
        return self._start_fallback

    def single_run_offset(self, start: int, end: int) -> int | None:
        """Return `src - norm` offset if `[start, end)` lies within one run."""
        if not 0 <= start < end <= self._length:
            return None
        self._locate(start)
        return self._offset if end <= self._run_end else None

    def src_span_tuple(
        self, start: int, end: int
    ) -> tuple[int, int, tuple[tuple[int, int], ...]]:
        """Allocation-free `src_span` returning `(start, end, deleted)`."""
        if not 0 <= start < end <= self._length:
            raise ValueError(f"not a non-empty normalized span: [{start}, {end})")
        start_run = self._locate(start)
        src_start = start + self._offset
        if end <= self._run_end:
            return src_start, src_start + (end - start), ()
        norm_starts = self._norm_starts
        src_starts = self._src_starts
        next_run = start_run + 1
        end_run = bisect_right(norm_starts, end - 1, next_run) - 1
        src_end = src_starts[end_run] + (end - norm_starts[end_run])
        run_deleted: list[tuple[int, int]] = []
        for run in range(next_run, end_run + 1):
            prev_end = src_starts[run - 1] + (norm_starts[run] - norm_starts[run - 1])
            next_start = src_starts[run]
            if next_start > prev_end:
                run_deleted.append((prev_end, next_start))
        return src_start, src_end, tuple(run_deleted)

    def src_span(self, start: int, end: int) -> SourceSpan:
        src_start, src_end, deleted = self.src_span_tuple(start, end)
        return SourceSpan(src_start, src_end, deleted)


@dataclass(frozen=True)
class NormalizedText:
    """Text that matching runs on, mapped back to the unchanged reference text.

    `spans[i]` is the source span of `text[i]`. Code points of one one-to-many
    replacement share a span; deleted source code points belong to no span.
    `barriers` are normalized positions that no placement may cross (spec 2.5).
    """

    reference: str
    text: str
    spans: Sequence[tuple[int, int]]
    barriers: frozenset[int] = frozenset()
    # (normalized removal position, source start, source end) per removed note.
    notes: tuple[tuple[int, int, int], ...] = ()
    # The same for attached annotations (spec 2.9); they never make a barrier.
    annotations: tuple[tuple[int, int, int], ...] = ()
    # True when every span is exact 1-to-1 with no gaps anywhere (e.g. identity).
    _contiguous: bool = field(default=False, compare=False, repr=False)
    _identity_spans: bool = field(init=False, compare=False, repr=False)
    _unit_starts: array[int] | None = field(init=False, compare=False, repr=False)
    _run_spans: _RunSpans | None = field(init=False, compare=False, repr=False)
    _strict_units: bool = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        spans = self.spans
        if len(spans) != len(self.text):
            raise ValueError("every normalized code point needs one source span")
        object.__setattr__(
            self,
            "_strict_units",
            type(spans) is _RunSpans or (type(spans) is _UnitSpans and spans._strict),
        )
        object.__setattr__(self, "_identity_spans", isinstance(spans, _IdentitySpans))
        object.__setattr__(
            self, "_unit_starts", spans._starts if type(spans) is _UnitSpans else None
        )
        object.__setattr__(
            self, "_run_spans", spans if type(spans) is _RunSpans else None
        )

    @cached_property
    def _deletion_index(
        self,
    ) -> tuple[bool, tuple[int, ...], tuple[tuple[int, int], ...]]:
        """Sparse index of source gaps between consecutive normalized code points."""
        spans = self.spans
        if self._identity_spans or len(spans) <= 1:
            return True, (), ()
        runs = self._run_spans
        if runs is not None:
            norm_starts = runs._norm_starts
            src_starts = runs._src_starts
            run_count = len(norm_starts)
            if run_count <= 1:
                return True, (), ()
            run_positions: list[int] = []
            run_gaps: list[tuple[int, int]] = []
            for run in range(1, run_count):
                prev_end = src_starts[run - 1] + (
                    norm_starts[run] - norm_starts[run - 1]
                )
                next_start = src_starts[run]
                if next_start < prev_end:
                    return False, (), ()
                if next_start > prev_end:
                    run_positions.append(norm_starts[run])
                    run_gaps.append((prev_end, next_start))
            return True, tuple(run_positions), tuple(run_gaps)
        positions: list[int] = []
        gaps: list[tuple[int, int]] = []
        starts = self._unit_starts
        if starts is not None:
            prev_start = starts[0]
            cursor = prev_start + 1
            for index in range(1, len(starts)):
                span_start = starts[index]
                span_end = span_start + 1
                if span_start < prev_start or span_end < cursor:
                    return False, (), ()
                if span_start > cursor:
                    positions.append(index)
                    gaps.append((cursor, span_start))
                prev_start = span_start
                if span_end > cursor:
                    cursor = span_end
            return True, tuple(positions), tuple(gaps)
        prev_start, cursor = spans[0]
        for index in range(1, len(spans)):
            span_start, span_end = spans[index]
            if span_start < prev_start or span_end < cursor:
                return False, (), ()
            if span_start > cursor:
                positions.append(index)
                gaps.append((cursor, span_start))
            prev_start = span_start
            if span_end > cursor:
                cursor = span_end
        return True, tuple(positions), tuple(gaps)

    @cached_property
    def _removal_index(
        self,
    ) -> dict[str, tuple[tuple[int, ...], tuple[tuple[int, int, int], ...]]]:
        index: dict[str, tuple[tuple[int, ...], tuple[tuple[int, int, int], ...]]] = {}
        for name in ("notes", "annotations"):
            items = tuple(sorted(getattr(self, name)))
            index[name] = (tuple(item[0] for item in items), items)
        return index

    @cached_property
    def sorted_barriers(self) -> tuple[int, ...]:
        """Sorted barrier positions reused across patterns matching this text."""
        return tuple(sorted(self.barriers))

    def removals_between(
        self, name: str, start: int, end: int
    ) -> tuple[tuple[int, int, int], ...]:
        """Removed metadata strictly inside a normalized span, including ties."""
        if (name == "notes" and not self.notes) or (
            name == "annotations" and not self.annotations
        ):
            return ()
        positions, items = self._removal_index[name]
        first = bisect_right(positions, start)
        last = bisect_left(positions, end, first)
        return items[first:last]

    def src_start(self, position: int) -> int:
        """Source position of a normalized boundary used as a start (spec 1.7)."""
        if self._identity_spans:
            return position if position < len(self.text) else len(self.text)
        runs = self._run_spans
        if runs is not None:
            if position < len(self.text):
                return runs._src_at(position)
            if runs._length:
                return runs._src_starts[-1] + (runs._length - runs._norm_starts[-1])
            return 0
        starts = self._unit_starts
        if starts is not None:
            if position < len(self.text):
                return starts[position]
            return starts[-1] + 1 if starts else 0
        if position < len(self.text):
            return self.spans[position][0]
        return self.spans[-1][1] if self.spans else 0

    def src_end(self, position: int) -> int:
        """Source position of a normalized boundary used as an end (spec 1.7)."""
        if self._identity_spans:
            return position if position > 0 else 0
        runs = self._run_spans
        if runs is not None:
            if position > 0:
                return runs._src_at(position - 1) + 1
            return runs._src_starts[0] if runs._length else 0
        starts = self._unit_starts
        if starts is not None:
            if position > 0:
                return starts[position - 1] + 1
            return starts[0] if starts else 0
        if position > 0:
            return self.spans[position - 1][1]
        return self.spans[0][0] if self.spans else 0

    @property
    def all_boundaries_exact(self) -> bool:
        """Whether every boundary in this normalized text is exact (spec 1.7)."""
        return self._identity_spans or self._strict_units

    def is_exact(self, position: int) -> bool:
        """Whether a boundary falls between different source spans (spec 1.7)."""
        if self._identity_spans or self._strict_units:
            return True
        if position <= 0 or position >= len(self.text):
            return True
        starts = self._unit_starts
        if starts is not None:
            return starts[position - 1] != starts[position]
        return self.spans[position - 1] != self.spans[position]

    def src_span(self, start: int, end: int) -> SourceSpan:
        """Source span of a non-empty normalized span, with deletions (spec 1.6)."""
        if not 0 <= start < end <= len(self.text):
            raise ValueError(f"not a non-empty normalized span: [{start}, {end})")
        if self._identity_spans:
            return SourceSpan(start, end, ())
        runs = self._run_spans
        if runs is not None:
            norm_starts = runs._norm_starts
            src_starts = runs._src_starts
            start_run = bisect_right(norm_starts, start) - 1
            src_start = src_starts[start_run] + (start - norm_starts[start_run])
            if end - start == 1:
                return SourceSpan(src_start, src_start + 1, ())
            next_run = start_run + 1
            if next_run == len(norm_starts) or end <= norm_starts[next_run]:
                return SourceSpan(src_start, src_start + (end - start), ())
            end_run = bisect_right(norm_starts, end - 1, next_run) - 1
            src_end = src_starts[end_run] + (end - norm_starts[end_run])
            run_deleted: list[tuple[int, int]] = []
            for run in range(next_run, end_run + 1):
                prev_end = src_starts[run - 1] + (
                    norm_starts[run] - norm_starts[run - 1]
                )
                next_start = src_starts[run]
                if next_start > prev_end:
                    run_deleted.append((prev_end, next_start))
            return SourceSpan(src_start, src_end, tuple(run_deleted))
        starts = self._unit_starts
        if starts is None:
            src_start, src_end = self.spans[start][0], self.spans[end - 1][1]
        else:
            src_start, src_end = starts[start], starts[end - 1] + 1
        if (
            self._contiguous
            or end - start <= 1
            or (self._strict_units and src_end - src_start == end - start)
        ):
            return SourceSpan(src_start, src_end, ())
        if end - start > 64:
            monotonic, positions, gaps = self._deletion_index
            if monotonic:
                if not positions:
                    return SourceSpan(src_start, src_end, ())
                lo = bisect_right(positions, start)
                hi = bisect_left(positions, end)
                return SourceSpan(src_start, src_end, gaps[lo:hi])
        deleted: list[tuple[int, int]] = []
        if starts is not None:
            cursor = src_start + 1
            for index in range(start + 1, end):
                span_start = starts[index]
                if span_start > cursor:
                    deleted.append((cursor, span_start))
                if span_start >= cursor:
                    cursor = span_start + 1
            return SourceSpan(src_start, src_end, tuple(deleted))
        cursor = self.spans[start][1]
        for index in range(start + 1, end):
            span_start, span_end = self.spans[index]
            if span_start > cursor:
                deleted.append((cursor, span_start))
            if span_end > cursor:
                cursor = span_end
        return SourceSpan(src_start, src_end, tuple(deleted))


def identity(reference: str) -> NormalizedText:
    """Identity normalization: matching text equals the reference text (spec 2.1)."""
    return NormalizedText(
        reference=reference,
        text=reference,
        spans=_IdentitySpans(len(reference)),
        _contiguous=True,
    )
