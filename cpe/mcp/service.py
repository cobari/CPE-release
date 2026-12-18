"""A library-injected application service for MCP frontends.

This module contains no MCP transport, SDK import, GUI window, preference or
provider request by itself.  The host supplies a preloaded
:class:`cpe.gui.service.Library`; online access is possible only for source IDs
listed in ``enabled_online`` and uses the same adapters as the desktop window.
"""

from __future__ import annotations

import copy
import json
import math
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.docusky.adapter import valid_database_name
from cpe.export.evidence import copy_json_value as _copy_value
from cpe.gui.online import SOURCE_OPTION_KEYS, SOURCE_OPTION_MAX_LENGTH
from cpe.gui.search_session import sorted_rows
from cpe.gui.service import Library
from cpe.gui.service import search_pair as _gui_search_pair
from cpe.gui.service import search_words as _gui_search_words
from cpe.gui.sort_scope import SORTS, date_coverage, provider_sort, sort_scope
from cpe.itkc.adapter import COLLECTIONS
from cpe.mcp.disclosure import DisclosurePolicy
from cpe.mcp.evidence import annotate_row
from cpe.mcp.response import (
    response_limit_error,
    wire_size,
)
from cpe.mcp.response import wire_fragment_size as _wire_fragment_size
from cpe.mcp.sources import (
    LOCAL_SOURCE_IDS,
    SOURCE_IDS,
    SourceRegistry,
    english_catalog,
)
from cpe.sources import RECORD_SOURCES, base_source

ADVERTISED_SOURCES = (*LOCAL_SOURCE_IDS, *SOURCE_IDS)
_WORDS_ONLY_SOURCES = frozenset(
    {
        "historydb",
        "sillok",
        "nrich",
        "ith",
        "nahf",
        "vietdien",
        "sat",
        "aksarchive",
        "ships",
        "engishiki",
        "thdl",
        "csid",
        "cand",
        "kyudb",
        "woodslip",
        "mokkanko",
    }
)
_MAX_PAGE_SIZE = 100
_DEFAULT_PAGE_SIZE = 20
_SESSION_OVERHEAD = 128
_CURSOR_RESERVE = "x" * 64
_CURSOR_RETENTION = 128
_MAX_SEARCH_WORKERS = 4


def format_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    return f"{limit} bytes"


class ServiceConfigError(ValueError):
    """An invalid service configuration supplied by the host."""


@dataclass(eq=False)
class _Operation:
    id: str
    source_id: str
    mode: str
    checkpoint: Callable[[], None]
    workers: int = 1
    cancelled: threading.Event = field(default_factory=threading.Event)
    owns_guard: bool = True

    def check(self) -> None:
        if self.cancelled.is_set():
            raise InterruptedError("MCP search cancelled")
        self.checkpoint()


@dataclass(frozen=True, eq=False)
class _StoredRows:
    """Projected source rows. Only page and export copies may be edited."""

    rows: tuple[dict[str, Any], ...]
    sizes: tuple[int, ...]
    bytes: int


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
    extra: dict[str, Any] = field(default_factory=dict)
    warnings: list[Any] = field(default_factory=list)
    cursors: dict[str, int] = field(default_factory=dict)
    cursor_at: dict[int, str] = field(default_factory=dict)


def _json_size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ServiceConfigError(f"{name} must be a positive integer")
    return value


