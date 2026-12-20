"""Bounded search snapshots, cursor pages and shared MCP retention limits."""

from __future__ import annotations

import copy
import json
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cpe.export.deferred import DEFERRED_RECORD_TYPES, DeferredRecord
from cpe.export.evidence import copy_json_value
from cpe.export.record_size import snapshot_strings
from cpe.gui.search_session import sorted_rows
from cpe.gui.sort_scope import SORTS, date_coverage, sort_scope
from cpe.mcp.disclosure import DisclosurePolicy
from cpe.mcp.evidence import annotate_row
from cpe.mcp.response import response_limit_error, wire_fragment_size, wire_size
from cpe.mcp.sources import LOCAL_SOURCE_IDS, english_catalog

DEFAULT_PAGE_SIZE = 20
DEFAULT_RETENTION_BYTES = 64 * 1024 * 1024
_SESSION_OVERHEAD = 128
_CURSOR_RESERVE = "x" * 64
_CURSOR_RETENTION = 128


def valid_page_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100


def format_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    return f"{limit} bytes"


def json_size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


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


@dataclass(frozen=True, eq=False)
class _StoredRows:
    """Projected source rows. Only page and export copies may be edited."""

    rows: tuple[dict[str, Any], ...]
    sizes: tuple[int, ...]
    bytes: int
    deferred: tuple[DeferredRecord | None, ...] | None = None


