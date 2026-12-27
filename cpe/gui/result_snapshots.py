"""Bounded, independently pinned panel results retained only in Python memory."""

from __future__ import annotations

import copy
import json
import secrets
import threading
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple

from cpe.export.deferred import (
    DEFERRED_RECORD_TYPES,
    DeferredRecord,
    RawJsonRecord,
)
from cpe.export.evidence import restore_row_evidence, shallow_compact_row
from cpe.export.record_size import snapshot_strings
from cpe.gui.search_session import GROUPS, PAGE_ROWS
from cpe.gui.sort_scope import SORTS, era_year
from cpe.local.txt import manifest_path

_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


class _RowRef(NamedTuple):
    row_id: str | None
    group: str
    year: int | float | None
    display_start: int
    display_end: int
    record_start: int
    record_end: int


def _sort_refs(refs: Sequence[_RowRef], order: str) -> list[_RowRef]:
    """Sort lightweight row refs using the exact era order from search_session."""
    if order == "source":
        return list(refs)
    direction = -1 if order == "era-desc" else 1

    def key(item: tuple[int, _RowRef]) -> tuple[int, float, int]:
        index, ref = item
        if ref.year is None:
            return 1, 0.0, index
        return 0, direction * ref.year, index

    return [ref for _, ref in sorted(enumerate(refs), key=key)]


class _LazyExportRows:
    """Sized, re-iterable row stream backed by retained snapshot buffers."""

    def __init__(
        self,
        refs: tuple[_RowRef, ...],
        display_buffer: bytes,
        record_buffer: bytes,
        deferred_records: tuple[DeferredRecord, ...],
    ) -> None:
        self._refs = refs
        self._display_buffer = display_buffer
        self._record_buffer = record_buffer
        self._deferred_records = deferred_records

    def __len__(self) -> int:
        return len(self._refs)

    def _decode_batch(
        self, refs_slice: Sequence[_RowRef], *, raw_records: bool
    ) -> list[dict[str, Any]]:
        display_buffer = self._display_buffer
        record_buffer = self._record_buffer
        deferred_records = self._deferred_records
        display_payload = (
            b"["
            + b",".join(
                display_buffer[ref.display_start : ref.display_end]
                for ref in refs_slice
            )
            + b"]"
        )
        decoded_display = json.loads(display_payload)
        if raw_records:
            for idx, ref in enumerate(refs_slice):
                if ref.record_start >= 0:
                    decoded_display[idx]["record"] = RawJsonRecord(
                        record_buffer[ref.record_start : ref.record_end]
                    )
                elif ref.record_start == -2:
                    decoded_display[idx]["record"] = deferred_records[
                        ref.record_end
                    ].materialize()
        else:
            rec_indices: list[int] = []
            rec_slices: list[bytes] = []
            for idx, ref in enumerate(refs_slice):
                if ref.record_start >= 0:
                    rec_indices.append(idx)
                    rec_slices.append(record_buffer[ref.record_start : ref.record_end])
                elif ref.record_start == -2:
                    decoded_display[idx]["record"] = deferred_records[
                        ref.record_end
                    ].materialize()
            if rec_slices:
                decoded_records = json.loads(b"[" + b",".join(rec_slices) + b"]")
                for idx, record in zip(rec_indices, decoded_records, strict=True):
                    decoded_display[idx]["record"] = record
        return [restore_row_evidence(row, deep_copy=False) for row in decoded_display]

    def iter_export_rows(self) -> Iterator[dict[str, Any]]:
        """Yield rows in batches with pre-encoded canonical records untouched."""
        refs = self._refs
        for start in range(0, len(refs), PAGE_ROWS):
            yield from self._decode_batch(
                refs[start : start + PAGE_ROWS], raw_records=True
            )

    def __iter__(self) -> Iterator[dict[str, Any]]:
        refs = self._refs
        for start in range(0, len(refs), PAGE_ROWS):
            yield from self._decode_batch(
                refs[start : start + PAGE_ROWS], raw_records=False
            )


