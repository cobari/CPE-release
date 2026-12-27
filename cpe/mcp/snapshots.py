"""Bounded search snapshots, cursor pages and shared MCP retention limits."""

from __future__ import annotations

import copy
import json
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, overload

from cpe.export.deferred import DEFERRED_RECORD_TYPES, DeferredRecord
from cpe.export.evidence import (
    _TEXT_VIEWS,
    copy_json_value,
    group_semantics,
    restore_row_evidence,
    shallow_compact_row,
)
from cpe.export.record_size import snapshot_strings
from cpe.gui.sort_scope import SORTS, date_coverage, era_year, sort_scope
from cpe.mcp.disclosure import DisclosurePolicy
from cpe.mcp.response import (
    _JSON_ENCODER,
    response_limit_error,
    wire_fragment_size,
    wire_size,
)
from cpe.mcp.sources import LOCAL_SOURCE_IDS, english_catalog

if TYPE_CHECKING:
    from cpe.gui.service import Library

DEFAULT_PAGE_SIZE = 20
DEFAULT_RETENTION_BYTES = 64 * 1024 * 1024
_SESSION_OVERHEAD = 128
_CURSOR_RESERVE = "x" * 64
_CURSOR_RETENTION = 128

_GROUP_SEMANTICS_BYTES: dict[str, int] = {
    group: len(
        f',"group_semantics":{_JSON_ENCODER.encode(group_semantics(group))}'.encode()
    )
    for group in ("likely", "less", "")
}
_TEXT_VIEWS_BYTES: int = len(
    f',"text_views":{_JSON_ENCODER.encode(_TEXT_VIEWS)}'.encode()
)


def _omitted_prose_bytes(row: Mapping[str, Any], group: str) -> int:
    extra = 0
    if "group_semantics" not in row:
        cached = _GROUP_SEMANTICS_BYTES.get(group)
        if cached is None:
            cached = len(
                f',"group_semantics":{_JSON_ENCODER.encode(group_semantics(group))}'.encode()
            )
        extra += cached
    if "text_views" not in row:
        extra += _TEXT_VIEWS_BYTES
    return extra


def valid_page_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100


def format_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    return f"{limit} bytes"


def json_size(value: Any) -> int:
    return len(_JSON_ENCODER.encode(value).encode("utf-8"))


_SORT_WARNINGS = frozenset(
    ("sort_kept_source_order", "sort_kept_server_order", "sort_received_sample_only")
)