@dataclass
class _Session:
    """One immutable search snapshot and its opaque cursor offsets."""

    search_id: str
    created: float
    last_access: float
    mode: str
    query: dict[str, Any]
    source: dict[str, Any]
    rows: tuple[dict[str, Any], ...]
    stored: _StoredRows
    row_sizes: tuple[int, ...]
    wire_sizes: list[int | None]
    counts: dict[str, int] | None
    page_size: int
    bytes: int
    deferred: tuple[DeferredRecord | None, ...] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    warnings: list[Any] = field(default_factory=list)
    cursors: dict[str, int] = field(default_factory=dict)
    cursor_at: dict[int, str] = field(default_factory=dict)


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
    ) -> dict[str, Any]:
        """Publish new results or another order of this host's projected rows."""
        if not isinstance(answer, dict):
            return {"error": "source_failed"}
        if "error" in answer:
            return {"error": str(answer["error"])}
        likely, less = self._validated_groups(answer)
        if likely is None or less is None:
            return {"error": "source_failed"}
        counts: dict[str, int] | None = {
            "likely": len(likely),
            "less": len(less),
            "total": len(likely) + len(less),
        }
        source = source_metadata(source_id, answer)
        extra = {
            key: copy.deepcopy(answer[key])
            for key in ("external_search_url", "server_sort")
            if key in answer
        }
        scope = sort_scope(
            request_query.get("sort", "source"),
            local=source_id in LOCAL_SOURCE_IDS,
            received=len(likely) + len(less),
            coverage=date_coverage(likely, less),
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
            rows: list[dict[str, Any]] = []
            size_list: list[int] = []
            deferred_list: list[DeferredRecord | None] = []
            has_deferred = False
            allows_records = policy is None or policy.allows(source_id)
            measure = snapshot_strings()
            for group, group_rows in (("likely", likely), ("less", less)):
                for row in group_rows:
                    raw_record = row.get("record")
                    if allows_records and isinstance(raw_record, DEFERRED_RECORD_TYPES):
                        has_deferred = True
                        display_row = {
                            key: value for key, value in row.items() if key != "record"
                        }
                        tagged = annotate_row(
                            display_row, group, matcher_scope=raw_record.evidence_scope
                        )
                        tagged["group"] = group
                        row_size = (
                            json_size(tagged)
                            + 10
                            + raw_record.serialized_bytes(measure)
                        )
                        deferred_entry: DeferredRecord | None = raw_record
                    else:
                        if policy is not None:
                            tagged = policy.search_row(
                                row, source_id, group, matcher_scope=matcher_scope
                            )
                        else:
                            tagged = annotate_row(row, group)
                        tagged["group"] = group
                        row_size = json_size(tagged)
                        deferred_entry = None
                    retained += row_size + _CURSOR_RETENTION
                    if retained + external_bytes > self.max_retained_bytes:
                        checkpoint()
                        return self._storage_limit(retained + external_bytes)
                    rows.append(tagged)
                    size_list.append(row_size)
                    deferred_list.append(deferred_entry)
            shared = _StoredRows(
                tuple(rows),
                tuple(size_list),
                sum(size_list),
                tuple(deferred_list) if has_deferred else None,
            )
        else:
            retained += shared.bytes + len(shared.rows) * _CURSOR_RETENTION
        size_by_identity = {
            id(row): size for row, size in zip(shared.rows, shared.sizes, strict=True)
        }
        session_rows = tuple(
            row
            for group in ("likely", "less")
            for row in sorted_rows(
                [row for row in shared.rows if row["group"] == group],
                scope["applied"],
            )
        )
        sizes = tuple(size_by_identity[id(row)] for row in session_rows)
        session_deferred: tuple[DeferredRecord | None, ...] | None = None
        if shared.deferred is not None:
            deferred_by_identity = {
                id(row): rec
                for row, rec in zip(shared.rows, shared.deferred, strict=True)
            }
            session_deferred = tuple(
                deferred_by_identity[id(row)] for row in session_rows
            )
        wire_sizes: list[int | None] = [None] * len(session_rows)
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
            rows=session_rows,
            stored=shared,
            row_sizes=sizes,
            wire_sizes=wire_sizes,
            counts=counts,
            page_size=page_size,
            bytes=retained,
            deferred=session_deferred,
            extra=extra,
            warnings=warnings,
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

    def snapshot(
        self,
        search_id: str,
        *,
        source_order: bool,
        copy_rows: bool,
        defer_records: bool = False,
    ) -> dict[str, Any]:
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        # Retirement removes the registry entry, not the captured immutable rows.
        raw_rows = session.stored.rows if source_order else session.rows
        deferred = session.stored.deferred if source_order else session.deferred
        if deferred is not None:
            materialized_rows: Any = [
                {
                    **(copy_json_value(row) if copy_rows else row),
                    "record": rec if defer_records else rec.materialize(),
                }
                if rec is not None
                else (copy_json_value(row) if copy_rows else row)
                for row, rec in zip(raw_rows, deferred, strict=True)
            ]
        else:
            materialized_rows = copy_json_value(raw_rows) if copy_rows else raw_rows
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
        # The startup disclosure policy is fixed. Sharing its projected rows
        # preserves evidence labels even when the canonical record was withheld.
        answer = {
            **session.extra,
            "source": session.source,
            "warnings": session.warnings,
            "likely": [row for row in session.stored.rows if row["group"] == "likely"],
            "less": [row for row in session.stored.rows if row["group"] == "less"],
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
        more = index < len(session.rows)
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
        while index < len(session.rows) and (
            len(rows) + len(omitted) < session.page_size
        ):
            row_size = session.row_sizes[index]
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
            deferred = session.deferred[index] if session.deferred is not None else None
            if deferred is not None:
                row = {**session.rows[index], "record": deferred.materialize()}
            else:
                row = session.rows[index]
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
        next_cursor = (
            self._cursor(session, index) if index < len(session.rows) else None
        )
        # Each page gets its own row copies. The MCP page tools project them in
        # place (server.create_server ``present_page``); returning the snapshot's
        # own rows would let one response redact the stored evidence.
        answer = self._page_payload(
            session, [copy_json_value(row) for row in rows], omitted, index
        )
        answer["next_cursor"] = next_cursor
        if wire_size(answer) > self.response_byte_budget:
            return self._response_limit(answer)
        return answer