class SnapshotError(ValueError):
    """A panel cannot be retained without losing an existing pinned snapshot."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class FrozenDict(dict[str, Any]):
    """A read-only mapping shared by panels from one library snapshot."""

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenDict:
        return self

    def __setitem__(self, key: str, value: Any) -> None:
        raise TypeError("shared provenance is immutable")

    def __delitem__(self, key: str) -> None:
        raise TypeError("shared provenance is immutable")

    def clear(self) -> None:
        raise TypeError("shared provenance is immutable")

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("shared provenance is immutable")

    def pop(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("shared provenance is immutable")

    def popitem(self) -> tuple[str, Any]:
        raise TypeError("shared provenance is immutable")

    def setdefault(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("shared provenance is immutable")


class SharedInputs(tuple[FrozenDict, ...]):
    """Captured input metadata shared by every panel from one library snapshot."""

    def __new__(cls, entries: Iterable[Mapping[str, Any]]) -> SharedInputs:
        return super().__new__(cls, (FrozenDict(entry) for entry in entries))

    def __deepcopy__(self, memo: dict[int, Any]) -> SharedInputs:
        return self

    @cached_property
    def by_id(self) -> Mapping[str, tuple[FrozenDict, ...]]:
        grouped: dict[str, list[FrozenDict]] = {}
        for item in self:
            text_id = item.get("text_id")
            if isinstance(text_id, str):
                grouped.setdefault(text_id, []).append(item)
        return {key: tuple(items) for key, items in grouped.items()}

    @cached_property
    def unique_paths(self) -> tuple[Path, ...]:
        paths: list[Path] = []
        seen_raw_paths: set[str] = set()
        seen_parents: set[Path] = set()
        for entry in self:
            raw_path = entry.get("path")
            if (
                isinstance(raw_path, str)
                and raw_path
                and raw_path not in seen_raw_paths
            ):
                seen_raw_paths.add(raw_path)
                source_path = Path(raw_path)
                paths.append(source_path)
                paths.append(manifest_path(source_path))
                parent = source_path.parent
                if parent not in seen_parents:
                    seen_parents.add(parent)
                    paths.extend(
                        (
                            parent / "manifest.json",
                            parent / "sources.toml",
                            parent / "variants.toml",
                        )
                    )
            for key in ("manifest", "manifest_path", "variants", "variants_path"):
                extra = entry.get(key)
                if isinstance(extra, str) and extra:
                    paths.append(Path(extra))
        return tuple(dict.fromkeys(paths))


def _json_size(value: Any) -> int:
    rows = value.get("rows") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not rows:
        return len(_JSON_ENCODER.encode(value).encode("utf-8"))
    # Count the same compact JSON bytes in bounded batches. Only separators
    # between batches need to be added to the encoded array contents.
    size = len(_JSON_ENCODER.encode({**value, "rows": []}).encode("utf-8"))
    for start in range(0, len(rows), PAGE_ROWS):
        batch = rows[start : start + PAGE_ROWS]
        size += len(_JSON_ENCODER.encode(batch).encode("utf-8")) - 2
        if start:
            size += 1
    return size


class PreparedSnapshot:
    """One isolated snapshot built outside any lock and committed at most once.

    Building encodes compact rows once into immutable UTF-8 display and record
    byte buffers indexed by per-row offsets, and measures the panel from those
    lengths, avoiding both per-row deep copies and throwaway sizing dumps.
    Callers build it before taking the store lock (or their own lock around a
    generation check), so Stop and other panels' reads do not wait on that work.
    A second commit would retain one snapshot_id for two results, so commit
    refuses it.
    """

    __slots__ = (
        "committed",
        "deferred_records",
        "display_buffer",
        "pagination",
        "record_buffer",
        "row_index",
        "size",
        "snapshot",
        "snapshot_id",
    )

    def __init__(
        self,
        snapshot_id: str,
        snapshot: dict[str, Any],
        size: int,
        *,
        display_buffer: bytes = b"",
        record_buffer: bytes = b"",
        deferred_records: tuple[DeferredRecord, ...] = (),
        row_index: tuple[_RowRef, ...] = (),
        pagination: dict[str, Any] | None = None,
    ) -> None:
        self.snapshot_id = snapshot_id
        self.snapshot = snapshot
        self.size = size
        self.display_buffer = display_buffer
        self.record_buffer = record_buffer
        self.deferred_records = deferred_records
        self.row_index = row_index
        self.pagination: dict[str, Any] = (
            pagination
            if pagination is not None
            else {
                "counts": {"likely": 0, "less": 0},
                "dated_counts": {"likely": 0, "less": 0},
                "era_kinds": [],
            }
        )
        self.committed = False


@dataclass
class _Entry:
    snapshot: dict[str, Any]
    size: int
    display_buffer: bytes = b""
    record_buffer: bytes = b""
    deferred_records: tuple[DeferredRecord, ...] = ()
    row_index: tuple[_RowRef, ...] = ()
    pagination: dict[str, Any] = field(default_factory=dict)
    pins: int = 0
    retired: bool = False
    displayed: bool = False
    page_orders: dict[str, tuple[str, list[_RowRef]]] = field(default_factory=dict)

    @cached_property
    def row_refs_by_id(self) -> dict[str, _RowRef]:
        index: dict[str, _RowRef] = {}
        for ref in self.row_index:
            if ref.row_id is not None:
                index.setdefault(ref.row_id, ref)
        return index

    @cached_property
    def inputs_by_id(self) -> Mapping[str, Sequence[Mapping[str, Any]]]:
        inputs = self.snapshot.get("inputs")
        if isinstance(inputs, SharedInputs):
            return inputs.by_id
        index: dict[str, list[Mapping[str, Any]]] = {}
        for item in inputs or ():
            if isinstance(item, Mapping) and isinstance(item.get("text_id"), str):
                index.setdefault(item["text_id"], []).append(item)
        return index


class ResultSnapshotStore:
    """Copy at both boundaries so UI sorting and callers cannot change evidence."""

    def __init__(
        self, *, max_snapshots: int = 8, max_bytes: int = 64 * 1024 * 1024
    ) -> None:
        if (
            type(max_snapshots) is not int
            or max_snapshots < 1
            or type(max_bytes) is not int
            or max_bytes < 1
        ):
            raise ValueError("snapshot budgets must be positive integers")
        self._max_snapshots = max_snapshots
        self._max_bytes = max_bytes
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.RLock()

    @property
    def max_bytes(self) -> int:
        """The most serialized bytes that all retained snapshots may use."""
        return self._max_bytes

    def prepare(
        self,
        source_id: str,
        answer: Mapping[str, Any],
        *,
        request: Mapping[str, Any] | None = None,
        panel_id: str = "",
        generation: int | None = None,
    ) -> PreparedSnapshot:
        """Build one isolated snapshot and its serialized size without retaining it.

        This reads no store state and must stay outside the store lock. Rows
        over the byte budget stop the build; every commit refuses the result.
        """
        if not isinstance(source_id, str) or not source_id or "error" in answer:
            raise SnapshotError("bad_request")
        if generation is not None and type(generation) is not int:
            raise SnapshotError("bad_request")
        raw_rows = answer.get("rows")
        if raw_rows is None:
            raw_items: list[tuple[str, dict[str, Any]]] = []
            for group in ("likely", "less"):
                group_rows = answer.get(group, [])
                if not isinstance(group_rows, (list, tuple)) or not all(
                    isinstance(row, dict) for row in group_rows
                ):
                    raise SnapshotError("bad_request")
                raw_items.extend((group, row) for row in group_rows)
        else:
            if not isinstance(raw_rows, (list, tuple)) or not all(
                isinstance(row, dict) for row in raw_rows
            ):
                raise SnapshotError("bad_request")
            raw_items = []
            for item in raw_rows:
                group = item.get("group", "likely")
                if group not in {"likely", "less"}:
                    raise SnapshotError("bad_request")
                raw_items.append((group, item))

        # Copy non-row metadata once; rows are compacted shallowly and encoded
        # once into immutable offset-indexed UTF-8 display and record buffers so
        # preparation neither deep-copies row trees nor runs a second sizing
        # dump, and era-sorted pages decode only the requested display rows.
        skip_keys = {"rows", "likely", "less"}
        if request is not None:
            skip_keys.add("query")
        snapshot = {
            key: copy.deepcopy(value)
            for key, value in answer.items()
            if key not in skip_keys
        }
        source = snapshot.get("source", {"name": source_id})
        query = request if request is not None else snapshot.get("query", {})
        if not isinstance(source, dict) or not isinstance(query, Mapping):
            raise SnapshotError("bad_request")

        display_parts: list[bytes] = []
        record_parts: list[bytes] = []
        deferred_list: list[DeferredRecord] = []
        row_refs: list[_RowRef] = []
        group_counts = {"likely": 0, "less": 0}
        dated_counts = {"likely": 0, "less": 0}
        era_kinds: set[str] = set()
        display_offset = 0
        record_offset = 0
        row_bytes = 0
        measure = snapshot_strings()
        for index, (group, item) in enumerate(raw_items):
            compacted = shallow_compact_row(item, group)
            group_counts[group] += 1
            year = era_year(compacted)
            if year is not None:
                dated_counts[group] += 1
                era_obj = compacted.get("era")
                if isinstance(era_obj, Mapping):
                    kind = era_obj.get("kind")
                    if isinstance(kind, str) and kind:
                        era_kinds.add(kind)
            raw_id = compacted.get("id")
            has_record = "record" in compacted
            if has_record:
                record_value = compacted.pop("record")
                if isinstance(record_value, DEFERRED_RECORD_TYPES):
                    record_start = -2
                    record_end = len(deferred_list)
                    deferred_list.append(record_value)
                    record_size = record_value.serialized_bytes(measure)
                else:
                    record_bytes = _JSON_ENCODER.encode(record_value).encode("utf-8")
                    record_parts.append(record_bytes)
                    record_start = record_offset
                    record_offset += len(record_bytes)
                    record_end = record_offset
                    record_size = len(record_bytes)
            else:
                record_start = -1
                record_end = -1
                record_size = 0
            display_bytes = _JSON_ENCODER.encode(compacted).encode("utf-8")
            display_parts.append(display_bytes)
            display_start = display_offset
            display_offset += len(display_bytes)
            display_end = display_offset
            row_refs.append(
                _RowRef(
                    row_id=raw_id if isinstance(raw_id, str) else None,
                    group=group,
                    year=year,
                    display_start=display_start,
                    display_end=display_end,
                    record_start=record_start,
                    record_end=record_end,
                )
            )
            row_bytes += len(display_bytes)
            if has_record:
                row_bytes += (10 if len(display_bytes) > 2 else 9) + record_size
            if index:
                row_bytes += 1
            if row_bytes > self._max_bytes:
                # No commit can retain these rows. Return only their size, not
                # an error: callers check for a stopped search or a replaced
                # panel first, and commit then reports storage_limit.
                return PreparedSnapshot("", {}, row_bytes)
        display_buffer = b"".join(display_parts)
        record_buffer = b"".join(record_parts)
        deferred_records = tuple(deferred_list)

        snapshot.update(
            source_id=source_id,
            panel_id=panel_id or source_id,
            query=copy.deepcopy(dict(request)) if request is not None else dict(query),
            generation=generation,
            source=source,
            rows=[],
        )
        if "counts" not in snapshot and not snapshot.get("source", {}).get(
            "external_only"
        ):
            likely_count = group_counts["likely"]
            total_count = len(raw_items)
            snapshot["counts"] = {
                "likely": likely_count,
                "less": total_count - likely_count,
                "total": total_count,
            }
        snapshot_id = "gui_" + secrets.token_urlsafe(18)
        snapshot["snapshot_id"] = snapshot_id
        # Shared library provenance is one object referenced by many panels; it
        # is not panel-specific storage and must not be serialized per panel.
        meta_size = _json_size(
            {
                key: value
                for key, value in snapshot.items()
                if not isinstance(value, SharedInputs)
            }
        )
        pagination = {
            "counts": group_counts,
            "dated_counts": dated_counts,
            "era_kinds": sorted(era_kinds),
        }
        return PreparedSnapshot(
            snapshot_id,
            snapshot,
            meta_size + row_bytes,
            display_buffer=display_buffer,
            record_buffer=record_buffer,
            deferred_records=deferred_records,
            row_index=tuple(row_refs),
            pagination=pagination,
        )

    def _retain(self, prepared: PreparedSnapshot, *, displayed: bool) -> str:
        """Store a prepared snapshot; the caller holds the lock and has made room."""
        prepared.committed = True
        self._entries[prepared.snapshot_id] = _Entry(
            prepared.snapshot,
            prepared.size,
            display_buffer=prepared.display_buffer,
            record_buffer=prepared.record_buffer,
            deferred_records=prepared.deferred_records,
            row_index=prepared.row_index,
            pagination=prepared.pagination,
            displayed=displayed,
        )
        return prepared.snapshot_id

    def _check_unused(self, prepared: PreparedSnapshot) -> None:
        if prepared.committed:
            raise SnapshotError("bad_request")
        if prepared.size > self._max_bytes:
            raise SnapshotError("storage_limit")

    def put(
        self,
        source_id: str,
        answer: Mapping[str, Any],
        *,
        request: Mapping[str, Any] | None = None,
        panel_id: str = "",
        generation: int | None = None,
        displayed: bool = False,
    ) -> str:
        prepared = self.prepare(
            source_id,
            answer,
            request=request,
            panel_id=panel_id,
            generation=generation,
        )
        return self.commit_replace("", prepared, displayed=displayed)

    def has(self, snapshot_id: str) -> bool:
        with self._lock:
            return snapshot_id in self._entries

    def commit_replace(
        self, snapshot_id: str, prepared: PreparedSnapshot, *, displayed: bool = False
    ) -> str:
        """Retain a prepared panel and retire snapshot_id in one locked step.

        Undisplayed unpinned entries (and snapshot_id first) are evicted only
        when the new entry then fits, so a storage_limit leaves every entry in
        place. A pinned snapshot_id stays readable until its export unpins it.
        """
        with self._lock:
            self._check_unused(prepared)
            removable = [
                key
                for key, entry in self._entries.items()
                if not entry.pins and (key == snapshot_id or not entry.displayed)
            ]
            if snapshot_id in removable:
                removable.remove(snapshot_id)
                removable.insert(0, snapshot_id)
            count = len(self._entries) + 1
            retained = (
                sum(entry.size for entry in self._entries.values()) + prepared.size
            )
            evict = []
            for key in removable:
                if count <= self._max_snapshots and retained <= self._max_bytes:
                    break
                evict.append(key)
                count -= 1
                retained -= self._entries[key].size
            if count > self._max_snapshots or retained > self._max_bytes:
                raise SnapshotError("storage_limit")
            for key in evict:
                del self._entries[key]
            new_id = self._retain(prepared, displayed=displayed)
            if snapshot_id:
                self.clear(snapshot_id)
            return new_id

    def commit_generation(
        self, prepared: PreparedSnapshot, *, displayed: bool = True
    ) -> str:
        """Retain this panel and retire the previous generation in one commit.

        The new snapshot is built and checked before any old entry is removed.
        A storage_limit therefore leaves the displayed panels (and their export
        pins) intact instead of trading them for a panel that cannot be stored.
        Pinned entries remain readable until their export releases them.
        """
        with self._lock:
            self._check_unused(prepared)
            pinned = {key for key, entry in self._entries.items() if entry.pins}
            retained = sum(self._entries[key].size for key in pinned) + prepared.size
            if len(pinned) + 1 > self._max_snapshots or retained > self._max_bytes:
                raise SnapshotError("storage_limit")
            for key in list(self._entries):
                entry = self._entries[key]
                if key in pinned:
                    entry.retired = True
                    entry.displayed = False
                else:
                    del self._entries[key]
            return self._retain(prepared, displayed=displayed)

    def _acquire_view(
        self, snapshot_id: str, sort: str
    ) -> (
        dict[str, str]
        | tuple[
            dict[str, Any],
            bytes,
            bytes,
            tuple[DeferredRecord, ...],
            tuple[_RowRef, ...],
        ]
    ):
        if sort not in SORTS:
            return {"error": "bad_sort"}
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None:
                return {"error": "snapshot_not_found"}
            self._entries.move_to_end(snapshot_id)
            retained = entry.snapshot
            display_buffer = entry.display_buffer
            record_buffer = entry.record_buffer
            deferred_records = entry.deferred_records
            row_index = entry.row_index
        ordered_refs: list[_RowRef] = []
        for group in ("likely", "less"):
            ordered_refs.extend(
                _sort_refs([ref for ref in row_index if ref.group == group], sort)
            )
        return (
            retained,
            display_buffer,
            record_buffer,
            deferred_records,
            tuple(ordered_refs),
        )

    def _view(
        self,
        snapshot_id: str,
        sort: str = "source",
        *,
        include_records: bool = True,
    ) -> dict[str, Any]:
        acquired = self._acquire_view(snapshot_id, sort)
        if isinstance(acquired, dict):
            return acquired
        retained, display_buffer, record_buffer, deferred_records, ordered_refs = (
            acquired
        )
        # Replacement and eviction never mutate an acquired payload. Decoding
        # and copying here keeps unrelated reads and retirement lock-free.
        if include_records:
            snapshot = copy.deepcopy(retained)
        else:
            snapshot = {
                key: copy.deepcopy(value)
                for key, value in retained.items()
                if key != "rows"
            }
        ordered_rows: list[dict[str, Any]] = []
        if ordered_refs:
            display_payload = (
                b"["
                + b",".join(
                    display_buffer[ref.display_start : ref.display_end]
                    for ref in ordered_refs
                )
                + b"]"
            )
            decoded_display = json.loads(display_payload)
            if include_records:
                rec_indices: list[int] = []
                rec_slices: list[bytes] = []
                for idx, ref in enumerate(ordered_refs):
                    if ref.record_start >= 0:
                        rec_indices.append(idx)
                        rec_slices.append(
                            record_buffer[ref.record_start : ref.record_end]
                        )
                    elif ref.record_start == -2:
                        decoded_display[idx]["record"] = deferred_records[
                            ref.record_end
                        ].materialize()
                if rec_slices:
                    decoded_records = json.loads(b"[" + b",".join(rec_slices) + b"]")
                    for idx, record in zip(rec_indices, decoded_records, strict=True):
                        decoded_display[idx]["record"] = record
            ordered_rows = [
                restore_row_evidence(row, deep_copy=True) for row in decoded_display
            ]
        snapshot["rows"] = ordered_rows
        snapshot["sort"] = sort
        return snapshot

    def get(self, snapshot_id: str, sort: str = "source") -> dict[str, Any]:
        return self._view(snapshot_id, sort, include_records=True)

    def export_stream(self, snapshot_id: str, sort: str = "source") -> dict[str, Any]:
        """Return metadata and a lazy row stream without decoding any rows yet."""
        acquired = self._acquire_view(snapshot_id, sort)
        if isinstance(acquired, dict):
            return acquired
        retained, display_buffer, record_buffer, deferred_records, ordered_refs = (
            acquired
        )
        snapshot = {key: value for key, value in retained.items() if key != "rows"}
        snapshot["rows"] = _LazyExportRows(
            ordered_refs, display_buffer, record_buffer, deferred_records
        )
        snapshot["sort"] = sort
        return snapshot

    def continuation_metadata(self, snapshot_id: str) -> dict[str, Any] | None:
        """Copy the active cursor and search inputs without decoding any rows."""
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None or entry.retired:
                return None
            retained = entry.snapshot
        keys = (
            "source_id",
            "generation",
            "query",
            "continuation",
            "normalization",
            "settings",
        )
        return {key: copy.deepcopy(retained.get(key)) for key in keys}

    def continuation_identities(self, snapshot_id: str) -> tuple[str, ...]:
        """Return stored continuation identity strings without copying row payloads."""
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None:
                return ()
            self._entries.move_to_end(snapshot_id)
            continuation = entry.snapshot.get("continuation") or {}
            identities = continuation.get("identities") or ()
            return tuple(str(item) for item in identities)

    def present(self, snapshot_id: str, sort: str = "source") -> dict[str, Any]:
        snapshot = self._view(snapshot_id, sort, include_records=False)
        if "error" in snapshot:
            return snapshot
        rows = snapshot.pop("rows")
        for group in ("likely", "less"):
            snapshot[group] = [row for row in rows if row["group"] == group]
        return snapshot

    def page(
        self, snapshot_id: str, group: str, start: int, sort: str
    ) -> dict[str, Any]:
        """Return one display slice without sending canonical export records."""
        if group not in GROUPS or type(start) is not int or start < 0:
            return {"error": "bad_request"}
        if sort not in SORTS:
            return {"error": "bad_sort"}
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None:
                return {"error": "snapshot_not_found"}
            self._entries.move_to_end(snapshot_id)
            cached = entry.page_orders.get(group)
            display_buffer = entry.display_buffer
            row_index = entry.row_index
        if cached is not None and cached[0] == sort:
            ordered_refs = cached[1]
        else:
            ordered_refs = _sort_refs(
                [ref for ref in row_index if ref.group == group], sort
            )
            with self._lock:
                # Keep only the last order for each group; refs are tiny tuples
                # pointing into the immutable UTF-8 display buffer.
                if self._entries.get(snapshot_id) is entry:
                    entry.page_orders[group] = (sort, ordered_refs)
        slice_refs = ordered_refs[start : start + PAGE_ROWS]
        if not slice_refs:
            return {"rows": []}
        payload = (
            b"["
            + b",".join(
                display_buffer[ref.display_start : ref.display_end]
                for ref in slice_refs
            )
            + b"]"
        )
        # The default evidence prose is the same for every row and the window
        # shows none of it; exports and saved rows still restore it.
        return {"rows": json.loads(payload)}

    def select_row(
        self, snapshot_id: str, row_id: str, *, context_only: bool = False
    ) -> dict[str, Any]:
        """Copy one result with its submitted query and provenance."""
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None:
                return {"error": "snapshot_not_found"}
            self._entries.move_to_end(snapshot_id)
            retained = entry.snapshot
            display_buffer = entry.display_buffer
            record_buffer = entry.record_buffer
            deferred_records = entry.deferred_records
        ref = entry.row_refs_by_id.get(row_id)
        if ref is None:
            return {"error": "snapshot_not_found"}
        if context_only:
            if ref.record_start == -2:
                record: Any = deferred_records[ref.record_end].context_record()
            elif ref.record_start >= 0:
                record = json.loads(record_buffer[ref.record_start : ref.record_end])
            else:
                record = None
            text_id = record.get("text_id") if isinstance(record, Mapping) else None
            inputs = (
                list(entry.inputs_by_id.get(text_id, ()))
                if isinstance(text_id, str)
                else []
            )
            return {
                "source_id": retained["source_id"],
                "rows": [{"record": record}],
                "inputs": copy.deepcopy(inputs),
            }
        row = json.loads(display_buffer[ref.display_start : ref.display_end])
        if ref.record_start == -2:
            row["record"] = deferred_records[ref.record_end].materialize()
        elif ref.record_start >= 0:
            row["record"] = json.loads(record_buffer[ref.record_start : ref.record_end])
        selected: dict[str, Any] = {
            key: retained[key]
            for key in (
                "source_id",
                "snapshot_id",
                "query",
                "normalization",
                "settings",
                "engine_version",
                "pattern_file_sha256",
            )
            if key in retained
        }
        if isinstance(row.get("text_id"), str):
            selected["inputs"] = list(entry.inputs_by_id.get(row["text_id"], ()))
        copied = copy.deepcopy(selected)
        copied["rows"] = [restore_row_evidence(row, deep_copy=True)]
        return copied

    def pin(self, snapshot_id: str) -> bool:
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None:
                return False
            entry.pins += 1
            return True

    def unpin(self, snapshot_id: str) -> bool:
        with self._lock:
            entry = self._entries.get(snapshot_id)
            if entry is None or not entry.pins:
                return False
            entry.pins -= 1
            if entry.retired and not entry.pins:
                del self._entries[snapshot_id]
            return True

    def clear(self, snapshot_id: str = "") -> int:
        """Retire displayed results while preserving any in-flight export pins."""
        with self._lock:
            keys = [snapshot_id] if snapshot_id else list(self._entries)
            count = 0
            for key in keys:
                entry = self._entries.get(key)
                if entry is None:
                    continue
                count += 1
                if entry.pins:
                    entry.retired = True
                    entry.displayed = False
                else:
                    del self._entries[key]
            return count

    def replace(
        self,
        snapshot_id: str,
        source_id: str,
        answer: Mapping[str, Any],
        *,
        request: Mapping[str, Any] | None = None,
        panel_id: str = "",
        generation: int | None = None,
        displayed: bool = False,
    ) -> str:
        prepared = self.prepare(
            source_id,
            answer,
            request=request,
            panel_id=panel_id,
            generation=generation,
        )
        return self.commit_replace(snapshot_id, prepared, displayed=displayed)