def present_sort_scope(scope: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Split a ``sort_scope`` result into its MCP block and its warning code.

    The block gains ``message``, the English GUI notice for the same state, so a
    client reads the same partial-order disclosure a GUI user sees.
    """
    block = dict(scope)
    warning = block.pop("warning", None)
    key = block.get("notice")
    if isinstance(key, str):
        catalog = english_catalog()
        text = catalog.get(key, "")
        for name, value in (block.get("notice_params") or {}).items():
            if name in {"kind", "basis"}:
                value = catalog.get(f"sort.date_kind.{value}", "") if value else ""
            text = text.replace("{" + name + "}", str(value))
        if text:
            block["message"] = text
    return block, warning


def with_sort_warning(warnings: list[Any], warning: str | None) -> list[Any]:
    """Copy ``warnings`` keeping only the sort warning of the order now applied.

    A reordered snapshot inherits the previous order's warning; keeping it would
    report a partial sort on rows that are now in provider order, or the reverse.
    """
    kept = [
        copy_json_value(item)
        for item in warnings
        if not (isinstance(item, str) and item in _SORT_WARNINGS)
    ]
    if warning is not None:
        kept.append(warning)
    return kept


def public_continuation(continuation: Mapping[str, Any]) -> dict[str, Any]:
    """The provider page position a client sees, without the received identities."""
    return {
        key: continuation[key]
        for key in ("page", "max_pages", "page_size", "records", "total", "has_more")
        if key in continuation
    }


class _StoredRowRef(NamedTuple):
    group: str
    year: int | float | None
    start: int
    end: int
    size: int
    deferred: DeferredRecord | None


_EXPORT_BATCH_ROWS = 200


class _LazyMcpExportRows:
    """Sized, re-iterable row stream decoding MCP display_buffer in batches."""

    def __init__(
        self,
        stored: _StoredRows,
        indices: range | tuple[int, ...],
        *,
        copy_rows: bool,
        defer_records: bool,
    ) -> None:
        self._stored = stored
        self._indices = indices
        self._copy_rows = copy_rows
        self._defer_records = defer_records

    def __len__(self) -> int:
        return len(self._indices)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        indices = self._indices
        if not indices:
            return
        buf = self._stored.display_buffer
        refs = self._stored.refs
        has_deferred = self._stored.has_deferred
        copy_rows = self._copy_rows
        defer_records = self._defer_records
        for start in range(0, len(indices), _EXPORT_BATCH_ROWS):
            batch_indices = indices[start : start + _EXPORT_BATCH_ROWS]
            payload = (
                b"["
                + b",".join(buf[refs[i].start : refs[i].end] for i in batch_indices)
                + b"]"
            )
            decoded = json.loads(payload)
            if has_deferred:
                for i, row in zip(batch_indices, decoded, strict=True):
                    restored = restore_row_evidence(row, deep_copy=copy_rows)
                    rec = refs[i].deferred
                    if rec is not None:
                        yield {
                            **restored,
                            "record": rec if defer_records else rec.materialize(),
                        }
                    else:
                        yield restored
            else:
                for row in decoded:
                    yield restore_row_evidence(row, deep_copy=copy_rows)


class _BufferRowView(Sequence[dict[str, Any]]):
    """Read-only sequence decoding rows on demand from compact UTF-8 bytes."""

    def __init__(
        self,
        display_buffer: bytes,
        refs: tuple[_StoredRowRef, ...],
        order: tuple[int, ...],
    ) -> None:
        self._display_buffer = display_buffer
        self._refs = refs
        self._order = order

    def __len__(self) -> int:
        return len(self._order)

    @overload
    def __getitem__(self, index: int) -> dict[str, Any]: ...

    @overload
    def __getitem__(self, index: slice) -> list[dict[str, Any]]: ...

    def __getitem__(self, index: int | slice) -> dict[str, Any] | list[dict[str, Any]]:
        if isinstance(index, slice):
            indices = self._order[index]
            if not indices:
                return []
            buf = self._display_buffer
            refs = self._refs
            payload = (
                b"["
                + b",".join(buf[refs[i].start : refs[i].end] for i in indices)
                + b"]"
            )
            return list(json.loads(payload))
        ref = self._refs[self._order[index]]
        row: dict[str, Any] = json.loads(self._display_buffer[ref.start : ref.end])
        return row


def _sort_group_indices(
    refs: tuple[_StoredRowRef, ...], group: str, order: str
) -> list[int]:
    indices = [idx for idx, ref in enumerate(refs) if ref.group == group]
    if order == "source":
        return indices
    direction = -1 if order == "era-desc" else 1

    def key(item: tuple[int, int]) -> tuple[int, float, int]:
        pos, idx = item
        year = refs[idx].year
        if year is None:
            return 1, 0.0, pos
        return 0, direction * year, pos

    return [idx for _, idx in sorted(enumerate(indices), key=key)]


@dataclass(frozen=True, eq=False)
class _StoredRows:
    """Compact UTF-8 projected source rows shared across sort orders."""

    display_buffer: bytes
    refs: tuple[_StoredRowRef, ...]
    bytes: int
    likely_count: int
    less_count: int
    coverage: dict[str, Any]
    has_deferred: bool
    # The hash each local text with a canonical record had when it was searched.
    # Positions are read back only from a text that still has this hash.
    text_hashes: dict[str, str] = field(default_factory=dict)


@dataclass
class _Session:
    """One immutable search snapshot and its opaque cursor offsets."""

    search_id: str
    created: float
    last_access: float
    mode: str
    query: dict[str, Any]
    source: dict[str, Any]
    stored: _StoredRows
    order: tuple[int, ...]
    wire_sizes: list[int | None]
    counts: dict[str, int] | None
    page_size: int
    bytes: int
    extra: dict[str, Any] = field(default_factory=dict)
    warnings: list[Any] = field(default_factory=list)
    cursors: dict[str, int] = field(default_factory=dict)
    cursor_at: dict[int, str] = field(default_factory=dict)
    # The provider page cursor with the identities already received, which stay
    # here: extra["continuation"] is the part a client sees.
    continuation: dict[str, Any] | None = None
    continued_as: str = ""

    @property
    def rows(self) -> _BufferRowView:
        return _BufferRowView(self.stored.display_buffer, self.stored.refs, self.order)

    @property
    def row_sizes(self) -> tuple[int, ...]:
        refs = self.stored.refs
        return tuple(refs[i].size for i in self.order)

    @property
    def deferred(self) -> tuple[DeferredRecord | None, ...] | None:
        if not self.stored.has_deferred:
            return None
        refs = self.stored.refs
        return tuple(refs[i].deferred for i in self.order)


@dataclass
class SnapshotBatch:
    """Completed panels kept private until the whole operation has finished."""

    sessions: dict[str, _Session] = field(default_factory=dict)


class SnapshotStore:
    """Own an MCP host's retained views and their opaque cursor state."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        clock: Callable[[], float],
        max_sessions: int,
        ttl_seconds: float,
        max_retained_bytes: int,
        response_byte_budget: int,
        external_retained: Callable[[], int],
    ) -> None:
        self._lock = lock
        self._clock = clock
        self._max_sessions = max_sessions
        self._ttl = ttl_seconds
        self.max_retained_bytes = max_retained_bytes
        self.response_byte_budget = response_byte_budget
        self._external_retained = external_retained
        self._sessions: dict[str, _Session] = {}
        # A bounded list of IDs removed by TTL or session eviction, so a stale
        # cursor reaches cursor_expired rather than being mistaken for a typo.
        self._retired: dict[str, None] = {}

    def clear(self, search_id: str, *, clear_all: bool) -> int:
        """Retire one search or all published searches."""
        with self._lock:
            keys = list(self._sessions) if clear_all else [search_id]
            removed = 0
            for key in keys:
                if key in self._sessions:
                    self._retire_locked(key)
                    removed += 1
            return removed

    def list_searches(self) -> list[dict[str, Any]]:
        with self._lock:
            self._expire_locked()
            return [
                {
                    "search_id": session.search_id,
                    "mode": session.mode,
                    "source": session.source.get("name"),
                    "counts": copy.deepcopy(session.counts),
                }
                for session in self._sessions.values()
            ]

    @property
    def retained_bytes(self) -> int:
        """Serialized ordinary searches, counting rows shared by sort views once."""
        with self._lock:
            return self._retained_locked()

    def reserve_external(self, retained: int) -> None:
        """Make room for the workspace's validated staged search state."""
        with self._lock:
            self._make_room_locked([], retained)

    def commit_batch(
        self,
        batch: SnapshotBatch,
        answers: list[dict[str, Any]],
        checkpoint: Callable[[], None],
    ) -> list[dict[str, Any]]:
        """Admit completed panels together in request order after the final check."""
        with self._lock:
            try:
                checkpoint()
            except InterruptedError:
                return [{"error": "search_cancelled"} for _ in answers]
            # A slow provider can outlive the TTL of an earlier panel. Start
            # every admitted panel's TTL now and recheck the staged ITKC bytes.
            external = self._external_retained()
            reserved = external
            admitted: list[_Session] = []
            for index, answer in enumerate(answers):
                session = batch.sessions.get(answer.get("search_id", ""))
                if session is None:
                    continue
                if reserved + session.bytes > self.max_retained_bytes:
                    answers[index] = self._storage_limit(reserved + session.bytes)
                    continue
                admitted.append(session)
                reserved += session.bytes
            if admitted:
                self._install_locked(admitted, external)
            return answers

    def publish(
        self,
        source_id: str,
        mode: str,
        request_query: dict[str, Any],
        page_size: int,
        answer: Any,
        checkpoint: Callable[[], None],
        *,
        policy: DisclosurePolicy | None,
        source_metadata: Callable[[str, dict[str, Any]], dict[str, Any]],
        shared: _StoredRows | None = None,
        matcher_scope: str = "",
        batch: SnapshotBatch | None = None,
        owned_rows: bool = False,
        library: Library | None = None,
    ) -> dict[str, Any]:
        """Publish new results or another order of this host's projected rows."""
        if not isinstance(answer, dict):
            return {"error": "source_failed"}
        if "error" in answer:
            return {"error": str(answer["error"])}
        if shared is None:
            likely, less = self._validated_groups(answer)
            if likely is None or less is None:
                return {"error": "source_failed"}
            likely_count = len(likely)
            less_count = len(less)
            coverage = date_coverage(likely, less)
        else:
            likely = []
            less = []
            likely_count = shared.likely_count
            less_count = shared.less_count
            coverage = shared.coverage
        counts: dict[str, int] | None = {
            "likely": likely_count,
            "less": less_count,
            "total": likely_count + less_count,
        }
        source = source_metadata(source_id, answer)
        extra = {
            key: copy.deepcopy(answer[key])
            for key in ("external_search_url", "server_sort")
            if key in answer
        }
        continuation = answer.get("continuation")
        if not isinstance(continuation, dict):
            continuation = None
        else:
            continuation = copy.deepcopy(continuation)
            extra["continuation"] = public_continuation(continuation)
        scope = sort_scope(
            request_query.get("sort", "source"),
            local=source_id in LOCAL_SOURCE_IDS,
            received=likely_count + less_count,
            coverage=coverage,
            server_sort=answer.get("server_sort"),
            received_opt_in=request_query.get("sort_received") is True,
        )
        extra["sort_scope"], sort_warning = present_sort_scope(scope)
        if policy is not None:
            extra["disclosure"] = policy.describe(source_id)
        if source.get("external_only"):
            counts = None
            extra["navigation_only"] = True
        raw_warnings = answer.get("warnings", [])
        warnings = with_sort_warning(
            raw_warnings if isinstance(raw_warnings, list) else [], sort_warning
        )
        # Bound the snapshot metadata too: the submitted query/mode/counts, the
        # source block, warnings, a fixed session overhead, and one reserved
        # cursor slot per row. This is serialized-retention accounting, not a
        # row-only cap.
        retained = (
            json_size(source)
            + json_size(warnings)
            + json_size({"mode": mode, "query": request_query, "counts": counts})
            + json_size(extra)
            + (json_size(continuation) if continuation is not None else 0)
            + _SESSION_OVERHEAD
        )
        external_bytes = self._external_retained()
        if batch is not None:
            if len(batch.sessions) >= self._max_sessions:
                return {
                    "error": "storage_limit",
                    "session_limit": self._max_sessions,
                    "hint": "Request fewer sources together.",
                }
            external_bytes += sum(item.bytes for item in batch.sessions.values())
        if retained + external_bytes > self.max_retained_bytes:
            checkpoint()
            return self._storage_limit(retained + external_bytes)
        # Cursor offsets belong to each view even when row payloads are shared.
        if shared is None:
            parts: list[bytes] = []
            refs_list: list[_StoredRowRef] = []
            offset = 0
            total_row_bytes = 0
            has_deferred = False
            text_hashes: dict[str, str] = {}
            allows_records = policy is None or policy.allows(source_id)
            measure = snapshot_strings()
            for group, group_rows in (("likely", likely), ("less", less)):
                for row in group_rows:
                    raw_record = row.get("record")
                    if allows_records and isinstance(raw_record, DEFERRED_RECORD_TYPES):
                        has_deferred = True
                        if owned_rows:
                            tagged = shallow_compact_row(
                                row,
                                group,
                                matcher_scope=raw_record.evidence_scope,
                                omit_record=True,
                            )
                        else:
                            display_row = {
                                key: copy_json_value(value)
                                for key, value in row.items()
                                if key != "record"
                            }
                            tagged = shallow_compact_row(
                                display_row,
                                group,
                                matcher_scope=raw_record.evidence_scope,
                            )
                        tagged["group"] = group
                        encoded = _JSON_ENCODER.encode(tagged).encode("utf-8")
                        row_size = (
                            len(encoded)
                            + _omitted_prose_bytes(tagged, group)
                            + 10
                            + raw_record.serialized_bytes(measure)
                        )
                        deferred_entry: DeferredRecord | None = raw_record
                        if library is not None:
                            text_id = row.get("text_id")
                            if text_id and text_id not in text_hashes:
                                text = library.texts_by_id.get(text_id)
                                if text is not None:
                                    text_hashes[text_id] = text.local.sha256
                    else:
                        if policy is not None and not policy.allows(source_id):
                            projected = policy.search_row(
                                row, source_id, group, matcher_scope=matcher_scope
                            )
                            tagged = shallow_compact_row(projected, group)
                        elif owned_rows:
                            tagged = shallow_compact_row(
                                row, group, matcher_scope=matcher_scope
                            )
                        else:
                            copied = copy_json_value(row)
                            tagged = shallow_compact_row(
                                copied, group, matcher_scope=matcher_scope
                            )
                        tagged["group"] = group
                        encoded = _JSON_ENCODER.encode(tagged).encode("utf-8")
                        row_size = len(encoded) + _omitted_prose_bytes(tagged, group)
                        deferred_entry = None
                    retained += row_size + _CURSOR_RETENTION
                    if retained + external_bytes > self.max_retained_bytes:
                        checkpoint()
                        return self._storage_limit(retained + external_bytes)
                    parts.append(encoded)
                    end = offset + len(encoded)
                    refs_list.append(
                        _StoredRowRef(
                            group,
                            era_year(tagged),
                            offset,
                            end,
                            row_size,
                            deferred_entry,
                        )
                    )
                    offset = end
                    total_row_bytes += row_size
            hash_bytes = json_size(text_hashes) if text_hashes else 0
            retained += hash_bytes
            if retained + external_bytes > self.max_retained_bytes:
                checkpoint()
                return self._storage_limit(retained + external_bytes)
            shared = _StoredRows(
                b"".join(parts),
                tuple(refs_list),
                total_row_bytes + hash_bytes,
                likely_count,
                less_count,
                coverage,
                has_deferred,
                text_hashes,
            )
        else:
            retained += shared.bytes + len(shared.refs) * _CURSOR_RETENTION
        order = tuple(
            _sort_group_indices(shared.refs, "likely", scope["applied"])
            + _sort_group_indices(shared.refs, "less", scope["applied"])
        )
        wire_sizes: list[int | None] = [None] * len(order)
        checkpoint()
        search_id = "search_" + secrets.token_urlsafe(18)
        now = self._clock()
        session = _Session(
            search_id=search_id,
            created=now,
            last_access=now,
            mode=mode,
            query=dict(request_query),
            source=source,
            stored=shared,
            order=order,
            wire_sizes=wire_sizes,
            counts=counts,
            page_size=page_size,
            bytes=retained,
            extra=extra,
            warnings=warnings,
            continuation=continuation,
        )
        # This session is private until insertion. Build and validate the page
        # before taking the lock, since a too-large response must not evict rows.
        page = self._page_locked(session, 0)
        with self._lock:
            checkpoint()
            if "error" in page:
                return page
            if batch is not None:
                batch.sessions[search_id] = session
                return page
            external_bytes = self._external_retained()
            if retained + external_bytes > self.max_retained_bytes:
                return self._storage_limit(retained + external_bytes)
            self._install_locked([session], external_bytes)
            return page

    def _install_locked(self, incoming: list[_Session], external_bytes: int) -> None:
        """Evict only older searches, after every incoming view has a reservation."""
        self._expire_locked()
        self._make_room_locked(incoming, external_bytes)
        now = self._clock()
        for session in incoming:
            session.last_access = now
            self._sessions[session.search_id] = session

    def _make_room_locked(self, incoming: list[_Session], external_bytes: int) -> None:
        while self._sessions and (
            len(self._sessions) + len(incoming) > self._max_sessions
            or self._retained_locked(*incoming) + external_bytes
            > self.max_retained_bytes
        ):
            oldest = min(
                self._sessions, key=lambda key: self._sessions[key].last_access
            )
            self._retire_locked(oldest)

    def _storage_limit(self, retained: int) -> dict[str, Any]:
        return {
            "error": "storage_limit",
            "bytes": retained,
            "limit": self.max_retained_bytes,
            "hint": (
                "Staged search snapshots exceeded the "
                f"{format_limit(self.max_retained_bytes)} memory limit. "
                "Narrow the query or clear older snapshots via "
                'manage_searches(action="clear"|"clear_all").'
            ),
        }

    @staticmethod
    def _validated_groups(
        answer: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | tuple[None, None]:
        if "likely" not in answer or "less" not in answer:
            return None, None
        likely = answer["likely"]
        less = answer["less"]
        if not isinstance(likely, list) or not isinstance(less, list):
            return None, None
        if any(not isinstance(row, dict) for row in likely) or any(
            not isinstance(row, dict) for row in less
        ):
            return None, None
        return likely, less

    def get_search_results(self, search_id: str, cursor: str) -> dict[str, Any]:
        """Read one page from a stored snapshot; never run or fetch the search."""
        if not isinstance(search_id, str) or not search_id:
            return {"error": "search_not_found"}
        token: str | None = None
        if cursor != "":
            if not isinstance(cursor, str) or ":" not in cursor:
                return {"error": "invalid_cursor"}
            prefix, token = cursor.split(":", 1)
            if prefix != search_id:
                return {"error": "invalid_cursor"}
        with self._lock:
            self._expire_locked()
            session = self._sessions.get(search_id)
            if session is None:
                if search_id in self._retired:
                    return {"error": "cursor_expired"}
                return {"error": "search_not_found"}
            offset = 0 if token is None else session.cursors.get(token)
            if offset is None:
                return {"error": "cursor_expired"}
            session.last_access = self._clock()
            return self._page_locked(session, offset)

    def _capture_session(self, search_id: str) -> _Session | None:
        with self._lock:
            self._expire_locked()
            session = self._sessions.get(search_id)
            if session is not None:
                session.last_access = self._clock()
            return session

    def continuation(self, search_id: str) -> dict[str, Any]:
        """What the next provider page of one search needs, without its rows."""
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        with self._lock:
            continued_as = session.continued_as
            if continued_as not in self._sessions:
                continued_as = ""
        return {
            "source_id": session.query.get("source_id", session.source["name"]),
            "mode": session.mode,
            "query": copy_json_value(session.query),
            "continuation": copy.deepcopy(session.continuation),
            "continued_as": continued_as,
        }

    def mark_continued(self, search_id: str, continued_as: str) -> None:
        with self._lock:
            session = self._sessions.get(search_id)
            if session is not None:
                session.continued_as = continued_as

    def end_continuation(self, search_id: str) -> None:
        """Stop offering further pages after the provider repeated one."""
        with self._lock:
            session = self._sessions.get(search_id)
            if session is not None and session.continuation is not None:
                ended = {**session.continuation, "has_more": False}
                session.continuation = ended
                session.extra = {
                    **session.extra,
                    "continuation": public_continuation(ended),
                }

    def select_row(self, search_id: str, row_id: str) -> dict[str, Any]:
        """One stored row with its canonical range, without paging to it.

        A row ID that occurs twice is refused: the first match could be another
        passage than the one the client chose.
        """
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        buffer = session.stored.display_buffer
        encoded_id = _JSON_ENCODER.encode(row_id).encode("utf-8")
        found: tuple[dict[str, Any], _StoredRowRef] | None = None
        for ref in session.stored.refs:
            if buffer.find(encoded_id, ref.start, ref.end) < 0:
                continue
            row = json.loads(buffer[ref.start : ref.end])
            if row.get("id", row.get("result_id")) != row_id:
                continue
            if found is not None:
                return {"error": "row_not_unique"}
            found = row, ref
        if found is None:
            return {"error": "row_not_found"}
        row, ref = found
        record = (
            ref.deferred.context_record()
            if ref.deferred is not None
            else row.get("record")
        )
        text_id = record.get("text_id") if isinstance(record, dict) else None
        return {
            "source_id": session.query.get("source_id", session.source["name"]),
            "row": row,
            "record": record,
            "text_sha256": session.stored.text_hashes.get(text_id)
            if isinstance(text_id, str)
            else None,
        }

    def snapshot(
        self,
        search_id: str,
        *,
        source_order: bool,
        copy_rows: bool,
        defer_records: bool = False,
        lazy_rows: bool = False,
    ) -> dict[str, Any]:
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        # Retirement removes the registry entry, not the captured immutable bytes.
        refs = session.stored.refs
        indices: range | tuple[int, ...] = (
            range(len(refs)) if source_order else session.order
        )
        materialized_rows: Any
        if lazy_rows:
            materialized_rows = _LazyMcpExportRows(
                session.stored,
                indices,
                copy_rows=copy_rows,
                defer_records=defer_records,
            )
        elif not indices:
            materialized_rows = [] if session.stored.has_deferred else ()
        else:
            buf = session.stored.display_buffer
            payload = (
                b"["
                + b",".join(buf[refs[i].start : refs[i].end] for i in indices)
                + b"]"
            )
            decoded = json.loads(payload)
            if session.stored.has_deferred:
                materialized_rows = [
                    {
                        **restore_row_evidence(row, deep_copy=copy_rows),
                        "record": rec if defer_records else rec.materialize(),
                    }
                    if (rec := refs[i].deferred) is not None
                    else restore_row_evidence(row, deep_copy=copy_rows)
                    for i, row in zip(indices, decoded, strict=True)
                ]
            else:
                materialized_rows = tuple(
                    restore_row_evidence(row, deep_copy=copy_rows) for row in decoded
                )
        return {
            "search_id": search_id,
            "mode": session.mode,
            "query": copy_json_value(session.query),
            "source": copy_json_value(session.source),
            "counts": copy_json_value(session.counts),
            "rows": materialized_rows,
            "warnings": copy_json_value(session.warnings),
            **copy_json_value(session.extra),
        }

    def reorder(
        self,
        search_id: str,
        sort: str,
        page_size: int,
        sort_received: bool,
        *,
        policy: DisclosurePolicy | None,
        source_metadata: Callable[[str, dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Publish a new view sharing the captured source-order rows."""
        if sort not in SORTS or not isinstance(sort_received, bool):
            return {"error": "bad_sort"}
        if not valid_page_size(page_size):
            return {"error": "bad_page_size"}
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        # The startup disclosure policy is fixed. Sharing its compact buffer
        # preserves evidence labels even when the canonical record was withheld.
        answer = {
            **session.extra,
            "source": session.source,
            "warnings": session.warnings,
            "continuation": session.continuation,
        }
        query = {**session.query, "sort": sort, "sort_received": sort_received}
        return self.publish(
            session.query.get("source_id", session.source["name"]),
            session.mode,
            query,
            page_size,
            answer,
            lambda: None,
            policy=policy,
            source_metadata=source_metadata,
            shared=session.stored,
        )

    def _expire_locked(self) -> None:
        now = self._clock()
        expired = [
            key
            for key, session in self._sessions.items()
            if now - session.last_access > self._ttl
        ]
        for key in expired:
            self._retire_locked(key)

    def _retained_locked(self, *incoming: _Session) -> int:
        # Recompute from live views so eviction of the original view never
        # releases a payload still referenced by another sort order.
        sessions = [*self._sessions.values(), *incoming]
        payloads = {session.stored for session in sessions}
        return sum(session.bytes - session.stored.bytes for session in sessions) + sum(
            payload.bytes for payload in payloads
        )

    def _retire_locked(self, search_id: str) -> None:
        self._sessions.pop(search_id, None)
        self._retired[search_id] = None
        while len(self._retired) > 256:
            self._retired.pop(next(iter(self._retired)))

    def _cursor(self, session: _Session, offset: int) -> str:
        existing = session.cursor_at.get(offset)
        if existing is not None:
            return existing
        token = secrets.token_urlsafe(18)
        session.cursors[token] = offset
        cursor = f"{session.search_id}:{token}"
        session.cursor_at[offset] = cursor
        return cursor

    def _page_payload(
        self,
        session: _Session,
        rows: list[dict[str, Any]],
        omitted: list[dict[str, Any]],
        index: int,
    ) -> dict[str, Any]:
        # A dummy cursor reserves its maximum serialized size. The real token is
        # shorter, so a page accepted against this envelope cannot exceed the
        # advertised budget once the actual next_cursor is written.
        more = index < len(session.order)
        next_cursor = f"{session.search_id}:{_CURSOR_RESERVE}" if more else None
        return {
            **copy_json_value(session.extra),
            "search_id": session.search_id,
            "mode": session.mode,
            "query": copy_json_value(session.query),
            "source": copy_json_value(session.source),
            "counts": copy_json_value(session.counts),
            "warnings": copy_json_value(session.warnings),
            "rows": rows,
            "omitted": omitted,
            "returned": len(rows),
            "next_cursor": next_cursor,
        }

    def _response_limit(self, payload: dict[str, Any]) -> dict[str, Any]:
        return response_limit_error(
            size=wire_size(payload), limit=self.response_byte_budget
        )

    def _page_locked(self, session: _Session, offset: int) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        omitted: list[dict[str, Any]] = []
        index = offset
        base = self._page_payload(session, [], [], offset)
        current_wire = wire_size(base)
        if current_wire > self.response_byte_budget:
            return self._response_limit(base)
        refs = session.stored.refs
        order = session.order
        buf = session.stored.display_buffer
        while index < len(order) and (len(rows) + len(omitted) < session.page_size):
            ref = refs[order[index]]
            row_size = ref.size
            if row_size > self.response_byte_budget:
                entry = {
                    "result_index": index,
                    "reason": "row_too_large",
                    "bytes": row_size,
                }
                # The entry contributes its structured copy, its escaped text
                # copy, and a list separator when `omitted` is already non-empty.
                delta = wire_fragment_size(entry) + (2 if omitted else 0)
                if current_wire + delta <= self.response_byte_budget:
                    current_wire += delta
                    omitted.append(entry)
                    index += 1
                    continue
                candidate_omitted = [*omitted, entry]
                payload = self._page_payload(
                    session, rows, candidate_omitted, index + 1
                )
                exact_wire = wire_size(payload)
                if exact_wire <= self.response_byte_budget:
                    current_wire = exact_wire
                    omitted = candidate_omitted
                    index += 1
                    continue
                if rows or omitted:
                    break
                return self._response_limit(payload)
            # Each page gets its own detached row dict decoded from immutable
            # UTF-8 bytes with default prose restored. The MCP page tools
            # project rows in place (server.create_server ``present_page``);
            # reusing stored dicts would let one response redact evidence.
            row = restore_row_evidence(
                json.loads(buf[ref.start : ref.end]), deep_copy=True
            )
            if ref.deferred is not None:
                row["record"] = ref.deferred.materialize()
            row_wire = session.wire_sizes[index]
            if row_wire is None:
                row_wire = wire_fragment_size(row)
                session.wire_sizes[index] = row_wire
            digit_delta = len(str(len(rows) + 1)) - len(str(len(rows)))
            delta = row_wire + (2 if rows else 0) + 2 * digit_delta
            if current_wire + delta <= self.response_byte_budget:
                current_wire += delta
                rows.append(row)
                index += 1
                continue
            candidate_rows = [*rows, row]
            payload = self._page_payload(session, candidate_rows, omitted, index + 1)
            exact_wire = wire_size(payload)
            if exact_wire <= self.response_byte_budget:
                current_wire = exact_wire
                rows = candidate_rows
                index += 1
                continue
            if rows or omitted:
                break
            # The envelope plus this row cannot fit even on an empty page. Keep
            # the cursor moving by recording an explicit omission, never by
            # truncating the source row or returning the same cursor forever.
            candidate_omitted = [
                *omitted,
                {
                    "result_index": index,
                    "reason": "page_budget",
                    "bytes": row_size,
                },
            ]
            payload = self._page_payload(session, rows, candidate_omitted, index + 1)
            exact_wire = wire_size(payload)
            if exact_wire <= self.response_byte_budget:
                current_wire = exact_wire
                omitted = candidate_omitted
                index += 1
                continue
            return self._response_limit(payload)
        next_cursor = self._cursor(session, index) if index < len(order) else None
        base["rows"] = rows
        base["omitted"] = omitted
        base["returned"] = len(rows)
        base["next_cursor"] = next_cursor
        max_cursor_len = len(session.search_id) + 1 + len(_CURSOR_RESERVE)
        if (
            next_cursor is not None
            and len(next_cursor) > max_cursor_len
            and wire_size(base) > self.response_byte_budget
        ):
            return self._response_limit(base)
        return base
