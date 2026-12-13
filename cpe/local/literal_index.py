"""Demand-built document postings for one immutable normalized library."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable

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

    def candidates(
        self,
        terms: Iterable[str],
        count: int,
        normalized: Callable[[int], str],
        checkpoint: Checkpoint = None,
    ) -> tuple[int, ...] | None:
        if count < _MIN_DOCUMENTS:
            return None
        literals = tuple(dict.fromkeys(terms))
        if not literals or len(literals) > _MAX_ALTERNATIVES:
            return None
        combined: set[int] = set()
        for term in literals:
            if checkpoint:
                checkpoint()
            if not term or len(term) > 256:
                return None
            positions = self._postings(term, count, normalized, checkpoint)
            if positions is None:
                return None
            if len(literals) == 1:
                return positions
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

        # Scan outside the lock. Cancellation must never publish a partial list.
        matches = []
        limit = min(count // 2, _MAX_POSITIONS)
        result = None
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
            if term in self._entries:
                return self._entries[term]
            self._entries[term] = result
            self._positions += len(result or ())
            while len(self._entries) > _MAX_TERMS or self._positions > _MAX_POSITIONS:
                _, removed = self._entries.popitem(last=False)
                self._positions -= len(removed or ())
        return result
