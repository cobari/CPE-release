"""Bounded ITKC search sessions for the GUI bridge.

The session owns the frozen query and the three first-page collection batches.
Each explicit advance adds one collection; the bridge receives metadata only,
and page reads transfer at most one bounded group slice from an immutable
revision. No later offset is requested and no provider-wide end is claimed.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from cpe.diagnostics import log_failure
from cpe.gui import online
from cpe.gui.sort_scope import SORTS, date_coverage, era_year
from cpe.itkc import adapter
from cpe.match.engine import Settings

TOTAL_COLLECTIONS = len(adapter.COLLECTIONS)
PAGE_ROWS = 100
GROUPS = ("likely", "less")


def _concat_json_array_bytes(prev: int, batch: int) -> int:
    """Exact inner UTF-8 byte length when concatenating two compact JSON arrays."""
    if not batch:
        return prev
    return prev + 1 + batch if prev else batch


@dataclass(frozen=True)
class Snapshot:
    revision: int
    completed: int
    likely: tuple[dict[str, Any], ...]
    less: tuple[dict[str, Any], ...]
    source: tuple[dict[str, Any], ...]
    state: str
    likely_bytes: int = field(default=0, repr=False, compare=False)
    less_bytes: int = field(default=0, repr=False, compare=False)
    source_bytes: int = field(default=0, repr=False, compare=False)
    coverage: dict[str, Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # A revision's rows never change after publication (readers deep-copy
        # them), so their date coverage is derived once here instead of on
        # every page() and metadata() call. Mutating a published row in place
        # would leave this count stale.
        object.__setattr__(self, "coverage", date_coverage(self.likely, self.less))


def _decorate_rows(
    answer: dict[str, Any], collection: str, batch: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    likely = [copy.deepcopy(row) for row in answer.get("likely", [])]
    less = [copy.deepcopy(row) for row in answer.get("less", [])]
    position = 0
    for group in (likely, less):
        for row in group:
            position += 1
            row["result_id"] = f"itkc:{collection}:{batch}:{position:06d}"
    return likely, less


def sorted_rows(rows: Sequence[dict[str, Any]], order: str) -> list[dict[str, Any]]:
    """Source order is stable; era orders put unknown years last in both directions."""
    if order == "source":
        return list(rows)
    direction = -1 if order == "era-desc" else 1

    def key(item: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        index, row = item
        year = era_year(row)
        if year is None:
            return 1, 0.0, index
        return 0, direction * year, index

    return [row for _, row in sorted(enumerate(rows), key=key)]


class ItkcSearchSession:
    """One active ITKC session with immutable batch revisions."""

    def __init__(
        self,
        job_id: str,
        request: dict[str, Any],
        settings: Settings,
        client: Any,
        generation: int,
        current_generation: Callable[[int], bool],
        *,
        analyzer: Callable[..., dict[str, Any]] | None = None,
        sizer: Callable[[Any], int] | None = None,
    ) -> None:
        self.id = job_id
        self._request = copy.deepcopy(request)
        self._settings = copy.deepcopy(settings)
        self._client = client
        self._generation = generation
        self._current_generation = current_generation
        self._analyzer = analyzer or partial(online.search_itkc, include_records=True)
        self._sizer = sizer
        self._lock = threading.RLock()
        self._snapshot_lock = threading.Lock()
        self._cancelled = threading.Event()
        self._state = "paused"
        self._error = ""
        self._revision = 0
        self._completed = 0
        self._snapshots: dict[int, Snapshot] = {0: Snapshot(0, 0, (), (), (), "paused")}
        self._sorted_cache: dict[tuple[int, str, str], list[dict[str, Any]]] = {}

    def _checkpoint(self) -> None:
        if self._cancelled.is_set() or not self._current_generation(self._generation):
            self._cancelled.set()
            raise InterruptedError("superseded ITKC session")

    def cancel(self) -> None:
        with self._snapshot_lock:
            self._cancelled.set()
            self._state = "cancelled"
            self._error = "search_cancelled"

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def completed(self) -> int:
        return self._completed

    @property
    def generation(self) -> int:
        return self._generation

    def _current_snapshot(self) -> Snapshot:
        return self._snapshots[self._revision]

    def _state_now(self) -> str:
        if self._cancelled.is_set():
            return "cancelled"
        if self._completed >= TOTAL_COLLECTIONS:
            return "complete"
        return self._state

    def _next_collection(self, completed: int) -> str | None:
        return adapter.COLLECTIONS[completed] if completed < TOTAL_COLLECTIONS else None

    def _metadata_for(self, snapshot: Snapshot, *, current: bool) -> dict[str, Any]:
        state = self._state_now() if current else snapshot.state
        collections = [copy.deepcopy(item) for item in snapshot.source]
        answer: dict[str, Any] = {
            "id": self.id,
            "state": state,
            "revision": snapshot.revision,
            "completed": snapshot.completed,
            "total": TOTAL_COLLECTIONS,
            "next_collection": self._next_collection(snapshot.completed),
            "source": {"name": "itkc", "collections": collections},
            "counts": {"likely": len(snapshot.likely), "less": len(snapshot.less)},
            **copy.deepcopy(snapshot.coverage),
            "warnings": [],
        }
        if current and self._error and state == "failed":
            answer["error"] = self._error
        return answer

    def metadata(self) -> dict[str, Any]:
        with self._snapshot_lock:
            return self._metadata_for(self._current_snapshot(), current=True)

    def _read_metadata(self, snapshot: Snapshot) -> dict[str, Any]:
        # A failed advance leaves the published revision readable. Top-level
        # errors make page and candidate readers reject valid rows.
        answer = self._metadata_for(
            snapshot, current=snapshot.revision == self._revision
        )
        if snapshot.revision and "error" in answer:
            answer["advance_error"] = answer.pop("error")
        return answer

    def revision_metadata(self, revision: int) -> dict[str, Any]:
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            return {"error": "bad_request"}
        with self._snapshot_lock:
            snapshot = self._snapshots.get(revision)
            if snapshot is None:
                return {"error": "bad_request"}
            return self._read_metadata(snapshot)

    def _cancel_metadata_locked(self) -> dict[str, Any]:
        with self._snapshot_lock:
            self._cancelled.set()
            self._state = "cancelled"
            self._error = "search_cancelled"
            return self._metadata_for(self._current_snapshot(), current=True)

    def _fail_metadata_locked(self, error: str) -> dict[str, Any]:
        with self._snapshot_lock:
            self._state = "failed"
            self._error = error
            return self._metadata_for(self._current_snapshot(), current=True)

    def _step_locked(self) -> dict[str, Any]:
        try:
            self._checkpoint()
        except InterruptedError:
            return self._cancel_metadata_locked()
        if self._completed >= TOTAL_COLLECTIONS:
            with self._snapshot_lock:
                self._state = "complete"
                return self._metadata_for(self._current_snapshot(), current=True)
        if self._cancelled.is_set():
            return self._cancel_metadata_locked()
        collection = adapter.COLLECTIONS[self._completed]
        try:
            answer = self._analyzer(
                self._request,
                self._client,
                self._settings,
                checkpoint=self._checkpoint,
                collections=(collection,),
            )
        except InterruptedError:
            return self._cancel_metadata_locked()
        except Exception:
            log_failure("_step_locked")
            return self._fail_metadata_locked("source_internal")
        if "error" in answer:
            return self._fail_metadata_locked(str(answer["error"]))
        try:
            self._checkpoint()
        except InterruptedError:
            return self._cancel_metadata_locked()
        source = answer.get("source", {}).get("collections", [])
        if not isinstance(source, list) or len(source) != 1:
            return self._fail_metadata_locked("source_internal")
        try:
            likely, less = _decorate_rows(answer, collection, self._completed)
            source_entry = copy.deepcopy(source[0])
            if self._sizer is not None:
                # Size only the newly fetched batch outside _snapshot_lock so
                # concurrent status/cancel/page calls never wait on JSON dumps.
                batch_likely_bytes = self._sizer(likely) - 2 if likely else 0
                batch_less_bytes = self._sizer(less) - 2 if less else 0
                batch_source_bytes = self._sizer([source_entry]) - 2
            else:
                batch_likely_bytes = 0
                batch_less_bytes = 0
                batch_source_bytes = 0
        except Exception:
            log_failure("_step_locked")
            return self._fail_metadata_locked("source_internal")
        with self._snapshot_lock:
            # Cancellation and publishing share this boundary so prepared rows
            # cannot become a new revision after the caller has stopped the job.
            try:
                self._checkpoint()
            except InterruptedError:
                self._cancelled.set()
                self._state = "cancelled"
                self._error = "search_cancelled"
                return self._metadata_for(self._current_snapshot(), current=True)
            previous = self._current_snapshot()
            snapshot = Snapshot(
                revision=previous.revision + 1,
                completed=previous.completed + 1,
                likely=previous.likely + tuple(likely),
                less=previous.less + tuple(less),
                source=tuple([*previous.source, source_entry]),
                state="complete"
                if previous.completed + 1 >= TOTAL_COLLECTIONS
                else "paused",
                likely_bytes=_concat_json_array_bytes(
                    previous.likely_bytes, batch_likely_bytes
                ),
                less_bytes=_concat_json_array_bytes(
                    previous.less_bytes, batch_less_bytes
                ),
                source_bytes=_concat_json_array_bytes(
                    previous.source_bytes, batch_source_bytes
                ),
            )
            self._revision = snapshot.revision
            self._completed = snapshot.completed
            self._snapshots[snapshot.revision] = snapshot
            self._state = snapshot.state
            self._error = ""
            return self._metadata_for(snapshot, current=True)

    def start(self) -> dict[str, Any]:
        with self._lock:
            return self._step_locked()

    def advance(self, generation: int) -> dict[str, Any]:
        if isinstance(generation, bool) or not isinstance(generation, int):
            return {"error": "bad_request"}
        if generation != self._generation:
            return {"error": "bad_request"}
        if not self._lock.acquire(blocking=False):
            return {"error": "source_internal"}
        try:
            with self._snapshot_lock:
                if not self._current_generation(generation):
                    self._cancelled.set()
                    self._state = "cancelled"
                    self._error = "search_cancelled"
                    return self._metadata_for(self._current_snapshot(), current=True)
                if (
                    self._cancelled.is_set()
                    or self._state == "cancelled"
                    or self._completed >= TOTAL_COLLECTIONS
                ):
                    return self._metadata_for(self._current_snapshot(), current=True)
            return self._step_locked()
        finally:
            self._lock.release()

    def rollback_to(self, revision: int) -> None:
        """Drop snapshots newer than `revision` when retaining them exceeds budget."""
        with self._snapshot_lock:
            previous = self._snapshots.get(revision)
            if previous is None:
                return
            for rev in [key for key in self._snapshots if key > revision]:
                del self._snapshots[rev]
            for cache_key in [key for key in self._sorted_cache if key[0] > revision]:
                del self._sorted_cache[cache_key]
            self._revision = previous.revision
            self._completed = previous.completed
            self._state = previous.state
            self._error = ""

    def _ordered_rows_locked(
        self, snapshot: Snapshot, group: str, sort: str
    ) -> list[dict[str, Any]]:
        key = (snapshot.revision, group, sort)
        ordered = self._sorted_cache.get(key)
        if ordered is None:
            source = snapshot.likely if group == "likely" else snapshot.less
            ordered = sorted_rows(source, sort)
            self._sorted_cache[key] = ordered
        return ordered

    def snapshot_for_export(
        self, revision: int, sort: str = "source"
    ) -> dict[str, Any]:
        """Copy the displayed revision without advancing or asking the provider."""
        from cpe.export.run_file import normalization_section, settings_section

        if type(revision) is not int or revision < 0 or sort not in SORTS:
            return {"error": "bad_request"}
        with self._snapshot_lock:
            snapshot = self._snapshots.get(revision)
            if snapshot is None:
                return {"error": "snapshot_not_found"}
            # The exported provenance keeps the session's status and error
            # fields even when another collection could not be fetched.
            answer = self._metadata_for(snapshot, current=revision == self._revision)
            groups = {
                group: self._ordered_rows_locked(snapshot, group, sort)
                for group in GROUPS
            }
        # The exporter trusts a panel's sort field. Use the same immutable
        # order as page() before attaching it, including ties and unknown years.
        answer.update(
            mode=self._request.get("mode", ""),
            query=copy.deepcopy(self._request),
            source_id="itkc",
            snapshot_id=f"{self.id}:{revision}",
            normalization=normalization_section(self._settings.normalization),
            settings=settings_section(self._settings),
            sort=sort,
            rows=[
                {**copy.deepcopy(row), "group": group}
                for group, items in groups.items()
                for row in items
            ],
        )
        return answer

    def select_row(self, revision: int, row_id: str) -> dict[str, Any]:
        """Copy only one displayed row and its shared provenance for saving a note."""
        from cpe.export.run_file import normalization_section, settings_section

        if (
            type(revision) is not int
            or revision < 0
            or not isinstance(row_id, str)
            or not row_id
        ):
            return {"error": "bad_request"}
        with self._snapshot_lock:
            snapshot = self._snapshots.get(revision)
            if snapshot is None:
                return {"error": "snapshot_not_found"}
            matched: dict[str, Any] | None = None
            for group, items in (
                ("likely", snapshot.likely),
                ("less", snapshot.less),
            ):
                for item in items:
                    if item.get("result_id") == row_id:
                        matched = {**copy.deepcopy(item), "group": group}
                        break
                if matched is not None:
                    break
            if matched is None:
                return {"error": "snapshot_not_found"}
            answer = self._read_metadata(snapshot)
            answer.update(
                mode=self._request.get("mode", ""),
                query=copy.deepcopy(self._request),
                source_id="itkc",
                snapshot_id=f"{self.id}:{revision}",
                normalization=normalization_section(self._settings.normalization),
                settings=settings_section(self._settings),
                rows=[matched],
            )
            return answer

    def page(
        self,
        revision: int,
        group: str,
        start: int = 0,
        sort: str = "source",
        *,
        include_records: bool = False,
        limit: int = PAGE_ROWS,
    ) -> dict[str, Any]:
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 0
            or group not in GROUPS
            or isinstance(start, bool)
            or not isinstance(start, int)
            or start < 0
            or sort not in SORTS
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= PAGE_ROWS
        ):
            return {"error": "bad_request"}
        with self._snapshot_lock:
            snapshot = self._snapshots.get(revision)
            if snapshot is None:
                return {"error": "bad_request"}
            ordered = self._ordered_rows_locked(snapshot, group, sort)
            answer = self._read_metadata(snapshot)
        page_slice = ordered[start : start + limit]
        if include_records:
            rows = copy.deepcopy(page_slice)
        else:
            rows = [
                {
                    key: copy.deepcopy(value)
                    for key, value in row.items()
                    if key != "record"
                }
                for row in page_slice
            ]
        answer.update({"group": group, "start": start, "rows": rows})
        return answer
