"""A library-injected application service for MCP frontends.

This module contains no MCP transport, SDK import, GUI window, preference or
provider request by itself.  The host supplies a preloaded
:class:`cpe.gui.service.Library`; online access is possible only for source IDs
listed in ``enabled_online`` and uses the same adapters as the desktop window.
"""

from __future__ import annotations

import copy
import inspect
import math
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.application.library_service import LibrarySlot
from cpe.diagnostics import log_failure
from cpe.docusky.adapter import valid_database_name
from cpe.gui.online import (
    SOURCE_OPTION_KEYS,
    SOURCE_OPTION_MAX_LENGTH,
    merge_docusky_page,
)
from cpe.gui.service import Library
from cpe.gui.service import search_pair as _gui_search_pair
from cpe.gui.service import search_words as _gui_search_words
from cpe.gui.sort_scope import SORTS, provider_sort
from cpe.itkc.adapter import COLLECTIONS
from cpe.match.engine import Settings
from cpe.mcp.disclosure import DisclosurePolicy
from cpe.mcp.response import RESPONSE_LIMIT
from cpe.mcp.snapshots import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_RETENTION_BYTES,
    SnapshotBatch,
    SnapshotStore,
    public_continuation,
    valid_page_size,
)
from cpe.mcp.sources import (
    LOCAL_SOURCE_IDS,
    SOURCE_IDS,
    SourceRegistry,
    docusky_details,
    english_catalog,
)
from cpe.sources import EXTERNAL_ONLY_SOURCES, RECORD_SOURCES, base_source

ADVERTISED_SOURCES = (*LOCAL_SOURCE_IDS, *SOURCE_IDS)
_WORDS_ONLY_SOURCES = frozenset(
    {
        "sillok",
        "nrich",
        "ith",
        "nahf",
        "vietdien",
        "sat",
        *EXTERNAL_ONLY_SOURCES,
        "thdl",
        "csid",
        "cand",
        "kyudb",
        "woodslip",
        "mokkanko",
        "ryuoki",
        "uigwe",
        "fosizhi",
        "nrich_epigraphy",
        "sinoryukyu",
        "huidian",
        "jozen",
        "jurin",
        "shinshu",
        "diary",
        "regional",
        "sinicacorp",
        "waks",
    }
)
_MAX_SEARCH_WORKERS = 4


class ServiceConfigError(ValueError):
    """An invalid service configuration supplied by the host."""


