"""Demand-built document postings for one immutable normalized library."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence

from cpe.backend import native
from cpe.cancellation import Checkpoint

_MAX_TERMS = 128
_MAX_POSITIONS = 131072
_MIN_DOCUMENTS = 64
_MAX_ALTERNATIVES = 16


class LiteralIndex:
    """Keep sparse, ordered document numbers. None means use the full scan."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[int, ...] | None] = OrderedDict()
        self._positions = 0
        self._documents: tuple[str, ...] | None = None

    def candidates(
        self,
        terms: Iterable[str] | Iterable[Sequence[str]],
        count: int,
        normalized: Callable[[int], str],
        checkpoint: Checkpoint = None,
    ) -> tuple[int, ...] | None:
        """Return candidate document indices for one disjunctive group or a conjunction
        of disjunctive groups, or `None` when no selective group narrows the scan.

        Dense groups (more than `count // 2` documents) are skipped so a rare
        companion conjunct still prunes the library; an empty selective group or
        empty intersection returns `()` immediately.
        """
        if count < _MIN_DOCUMENTS:
            return None
        items = tuple(terms)
        if not items:
            return None
        if isinstance(items[0], str):
            flat = tuple(item for item in items if isinstance(item, str))
            if len(flat) != len(items):
                raise TypeError("terms must be either strings or groups of strings")
            return self._group_postings(
                tuple(dict.fromkeys(flat)), count, normalized, checkpoint
            )
        groups = tuple(item for item in items if not isinstance(item, str))
        if len(groups) != len(items):
            raise TypeError("terms must be either strings or groups of strings")
        if len(groups) == 1:
            return self._group_postings(
                tuple(dict.fromkeys(groups[0])), count, normalized, checkpoint
            )
        ordered = sorted(
            (tuple(dict.fromkeys(group)) for group in groups),
            key=lambda group: (0 if self._all_cached(group) else 1, len(group)),
        )
        result: tuple[int, ...] | None = None
        for literals in ordered:
            if (
                result is not None
                and len(result) * 16 < count
                and not self._all_cached(literals)
            ):
                if not literals or len(literals) > _MAX_ALTERNATIVES:
                    continue
                if any(not term or len(term) > 256 for term in literals):
                    continue
                result = self._filter_candidates(
                    result, literals, normalized, checkpoint
                )
                if not result:
                    return ()
                continue
            positions = self._group_postings(literals, count, normalized, checkpoint)
            if positions is None:
                continue
            if not positions:
                return ()
            if result is None:
                result = positions
            else:
                smaller, larger = (
                    (result, positions)
                    if len(result) <= len(positions)
                    else (positions, result)
                )
                smaller_set = set(smaller)
                result = tuple(i for i in larger if i in smaller_set)
                if not result:
                    return ()
        return result

    def _all_cached(self, literals: tuple[str, ...]) -> bool:
        if not literals:
            return False
        with self._lock:
            return all(term in self._entries for term in literals)

    def _filter_candidates(
        self,
        result: tuple[int, ...],
        literals: tuple[str, ...],
        normalized: Callable[[int], str],
        checkpoint: Checkpoint,
    ) -> tuple[int, ...]:
        """Filter an already narrowed candidate set without polluting _entries."""
        with self._lock:
            documents = self._documents
        kept: list[int] = []
        for offset, index in enumerate(result):
            if checkpoint and offset % 128 == 0:
                checkpoint()
            doc = documents[index] if documents is not None else normalized(index)
            if any(term in doc for term in literals):
                kept.append(index)
        return tuple(kept)

    def _group_postings(
        self,
        literals: tuple[str, ...],
        count: int,
        normalized: Callable[[int], str],
        checkpoint: Checkpoint,
    ) -> tuple[int, ...] | None:
        if not literals or len(literals) > _MAX_ALTERNATIVES:
            return None
        for term in literals:
            if not term or len(term) > 256:
                return None
        if len(literals) == 1:
            if checkpoint:
                checkpoint()
            return self._postings(literals[0], count, normalized, checkpoint)
        combined: set[int] = set()
        for term in literals:
            if checkpoint:
                checkpoint()
            positions = self._postings(term, count, normalized, checkpoint)
            if positions is None:
                return None
            combined.update(positions)
            if len(combined) > _MAX_POSITIONS:
                return None
        return tuple(sorted(combined))

    def _postings(
        self,
        term: str,
        count: int,
        normalized: Callable[[int], str],
        checkpoint: Checkpoint,
    ) -> tuple[int, ...] | None:
        with self._lock:
            if term in self._entries:
                self._entries.move_to_end(term)
                return self._entries[term]
            documents = self._documents

        # Scan outside the lock. Cancellation must never publish a partial list.
        # Retain at most one bounded array of references to the library's strings.
        limit = min(count // 2, _MAX_POSITIONS)
        result: tuple[int, ...] | None = None
        captured: tuple[str, ...] | None = None
        if native is not None and count <= _MAX_POSITIONS:
            result, captured = native.document_postings(
                documents, normalized, count, term, limit, checkpoint
            )
        else:
            matches = []
            for index in range(count):
                if checkpoint and index % 128 == 0:
                    checkpoint()
                if term in normalized(index):
                    matches.append(index)
                    if len(matches) > limit:
                        break
            else:
                result = tuple(matches)

        with self._lock:
            if self._documents is None:
                self._documents = captured
            if term in self._entries:
                return self._entries[term]
            self._entries[term] = result
            self._positions += len(result or ())
            while len(self._entries) > _MAX_TERMS or self._positions > _MAX_POSITIONS:
                _, removed = self._entries.popitem(last=False)
                self._positions -= len(removed or ())
        return result