class SearchService:
    """Application-level search service for an MCP host.

    The service never opens a local folder, accepts a path or URL, imports text,
    or starts an online request at construction.  ``library`` is the host's
    already-loaded collection.  Online source IDs are usable only when named in
    ``enabled_online``; ITKC additionally needs either ``itkc_log`` or an
    injected ``clients["itkc"]`` carrying its recorded request log.
    """

    def __init__(
        self,
        library: Library,
        *,
        enabled_online: Iterable[str] = (),
        itkc_log: Path | None = None,
        clients: Mapping[str, Any] | None = None,
        registry: SourceRegistry | None = None,
        library_provider: Callable[[str], Library | None] | None = None,
        local_status: Callable[[str], dict[str, Any]] | None = None,
        external_retained: Callable[[], int] | None = None,
        max_sessions: int = 8,
        ttl_seconds: float = 900.0,
        max_retained_bytes: int = 64 * 1024 * 1024,
        response_byte_budget: int = 256 * 1024,
        clock: Callable[[], float] = time.monotonic,
        disclosure: DisclosurePolicy | None = None,
    ) -> None:
        if not isinstance(library, Library):
            raise ServiceConfigError("library must be a loaded cpe.gui.service.Library")
        enabled = tuple(dict.fromkeys(enabled_online or ()))
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise ServiceConfigError("ttl_seconds must be a positive number")
        if ttl_seconds <= 0 or not math.isfinite(float(ttl_seconds)):
            raise ServiceConfigError("ttl_seconds must be a finite positive number")
        if clients is not None and not isinstance(clients, Mapping):
            raise ServiceConfigError("clients must be a mapping")
        self._library = library
        self.disclosure = disclosure
        self.registry = registry or SourceRegistry(
            library.settings, enabled_online=enabled, itkc_log=itkc_log, clients=clients
        )
        self._library_provider = library_provider
        self._local_status = local_status
        self._external_retained = external_retained or (lambda: 0)
        self._max_sessions = _positive_int(max_sessions, "max_sessions")
        self._ttl = float(ttl_seconds)
        self._max_retained = _positive_int(max_retained_bytes, "max_retained_bytes")
        self._response_budget = _positive_int(
            response_byte_budget, "response_byte_budget"
        )
        self._clock = clock
        self._sessions: dict[str, _Session] = {}
        # A bounded list of IDs removed by TTL or session eviction, so a stale
        # cursor reaches cursor_expired rather than being mistaken for a typo.
        self._retired: dict[str, None] = {}
        self._lock = threading.RLock()
        self._search_lock = threading.Lock()
        self._active_operation: _Operation | None = None
        self._operations: set[_Operation] = set()

    # ------------------------------------------------------------------ source
    def list_sources(self) -> dict[str, Any]:
        """The four local slots, registered online sources and enabled profiles."""
        return {
            "sources": [
                self._source_summary(source_id)
                for source_id in (
                    *ADVERTISED_SOURCES,
                    *(
                        value
                        for value in self.registry.enabled_online
                        if value.startswith("docusky:")
                    ),
                )
            ]
        }

    def get_source_details(self, source_id: str) -> dict[str, Any]:
        """English scope/notes for one advertised source; no download action."""
        return self._source_details(source_id)

    def _source_summary(self, source_id: str) -> dict[str, Any]:
        enabled = source_id in LOCAL_SOURCE_IDS or self.registry.enabled(source_id)
        configured = self._configured(source_id)
        catalog = english_catalog()
        status = (
            self._local_status(source_id)
            if (self._local_status is not None and source_id in LOCAL_SOURCE_IDS)
            else {}
        )
        return {
            "id": source_id,
            "name": catalog.get(f"source.{source_id}", source_id),
            "kind": "local" if source_id in LOCAL_SOURCE_IDS else "online",
            "enabled": enabled,
            "configured": configured,
            "available": enabled and configured and not status.get("load_error"),
            **(
                {"load_error": status["load_error"]} if status.get("load_error") else {}
            ),
        }

    def _configured(self, source_id: str) -> bool:
        if source_id in LOCAL_SOURCE_IDS:
            if self._local_status is not None:
                return bool(self._local_status(source_id).get("configured"))
            # An empty host library is not a corpus: say so instead of returning
            # a global zero that a caller could mistake for "no text contains it".
            library = self._get_library(source_id)
            return library is not None and bool(library.texts)
        if source_id == "itkc":
            return self.registry._has_itkc()
        return True

    def _source_details(self, source_id: Any) -> dict[str, Any]:
        if not isinstance(source_id, str) or not source_id:
            return {"error": "unknown_source"}
        if not self._known_source(source_id):
            return {"error": "unimplemented_source"}
        catalog = english_catalog()
        details: dict[str, Any] = {
            **self._source_summary(source_id),
            "search_modes": ["words"]
            if source_id in _WORDS_ONLY_SOURCES
            else ["pair", "words"],
        }
        if source_id in LOCAL_SOURCE_IDS:
            library = self._get_library(source_id)
            details.update(
                {
                    "note": catalog.get("library.help", ""),
                    "scope": catalog.get("library.guide.scope", ""),
                    "provided": catalog.get("library.guide.provided", ""),
                    "limits": catalog.get("library.guide.limits", ""),
                    "text_count": len(library.texts) if library else 0,
                    "skipped_count": len(library.skipped) if library else 0,
                }
            )
            return details
        prefix = f"source.{source_id.split(':', 1)[0]}"
        details["note"] = catalog.get(f"{prefix}.note", "")
        details["scope"] = catalog.get(f"{prefix}.guide.scope", "")
        details["provided"] = catalog.get(f"{prefix}.guide.provided", "")
        details["limits"] = catalog.get(f"{prefix}.guide.limits", "")
        usage = catalog.get(f"{prefix}.guide.usage")
        if usage is not None:
            details["usage"] = usage
        if source_id == "itkc":
            details["collections"] = [
                {"id": code, "label": catalog[f"source.itkc.{code}"]}
                for code in COLLECTIONS
            ]
        return details

    # ------------------------------------------------------------------ search
    def search_pattern(
        self,
        source_id: str,
        mode: str = "pair",
        first: str = "",
        second: str = "",
        query: str = "",
        page_size: int = _DEFAULT_PAGE_SIZE,
        *,
        checkpoint: Callable[[], None] | None = None,
        options: dict[str, str] | None = None,
        sort: str = "source",
        sort_received: bool = False,
        _operation: _Operation | None = None,
        _publish_ready: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run one GUI-equivalent local or enabled online search.

        ``mode`` is the GUI compound pair mode or the GUI one-box word mode;
        this service does not claim the full pattern DSL.  The returned search ID
        owns an immutable snapshot, and ``next_cursor`` reads the next bounded
        page without searching or fetching again.

        ``sort`` is the requested order, as the GUI's global sort selector. A
        provider with a verified server-side order receives it in the request;
        other online rows keep provider order unless ``sort_received`` opts in to
        sorting only the received rows (see ``cpe.gui.sort_scope.sort_scope``).
        """
        if not isinstance(page_size, int) or isinstance(page_size, bool):
            return {"error": "bad_page_size"}
        if not 1 <= page_size <= _MAX_PAGE_SIZE:
            return {"error": "bad_page_size"}
        source_id = source_id.strip() if isinstance(source_id, str) else ""
        if not self._known_source(source_id):
            if not source_id:
                return {"error": "unknown_source"}
            return {"error": "unimplemented_source"}
        if mode not in ("pair", "words"):
            return {"error": "bad_mode"}
        if sort not in SORTS:
            return {"error": "bad_sort"}
        if not isinstance(sort_received, bool):
            return {"error": "bad_sort"}
        if options is not None and (
            not isinstance(options, dict)
            or any(
                key not in SOURCE_OPTION_KEYS
                or not isinstance(value, str)
                or len(value) > SOURCE_OPTION_MAX_LENGTH
                for key, value in options.items()
            )
        ):
            return {"error": "bad_options"}
        request_query: dict[str, Any]
        if mode == "pair":
            if not isinstance(first, str) or not isinstance(second, str):
                return {"error": "bad_request"}
            request_query = {"first": first, "second": second}
        else:
            if not isinstance(query, str):
                return {"error": "bad_request"}
            request_query = {"query": query}
        if source_id in LOCAL_SOURCE_IDS and not self._configured(source_id):
            return {"error": "local_unconfigured"}
        if source_id in LOCAL_SOURCE_IDS and self._local_status is not None:
            status = self._local_status(source_id)
            if status.get("load_error"):
                return {"error": status["load_error"]}
        if source_id not in LOCAL_SOURCE_IDS and not self.registry.enabled(source_id):
            return {"error": "source_disabled"}
        if checkpoint is None:
            checkpoint = _noop
        elif not callable(checkpoint):
            return {"error": "bad_request"}

        operation = _operation or self.begin_operation(checkpoint, source_id, mode)
        if operation is None:
            return {"error": "search_busy"}
        try:
            check = operation.check
            check()
            from cpe.export.run_file import normalization_section

            settings = self.registry.settings
            local_library: Library | None = None
            if source_id in LOCAL_SOURCE_IDS:
                local_library = self._get_library(source_id)
                if local_library is None:
                    status = self._local_status(source_id) if self._local_status else {}
                    return {"error": status.get("load_error") or "local_unconfigured"}
                settings = local_library.settings
            request_query["normalization"] = normalization_section(
                settings.normalization
            )
            if source_id in LOCAL_SOURCE_IDS:
                # Use the same Library snapshot for the provenance metadata and
                # the match itself. A second lazy load could observe a settings
                # change between those two reads.
                answer = self._run(
                    source_id,
                    mode,
                    first,
                    second,
                    query,
                    check,
                    library=local_library,
                )
            else:
                answer = self._run_options(
                    source_id, mode, first, second, query, check, options or {}, sort
                )
            request_query.update(
                source_id=source_id,
                options=copy.deepcopy(options or {}),
                sort=sort,
                sort_received=sort_received,
            )
            if _publish_ready is not None:
                _publish_ready.wait()
            check()
            return self._publish(
                source_id,
                mode,
                request_query,
                page_size,
                answer,
                check,
                matcher_scope=self.withheld_matcher_scope(source_id, mode),
            )
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            return {"error": "source_internal"}
        finally:
            if _operation is None:
                self.finish_operation(operation)

    def search_sources(
        self,
        source_ids: list[str],
        *,
        checkpoint: Callable[[], None],
        **arguments: Any,
    ) -> list[dict[str, Any]]:
        """Collect independent sources concurrently under one foreground lease."""
        if not source_ids:
            return []
        operation = self.begin_operation(
            checkpoint, source_ids[0], arguments["mode"], workers=len(source_ids)
        )
        if operation is None:
            return [{"error": "search_busy"} for _ in source_ids]
        try:
            if len(source_ids) == 1:
                return [
                    self.search_pattern(
                        source_id=source_ids[0], _operation=operation, **arguments
                    )
                ]
            turns = [threading.Event() for _ in range(len(source_ids) + 1)]
            turns[0].set()

            def panel(index: int, source: str) -> dict[str, Any]:
                try:
                    return self.search_pattern(
                        source_id=source,
                        _operation=operation,
                        _publish_ready=turns[index],
                        **arguments,
                    )
                finally:
                    # A panel may return a validation error before publishing.
                    # Wait for its predecessor even then, or a later panel can
                    # evict snapshots out of request order.
                    turns[index].wait()
                    turns[index + 1].set()

            with ThreadPoolExecutor(max_workers=len(source_ids)) as pool:
                searches = [
                    pool.submit(panel, index, source)
                    for index, source in enumerate(source_ids)
                ]
                return [search.result() for search in searches]
        finally:
            self.finish_operation(operation)

    def begin_operation(
        self,
        checkpoint: Callable[[], None],
        source_id: str,
        mode: str,
        *,
        workers: int = 1,
    ) -> _Operation | None:
        with self._lock:
            # Cancelled workers retire at bounded core/network checkpoints.
            # They cannot be allowed to accumulate indefinitely under repeated
            # cancel/restart calls while a provider request is still in flight.
            if sum(
                operation.workers for operation in self._operations
            ) + workers > _MAX_SEARCH_WORKERS or not self._search_lock.acquire(
                blocking=False
            ):
                return None
            operation = _Operation(
                "operation_" + secrets.token_urlsafe(12),
                source_id,
                mode,
                checkpoint,
                workers,
            )
            self._active_operation = operation
            self._operations.add(operation)
            return operation

    def finish_operation(self, operation: _Operation) -> None:
        with self._lock:
            if operation.owns_guard:
                operation.owns_guard = False
                self._search_lock.release()
            if self._active_operation is operation:
                self._active_operation = None
            self._operations.discard(operation)

    def cancel_active(
        self, checkpoint: Callable[[], None] | None = None, operation_id: str = ""
    ) -> bool:
        with self._lock:
            operation = self._active_operation
            if operation is None or (
                checkpoint is not None and operation.checkpoint is not checkpoint
            ):
                return False
            if operation_id and operation.id != operation_id:
                return False
            operation.cancelled.set()
            if operation.owns_guard:
                operation.owns_guard = False
                self._search_lock.release()
            self._active_operation = None
            return True

    def manage_searches(
        self, action: str, search_id: str = "", operation_id: str = ""
    ) -> dict[str, Any]:
        with self._lock:
            if action == "cancel":
                return {"cancelled": self.cancel_active(operation_id=operation_id)}
            if action in {"clear", "clear_all"}:
                keys = list(self._sessions) if action == "clear_all" else [search_id]
                removed = 0
                for key in keys:
                    if key in self._sessions:
                        del self._sessions[key]
                        self._retire_locked(key)
                        removed += 1
                return {"cleared": removed}
            if action != "list":
                return {"error": "bad_request"}
            self._expire_locked()
            active = self._active_operation
            return {
                "active_operation": None
                if active is None
                else {
                    "id": active.id,
                    "source_id": active.source_id,
                    "mode": active.mode,
                },
                "retiring_operations": len(self._operations) - int(active is not None),
                "searches": [
                    {
                        "search_id": session.search_id,
                        "mode": session.mode,
                        "source": session.source.get("name"),
                        "counts": copy.deepcopy(session.counts),
                    }
                    for session in self._sessions.values()
                ],
            }

    def _publish(
        self,
        source_id: str,
        mode: str,
        request_query: dict[str, Any],
        page_size: int,
        answer: Any,
        checkpoint: Callable[[], None],
        *,
        shared: _StoredRows | None = None,
        matcher_scope: str = "",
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
        source = self._source_metadata(source_id, answer)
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
        if self.disclosure is not None:
            extra["disclosure"] = self.disclosure.describe(source_id)
        if source.get("external_only"):
            counts = None
            extra["navigation_only"] = True
        details = self._source_details(source_id)
        for key in ("scope", "limits", "note"):
            if key in details:
                source.setdefault(key, details[key])
        raw_warnings = answer.get("warnings", [])
        warnings = with_sort_warning(
            raw_warnings if isinstance(raw_warnings, list) else [], sort_warning
        )
        # Bound the snapshot metadata too: the submitted query/mode/counts, the
        # source block, warnings, a fixed session overhead, and one reserved
        # cursor slot per row. This is serialized-retention accounting, not a
        # row-only cap.
        retained = (
            _json_size(source)
            + _json_size(warnings)
            + _json_size({"mode": mode, "query": request_query, "counts": counts})
            + _json_size(extra)
            + _SESSION_OVERHEAD
        )
        external_bytes = self._external_retained()
        if retained + external_bytes > self._max_retained:
            checkpoint()
            return self._storage_limit(retained + external_bytes)
        # Cursor offsets belong to each view even when row payloads are shared.
        if shared is None:
            rows: list[dict[str, Any]] = []
            size_list: list[int] = []
            for group, group_rows in (("likely", likely), ("less", less)):
                for row in group_rows:
                    if self.disclosure is not None:
                        tagged = self.disclosure.search_row(
                            row, source_id, group, matcher_scope=matcher_scope
                        )
                    else:
                        tagged = annotate_row(row, group)
                    tagged["group"] = group
                    row_size = _json_size(tagged)
                    retained += row_size + _CURSOR_RETENTION
                    if retained + external_bytes > self._max_retained:
                        checkpoint()
                        return self._storage_limit(retained + external_bytes)
                    rows.append(tagged)
                    size_list.append(row_size)
            shared = _StoredRows(tuple(rows), tuple(size_list), sum(size_list))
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
            external_bytes = self._external_retained()
            if retained + external_bytes > self._max_retained:
                return self._storage_limit(retained + external_bytes)
            self._expire_locked()
            while self._sessions and (
                len(self._sessions) >= self._max_sessions
                or self._retained_locked(session) + external_bytes > self._max_retained
            ):
                oldest = min(
                    self._sessions, key=lambda key: self._sessions[key].last_access
                )
                del self._sessions[oldest]
                self._retire_locked(oldest)
            self._sessions[search_id] = session
            return page

    def _storage_limit(self, retained: int) -> dict[str, Any]:
        return {
            "error": "storage_limit",
            "bytes": retained,
            "limit": self._max_retained,
            "hint": (
                "Staged search snapshots exceeded the "
                f"{format_limit(self._max_retained)} memory limit. "
                "Narrow the query or clear older snapshots via "
                'manage_searches(action="clear"|"clear_all").'
            ),
        }

    def get_search_results(self, search_id: str, cursor: str) -> dict[str, Any]:
        """Read one page from a stored snapshot; never run or fetch the search."""
        if not isinstance(search_id, str) or not search_id:
            return {"error": "search_not_found"}
        if cursor == "":
            with self._lock:
                self._expire_locked()
                session = self._sessions.get(search_id)
                if session is None:
                    return {
                        "error": "cursor_expired"
                        if search_id in self._retired
                        else "search_not_found"
                    }
                session.last_access = self._clock()
                return self._page_locked(session, 0)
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
            offset = session.cursors.get(token)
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

    def _snapshot_payload(
        self, search_id: str, *, source_order: bool, copy_rows: bool
    ) -> dict[str, Any]:
        session = self._capture_session(search_id)
        if session is None:
            return {"error": "search_not_found"}
        # Retirement removes the registry entry, not the captured immutable rows.
        rows = session.stored.rows if source_order else session.rows
        return {
            "search_id": search_id,
            "mode": session.mode,
            "query": _copy_value(session.query),
            "source": _copy_value(session.source),
            "counts": _copy_value(session.counts),
            "rows": _copy_value(rows) if copy_rows else rows,
            "warnings": _copy_value(session.warnings),
            **_copy_value(session.extra),
        }

    def snapshot(self, search_id: str, *, source_order: bool = False) -> dict[str, Any]:
        """A complete retained snapshot with detached row copies, not a wire page.

        ``source_order`` returns the rows in the order the source supplied them;
        the default returns the active display sort.
        """
        return self._snapshot_payload(
            search_id, source_order=source_order, copy_rows=True
        )

    def snapshot_view(
        self, search_id: str, *, source_order: bool = False
    ) -> dict[str, Any]:
        """A read-only snapshot view sharing retained immutable row dicts.

        Callers must never mutate rows or nested row values returned here (safe
        for ``DisclosurePolicy.search(..., owned_rows=True)`` and read-only
        ``cpe.export.snapshot.write``, never for ``DisclosurePolicy.present``).
        """
        return self._snapshot_payload(
            search_id, source_order=source_order, copy_rows=False
        )

    def reorder(
        self,
        search_id: str,
        sort: str = "source",
        page_size: int = 20,
        sort_received: bool = False,
    ) -> dict[str, Any]:
        """Publish the snapshot's rows in another order without searching again.

        Online rows follow the same rule as ``search_pattern``: a provider-sorted
        snapshot is never re-sorted locally, and other online rows are sorted
        only with ``sort_received``.
        """
        if sort not in SORTS or not isinstance(sort_received, bool):
            return {"error": "bad_sort"}
        if (
            isinstance(page_size, bool)
            or not isinstance(page_size, int)
            or not 1 <= page_size <= 100
        ):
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
        return self._publish(
            session.query.get("source_id", session.source["name"]),
            session.mode,
            query,
            page_size,
            answer,
            _noop,
            shared=session.stored,
        )

    # --------------------------------------------------------------- internals
    def withheld_matcher_scope(self, source_id: str, mode: str) -> str:
        """Evidence produced by shared matcher routes with a withheld record."""
        if self.disclosure is None or self.disclosure.allows(source_id):
            return ""
        if (
            source_id not in LOCAL_SOURCE_IDS
            and base_source(source_id) not in RECORD_SOURCES
        ):
            return ""
        return "literal_occurrence" if mode == "words" else "structural_candidate"

    def _run(
        self,
        source_id: str,
        mode: str,
        first: str,
        second: str,
        query: str,
        checkpoint: Callable[[], None],
        *,
        library: Library | None = None,
    ) -> dict[str, Any]:
        if source_id in LOCAL_SOURCE_IDS:
            include_records = not self.withheld_matcher_scope(source_id, mode)
            if library is None:
                library = self._get_library(source_id)
            if library is None:
                status = self._local_status(source_id) if self._local_status else {}
                return {"error": status.get("load_error") or "local_unconfigured"}
            if mode == "pair":
                answer = _gui_search_pair(
                    library,
                    first,
                    second,
                    checkpoint=checkpoint,
                    include_records=include_records,
                )
            else:
                answer = _gui_search_words(
                    library,
                    query,
                    checkpoint=checkpoint,
                    include_records=include_records,
                )
            return {
                **answer,
                "source": {
                    "name": source_id,
                    "text_count": len(library.texts),
                    "skipped_count": len(library.skipped),
                },
            }
        return self._run_options(source_id, mode, first, second, query, checkpoint, {})

    def _run_options(
        self,
        source_id: str,
        mode: str,
        first: str,
        second: str,
        query: str,
        checkpoint: Callable[[], None],
        options: dict[str, str],
        sort: str = "source",
    ) -> dict[str, Any]:
        if source_id in LOCAL_SOURCE_IDS:
            return self._run(source_id, mode, first, second, query, checkpoint)
        # Each documented option maps to its adapter field; search_pattern has
        # already refused any other key, so a raw adapter field cannot override it.
        request: dict[str, Any] = {"source": source_id, "mode": mode}
        # Only a verified provider order is sent, as the GUI submit handler does
        # for CBETA; the answer's server_sort then records what was applied.
        requested_order = provider_sort(source_id, sort)
        if requested_order is not None:
            request["sort"] = requested_order
        if source_id == "historydb":
            request["site"] = options.get("historydb_site", "")
            request["item"] = options.get("historydb_item", "")
        elif source_id == "nahf":
            request["item"] = options.get("nahf_item", "")
        elif source_id == "ships":
            request["database"] = options.get("ships_database", "diaries")
        if mode == "pair":
            request.update(first=first, second=second)
        else:
            request["query"] = query
        return self.registry.search(
            request,
            checkpoint,
            include_records=not self.withheld_matcher_scope(source_id, mode),
        )

    def _client(self, source_id: str) -> Any | None:
        return self.registry.client(source_id)

    def _get_library(self, source_id: str) -> Library | None:
        if self._library_provider is not None:
            return self._library_provider(source_id)
        return self._library if source_id == "local" else None

    @staticmethod
    def _known_source(source_id: str) -> bool:
        return source_id in ADVERTISED_SOURCES or (
            source_id.startswith("docusky:") and valid_database_name(source_id[8:])
        )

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

    def _source_metadata(
        self, source_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]:
        if isinstance(answer.get("source"), dict):
            return copy.deepcopy(answer["source"])
        if source_id in LOCAL_SOURCE_IDS:
            library = self._get_library(source_id)
            return {
                "name": source_id,
                "text_count": len(library.texts) if library else 0,
                "skipped_count": len(library.skipped) if library else 0,
            }
        source = answer.get("source")
        if not isinstance(source, dict):
            return {"name": source_id}
        return copy.deepcopy(source)

    def _expire_locked(self) -> None:
        now = self._clock()
        expired = [
            key
            for key, session in self._sessions.items()
            if now - session.last_access > self._ttl
        ]
        for key in expired:
            del self._sessions[key]
            self._retire_locked(key)

    def _retained_locked(self, incoming: _Session | None = None) -> int:
        # Recompute from live views so eviction of the original view never
        # releases a payload still referenced by another sort order.
        sessions = list(self._sessions.values())
        if incoming is not None:
            sessions.append(incoming)
        payloads = {session.stored for session in sessions}
        return sum(session.bytes - session.stored.bytes for session in sessions) + sum(
            payload.bytes for payload in payloads
        )

    def _retire_locked(self, search_id: str) -> None:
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
            **_copy_value(session.extra),
            "search_id": session.search_id,
            "mode": session.mode,
            "query": _copy_value(session.query),
            "source": _copy_value(session.source),
            "counts": _copy_value(session.counts),
            "warnings": _copy_value(session.warnings),
            "rows": rows,
            "omitted": omitted,
            "returned": len(rows),
            "next_cursor": next_cursor,
        }

    def _response_limit(self, payload: dict[str, Any]) -> dict[str, Any]:
        return response_limit_error(
            size=wire_size(payload), limit=self._response_budget
        )

    def _page_locked(self, session: _Session, offset: int) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        omitted: list[dict[str, Any]] = []
        index = offset
        base = self._page_payload(session, [], [], offset)
        current_wire = wire_size(base)
        if current_wire > self._response_budget:
            return self._response_limit(base)
        while index < len(session.rows) and (
            len(rows) + len(omitted) < session.page_size
        ):
            row = session.rows[index]
            row_size = session.row_sizes[index]
            if row_size > self._response_budget:
                entry = {
                    "result_index": index,
                    "reason": "row_too_large",
                    "bytes": row_size,
                }
                # The entry contributes its structured copy, its escaped text
                # copy, and a list separator when `omitted` is already non-empty.
                delta = _wire_fragment_size(entry) + (2 if omitted else 0)
                if current_wire + delta <= self._response_budget:
                    current_wire += delta
                    omitted.append(entry)
                    index += 1
                    continue
                candidate_omitted = [*omitted, entry]
                payload = self._page_payload(
                    session, rows, candidate_omitted, index + 1
                )
                exact_wire = wire_size(payload)
                if exact_wire <= self._response_budget:
                    current_wire = exact_wire
                    omitted = candidate_omitted
                    index += 1
                    continue
                if rows or omitted:
                    break
                return self._response_limit(payload)
            row_wire = session.wire_sizes[index]
            if row_wire is None:
                row_wire = _wire_fragment_size(row)
                session.wire_sizes[index] = row_wire
            digit_delta = len(str(len(rows) + 1)) - len(str(len(rows)))
            delta = row_wire + (2 if rows else 0) + 2 * digit_delta
            if current_wire + delta <= self._response_budget:
                current_wire += delta
                rows.append(row)
                index += 1
                continue
            candidate_rows = [*rows, row]
            payload = self._page_payload(session, candidate_rows, omitted, index + 1)
            exact_wire = wire_size(payload)
            if exact_wire <= self._response_budget:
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
            if exact_wire <= self._response_budget:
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
            session, [_copy_value(row) for row in rows], omitted, index
        )
        answer["next_cursor"] = next_cursor
        if wire_size(answer) > self._response_budget:
            return self._response_limit(answer)
        return answer


def _noop() -> None:
    """A checkpoint that does nothing."""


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
        _copy_value(item)
        for item in warnings
        if not (isinstance(item, str) and item in _SORT_WARNINGS)
    ]
    if warning is not None:
        kept.append(warning)
    return kept