@dataclass(eq=False)
class SearchOperation:
    id: str
    source_id: str
    mode: str
    checkpoint: Callable[[], None]
    online_settings: Settings
    workers: int = 1
    cancelled: threading.Event = field(default_factory=threading.Event)
    owns_guard: bool = True
    batch: SnapshotBatch = field(default_factory=SnapshotBatch)

    def check(self) -> None:
        if self.cancelled.is_set():
            raise InterruptedError("MCP search cancelled")
        self.checkpoint()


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
        library_provider: Callable[[str], Library | LibrarySlot | None] | None = None,
        local_status: Callable[[str], dict[str, Any]] | None = None,
        external_retained: Callable[[], int] | None = None,
        max_sessions: int = 8,
        ttl_seconds: float = 900.0,
        max_retained_bytes: int = DEFAULT_RETENTION_BYTES,
        response_byte_budget: int = RESPONSE_LIMIT,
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
        # Checking cancellation and publishing the corresponding snapshots must
        # remain atomic, including the last panel of a multi-source operation.
        self._lock = threading.RLock()
        self._snapshots = SnapshotStore(
            lock=self._lock,
            clock=clock,
            max_sessions=_positive_int(max_sessions, "max_sessions"),
            ttl_seconds=float(ttl_seconds),
            max_retained_bytes=_positive_int(max_retained_bytes, "max_retained_bytes"),
            response_byte_budget=_positive_int(
                response_byte_budget, "response_byte_budget"
            ),
            external_retained=external_retained or (lambda: 0),
        )
        self._search_lock = threading.Lock()
        self._active_operation: SearchOperation | None = None
        self._operations: set[SearchOperation] = set()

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

    def _source_summary(
        self, source_id: str, slot: LibrarySlot | None = None
    ) -> dict[str, Any]:
        enabled = source_id in LOCAL_SOURCE_IDS or self.registry.enabled(source_id)
        catalog = english_catalog()
        error = slot.error if slot is not None else ""
        if source_id in LOCAL_SOURCE_IDS:
            if self._local_status is not None:
                # A workspace can advertise a saved path without loading it.
                status = self._local_status(source_id)
                configured = bool(status.get("configured"))
                error = error or status.get("load_error", "")
            else:
                slot = slot or self._read_slot(source_id)
                configured, error = slot.configured, slot.error
        else:
            configured = source_id != "itkc" or self.registry._has_itkc()
        return {
            "id": source_id,
            "name": catalog.get(f"source.{source_id}", source_id),
            "kind": "local" if source_id in LOCAL_SOURCE_IDS else "online",
            "enabled": enabled,
            "configured": configured,
            "available": enabled and configured and not error,
            **({"load_error": error} if error else {}),
        }

    def _source_details(self, source_id: Any) -> dict[str, Any]:
        if not isinstance(source_id, str) or not source_id:
            return {"error": "unknown_source"}
        if not self._known_source(source_id):
            return {"error": "unimplemented_source"}
        catalog = english_catalog()
        slot = self._read_slot(source_id) if source_id in LOCAL_SOURCE_IDS else None
        details: dict[str, Any] = {
            **self._source_summary(source_id, slot),
            "search_modes": ["words"]
            if source_id in _WORDS_ONLY_SOURCES
            else ["pair", "words"],
        }
        if slot is not None:
            library = slot.library if details["available"] else None
            details.update(
                {
                    **self._library_guidance(),
                    "text_count": len(library.texts) if library else 0,
                    "skipped_count": len(library.skipped) if library else 0,
                }
            )
            return details
        if base_source(source_id) == "docusky":
            details.update(docusky_details(source_id))
            return details
        prefix = f"source.{source_id}"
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
        elif source_id in ("kyudb", "sinoryukyu", "ryuoki", "sinicacorp"):
            choices = self.registry.catalog(source_id)
            details.update(
                option=choices["option"],
                default=choices["default"],
                collections=choices["items"],
            )
        return details

    @staticmethod
    def _library_guidance() -> dict[str, str]:
        catalog = english_catalog()
        return {
            "note": catalog.get("library.help", ""),
            "scope": catalog.get("library.guide.scope", ""),
            "provided": catalog.get("library.guide.provided", ""),
            "limits": catalog.get("library.guide.limits", ""),
        }

    # ------------------------------------------------------------------ search
    def search_pattern(
        self,
        source_id: str,
        mode: str = "pair",
        first: str = "",
        second: str = "",
        query: str = "",
        page_size: int = DEFAULT_PAGE_SIZE,
        *,
        checkpoint: Callable[[], None] | None = None,
        options: dict[str, str] | None = None,
        sort: str = "source",
        sort_received: bool = False,
        _operation: SearchOperation | None = None,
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
        if not valid_page_size(page_size):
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
        if source_id in LOCAL_SOURCE_IDS and self._local_status is not None:
            status = self._local_status(source_id)
            if status.get("load_error") or not status.get("configured"):
                return {"error": status.get("load_error") or "local_unconfigured"}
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

            settings = operation.online_settings
            local_library: Library | None = None
            if source_id in LOCAL_SOURCE_IDS:
                slot = self._read_slot(source_id)
                local_library = slot.library
                if local_library is None:
                    return {"error": slot.error or "local_unconfigured"}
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
                    source_id,
                    mode,
                    first,
                    second,
                    query,
                    check,
                    options or {},
                    sort,
                    settings,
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
            return self.publish_results(
                operation,
                source_id,
                request_query,
                page_size,
                answer,
                owned_rows=source_id in LOCAL_SOURCE_IDS,
                library=local_library,
            )
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            log_failure("search_pattern")
            return {"error": "source_internal"}
        finally:
            if _operation is None:
                self.finish_operation(operation)

    def continue_docusky_search(
        self,
        search_id: str,
        page_size: int = DEFAULT_PAGE_SIZE,
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Request one more DocuSky page and publish the search with its rows added.

        One call sends one provider request, as one click does on the desktop. The
        earlier snapshot keeps its rows. Asking it again returns the search ID of
        the continued snapshot instead of requesting the same page twice.
        """
        if not valid_page_size(page_size):
            return {"error": "bad_page_size"}
        check = checkpoint or _noop
        state = self._snapshots.continuation(search_id)
        if "error" in state:
            return state
        source_id = state["source_id"]
        if state["continuation"] is None or base_source(source_id) != "docusky":
            return {"error": "continuation_unsupported"}
        if not self.registry.enabled(source_id):
            return {"error": "source_disabled"}
        operation = self.begin_operation(check, source_id, state["mode"])
        if operation is None:
            return {"error": "search_busy"}
        try:
            check = operation.check
            check()
            from cpe.export.run_file import normalization_section

            # Another call may have continued this search before the operation began.
            state = self._snapshots.continuation(search_id)
            if "error" in state:
                return state
            if state["continued_as"]:
                return {
                    "error": "already_continued",
                    "continued_search_id": state["continued_as"],
                }
            query, continuation = state["query"], state["continuation"]
            if not continuation["has_more"]:
                return {
                    "error": "no_more_pages",
                    "continuation": public_continuation(continuation),
                }
            settings = operation.online_settings
            if normalization_section(settings.normalization) != query["normalization"]:
                # Rows matched under different rules would share one result list.
                return {"error": "normalization_changed"}
            answer = self.registry.search(
                {
                    "source": source_id,
                    "mode": state["mode"],
                    "page": continuation["page"] + 1,
                    **{
                        key: query[key]
                        for key in ("first", "second", "query")
                        if key in query
                    },
                },
                check,
                include_records=not self.withheld_matcher_scope(
                    source_id, state["mode"]
                ),
                settings=settings,
            )
            check()
            if "error" in answer:
                return {"error": str(answer["error"])}
            existing = self._snapshots.snapshot(
                search_id, source_order=True, copy_rows=True, defer_records=True
            )
            if "error" in existing:
                return existing
            try:
                merged = merge_docusky_page(
                    {**existing, "continuation": continuation}, answer
                )
            except ValueError:
                self._snapshots.end_continuation(search_id)
                return {"error": "page_repeated"}
            page = self.publish_results(operation, source_id, query, page_size, merged)
            if "search_id" in page:
                self._snapshots.mark_continued(search_id, page["search_id"])
            return page
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            log_failure("continue_docusky_search")
            return {"error": "source_internal"}
        finally:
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
                    # Reserve the shared budget in request order even then.
                    turns[index].wait()
                    turns[index + 1].set()

            with ThreadPoolExecutor(max_workers=len(source_ids)) as pool:
                searches = [
                    pool.submit(panel, index, source)
                    for index, source in enumerate(source_ids)
                ]
                answers = [search.result() for search in searches]
            return self._snapshots.commit_batch(
                operation.batch, answers, operation.check
            )
        finally:
            self.finish_operation(operation)

    def begin_operation(
        self,
        checkpoint: Callable[[], None],
        source_id: str,
        mode: str,
        *,
        workers: int = 1,
    ) -> SearchOperation | None:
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
            operation = SearchOperation(
                "operation_" + secrets.token_urlsafe(12),
                source_id,
                mode,
                checkpoint,
                self.registry.settings,
                workers,
            )
            self._active_operation = operation
            self._operations.add(operation)
            return operation

    def finish_operation(self, operation: SearchOperation) -> None:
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
                removed = self._snapshots.clear(
                    search_id, clear_all=action == "clear_all"
                )
                return {"cleared": removed}
            if action != "list":
                return {"error": "bad_request"}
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
                "searches": self._snapshots.list_searches(),
            }

    @property
    def max_retained_bytes(self) -> int:
        """Serialized byte limit shared by ordinary and staged searches."""
        return self._snapshots.max_retained_bytes

    @property
    def response_byte_budget(self) -> int:
        """Host wire budget for each result page."""
        return self._snapshots.response_byte_budget

    def reserve_external(self, retained: int) -> None:
        """Make room for the workspace's validated staged search state."""
        self._snapshots.reserve_external(retained)

    def publish_results(
        self,
        operation: SearchOperation,
        source_id: str,
        query: dict[str, Any],
        page_size: int,
        answer: dict[str, Any],
        *,
        owned_rows: bool = False,
        library: Library | None = None,
    ) -> dict[str, Any]:
        """Publish one verified search answer under its foreground operation."""
        return self._snapshots.publish(
            source_id,
            operation.mode,
            query,
            page_size,
            answer,
            operation.check,
            policy=self.disclosure,
            source_metadata=self._source_metadata,
            matcher_scope=self.withheld_matcher_scope(source_id, operation.mode),
            batch=operation.batch if operation.workers > 1 else None,
            owned_rows=owned_rows,
            library=library,
        )

    def get_search_results(self, search_id: str, cursor: str) -> dict[str, Any]:
        """Read one page from a stored snapshot without rerunning the search."""
        return self._snapshots.get_search_results(search_id, cursor)

    def select_row(self, search_id: str, row_id: str) -> dict[str, Any]:
        """One row of a retained snapshot, for reading or comparing its text."""
        return self._snapshots.select_row(search_id, row_id)

    def snapshot(self, search_id: str, *, source_order: bool = False) -> dict[str, Any]:
        """A complete retained snapshot with detached row copies, not a wire page.

        ``source_order`` returns the rows in the order the source supplied them;
        the default returns the active display sort.
        """
        return self._snapshots.snapshot(
            search_id, source_order=source_order, copy_rows=True
        )

    def snapshot_view(
        self,
        search_id: str,
        *,
        source_order: bool = False,
        defer_records: bool = False,
        lazy_rows: bool = False,
    ) -> dict[str, Any]:
        """A read-only snapshot view sharing retained immutable row dicts.

        Callers must never mutate rows or nested row values returned here (safe
        for ``DisclosurePolicy.search(..., owned_rows=True)`` and read-only
        ``cpe.export.snapshot.write``, never for ``DisclosurePolicy.present``).
        Pass ``defer_records`` and ``lazy_rows`` only for streaming export.
        """
        return self._snapshots.snapshot(
            search_id,
            source_order=source_order,
            copy_rows=False,
            defer_records=defer_records,
            lazy_rows=lazy_rows,
        )

    def reorder(
        self,
        search_id: str,
        sort: str = "source",
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_received: bool = False,
    ) -> dict[str, Any]:
        """Publish the snapshot's rows in another order without searching again.

        Online rows follow the same rule as ``search_pattern``: a provider-sorted
        snapshot is never re-sorted locally, and other online rows are sorted
        only with ``sort_received``.
        """
        return self._snapshots.reorder(
            search_id,
            sort,
            page_size,
            sort_received,
            policy=self.disclosure,
            source_metadata=self._source_metadata,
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
                slot = self._read_slot(source_id)
                library = slot.library
                if library is None:
                    return {"error": slot.error or "local_unconfigured"}
            kwargs: dict[str, Any] = {
                "checkpoint": checkpoint,
                "include_records": include_records,
            }
            handler = _gui_search_pair if mode == "pair" else _gui_search_words
            option = "defer_records" if include_records else "references_only"
            if option in inspect.signature(handler).parameters:
                kwargs[option] = True
            if mode == "pair":
                answer = _gui_search_pair(library, first, second, **kwargs)
            else:
                answer = _gui_search_words(library, query, **kwargs)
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
        settings: Settings | None = None,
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
            request["site"] = options.get("historydb_site") or "joseon"
        elif source_id == "nahf":
            request["item"] = options.get("nahf_item", "")
        elif source_id == "ships":
            request["database"] = options.get("ships_database", "diaries")
        elif source_id == "kyudb":
            request["collection"] = options.get("kyudb_collection", "GMS")
        elif source_id == "sinoryukyu":
            request["collection"] = options.get("sinoryukyu_collection", "all")
        elif source_id == "ryuoki":
            request["collection"] = options.get("ryuoki_collection", "01")
        elif source_id == "sinicacorp":
            request["collection"] = options.get("sinicacorp_collection", "akiwi")
        if mode == "pair":
            request.update(first=first, second=second)
        else:
            request["query"] = query
        return self.registry.search(
            request,
            checkpoint,
            include_records=not self.withheld_matcher_scope(source_id, mode),
            settings=settings,
        )

    def _client(self, source_id: str) -> Any | None:
        return self.registry.client(source_id)

    def _read_slot(self, source_id: str) -> LibrarySlot:
        value = (
            self._library_provider(source_id)
            if self._library_provider is not None
            else self._library
            if source_id == "local"
            else None
        )
        if isinstance(value, LibrarySlot):
            # Custom providers can include a stale cache alongside a read error.
            # Never use such a cache for matching or for advertised text counts.
            return value.failed(value.error) if value.error else value
        if self._local_status is not None:
            error = self._local_status(source_id).get("load_error")
            if error:
                return LibrarySlot(error=error)
        elif value is not None and not value.texts:
            # A bare empty host library has no evidence of a configured folder.
            return LibrarySlot()
        return LibrarySlot(library=value)

    @staticmethod
    def _known_source(source_id: str) -> bool:
        return source_id in ADVERTISED_SOURCES or (
            source_id.startswith("docusky:") and valid_database_name(source_id[8:])
        )

    def _source_metadata(
        self, source_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]:
        source = answer.get("source")
        if isinstance(source, dict):
            source = copy.deepcopy(source)
        elif source_id in LOCAL_SOURCE_IDS:
            library = self._read_slot(source_id).library
            source = {
                "name": source_id,
                "text_count": len(library.texts) if library else 0,
                "skipped_count": len(library.skipped) if library else 0,
            }
        else:
            source = {"name": source_id}
        details = (
            self._library_guidance()
            if source_id in LOCAL_SOURCE_IDS
            else self._source_details(source_id)
        )
        for key in (
            "scope",
            "limits",
            "note",
            "provider_page_size",
            "provider_max_pages",
        ):
            if key in details:
                source.setdefault(key, details[key])
        return source


def _noop() -> None:
    """A checkpoint that does nothing."""
