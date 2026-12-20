"""Desktop search window: the page in cpe/gui/static inside a native web view.

The page talks to Python through the in-process bridge (window.pywebview.api),
not over a local HTTP server: on the researcher's Windows machine a Python process
sending more than about 16 KB over localhost TCP lost data or stalled, while the bridge
moved 4 MB intact (docs/decisions.md "The GUI is built before gate 1-A is complete").
`webview` is imported only when a window opens, so the API is testable without it.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import re
import secrets
import sqlite3
import sys
import threading
import urllib.parse
import uuid
from base64 import b64encode
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Literal

from cpe.application import library_service, review_service
from cpe.application.library_service import LibraryService
from cpe.docusky.adapter import (
    BY_DATABASE,
    MAX_DATABASE_NAME_CHARS,
    MAX_MANUAL_PAGES,
    DocuskyError,
    profile_for_source,
)
from cpe.export import collation
from cpe.export import snapshot as snapshot_export
from cpe.export.deferred import DEFERRED_RECORD_TYPES
from cpe.export.run_file import (
    ENGINE_VERSION,
    inputs_section,
    normalization_section,
    settings_section,
)
from cpe.gui import compare, review, review_backup
from cpe.gui import patterns as gui_patterns
from cpe.gui.cand import search_cand as search_cand
from cpe.gui.compare_worker import AlignmentWorkerError, ComparisonCancelled
from cpe.gui.csid import search_csid as search_csid
from cpe.gui.external import search_engishiki as search_engishiki
from cpe.gui.external import search_jicheng as search_jicheng
from cpe.gui.external import search_ships as search_ships
from cpe.gui.fosizhi import search_fosizhi as search_fosizhi
from cpe.gui.kyudb import search_kyudb as search_kyudb
from cpe.gui.mokkanko import search_mokkanko as search_mokkanko
from cpe.gui.nrich_epigraphy import search_nrich_epigraphy as search_nrich_epigraphy
from cpe.gui.online import (
    itkc_plan,
    merge_docusky_page_results,
    repeated_docusky_page,
    search_docusky,
)
from cpe.gui.online import search_aksarchive as search_aksarchive
from cpe.gui.online import search_cbeta as search_cbeta
from cpe.gui.online import search_cyberseodang as search_cyberseodang
from cpe.gui.online import search_historydb as search_historydb
from cpe.gui.online import search_ith as search_ith
from cpe.gui.online import search_itkc as search_itkc
from cpe.gui.online import search_nahf as search_nahf
from cpe.gui.online import search_ndl as search_ndl
from cpe.gui.online import search_nrich as search_nrich
from cpe.gui.online import search_sat as search_sat
from cpe.gui.online import search_sillok as search_sillok
from cpe.gui.online import search_vietdien as search_vietdien
from cpe.gui.preferences import Preferences, config_dir
from cpe.gui.result_snapshots import (
    PreparedSnapshot,
    ResultSnapshotStore,
    SharedInputs,
    SnapshotError,
)
from cpe.gui.ryuoki import search_ryuoki as search_ryuoki
from cpe.gui.search_session import ItkcSearchSession
from cpe.gui.service import (
    Library,
    search_pair,
    search_words,
)
from cpe.gui.sort_scope import SORTS
from cpe.gui.thdl import search_thdl as search_thdl
from cpe.gui.uigwe import search_uigwe as search_uigwe
from cpe.gui.woodslip import search_woodslip as search_woodslip
from cpe.gui.work_finder import work_finder_catalog
from cpe.local.import_providers import OFFLINE_PROVIDERS
from cpe.local.release_jobs import ReleaseJobs, convert_release
from cpe.local.search import SEARCH_VERSION
from cpe.local.txt import BUNDLE_SUFFIX, InputError, manifest_path
from cpe.match.dsl import DslError
from cpe.match.dsl import parse as parse_pattern_dsl
from cpe.match.engine import Settings
from cpe.match.pattern_file import PatternFileError
from cpe.match.pattern_file import loads as load_pattern_file
from cpe.normalize.options import (
    NormalizationError,
    Options,
    VariantTable,
    load_variant_table,
    variant_table,
)
from cpe.sources import (
    DOCUSKY_PREFIX,
    EXTERNAL_ONLY_SOURCES,
    LOCAL_SOURCE_IDS,
    ONLINE_SOURCE_IDS,
    base_source,
    dispatch_online_search,
    is_online_source,
    make_online_client,
    normalize_online_source,
)
from cpe.sources import (
    docusky_catalog as shared_docusky_catalog,
)
from cpe.sources import (
    historydb_catalog as shared_historydb_catalog,
)
from cpe.sources import (
    kyudb_catalog as shared_kyudb_catalog,
)
from cpe.sources import (
    nahf_catalog as shared_nahf_catalog,
)


def _unavailable_comparison_error(comparison: Mapping[str, Any]) -> dict[str, Any]:
    """Extract an error response for an unavailable comparison."""
    extra = {"max_chars": comparison["max_chars"]} if "max_chars" in comparison else {}
    raw = comparison.get("error")
    if isinstance(raw, str) and raw:
        error = raw
        return {"error": error, **extra}
    return {"error": "collation_unavailable", **extra}


def _safe_file_type_label(label: Any, fallback: str) -> str:
    """Sanitize a dialog filter description so pywebview's parser accepts it.

    pywebview accepts only ``[\\w ]+`` before ``(*.ext)`` and raises ``ValueError``
    on characters such as ``-`` or ``(``.
    """
    cleaned = re.sub(r"[^\w ]+", " ", str(label or "")).strip()
    collapsed = " ".join(cleaned.split())
    return collapsed or fallback


MAX_PATTERN_FILE_BYTES = 1024 * 1024
MAX_VARIANT_TABLE_BYTES = 16 * 1024 * 1024
MAX_REVIEW_SOURCE_CHARS = len(DOCUSKY_PREFIX) + MAX_DATABASE_NAME_CHARS
MAX_PATTERN_TOKENS = 16
MAX_EXPORT_TOKENS = 8
MAX_PATTERN_PRESETS = 50
MAX_PRESET_NAME_CHARS = 80
MAX_PRESET_EXPR_CHARS = 2_000
MAX_MARKER_CHARS = 8
DEFAULT_LOCAL_CONTEXT_RADIUS = 1_200
MAX_LOCAL_CONTEXT_RADIUS = 20_000

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
I18N = HERE / "i18n"
# English is the source catalog (AGENTS.md "Language"); this order is the menu order.
LANGUAGES = ("ko", "ja", "zh-Hans", "zh-Hant", "vi", "en")
LOCAL_SOURCES = LOCAL_SOURCE_IDS
ONLINE_SOURCES = ONLINE_SOURCE_IDS
online_source = is_online_source


@lru_cache(maxsize=len(LANGUAGES))
def _catalog(code: str) -> dict[str, str]:
    data: dict[str, str] = json.loads(
        (I18N / f"{code}.json").read_text(encoding="utf-8")
    )
    return data


@lru_cache(maxsize=1)
def _home_icon(path: Path) -> str:
    icon = b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{icon}"


@dataclass(frozen=True)
class _StagedDocuSkyPage:
    source: str
    snapshot_id: str
    settings: Settings
    answer: dict[str, Any]


def _matcher_provenance(settings: Settings) -> dict[str, Any]:
    return {
        "normalization": normalization_section(settings.normalization),
        "settings": {
            **settings_section(settings),
            "state_limit": settings.state_limit,
            "result_limit": settings.result_limit,
        },
    }


def _docusky_page_error(
    previous: Mapping[str, Any], request: Mapping[str, Any], settings: Settings
) -> str | None:
    query = previous["query"]
    continuation = previous.get("continuation") or {}
    fields = ("query",) if query.get("mode") == "words" else ("first", "second")
    if (
        previous["source_id"] != request["source"]
        or query.get("mode") != request.get("mode")
        or any(query.get(field) != request.get(field) for field in fields)
        or not continuation.get("has_more")
        or continuation.get("page") != request["page"] - 1
    ):
        return "bad_request"
    if previous["generation"] != request.get("generation") or any(
        previous.get(k) != v for k, v in _matcher_provenance(settings).items()
    ):
        return "search_cancelled"
    return None


def _local_search_answer(
    library: Library, answer: dict[str, Any], pattern_bytes: bytes | None = None
) -> dict[str, Any]:
    if "error" in answer:
        return answer
    provenance = library._export_provenance
    if provenance is None:
        inputs = inputs_section([text.local for text in library.texts])
        for entry, text in zip(inputs, library.texts, strict=True):
            entry.update(
                sha256_scope="reference_utf8"
                if text.local.path.name.lower().endswith(BUNDLE_SUFFIX)
                else "input_bytes",
                era=text.local.era,
                year=text.local.year,
                year_end=text.local.year_end,
            )
        provenance = {
            **_matcher_provenance(library.settings),
            "inputs": SharedInputs(inputs),
        }
        library._export_provenance = provenance
    provenance = {
        **provenance,
        "engine_version": SEARCH_VERSION
        if answer.get("mode") == "words"
        else ENGINE_VERSION,
    }
    if pattern_bytes is not None:
        provenance["pattern_file_sha256"] = hashlib.sha256(pattern_bytes).hexdigest()
    return {**answer, "_export_provenance": provenance}


def _continue_row_ids(
    kept: Sequence[dict[str, Any]], added: Sequence[dict[str, Any]]
) -> None:
    """Renumber appended rows in place so every row ID in the snapshot is unique.

    Each search call numbers its rows from r000001, so a later page arrives with
    IDs the kept rows already use. ``select_row`` and the review fingerprint
    resolve a row by this ID; a repeated ID would make them return the first
    page's row instead. Kept rows keep their IDs because the displayed panel and
    saved review candidates already refer to them. A canonical record carrying
    the same ID is renumbered with its row so the export does not disagree with
    the display.
    """
    used = {row.get("id") for row in kept}
    number = len(kept)
    for row in added:
        old = row.get("id")
        number += 1
        while f"r{number:06d}" in used:
            number += 1
        new = f"r{number:06d}"
        used.add(new)
        row["id"] = new
        record = row.get("record")
        if isinstance(record, dict) and record.get("result_id") == old:
            record["result_id"] = new
        elif isinstance(record, DEFERRED_RECORD_TYPES) and (
            record.current_result_id() == old
        ):
            row["record"] = record.with_result_id(new)


@dataclass(frozen=True)
class _VariantDraft:
    token: str
    path: Path
    table: VariantTable


def _read_normalization_table(path: Path) -> tuple[Path, VariantTable]:
    resolved = path.resolve()
    if not resolved.is_file() or resolved.stat().st_size > MAX_VARIANT_TABLE_BYTES:
        raise NormalizationError("Invalid variant table file or size")
    return resolved, load_variant_table(resolved)


class Api:
    """Methods the page calls; each returns plain JSON-compatible values."""

    def __init__(
        self,
        library: Library,
        preferences: Preferences | None = None,
        folder: str = "",
    ) -> None:
        self._preferences = preferences or Preferences()
        self._client_lock = threading.RLock()
        self._itkc_session_lock = threading.RLock()
        self._itkc_start_lock = threading.Lock()
        self._itkc_session: ItkcSearchSession | None = None
        self._search_generation = 0
        self._submitted_search: review_service.SubmittedSearch | None = None
        self._snapshot_lock = threading.RLock()
        self._result_snapshots = ResultSnapshotStore(max_snapshots=16)
        self._panel_snapshots: dict[str, str] = {}
        self._snapshot_generation: int | None = None
        self._pattern_lock = threading.Lock()
        self._pattern_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._recent_pattern: tuple[str, dict[str, str]] | None = None
        self._compare_variant_lock = threading.Lock()
        self._compare_variant_table: VariantTable | None = None
        self._compare_variant_path: Path | None = None
        # The cancel event of the comparison call in flight, None between calls.
        # Only _begin_comparison and _end_comparison replace it.
        self._compare_lock = threading.Lock()
        self._compare_cancel: threading.Event | None = None
        self._compare_cache: dict[str, tuple[tuple[Any, ...], Any]] = {}
        self._compare_review_revision = 0
        self._export_lock = threading.Lock()
        self._export_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._export_overwrite_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._ctp_operation_lock = threading.Lock()
        self._norm_variant_draft: _VariantDraft | None = None
        self._norm_variants_path: Path | None = None
        self._norm_variants_missing = False
        restored_opts, v_path, v_missing = self._restore_saved_normalization(
            library.settings
        )
        if library.settings.normalization == restored_opts:
            self._norm_variants_path = v_path
            self._norm_variants_missing = v_missing
        elif library.settings.normalization == Options():
            self._norm_variants_missing = v_missing
            try:
                new_settings = replace(library.settings, normalization=restored_opts)
                library = library.renormalize(new_settings)
                self._norm_variants_path = v_path
            except (InputError, NormalizationError):
                pass
        self._libraries = LibraryService(library, self._preferences, folder)
        self._review_service = review_service.ReviewService(self._libraries)
        self._window: Any = None
        # Online clients live for the session, so their call caps count every search.
        for code in ONLINE_SOURCE_IDS:
            if code not in EXTERNAL_ONLY_SOURCES:
                setattr(self, f"_{code}", None)
        # Tests replace CTP's transport here; None means the real network.
        self._ctp_transport: Any = None
        self._ctp: Any = None
        # Tests replace the portal's transport with recorded answers.
        self._portal: Any = None
        self._portal_transport: Any = None
        self._external: Any = None
        self._external_pending: Any = None
        self._external_token = ""
        self._external_generation = 0
        self._external_lock = threading.Lock()
        self._external_download_lock = threading.Lock()
        self._external_write_lock = threading.Lock()
        self._external_job_lock = threading.Lock()
        self._external_job: dict[str, Any] | None = None
        self._external_closed = False
        self._release_jobs = ReleaseJobs()
        self._docusky_staged: OrderedDict[str, _StagedDocuSkyPage] = OrderedDict()
        self._rise: Any = None
        self._rise_lock = threading.Lock()

    def _rise_client(self) -> Any:
        from cpe.local.rise import RiseClient

        with self._rise_lock:
            if self._rise is None:
                self._rise = RiseClient()
            return self._rise

    def rise_books(self, page: Any = 1) -> dict[str, Any]:
        """One page of the verified MPIWG catalog for the book picker."""
        from cpe.local.external import ExternalError
        from cpe.local.rise import books

        try:
            return books(self._rise_client(), page)
        except ExternalError as error:
            return {"error": error.code}

    def rise_sections(self, resource_uuid: Any) -> dict[str, Any]:
        """The selected book's sections; no caller-supplied section ids."""
        from cpe.local.external import ExternalError
        from cpe.local.rise import sections

        try:
            return sections(self._rise_client(), resource_uuid)
        except ExternalError as error:
            return {"error": error.code}

    def preview_external(
        self, provider: str, address: str, revision: str = ""
    ) -> dict[str, Any]:
        return self._preview_external(provider, address, revision=revision)

    def _preview_external(
        self, provider: str, address: str, control: Any = None, revision: str = ""
    ) -> dict[str, Any]:
        """Fetch one supplied book; keep preview bytes only until import/replacement."""
        from cpe.local.external import NDL, ExternalClient, ExternalError, fetch
        from cpe.local.external import transport as external_transport
        from cpe.ndl.adapter import NdlCapReached, NdlError
        from cpe.ndl.adapter import urllib_transport as ndl_transport

        def download_transport(url: str, timeout: float) -> bytes:
            if url.startswith(NDL):
                try:
                    data: bytes = self.ndl_client().request(url, {})
                    return data
                except NdlCapReached:
                    raise ExternalError("external_cap") from None
                except NdlError:
                    raise ExternalError("external_network") from None
            return external_transport(url, timeout)

        def download_stream(url: str, timeout: float, task: Any) -> bytes:
            if not url.startswith(NDL):
                return external_transport(url, timeout, task)
            source = self.ndl_client()
            try:
                data: bytes = source.request(
                    url,
                    {},
                    (lambda u, p, t: external_transport(u, t, task))
                    if source.transport is ndl_transport
                    else None,
                    checkpoint=task.checkpoint,
                    wait=lambda seconds: task.wait(seconds, source.sleep),
                )
                return data
            except NdlCapReached:
                raise ExternalError("external_cap") from None
            except NdlError:
                raise ExternalError("external_network") from None

        # _external_lock guards only the pending preview, its token and the
        # generation; holding it across the download would make discard,
        # external_unit, import and report wait for the whole download.
        # Starting a preview, or a discard without a token, moves the
        # generation on, so this download's result is published only if
        # nothing replaced or discarded it meanwhile.
        with self._external_lock:
            self._external_pending = None
            self._external_token = ""
            self._external_generation += 1
            generation = self._external_generation
            if self._external is None:
                self._external = ExternalClient(
                    transport=download_transport, streaming=download_stream
                )
            client = self._external
        # Downloads still run one at a time, as one shared request budget.
        with self._external_download_lock:
            try:
                if provider == "rise":
                    from cpe.local.rise import preview as rise_preview

                    download = rise_preview(self._rise_client(), address, control)
                elif provider in OFFLINE_PROVIDERS:
                    from cpe.local.offline import fetch_file

                    download = fetch_file(provider, address, revision, control)
                else:
                    download = fetch(str(provider), str(address), client, control)
                if control:
                    control.checkpoint()
            except ExternalError as error:
                return {"error": error.code}
        with self._libraries.lock:
            folder = self._libraries.folder
        edition = download.edition
        if folder:
            from cpe.local.external_store import saved_edition

            saved_book = Path(folder) / f"{download.provider}-{download.id}"
            existing_edition = saved_edition(saved_book)
            if existing_edition:
                edition = existing_edition
        token = uuid.uuid4().hex
        with self._external_lock:
            if generation != self._external_generation:
                return {"error": "external_stale"}
            self._external_pending = download
            self._external_token = token
            return {
                "token": token,
                "title": download.title,
                "edition": edition,
                "details": download.details,
                "units": [
                    {
                        "id": unit.id,
                        "characters": len(unit.text),
                        "page": int(unit.id.rsplit("_", 1)[1])
                        if download.provider == "ndl"
                        else None,
                    }
                    for unit in download.units
                ],
            }

    def external_unit(self, token: str, unit_id: str) -> dict[str, Any]:
        """Return only a unit actually supplied by the pending download."""
        with self._external_lock:
            if (
                not token
                or token != self._external_token
                or self._external_pending is None
            ):
                return {"error": "external_stale"}
            for unit in self._external_pending.units:
                if unit.id == unit_id:
                    return {"text": unit.text, "source": unit.source}
            return {"error": "external_selection"}

    def import_external(
        self, token: str, selected: Any, edition: str, reviewed: bool
    ) -> dict[str, Any]:
        """Save explicitly reviewed original-text units and reload the open folder."""
        with self._libraries.operation():
            from cpe.local.external import ExternalError, save

            # _external_lock guards only reading the pending preview here and
            # clearing it afterwards; the write to the folder runs outside it,
            # so discard, external_unit and a new preview do not wait for the
            # disk. _external_write_lock keeps writers one at a time and is
            # taken before _external_lock, never while holding it. The token
            # is checked inside the write lock: checked before it, a second
            # import of the same preview would pass the check, wait, and then
            # write the same units again.
            with self._external_write_lock:
                with self._external_lock:
                    pending = self._external_pending
                    if not token or token != self._external_token or pending is None:
                        return {"error": "external_stale"}
                if not isinstance(selected, list) or not all(
                    isinstance(item, str) for item in selected
                ):
                    return {"error": "external_selection"}
                if (
                    not self._libraries.folder
                    or not Path(self._libraries.folder).is_dir()
                ):
                    return {"error": "release_no_folder"}
                if destination_error := self._libraries.destination_error(
                    self._libraries.folder
                ):
                    return destination_error
                try:
                    imported = save(
                        pending,
                        selected,
                        Path(self._libraries.folder),
                        str(edition),
                        reviewed is True,
                    )
                except ExternalError as error:
                    return {"error": error.code}
                except OSError:
                    return {"error": "release_write_failed"}
                # A started write completes and is reported. A discard or a
                # new preview during it already replaced the token, so this
                # clears the preview only if it is still the one imported;
                # clearing unconditionally would drop the newer preview.
                with self._external_lock:
                    if token == self._external_token:
                        self._external_pending = None
                        self._external_token = ""
                return {
                    "imported": imported,
                    "library": self._libraries.refresh_import(self._libraries.folder),
                }

    def close_external_jobs(self) -> None:
        """Reject new previews and cancel/join any active preview job."""
        with self._external_job_lock:
            self._external_closed = True
            job = self._external_job
            if job and job["result"] is None:
                job["control"].cancel.set()
        if job:
            thread = job.get("thread")
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1)

    def start_external_preview(
        self, provider: str, address: str, revision: str = ""
    ) -> dict[str, Any]:
        """Start one bounded background download; progress/cancel never wait on I/O."""
        from cpe.local.external import DownloadControl

        with self._external_job_lock:
            if self._external_closed:
                return {"error": "external_cancelled"}
            if self._external_job and self._external_job["result"] is None:
                return {"error": "external_busy"}
            job_id = uuid.uuid4().hex
            task = DownloadControl()
            job: dict[str, Any] = {"id": job_id, "control": task, "result": None}
            self._external_job = job

            def work() -> None:
                try:
                    answer = self._preview_external(provider, address, task, revision)
                except Exception:
                    # An unexpected parser failure must retire the job instead of
                    # leaving the window polling a permanently running task.
                    answer = {"error": "external_format"}
                # A cancellation accepted after the last download checkpoint must
                # still win before the result and its preview token are published.
                with self._external_lock:
                    with self._external_job_lock:
                        if task.cancel.is_set():
                            if answer.get("token") == self._external_token:
                                self._external_pending = None
                                self._external_token = ""
                            answer = {"error": "external_cancelled"}
                        job["result"] = answer

            thread = threading.Thread(target=work, daemon=True)
            job["thread"] = thread
            try:
                thread.start()
            except RuntimeError:
                self._external_job = None
                return {"error": "import_internal"}
            return {"job": job_id}

    def save_external_report(self, token: str) -> dict[str, Any]:
        with self._libraries.operation():
            from cpe.local.external import ExternalError
            from cpe.local.external_store import save_report

            # Same locking as import_external: the report is written outside
            # _external_lock and one writer at a time. The report never clears
            # the preview, so a discard or new preview during the write keeps
            # its own state and the finished report is still returned.
            with self._external_write_lock:
                with self._external_lock:
                    pending = self._external_pending
                    if not token or token != self._external_token or pending is None:
                        return {"error": "external_stale"}
                if not self._libraries.folder:
                    return {"error": "release_no_folder"}
                try:
                    report = save_report(pending, Path(self._libraries.folder))
                    return {"report": str(report)}
                except ExternalError as error:
                    return {"error": error.code}
                except OSError:
                    return {"error": "release_write_failed"}

    def external_progress(self, job_id: str) -> dict[str, Any]:
        with self._external_job_lock:
            job = self._external_job
            if not job or job["id"] != job_id:
                return {"error": "external_stale"}
            return {
                **job["control"].snapshot(),
                "done": job["result"] is not None,
                "answer": job["result"],
            }

    def cancel_external(self, job_id: str) -> bool:
        with self._external_job_lock:
            job = self._external_job
            if not job or job["id"] != job_id or job["result"] is not None:
                return False
            job["control"].cancel.set()
            return True

    def has_external_history(self) -> dict[str, Any]:
        """Cheap receipt/directory presence check for enabling the History button."""
        from cpe.local.external import ExternalError
        from cpe.local.external_store import has_history

        with self._libraries.lock:
            folder = self._libraries.folder
        try:
            return (
                {"available": has_history(Path(folder))}
                if folder
                else {"available": False}
            )
        except ExternalError as error:
            return {"error": error.code}
        except OSError:
            return {"error": "external_history_conflict"}

    def external_history(self, folder: str | Path | None = None) -> dict[str, Any]:
        from cpe.local.external import ExternalError
        from cpe.local.external_store import history

        if folder is None:
            with self._libraries.lock:
                target_folder: str | Path = self._libraries.folder
        else:
            target_folder = folder
        try:
            return (
                {"books": history(Path(target_folder))}
                if target_folder
                else {"books": []}
            )
        except ExternalError as error:
            return {"error": error.code}
        except OSError:
            return {"error": "external_history_conflict"}

    def pick_external_xml(self, file_label: str) -> dict[str, Any]:
        if self._window is None:
            return {"cancelled": True}
        import webview

        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            file_types=(f"{_safe_file_type_label(file_label, 'XML files')} (*.xml)",),
        )
        return {"path": str(chosen[0])} if chosen else {"cancelled": True}

    def discard_external(self, token: str = "") -> bool:
        with self._external_lock:
            if token and token != self._external_token:
                return False
            self._external_pending = None
            self._external_token = ""
            # A download still running belongs to this generation; it must
            # not publish a preview after the discard.
            self._external_generation += 1
        return True

    def saved_language(self) -> str:
        """The language chosen last time, or "" so the page starts in the OS one."""
        code = self._preferences.get("language")
        return code if code in LANGUAGES else ""

    def save_language(self, code: str) -> bool:
        if code not in LANGUAGES:
            return False
        try:
            self._preferences.set("language", code)
        except OSError:
            return False
        return True

    def saved_sort(self) -> str:
        """Restore supported orders; old or corrupt values use source order."""
        order = self._preferences.get("result_sort")
        return order if order in SORTS else "source"

    def save_sort(self, order: Any) -> bool:
        if not isinstance(order, str) or order not in SORTS:
            return False
        try:
            self._preferences.set("result_sort", order)
        except OSError:
            return False
        return True

    def local_libraries(self) -> dict[str, Any]:
        return self._libraries.local_libraries()

    def activate_local(self, source: str) -> dict[str, Any]:
        return self._libraries.activate_local(source)

    def load_local(self, source: str) -> dict[str, Any]:
        return self._libraries.load_local(source)

    def reload_local(self, source: str) -> dict[str, Any]:
        return self._libraries.reload_local(source)

    def remove_local(self, source: str) -> dict[str, Any]:
        return self._libraries.remove_local(source)

    def set_sources(self, sources: Any, options: Any = None) -> dict[str, Any]:
        return self._libraries.set_sources(sources, options)

    def source_options(self) -> dict[str, str]:
        return self._libraries.source_options()

    def open_folder(self, folder: str, source: str = "") -> dict[str, Any]:
        return self._libraries.open_folder(folder, source)

    def library(self) -> dict[str, Any]:
        return self._libraries.library()

    def datasets(self) -> list[dict[str, str]]:
        """The institute releases the import dialog offers (cpe.local.portal); the
        page words their names and rights from its catalogs."""
        from cpe.local.portal import DATASETS, page_url

        return [
            {
                "pk": entry.pk,
                "institute": entry.institute,
                "rights": entry.rights,
                "page": page_url(entry.pk),
            }
            for entry in DATASETS
        ]

    def pick_folder(self) -> dict[str, Any]:
        """Ask for a folder with the system dialog without opening it yet."""
        if self._window is None:
            return {"cancelled": True}
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not chosen:
            return {"cancelled": True}
        return {"folder": str(chosen[0])}

    def _import_dataset(
        self, pk: str, folder: str = "", control: Any = None
    ) -> dict[str, Any]:
        """Download a listed release into a temporary file, convert it into folder,
        and open that folder."""
        with self._libraries.operation():
            from cpe.local.portal import PortalClient, download
            from cpe.local.releases import ReleaseError

            if not folder:
                with self._libraries.lock:
                    folder = self._libraries.folder
            if not folder or not Path(folder).is_dir():
                return {"error": "release_no_folder"}
            if destination_error := self._libraries.destination_error(folder):
                return destination_error
            with self._client_lock:
                if self._portal is None:
                    self._portal = PortalClient(transport=self._portal_transport)
            if control is not None:
                control.update(
                    phase="downloading", received=0, total=0, size_known=False
                )

            def on_download(received: int, total: int | None) -> None:
                if control is not None:
                    control.update(
                        phase="downloading",
                        received=received,
                        total=total or 0,
                        size_known=total is not None,
                    )

            try:
                path = download(
                    str(pk),
                    self._portal,
                    progress=on_download if control is not None else None,
                    checkpoint=control.checkpoint if control is not None else None,
                )
            except ReleaseError as error:
                return {"error": error.code}
            try:
                return self._import_release_file(str(path), folder, control=control)
            finally:
                path.unlink(missing_ok=True)

    def import_dataset(self, pk: str, folder: str) -> dict[str, Any]:
        """Download a listed release into a temporary file, convert it into folder,
        and open that folder."""
        return self._import_dataset(pk, folder)

    def choose_release_file(self, file_label: str) -> dict[str, Any]:
        """Ask the researcher for a local ZIP/XML release file without blocking jobs."""
        with self._libraries.operation():
            if self._window is None:
                return {"cancelled": True}
            import webview

            label = _safe_file_type_label(file_label, "Release files")
            chosen = self._window.create_file_dialog(
                webview.FileDialog.OPEN, file_types=(f"{label} (*.zip;*.xml)",)
            )
            if not chosen:
                return {"cancelled": True}
            return {"path": str(chosen[0])}

    def choose_release_directory(self) -> dict[str, Any]:
        """Ask the researcher for a directory of release files."""
        with self._libraries.operation():
            if self._window is None:
                return {"cancelled": True}
            import webview

            chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"cancelled": True}
            return {"source": str(chosen[0])}

    def _start_release_job(
        self,
        run: Callable[[Any], dict[str, Any]],
        *,
        on_done: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run a release download and import job with progress and cancel."""
        return self._release_jobs.start(run, on_done=on_done)

    def start_release_download(self, pk: str, folder: str = "") -> dict[str, Any]:
        """Start an asynchronous portal download and streaming release import."""
        return self._start_release_job(
            lambda control: self._import_dataset(pk, folder, control=control)
        )

    def start_release_file(self, path: str, folder: str = "") -> dict[str, Any]:
        """Start an asynchronous streaming import for a local release ZIP/XML file."""
        return self._start_release_job(
            lambda control: self._import_release_file(path, folder, control=control)
        )

    def start_release_directory(self, source: str, folder: str = "") -> dict[str, Any]:
        """Start an asynchronous streaming batch import for a folder of releases."""
        return self._start_release_job(
            lambda control: self._import_release_directory(
                source, folder, control=control
            )
        )

    def release_progress(self, job_id: str) -> dict[str, Any]:
        return self._release_jobs.progress(job_id)

    def cancel_release_import(self, job_id: str) -> bool:
        return self._release_jobs.cancel(job_id)

    def import_release(self, file_label: str, folder: str = "") -> dict[str, Any]:
        """Convert a release file the researcher already downloaded.

        `file_label` is the file-type name in the page's language, for the dialog.
        """
        with self._libraries.operation():
            if self._window is None:
                return {"cancelled": True}
            import webview

            label = _safe_file_type_label(file_label, "Release files")
            chosen = self._window.create_file_dialog(
                webview.FileDialog.OPEN, file_types=(f"{label} (*.zip;*.xml)",)
            )
            if not chosen:
                return {"cancelled": True}
            return self.import_release_file(str(chosen[0]), folder)

    def _convert_release(
        self, source: str, folder: str, control: Any, *, batch: bool
    ) -> dict[str, Any]:
        with self._libraries.operation():
            folder = folder or self._libraries.folder
            if not folder or not Path(folder).is_dir():
                return {"error": "release_no_folder"}
            if destination_error := self._libraries.destination_error(folder):
                return destination_error
            return convert_release(
                source,
                folder,
                batch=batch,
                control=control,
                reload_folder=self._libraries.refresh_import,
            )

    def _import_release_file(
        self, path: str, folder: str = "", control: Any = None
    ) -> dict[str, Any]:
        """Convert a release into folder (default: the open folder), then open it."""
        return self._convert_release(path, folder, control, batch=False)

    def import_release_file(self, path: str, folder: str = "") -> dict[str, Any]:
        """Convert a release into folder (default: the open folder), then open it."""
        return self._import_release_file(path, folder)

    def import_word(self, file_label: str, folder: str = "") -> dict[str, Any]:
        """Convert Word documents the researcher chooses; the files stay unchanged.

        `file_label` is the file-type name in the page's language, for the dialog.
        """
        with self._libraries.operation():
            if self._window is None:
                return {"cancelled": True}
            import webview

            label = _safe_file_type_label(file_label, "Word documents")
            chosen = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=(f"{label} (*.docx)",),
            )
            if not chosen:
                return {"cancelled": True}
            return self.import_word_files([str(path) for path in chosen], folder)

    def import_word_files(self, paths: Any, folder: str = "") -> dict[str, Any]:
        """Convert Word files into folder (default: the open folder), then open it."""
        with self._libraries.operation():
            from cpe.local.docx_import import import_documents
            from cpe.local.releases import ReleaseError

            if (
                not isinstance(paths, list)
                or not paths
                or not all(isinstance(path, str) and path for path in paths)
            ):
                return {"error": "word_unreadable"}
            folder = folder or self._libraries.folder
            if not folder or not Path(folder).is_dir():
                return {"error": "release_no_folder"}
            if destination_error := self._libraries.destination_error(folder):
                return destination_error
            try:
                imported = import_documents(
                    [Path(path) for path in paths], Path(folder)
                )
            except ReleaseError as error:
                return {"error": error.code}
            except OSError:
                return {"error": "release_write_failed"}
            return {"word": imported, "library": self._libraries.refresh_import(folder)}

    def import_releases(self, folder: str = "") -> dict[str, Any]:
        """Ask for the folder holding downloaded releases, then import them all."""
        with self._libraries.operation():
            if self._window is None:
                return {"cancelled": True}
            import webview

            chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"cancelled": True}
            return self.import_release_directory(str(chosen[0]), folder)

    def _import_release_directory(
        self, source: str, folder: str = "", control: Any = None
    ) -> dict[str, Any]:
        """Convert every release file under source into folder (default: the open
        folder), each as one complete release (cpe.local.batch), then open folder.

        The per-file results come back even when the folder cannot be opened
        afterwards; the library then carries its own error.
        """
        return self._convert_release(source, folder, control, batch=True)

    def import_release_directory(self, source: str, folder: str = "") -> dict[str, Any]:
        """Convert every release file under source into folder (default: the open
        folder), each as one complete release (cpe.local.batch), then open folder.

        The per-file results come back even when the folder cannot be opened
        afterwards; the library then carries its own error.
        """
        return self._import_release_directory(source, folder)

    def ctp_key_set(self) -> bool:
        """Whether a CTP API key is stored; the key itself never goes to the page."""
        return bool(self._preferences.get("ctp_key"))

    def save_ctp_key(self, key: str) -> bool:
        try:
            self._preferences.set("ctp_key", str(key).strip())
        except OSError:
            return False
        return True

    def import_ctp(
        self, address: str, folder: str = "", *, reset_cap: bool = True
    ) -> dict[str, Any]:
        """Save a CTP work into folder (default: the open text folder), then read it."""
        with self._libraries.operation(), self._ctp_operation_lock:
            if not folder:
                with self._libraries.lock:
                    folder = self._libraries.folder
            if not folder:
                return {"error": "ctp_no_folder"}
            if destination_error := self._libraries.destination_error(folder):
                return destination_error
            from cpe.ctp.adapter import CtpClient, CtpError, import_work

            if self._ctp is None:
                self._ctp = CtpClient()
            client = self._ctp
            client.apikey = self._preferences.get("ctp_key")
            # The GUI resets per import; MCP keeps a persistent session cap.
            if reset_cap:
                client.calls = 0
            if self._ctp_transport is not None:
                client.transport = self._ctp_transport
            try:
                imported = import_work(str(address), client, Path(folder))
            except CtpError as error:
                return {"error": error.code}
            except OSError:
                return {"error": "ctp_write_failed"}
            library = self._libraries.refresh_import(folder)
            return {"imported": imported, "library": library}

    def choose_folder(self, source: str = "") -> dict[str, Any]:
        """Ask for a folder with the system dialog, then open it."""
        if source and source not in LOCAL_SOURCES:
            return {"error": "bad_request"}
        with self._libraries.lock:
            if self._libraries.busy:
                return {"error": "local_busy"}
        if self._window is None:
            return {"cancelled": True}
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not chosen:
            return {"cancelled": True}
        return self.open_folder(str(chosen[0]), source)

    def set_title(self, text: str) -> None:
        """The page names the window in the chosen language."""
        if self._window is not None:
            self._window.set_title(str(text))

    def home_icon(self) -> str:
        """Send the image separately from WebView2's size-limited initial HTML."""
        return _home_icon(HERE / "assets" / "home-icon.png")

    def languages(self) -> list[dict[str, str]]:
        return [
            {"code": code, "name": self.catalog(code)["language.name"]}
            for code in LANGUAGES
        ]

    def catalog(self, code: str) -> dict[str, str]:
        if code not in LANGUAGES:
            # Only the listed files: a code from the page never becomes a path.
            return {}
        return _catalog(code).copy()

    def open_link(self, url: str) -> bool:
        """Open a result's source page in the system browser (web addresses only)."""
        if not isinstance(url, str) or any(
            ord(char) <= 0x20 or ord(char) == 0x7F for char in url
        ):
            return False
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return False
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            return False
        import webbrowser

        return webbrowser.open(url)

    def _client_for_route(self, source: str) -> Any:
        code = base_source(source)
        factory = getattr(self, f"{code}_client", None)
        return factory() if factory is not None else self._online_client(code)

    def _online_client(self, source: str) -> Any:
        attr = f"_{source}"
        with self._client_lock:
            client = getattr(self, attr)
            if client is None:
                if source == "itkc":
                    config_dir().mkdir(parents=True, exist_ok=True)
                    client = make_online_client(
                        "itkc", itkc_log=config_dir() / "itkc-requests.jsonl"
                    )
                else:
                    client = make_online_client(source)
                setattr(self, attr, client)
            return client

    def itkc_client(self) -> Any:
        return self._online_client("itkc")

    def ndl_client(self) -> Any:
        return self._online_client("ndl")

    def cbeta_client(self) -> Any:
        return self._online_client("cbeta")

    def cyberseodang_client(self) -> Any:
        return self._online_client("cyberseodang")

    def docusky_client(self) -> Any:
        return self._online_client("docusky")

    def nrich_client(self) -> Any:
        return self._online_client("nrich")

    def nrich_epigraphy_client(self) -> Any:
        return self._online_client("nrich_epigraphy")

    def sillok_client(self) -> Any:
        return self._online_client("sillok")

    def historydb_client(self) -> Any:
        return self._online_client("historydb")

    def ith_client(self) -> Any:
        return self._online_client("ith")

    def nahf_client(self) -> Any:
        return self._online_client("nahf")

    def kyudb_catalog(self) -> dict[str, Any]:
        """Expose the same static collection codes as MCP. The GUI localizes by ID."""
        return shared_kyudb_catalog(_catalog("en"))

    def nahf_catalog(self) -> dict[str, Any]:
        """Source-library collections for the NAHF selector; no provider request."""
        return shared_nahf_catalog()

    def vietdien_client(self) -> Any:
        return self._online_client("vietdien")

    def sat_client(self) -> Any:
        return self._online_client("sat")

    def kyudb_client(self) -> Any:
        return self._online_client("kyudb")

    def woodslip_client(self) -> Any:
        return self._online_client("woodslip")

    def mokkanko_client(self) -> Any:
        return self._online_client("mokkanko")

    def ryuoki_client(self) -> Any:
        return self._online_client("ryuoki")

    def uigwe_client(self) -> Any:
        return self._online_client("uigwe")

    def fosizhi_client(self) -> Any:
        return self._online_client("fosizhi")

    def cand_client(self) -> Any:
        return self._online_client("cand")

    def csid_client(self) -> Any:
        return self._online_client("csid")

    def thdl_client(self) -> Any:
        return self._online_client("thdl")

    def aksarchive_client(self) -> Any:
        return self._online_client("aksarchive")

    def historydb_catalog(self, site: Any) -> dict[str, Any]:
        """Era database items for the integrated-search item selector."""
        if not isinstance(site, str):
            return {"error": "historydb_site"}
        return shared_historydb_catalog(self.historydb_client(), site)

    def docusky_catalog(self) -> dict[str, Any]:
        """The public DocuSky database list the window offers as profile choices."""
        try:
            return shared_docusky_catalog(self.docusky_client())
        except Exception:
            return {"error": "source_internal"}

    def docusky_reviewed(self) -> list[str]:
        """Database names for reviewed DocuSky profiles."""
        return sorted(db for db, profile in BY_DATABASE.items() if profile.reviewed)

    def start_itkc_search(self, request: Any) -> dict[str, Any]:
        """Start one bounded ITKC session and return metadata only."""
        try:
            return self._start_itkc_search(request)
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            return {"error": "source_internal"}

    def _start_itkc_search(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        if request.get("source") not in (None, "itkc"):
            return {"error": "bad_request"}
        if request.get("mode") == "pattern":
            return {"error": "dsl_local_only"}
        _, error = itkc_plan(request)
        if error is not None:
            return {"error": error}
        generation = request.get("generation")
        if generation is not None:
            if isinstance(generation, bool) or not isinstance(generation, int):
                return {"error": "bad_request"}
            self.invalidate_searches(generation)
            if generation != self.search_generation():
                return {"error": "search_cancelled"}
        else:
            generation = self.search_generation()
        with self._itkc_start_lock:
            if generation != self.search_generation():
                return {"error": "search_cancelled"}
            with self._libraries.lock:
                self._record_submission(
                    request, "itkc", self._libraries.current.settings
                )
                settings = copy.deepcopy(self._libraries.current.settings)
            session = ItkcSearchSession(
                uuid.uuid4().hex,
                request,
                settings,
                self.itkc_client(),
                generation,
                lambda value: self.search_generation() == value,
            )
            with self._itkc_session_lock:
                previous = self._itkc_session
                if previous is not None:
                    previous.cancel()
                self._itkc_session = session
        # A newer session can replace this one while its first request waits.
        # The shared provider client still enforces request order and limits.
        return session.start()

    def advance_itkc_search(self, job_id: Any, generation: Any) -> dict[str, Any]:
        """Fetch and analyze exactly the next collection on explicit advance."""
        try:
            if not isinstance(job_id, str) or not job_id:
                return {"error": "bad_request"}
            if isinstance(generation, bool) or not isinstance(generation, int):
                return {"error": "bad_request"}
            with self._itkc_session_lock:
                session = self._itkc_session
            if session is None or session.id != job_id:
                return {"error": "bad_request"}
            return session.advance(generation)
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            return {"error": "source_internal"}

    def itkc_search_page(
        self,
        job_id: Any,
        revision: Any,
        group: Any,
        start: Any = 0,
        sort: Any = "source",
    ) -> dict[str, Any]:
        """Read a bounded slice of one immutable session revision without network."""
        try:
            if not isinstance(job_id, str) or not job_id:
                return {"error": "bad_request"}
            with self._itkc_session_lock:
                session = self._itkc_session
            if session is None or session.id != job_id:
                return {"error": "bad_request"}
            return session.page(revision, group, start, sort)
        except Exception:
            return {"error": "source_internal"}

    def docusky_page(self, request: Any) -> dict[str, Any]:
        """Fetch exactly one next page (2..5) for a reviewed DocuSky profile."""
        try:
            if not isinstance(request, dict):
                return {"error": "bad_request"}
            source = request.get("source")
            if not isinstance(source, str) or not (
                source == "docusky" or source.startswith("docusky:")
            ):
                return {"error": "bad_request"}
            try:
                profile = profile_for_source(source)
            except (DocuskyError, ValueError):
                return {"error": "bad_request"}
            if not profile.reviewed:
                return {"error": "bad_request"}
            page = request.get("page")
            if (
                isinstance(page, bool)
                or not isinstance(page, int)
                or page < 2
                or page > MAX_MANUAL_PAGES
            ):
                return {"error": "bad_request"}
            generation = request.get("generation")
            if generation is not None and (
                isinstance(generation, bool) or not isinstance(generation, int)
            ):
                return {"error": "bad_request"}

            def checkpoint() -> None:
                if generation is not None and generation != self.search_generation():
                    raise InterruptedError("superseded search")

            checkpoint()
            with self._libraries.lock:
                settings = self._libraries.current.settings
            snap_id = request.get("snapshot_id", "")
            if not isinstance(snap_id, str):
                return {"error": "bad_request"}
            seen_ids: set[str] = set()
            if snap_id:
                previous = self._result_snapshots.continuation_metadata(snap_id)
                if previous is None:
                    return {"error": "snapshot_not_found"}
                if error := _docusky_page_error(previous, request, settings):
                    return {"error": error}
                seen_ids.update(previous["continuation"]["identities"])
                request = {**previous["query"], "page": page}
            elif isinstance(request.get("seen_identities"), list):
                seen_ids.update(
                    item for item in request["seen_identities"] if isinstance(item, str)
                )
            answer = search_docusky(
                request,
                self.docusky_client(),
                settings,
                checkpoint,
                page=page,
                include_records=True,
            )
            checkpoint()
            if not isinstance(answer, dict) or "error" in answer:
                return answer

            incoming_ids = [
                str(item)
                for item in (answer.get("continuation") or {}).get("identities") or []
            ]
            if repeated_docusky_page(seen_ids, incoming_ids):
                return {
                    "error": "page_repeated",
                    "continuation": answer.get("continuation"),
                }

            token = secrets.token_urlsafe(12)
            with self._libraries.lock, self._snapshot_lock, self._client_lock:
                checkpoint()
                if self._libraries.current.settings != settings:
                    return {"error": "search_cancelled"}
                if snap_id and self._panel_snapshots.get(source) != snap_id:
                    return {"error": "snapshot_not_found"}
                while len(self._docusky_staged) >= 16:
                    self._docusky_staged.popitem(last=False)
                self._docusky_staged[token] = _StagedDocuSkyPage(
                    source, snap_id, settings, answer
                )
            presented = self._strip_records(answer)
            presented["page_token"] = token
            return presented
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            return {"error": "source_internal"}

    def apply_docusky_page(
        self, snapshot_id: Any, page_token: Any, paged: bool = False
    ) -> dict[str, Any]:
        """Merge one fetched manual DocuSky page into the stored panel snapshot."""
        if (
            not isinstance(snapshot_id, str)
            or not snapshot_id
            or not isinstance(page_token, str)
            or not page_token
            or type(paged) is not bool
        ):
            return {"error": "bad_request"}
        with self._snapshot_lock:
            entry = self._docusky_staged.get(page_token)
            if entry is None or not entry.snapshot_id:
                return {"error": "bad_request"}
            staged_source, staged_answer = entry.source, entry.answer
            if not self._result_snapshots.has(snapshot_id):
                return {"error": "snapshot_not_found"}
            active_id = self._panel_snapshots.get(staged_source)
            if entry.snapshot_id != snapshot_id:
                # A second token for an already applied page still reports a
                # repeat. It can never be used to advance another snapshot.
                if active_id == snapshot_id and repeated_docusky_page(
                    set(self._result_snapshots.continuation_identities(snapshot_id)),
                    staged_answer["continuation"]["identities"],
                ):
                    return {"error": "page_repeated"}
                return {"error": "bad_request"}
            if active_id != snapshot_id:
                return {"error": "snapshot_not_found"}
        existing = self._result_snapshots.get(snapshot_id)
        if "error" in existing:
            return existing
        generation = existing.get("generation")
        if generation is not None and generation != self.search_generation():
            return {"error": "search_cancelled"}
        current = existing.get("continuation") or {}
        if (
            existing.get("source_id") != staged_source
            or not current.get("has_more")
            or staged_answer["continuation"]["page"] != current["page"] + 1
        ):
            return {"error": "bad_request"}
        try:
            merged = merge_docusky_page_results(existing, staged_answer)
        except ValueError:
            return {"error": "page_repeated"}

        existing_rows = merged.pop("rows", [])
        seen = {
            str(item)
            for item in (existing.get("continuation") or {}).get("identities") or []
        }
        added_by_group = {
            group: [
                copy.deepcopy(row)
                for row in staged_answer.get(group) or []
                if isinstance(row, dict)
                and (not seen or str(row.get("text_id", "")) not in seen)
            ]
            for group in ("likely", "less")
        }
        _continue_row_ids(
            [row for row in existing_rows if isinstance(row, dict)],
            added_by_group["likely"] + added_by_group["less"],
        )
        for group in ("likely", "less"):
            prev = [
                {k: v for k, v in row.items() if k != "group"}
                for row in existing_rows
                if isinstance(row, dict) and row.get("group") == group
            ]
            merged[group] = prev + added_by_group[group]
        merged["counts"] = {
            "likely": len(merged["likely"]),
            "less": len(merged["less"]),
            "total": len(merged["likely"]) + len(merged["less"]),
        }
        cont = merged["continuation"]
        source_info = dict(merged.get("source") or {})
        source_info["total"] = cont["total"]
        source_info["records"] = cont["records"]
        source_info["accepted"] = cont["accepted"]
        source_info["excluded"] = cont["excluded"]
        merged["source"] = source_info

        try:
            prepared = self._result_snapshots.prepare(
                staged_source,
                merged,
                request=existing.get("query"),
                panel_id=existing.get("panel_id", staged_source),
                generation=generation,
            )
        except SnapshotError as error:
            return {"error": error.code}
        with self._libraries.lock, self._snapshot_lock, self._client_lock:
            if self._docusky_staged.get(page_token) is not entry:
                return {"error": "bad_request"}
            if self._libraries.current.settings != entry.settings or (
                generation is not None and generation != self._search_generation
            ):
                return {"error": "search_cancelled"}
            if self._panel_snapshots.get(
                staged_source
            ) != snapshot_id or not self._result_snapshots.has(snapshot_id):
                return {"error": "snapshot_not_found"}
            try:
                new_snapshot_id = self._result_snapshots.commit_replace(
                    snapshot_id, prepared, displayed=True
                )
            except SnapshotError as error:
                return {"error": error.code}
            self._docusky_staged.pop(page_token, None)
            self._panel_snapshots[staged_source] = new_snapshot_id
        return self._present_panel(merged, prepared, paged=paged)

    def invalidate_searches(self, generation: int) -> bool:
        if isinstance(generation, bool) or not isinstance(generation, int):
            return False
        bumped = False
        with self._client_lock:
            if generation > self._search_generation:
                self._search_generation = generation
                bumped = True
        if bumped:
            with self._snapshot_lock:
                self._docusky_staged.clear()
        with self._itkc_session_lock:
            session = self._itkc_session
            if session is not None and generation > session.generation:
                session.cancel()
        return True

    def search_generation(self) -> int:
        """Resume the current search generation when the window page reloads."""
        with self._client_lock:
            return self._search_generation

    def search(self, request: Any, paged: bool = False) -> dict[str, Any]:
        if type(paged) is not bool:
            return {"error": "bad_request"}
        try:
            return self._search(request, paged=paged)
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            # The bridge must return an explicit failure instead of letting an
            # adapter exception masquerade as a disconnected desktop bridge.
            return {"error": "source_internal"}

    def _search(self, request: Any, *, paged: bool) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        generation = request.get("generation")
        if generation is not None:
            if not isinstance(generation, int) or isinstance(generation, bool):
                return {"error": "bad_request"}
            self.invalidate_searches(generation)

        def checkpoint() -> None:
            if generation is not None and generation != self.search_generation():
                raise InterruptedError("superseded search")

        checkpoint()
        answer = self._dispatch_search(request, checkpoint)
        checkpoint()
        if isinstance(answer, dict) and "error" not in answer:
            return self._store_panel_snapshot(request, answer, generation, paged=paged)
        return answer

    def _record_submission(
        self,
        request: dict[str, Any],
        source: str,
        settings: Settings,
        library: Library | None = None,
    ) -> None:
        with self._libraries.lock:
            generation = request.get("generation")
            if generation is not None and generation != self.search_generation():
                return
            if (
                library is not None
                and self._libraries.loaded.get(source) is not library
            ):
                return
            self._submitted_search = review_service.SubmittedSearch.for_panel(
                self._submitted_search,
                request,
                source,
                settings,
                library,
                self._libraries.paths.get(source, ""),
            )

    def _dispatch_search(
        self, request: dict[str, Any], checkpoint: Callable[[], None]
    ) -> dict[str, Any]:
        source = request.get("source")
        is_pattern = request.get("mode") == "pattern"
        route = normalize_online_source(source)
        if route is not None:
            if is_pattern:
                return {"error": "dsl_local_only"}
            if base_source(route) == "docusky" and request.get("page", 1) != 1:
                return {"error": "bad_request"}
            with self._libraries.lock:
                settings = self._libraries.current.settings
                self._record_submission(request, route, settings)
            answer = dispatch_online_search(
                route,
                request,
                get_client=self._client_for_route,
                get_settings=lambda: settings,
                checkpoint=checkpoint,
                include_records=True,
                resolve_function=lambda item: globals().get(item.function_name),
            )
            if base_source(route) == "docusky" and "error" not in answer:
                answer = {**answer, "_export_provenance": _matcher_provenance(settings)}
            return answer
        if "source" in request:
            source = request["source"]
        else:
            with self._libraries.lock:
                source = self._libraries.active
        if source not in LOCAL_SOURCES:
            return {"error": "bad_request"}
        with self._libraries.lock:
            slot = self._libraries.snapshot(source)
            if slot.error:
                return {"error": "load_failed", "path": slot.path}
            library = slot.library
            if library is None:
                if not slot.configured:
                    return {"error": "local_unconfigured"}
                if self._libraries.busy:
                    return {"error": "local_busy"}
            settings = self._libraries.current.settings
        if library is None:
            library = self._libraries.load_slot(source, settings)
            if library is None:
                with self._libraries.lock:
                    if source in self._libraries.errors:
                        return {
                            "error": "load_failed",
                            "path": self._libraries.paths.get(source, ""),
                        }
                    if self._libraries.busy:
                        return {"error": "local_busy"}
                    if not self._libraries.configured(source):
                        return {"error": "local_unconfigured"}
                return {
                    "error": "load_failed",
                    "path": self._libraries.paths.get(source, ""),
                }
        self._record_submission(request, source, library.settings, library)
        if is_pattern:
            token = request.get("pattern_token", "")
            expression = request.get("expression", "")
            pattern_params = inspect.signature(gui_patterns.search).parameters
            pattern_extra: dict[str, Any] = (
                {"defer_records": True} if "defer_records" in pattern_params else {}
            )
            if token:
                if not isinstance(token, str):
                    return {"error": "bad_request"}
                if isinstance(expression, str) and expression.strip():
                    return {"error": "bad_request"}
                with self._pattern_lock:
                    entry = self._pattern_tokens.get(token)
                    if entry is not None:
                        self._recent_pattern = (token, entry["identity"])
                if entry is None:
                    return {"error": "pattern_token_missing"}
                return _local_search_answer(
                    library,
                    gui_patterns.search(
                        library,
                        pattern_content=entry["content"],
                        checkpoint=checkpoint,
                        inline_id="gui-pattern",
                        **pattern_extra,
                    ),
                    entry["content"],
                )
            if not isinstance(expression, str):
                return {"error": "bad_request"}
            return _local_search_answer(
                library,
                gui_patterns.search(
                    library,
                    expression=expression,
                    checkpoint=checkpoint,
                    inline_id="gui-pattern",
                    **pattern_extra,
                ),
            )
        if request.get("mode") == "pair":
            pair_params = inspect.signature(search_pair).parameters
            pair_kwargs: dict[str, Any] = {"checkpoint": checkpoint}
            if "include_records" in pair_params:
                pair_kwargs["include_records"] = True
            if "defer_records" in pair_params:
                pair_kwargs["defer_records"] = True
            return _local_search_answer(
                library,
                search_pair(
                    library,
                    str(request.get("first", "")),
                    str(request.get("second", "")),
                    **pair_kwargs,
                ),
            )
        if request.get("mode") == "words":
            words_params = inspect.signature(search_words).parameters
            words_kwargs: dict[str, Any] = {"checkpoint": checkpoint}
            if "include_records" in words_params:
                words_kwargs["include_records"] = True
            if "defer_records" in words_params:
                words_kwargs["defer_records"] = True
            return _local_search_answer(
                library,
                search_words(library, str(request.get("query", "")), **words_kwargs),
            )
        return {"error": "bad_request"}

    def work_finder(self) -> dict[str, Any]:
        """Curated offline work-to-DB catalog for the sources view selector."""
        return {"works": work_finder_catalog()}

    @cached_property
    def _review(self) -> review.ReviewStore:
        return review.ReviewStore(self._preferences.path.with_name("review.sqlite3"))

    def review_items(self) -> dict[str, Any]:
        try:
            return {
                "candidates": self._review.items("candidate"),
                "searches": self._review.items("search"),
            }
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}

    def review_page(
        self,
        offset: Any = 0,
        limit: Any = review.DEFAULT_PAGE_SIZE,
        filters: Any = None,
    ) -> dict[str, Any]:
        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= review.MAX_PAGE_SIZE
        ):
            return {"error": "bad_request"}
        source_filter = ""
        status_filter = ""
        has_note = False
        query_filter = ""
        if filters is not None:
            if not isinstance(filters, dict) or not set(filters).issubset(
                {"source", "status", "has_note", "query"}
            ):
                return {"error": "bad_request"}
            raw_source = filters.get("source", "")
            raw_status = filters.get("status", "")
            raw_note = filters.get("has_note", False)
            raw_query = filters.get("query", "")
            if (
                not isinstance(raw_source, str)
                or len(raw_source) > MAX_REVIEW_SOURCE_CHARS
                or not isinstance(raw_status, str)
                or (raw_status and raw_status not in review.STATUSES)
                or not isinstance(raw_note, bool)
                or not isinstance(raw_query, str)
                or len(raw_query) > review.MAX_QUERY_CHARS
            ):
                return {"error": "bad_request"}
            source_filter = raw_source
            status_filter = raw_status
            has_note = raw_note
            query_filter = raw_query
        try:
            return self._review.notebook_page(
                offset, limit, source_filter, status_filter, has_note, query_filter
            )
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}

    def review_candidate_details(self, ids: Any) -> dict[str, Any]:
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= review.MAX_PAGE_SIZE
            or not all(isinstance(id_, str) and id_ for id_ in ids)
        ):
            return {"error": "bad_request"}
        try:
            entries = self._review.items("candidate", ids)
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        by_id = {entry["id"]: entry for entry in entries}
        return {"candidates": [by_id[id_] for id_ in ids if id_ in by_id]}

    def _active_compare_variant_table(self) -> VariantTable | None:
        with self._compare_variant_lock:
            if self._compare_variant_table is not None:
                return self._compare_variant_table
        with self._libraries.lock:
            return self._libraries.current.settings.normalization.variants

    def _begin_comparison(self) -> threading.Event:
        """Make a new comparison the current one; an older one still running stops.

        review.js keeps one comparison in flight, so the older one exists only if
        its answer has not reached the window yet; it answers cancelled.
        """
        cancel = threading.Event()
        with self._compare_lock:
            if self._compare_cancel is not None:
                self._compare_cancel.set()
            self._compare_cancel = cancel
        return cancel

    def _end_comparison(self, cancel: threading.Event) -> None:
        with self._compare_lock:
            if self._compare_cancel is cancel:
                self._compare_cancel = None

    def _run_comparison(
        self, compute: Callable[[threading.Event], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """compute's comparison, or None when cancel_comparison stopped it.

        A cancel that arrives after compute returned still answers None, so a
        window that has closed the dialog never receives a result it gave up.
        A worker that cannot be started or dies raises AlignmentWorkerError.
        """
        cancel = self._begin_comparison()
        try:
            comparison = compute(cancel)
        except ComparisonCancelled:
            return None
        finally:
            self._end_comparison(cancel)
        return None if cancel.is_set() else comparison

    def cancel_comparison(self) -> bool:
        """Stop the comparison in flight; False when none is running.

        The comparison call then answers {"cancelled": True}. An alignment in the
        worker process stops when compare_worker terminates the worker, within
        compare_worker.POLL_SECONDS; a small in-process one finishes first.
        """
        with self._compare_lock:
            cancel = self._compare_cancel
        if cancel is None:
            return False
        cancel.set()
        return True

    def _bump_compare_review_revision(self) -> None:
        with self._compare_lock:
            self._compare_review_revision += 1
            self._compare_cache.pop("candidates", None)

    def _cached_comparison(self, mode: str, key: tuple[Any, ...]) -> Any:
        with self._compare_lock:
            entry = self._compare_cache.get(mode)
            if entry is not None and entry[0] == key:
                return entry[1]
        return None

    def _store_comparison(
        self,
        mode: str,
        key: tuple[Any, ...],
        value: Any,
        *,
        expected_revision: int | None = None,
    ) -> None:
        with self._compare_lock:
            if (
                expected_revision is not None
                and self._compare_review_revision != expected_revision
            ):
                return
            self._compare_cache[mode] = (key, value)

    def compare_review_candidates(
        self, ids: Any, options: Any = None
    ) -> dict[str, Any]:
        if (
            not isinstance(ids, list)
            or not compare.MIN_COMPARE_CANDIDATES
            <= len(ids)
            <= compare.MAX_COMPARE_CANDIDATES
            or not all(isinstance(id_, str) and id_ for id_ in ids)
            or len(set(ids)) != len(ids)
            or (options is not None and not isinstance(options, dict))
        ):
            return {"error": "bad_request"}
        ignore_punctuation = (
            bool(options.get("ignore_punctuation", False))
            if isinstance(options, dict)
            else False
        )
        group_variants = (
            bool(options.get("group_variants", False))
            if isinstance(options, dict)
            else False
        )
        with self._compare_lock:
            review_revision = self._compare_review_revision
        try:
            entries = self._review.items("candidate", ids)
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        by_id = {entry["id"]: entry for entry in entries}
        ordered = [by_id[id_] for id_ in ids if id_ in by_id]
        if len(ordered) != len(ids):
            return {"candidates": ordered, "comparison": None}
        variants = self._active_compare_variant_table()
        try:
            comparison = self._run_comparison(
                lambda cancel: compare.compare_candidates_many(
                    ordered,
                    ignore_punctuation=ignore_punctuation,
                    variants=variants,
                    group_variants=group_variants,
                    cancel=cancel,
                )
            )
        except AlignmentWorkerError:
            return {"error": "paste_compare_failed"}
        if comparison is None:
            return {"cancelled": True}
        if comparison.get("available"):
            cache_key = (
                tuple(ids),
                ignore_punctuation,
                group_variants,
                variants,
                review_revision,
            )
            self._store_comparison(
                "candidates",
                cache_key,
                (ordered, comparison),
                expected_revision=review_revision,
            )
        return {"candidates": ordered, "comparison": comparison}

    def compare_pasted_texts(self, texts: Any, options: Any = None) -> dict[str, Any]:
        """Compare 2 to 4 pasted strings against texts[0]; nothing is stored.

        The strings are compared verbatim: no local markup is stripped, because
        pasted text is not a saved segment and a marker character in it is part
        of what the reader wants compared.
        """
        if (
            not isinstance(texts, list)
            or not compare.MIN_COMPARE_CANDIDATES
            <= len(texts)
            <= compare.MAX_COMPARE_CANDIDATES
            or not all(isinstance(text, str) for text in texts)
            or not texts[0]
            or (options is not None and not isinstance(options, dict))
        ):
            return {"error": "bad_request"}
        opts = options if isinstance(options, dict) else {}
        ignore_punctuation = bool(opts.get("ignore_punctuation", False))
        group_variants = bool(opts.get("group_variants", False))
        variants = self._active_compare_variant_table()
        try:
            comparison = self._run_comparison(
                lambda cancel: compare.compare_texts_against_base(
                    texts[0],
                    texts[1:],
                    ignore_punctuation=ignore_punctuation,
                    variants=variants,
                    group_variants=group_variants,
                    cancel=cancel,
                )
            )
        except AlignmentWorkerError:
            return {"error": "paste_compare_failed"}
        if comparison is None:
            return {"cancelled": True}
        if comparison.get("available"):
            cache_key = (
                tuple(texts),
                ignore_punctuation,
                group_variants,
                variants,
            )
            self._store_comparison("pasted", cache_key, comparison)
        return {"comparison": comparison}

    def _load_compare_variant_table(self, path_str: str) -> dict[str, Any]:
        path = Path(path_str)
        try:
            if not path.is_file() or path.stat().st_size > MAX_VARIANT_TABLE_BYTES:
                return {"error": "bad_variant_table"}
            table = load_variant_table(path)
            resolved = path.resolve()
        except (OSError, RuntimeError, NormalizationError):
            return {"error": "bad_variant_table"}
        with self._compare_variant_lock:
            self._compare_variant_table = table
            self._compare_variant_path = resolved
        return {
            "variant_table": {
                "id": table.id,
                "version": table.version,
                "count": len(table.map),
            }
        }

    def pick_compare_variant_table(
        self, file_label: str = "Variant table"
    ) -> dict[str, Any]:
        """Open an OS file dialog for a UTF-8 TOML variant table used in comparison."""
        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, "Variant table")
        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=(f"{label} (*.toml)",)
        )
        if not chosen:
            return {"cancelled": True}
        raw = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        return self._load_compare_variant_table(str(raw))

    def compare_variant_status(self) -> dict[str, Any]:
        active = self._active_compare_variant_table()
        return {
            "variant_table": (
                {"id": active.id, "version": active.version}
                if active is not None
                else None
            )
        }

    def clear_compare_variant_table(self) -> dict[str, Any]:
        with self._compare_variant_lock:
            self._compare_variant_table = None
            self._compare_variant_path = None
        return self.compare_variant_status()

    def save_review_candidate(self, panel: Any, row_id: Any) -> dict[str, Any]:
        if not isinstance(panel, dict) or not isinstance(row_id, str) or not row_id:
            return {"error": "bad_request"}
        snapshot_id = panel.get("snapshot_id")
        if isinstance(snapshot_id, str) and snapshot_id:
            snapshot = self._result_snapshots.select_row(snapshot_id, row_id)
            id_field = "id"
        else:
            revision = panel.get("revision")
            if type(revision) is not int:
                return {"error": "bad_request"}
            with self._itkc_session_lock:
                session = self._itkc_session
            if session is None or session.id != panel.get("session_id"):
                return {"error": "snapshot_not_found"}
            snapshot = session.select_row(revision, row_id)
            id_field = "result_id"
        if "error" in snapshot:
            return snapshot
        row = next(
            (item for item in snapshot["rows"] if item.get(id_field) == row_id),
            None,
        )
        if row is None:
            return {"error": "snapshot_not_found"}
        id_ = review.fingerprint([snapshot["snapshot_id"], row_id])
        try:
            self._review.put(
                id_,
                "candidate",
                review.candidate(
                    snapshot, row, local=snapshot["source_id"] in LOCAL_SOURCES
                ),
            )
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        self._bump_compare_review_revision()
        return {"id": id_}

    def update_review_candidate(
        self, id_: Any, status: Any, note: Any
    ) -> dict[str, Any]:
        if (
            not isinstance(id_, str)
            or status not in review.STATUSES
            or not isinstance(note, str)
            or len(note) > review.MAX_NOTE_CHARS
        ):
            return {"error": "bad_request"}
        try:
            if self._review.update(id_, status, note):
                self._bump_compare_review_revision()
                return {"id": id_}
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        return {"error": "review_unavailable"}

    def remove_review_item(self, id_: Any) -> dict[str, Any]:
        if not isinstance(id_, str):
            return {"error": "bad_request"}
        try:
            if self._review.remove(id_):
                self._bump_compare_review_revision()
                return {"id": id_}
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        return {"error": "review_unavailable"}

    def save_review_search(self, draft: Any) -> dict[str, Any]:
        if not review_service.valid_draft(draft):
            return {"error": "bad_request"}
        token = draft["query"].get("pattern_token", "")
        pattern = None
        if token:
            if not isinstance(token, str):
                return {"error": "bad_request"}
            with self._pattern_lock:
                entry = self._pattern_tokens.get(token)
                recent = self._recent_pattern
            if entry is not None:
                pattern = entry["identity"]
            elif recent is not None and recent[0] == token:
                pattern = recent[1]
            else:
                return {"error": "pattern_token_missing"}
        with self._libraries.lock:
            setup = review_service.SubmittedSearch.for_draft(
                self._submitted_search,
                draft,
                self._libraries.current.settings,
                self._libraries.loaded,
                self._libraries.paths,
            )
        if setup is None:
            return {"error": "review_unavailable"}
        try:
            payload = setup.payload(draft, pattern)
            id_ = review.fingerprint(payload)
            self._review.put(id_, "search", payload)
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        return {"id": id_}

    def restore_review_search(
        self, id_: Any, accept_changes: bool = False, mode: Any = "auto"
    ) -> dict[str, Any]:
        if (
            not isinstance(id_, str)
            or type(accept_changes) is not bool
            or mode not in ("auto", "reopen", "current")
        ):
            return {"error": "bad_request"}
        try:
            entries = self._review.items("search", [id_])
        except (OSError, sqlite3.Error, ValueError):
            return {"error": "review_storage"}
        if not entries:
            return {"error": "review_unavailable"}
        saved = entries[0]
        try:
            settings = review.restore_settings(saved["settings"])
            return self._restore_review_search(saved, settings, accept_changes, mode)
        except (
            OSError,
            InputError,
            NormalizationError,
            KeyError,
            TypeError,
            ValueError,
        ):
            return {"error": "review_unavailable"}

    def _restore_review_search(
        self,
        saved: dict[str, Any],
        settings: Settings,
        accept_changes: bool,
        mode: str = "auto",
    ) -> dict[str, Any]:
        plan = self._review_service.prepare(
            saved.get("libraries"), settings, accept_changes, mode
        )
        if isinstance(plan, dict):
            return plan

        pattern = saved["pattern"]
        pattern_file = None
        if pattern is not None:
            pattern_file = self._register_pattern_file(
                pattern["path"], None if accept_changes else pattern["sha256"]
            )
            if pattern_file.get("error") == "review_changed":
                plan.changed.append("pattern")
                pattern_file = None
            elif "error" in pattern_file:
                return pattern_file

        def persist(values: dict[str, Any]) -> None:
            options = settings.normalization
            current = self._libraries.current.settings.normalization
            path = (
                self._norm_variants_path
                if options.variants is not None and current.variants == options.variants
                else None
            )
            values["local_normalization"] = self._serialize_normalization(options, path)
            self._preferences.update(values)
            self._norm_variants_path = path
            self._norm_variants_missing = False
            self._norm_variant_draft = None

        published = False
        try:
            result = self._review_service.publish(plan, saved, persist)
            if "error" in result:
                return result
            published = True
        finally:
            if not published and pattern_file is not None:
                self.clear_pattern_file(pattern_file["token"])
        return {
            "sources": saved["sources"],
            "options": saved["options"],
            "sort": saved["sort"],
            "query": saved["query"],
            "builder": saved["builder"],
            "pattern_file": pattern_file,
            "libraries": self.local_libraries(),
            "library": self.library(),
            "normalization": self.normalization_settings(),
        }

    def pick_pattern_file(self, file_label: str = "Pattern file") -> dict[str, Any]:
        """Open an OS file dialog for one UTF-8 pattern .toml and cache its token."""
        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, "Pattern file")
        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=(f"{label} (*.toml)",)
        )
        if not chosen:
            return {"cancelled": True}
        raw = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        return self._register_pattern_file(str(raw))

    def clear_pattern_file(self, token: str = "") -> bool:
        """Forget a cached pattern file token when the user clears it."""
        with self._pattern_lock:
            if token:
                return self._pattern_tokens.pop(token, None) is not None
            had = bool(self._pattern_tokens)
            self._pattern_tokens.clear()
            return had

    def _register_pattern_file(
        self, path_str: str, expected_sha256: str | None = None
    ) -> dict[str, Any]:
        path = Path(path_str)
        try:
            if not path.is_file():
                return {"error": "bad_pattern"}
            if path.stat().st_size > MAX_PATTERN_FILE_BYTES:
                return {"error": "pattern_file_large"}
            raw_bytes = path.read_bytes()
        except OSError:
            return {"error": "load_failed", "path": str(path)}
        if len(raw_bytes) > MAX_PATTERN_FILE_BYTES:
            return {"error": "pattern_file_large"}
        if expected_sha256 and hashlib.sha256(raw_bytes).hexdigest() != expected_sha256:
            return {"error": "review_changed"}
        try:
            raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return {"error": "pattern_file_encoding"}
        try:
            specs = load_pattern_file(raw_bytes, str(path))
        except (DslError, PatternFileError):
            return {"error": "bad_pattern"}
        if not specs:
            return {"error": "bad_pattern"}
        token = secrets.token_urlsafe(18)
        try:
            resolved_path = str(path.resolve())
        except (OSError, RuntimeError):
            return {"error": "load_failed", "path": str(path)}
        entry = {
            "path": path,
            "name": path.name,
            "content": raw_bytes,
            "count": len(specs),
            "identity": {
                "path": resolved_path,
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            },
        }
        with self._pattern_lock:
            while len(self._pattern_tokens) >= MAX_PATTERN_TOKENS:
                self._pattern_tokens.popitem(last=False)
            self._pattern_tokens[token] = entry
        return {"token": token, "name": path.name, "count": len(specs)}

    def clear_result_snapshots(self) -> bool:
        """Retire unpinned result snapshots when displayed results are cleared."""
        with self._libraries.lock:
            self._submitted_search = None
        with self._snapshot_lock:
            self._panel_snapshots.clear()
            self._snapshot_generation = None
            self._result_snapshots.clear()
            self._docusky_staged.clear()
        with self._itkc_session_lock:
            session = self._itkc_session
            self._itkc_session = None
            if session is not None:
                session.cancel()
        return True

    @staticmethod
    def _strip_records(answer: dict[str, Any]) -> dict[str, Any]:
        presented = dict(answer)
        presented.pop("_export_provenance", None)
        for group in ("likely", "less"):
            if isinstance(presented.get(group), list):
                presented[group] = [
                    {k: v for k, v in row.items() if k != "record"}
                    if isinstance(row, dict)
                    else row
                    for row in presented[group]
                ]
        return presented

    def _store_panel_snapshot(
        self,
        request: dict[str, Any],
        answer: dict[str, Any],
        generation: int | None,
        *,
        paged: bool = False,
    ) -> dict[str, Any]:
        raw_source = request.get("source")
        if raw_source:
            source_id = str(raw_source)
        else:
            with self._libraries.lock:
                source_id = str(self._libraries.active)
        req_meta = {
            key: value for key, value in request.items() if key != "pattern_token"
        }
        token = request.get("pattern_token")
        if isinstance(token, str) and token:
            with self._pattern_lock:
                entry = self._pattern_tokens.get(token)
            if entry is not None:
                req_meta["pattern_file"] = entry["name"]
        if generation is not None and generation != self.search_generation():
            return {"error": "search_cancelled"}
        retained_answer = dict(answer)
        provenance = retained_answer.pop("_export_provenance", {})
        retained_answer.update(provenance)
        try:
            # The copy and size measurement grow with the result, so they run
            # before _snapshot_lock: invalidate_searches (Stop, a new search)
            # takes that lock and would otherwise wait for a large local panel.
            # The generation check and the commit stay together under the lock;
            # splitting them would store a panel Stop has already cancelled.
            prepared = self._result_snapshots.prepare(
                source_id,
                retained_answer,
                request=req_meta,
                panel_id=source_id,
                generation=generation,
            )
            with self._snapshot_lock:
                if generation is not None and generation != self.search_generation():
                    return {"error": "search_cancelled"}
                if generation is not None and generation != self._snapshot_generation:
                    snapshot_id = self._result_snapshots.commit_generation(
                        prepared, displayed=True
                    )
                    self._panel_snapshots.clear()
                    self._snapshot_generation = generation
                else:
                    previous_id = self._panel_snapshots.get(source_id, "")
                    snapshot_id = self._result_snapshots.commit_replace(
                        previous_id, prepared, displayed=True
                    )
                self._panel_snapshots[source_id] = snapshot_id
        except SnapshotError as error:
            return {"error": error.code}
        return self._present_panel(answer, prepared, paged=paged)

    @staticmethod
    def _present_panel(
        answer: dict[str, Any], prepared: PreparedSnapshot, *, paged: bool
    ) -> dict[str, Any]:
        if paged:
            presented = {
                key: value
                for key, value in answer.items()
                if key not in {"likely", "less", "rows", "_export_provenance"}
            }
            if isinstance(continuation := presented.get("continuation"), dict):
                presented["continuation"] = {
                    key: value
                    for key, value in continuation.items()
                    if key != "identities"
                }
            presented["pagination"] = {
                "counts": dict(prepared.pagination["counts"]),
                "dated_counts": dict(prepared.pagination["dated_counts"]),
                "era_kinds": list(prepared.pagination["era_kinds"]),
            }
        else:
            presented = Api._strip_records(answer)
        presented["snapshot_id"] = prepared.snapshot_id
        return presented

    def result_snapshot_page(
        self, snapshot_id: Any, group: Any, start: Any = 0, sort: Any = "source"
    ) -> dict[str, Any]:
        """Read one retained result page without searching the source again."""
        if not isinstance(snapshot_id, str) or not snapshot_id:
            return {"error": "bad_request"}
        if not isinstance(group, str) or not isinstance(sort, str):
            return {"error": "bad_request"}
        return self._result_snapshots.page(snapshot_id, group, start, sort)

    @staticmethod
    def _collect_snapshot_protected_paths(
        snapshot: Mapping[str, Any], protected: list[Path]
    ) -> None:
        inputs_sources: list[Any] = [snapshot.get("inputs")]
        provenance = snapshot.get("provenance")
        if isinstance(provenance, Mapping):
            inputs_sources.append(provenance.get("inputs"))
        seen_raw_paths: set[str] = set()
        seen_parents: set[Path] = set()
        for inputs in inputs_sources:
            if not isinstance(inputs, (list, tuple)):
                continue
            for entry in inputs:
                if not isinstance(entry, Mapping):
                    continue
                raw_path = entry.get("path")
                if (
                    isinstance(raw_path, str)
                    and raw_path
                    and raw_path not in seen_raw_paths
                ):
                    seen_raw_paths.add(raw_path)
                    source_path = Path(raw_path)
                    protected.append(source_path)
                    protected.append(manifest_path(source_path))
                    parent = source_path.parent
                    if parent not in seen_parents:
                        seen_parents.add(parent)
                        protected.extend(
                            (
                                parent / "manifest.json",
                                parent / "sources.toml",
                                parent / "variants.toml",
                            )
                        )
                for key in ("manifest", "manifest_path", "variants", "variants_path"):
                    extra = entry.get(key)
                    if isinstance(extra, str) and extra:
                        protected.append(Path(extra))
        norm = snapshot.get("normalization")
        if isinstance(norm, Mapping):
            variants_path = norm.get("variants_path")
            if isinstance(variants_path, str) and variants_path:
                protected.append(Path(variants_path))
        variants_path = snapshot.get("variants_path")
        if isinstance(variants_path, str) and variants_path:
            protected.append(Path(variants_path))
        query = snapshot.get("query")
        for candidate in (
            snapshot.get("pattern"),
            snapshot.get("pattern_file"),
            query.get("pattern_file") if isinstance(query, Mapping) else None,
        ):
            if isinstance(candidate, Mapping):
                raw_pattern = candidate.get("path")
                if isinstance(raw_pattern, str) and raw_pattern:
                    protected.append(Path(raw_pattern))
            elif isinstance(candidate, str) and candidate:
                pattern_path = Path(candidate)
                if pattern_path.is_absolute() or len(pattern_path.parts) > 1:
                    protected.append(pattern_path)

    def _protected_paths(
        self, snapshots: Sequence[Mapping[str, Any]] = ()
    ) -> tuple[Path, ...]:
        protected: list[Path] = []
        with self._libraries.lock:
            libraries = list(self._libraries.loaded.values())
            if self._libraries.current not in libraries:
                libraries.append(self._libraries.current)
            folders = [path for path in self._libraries.paths.values() if path]
            if self._libraries.folder and self._libraries.folder not in folders:
                folders.append(self._libraries.folder)
            normalization_path = self._norm_variants_path
            if self._norm_variant_draft is not None:
                protected.append(self._norm_variant_draft.path)
        for lib in libraries:
            # A bundle with many records shares one file path; deduplicate before
            # adding manifest paths so collision checks scale with files, not rows.
            for source_path in dict.fromkeys(
                Path(text.local.path) for text in lib.texts
            ):
                protected.append(source_path)
                protected.append(manifest_path(source_path))
            variants_path = getattr(lib.settings.normalization, "variants_path", None)
            if variants_path is not None:
                protected.append(Path(variants_path))
        for folder in folders:
            root = Path(folder)
            protected.extend(
                (root / "manifest.json", root / "sources.toml", root / "variants.toml")
            )
        for snapshot in snapshots:
            self._collect_snapshot_protected_paths(snapshot, protected)
        with self._pattern_lock:
            for entry in self._pattern_tokens.values():
                protected.append(Path(entry["path"]))
        if normalization_path is not None:
            protected.append(normalization_path)
        with self._compare_variant_lock:
            if self._compare_variant_path is not None:
                protected.append(self._compare_variant_path)
        protected.append(self._preferences.path)
        protected.append(self._review.path)
        protected.append(config_dir() / "itkc-requests.jsonl")
        return tuple(dict.fromkeys(protected))

    def _pin_export_panels(
        self, panels: Any, default_sort: str = "source"
    ) -> tuple[list[str], list[dict[str, Any]], str]:
        if not isinstance(panels, list):
            return [], [], "bad_request"
        if not panels:
            return [], [], "export_empty"
        pinned: list[str] = []
        specs: list[dict[str, Any]] = []
        for panel in panels:
            if not isinstance(panel, dict):
                self._unpin_panels(pinned)
                return [], [], "bad_request"
            source = panel.get("source")
            if not isinstance(source, str) or not source:
                self._unpin_panels(pinned)
                return [], [], "bad_request"
            panel_sort = panel.get("sort")
            if panel_sort is not None and (
                not isinstance(panel_sort, str) or panel_sort not in SORTS
            ):
                self._unpin_panels(pinned)
                return [], [], "bad_sort"
            effective_sort = panel_sort if panel_sort is not None else default_sort
            snapshot_id = panel.get("snapshot_id")
            if isinstance(snapshot_id, str) and snapshot_id:
                if not self._result_snapshots.pin(snapshot_id):
                    self._unpin_panels(pinned)
                    return [], [], "snapshot_not_found"
                pinned.append(snapshot_id)
                specs.append(
                    {
                        "kind": "store",
                        "snapshot_id": snapshot_id,
                        "sort": effective_sort,
                    }
                )
                continue
            if source == "itkc":
                session_id = panel.get("session_id")
                revision = panel.get("revision")
                if not isinstance(session_id, str) or not session_id:
                    self._unpin_panels(pinned)
                    return [], [], "snapshot_not_found"
                if type(revision) is not int or revision < 0:
                    self._unpin_panels(pinned)
                    return [], [], "bad_request"
                with self._itkc_session_lock:
                    session = self._itkc_session
                if session is None or session.id != session_id:
                    self._unpin_panels(pinned)
                    return [], [], "snapshot_not_found"
                snap = session.snapshot_for_export(revision, effective_sort)
                # A failed advance can accompany a committed snapshot. Its
                # collection error belongs in the exported provenance.
                if "error" in snap and ("rows" not in snap or not revision):
                    self._unpin_panels(pinned)
                    err = snap["error"]
                    return (
                        [],
                        [],
                        err
                        if err in {"bad_request", "snapshot_not_found"}
                        else "snapshot_not_found",
                    )
                specs.append({"kind": "itkc", "snapshot": snap})
                continue
            self._unpin_panels(pinned)
            return [], [], "snapshot_not_found"
        return pinned, specs, ""

    def _unpin_panels(self, pinned: list[str]) -> None:
        for snapshot_id in pinned:
            self._result_snapshots.unpin(snapshot_id)

    def _discard_export_entry(self, entry: dict[str, Any]) -> None:
        self._unpin_panels(entry.get("pinned_ids", []))

    def pick_export_path(
        self, request: Any = None, file_label: str = ""
    ) -> dict[str, Any]:
        """Validate/pin displayed snapshots and open the OS Save dialog for export."""
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        fmt = request.get("format", "csv")
        sort = request.get("sort", "source")
        if fmt not in ("csv", "jsonl"):
            return {"error": "bad_request"}
        if sort not in SORTS:
            return {"error": "bad_sort"}
        if "review_ids" in request:
            ids = request["review_ids"]
            if (
                fmt != "jsonl"
                or not isinstance(ids, list)
                or not all(isinstance(id_, str) for id_ in ids)
                or len(ids) > 1000
            ):
                return {"error": "bad_request"}
            if not ids:
                return {"error": "export_empty"}
            try:
                items = self._review.items("candidate", ids)
            except (OSError, sqlite3.Error, ValueError):
                return {"error": "review_storage"}
            if len(items) != len(set(ids)):
                return {"error": "review_unavailable"}
            pinned: list[str] = []
            specs = [
                {
                    "kind": "review",
                    "snapshot": {
                        "source_id": item["source_id"],
                        "snapshot_id": item["snapshot_id"],
                        "query": item["query"],
                        **item["provenance"],
                        "rows": [
                            {
                                **item["result"],
                                "review": {
                                    "id": item["id"],
                                    "status": item["status"],
                                    "note": item["note"],
                                    "reference_only": item["reference_only"],
                                },
                            }
                        ],
                    },
                }
                for item in items
            ]
            error = ""
        else:
            pinned, specs, error = self._pin_export_panels(
                request.get("panels"), default_sort=sort
            )
        if error:
            return {"error": error}
        committed = False
        try:
            if self._window is None:
                return {"cancelled": True}
            import webview

            label = _safe_file_type_label(file_label, fmt.upper())
            chosen = self._window.create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename=f"cpe-results.{fmt}",
                file_types=(f"{label} (*.{fmt})",),
            )
            if not chosen:
                return {"cancelled": True}
            raw_path = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
            if not raw_path:
                return {"cancelled": True}
            target = Path(str(raw_path))
            if target.suffix.lower() != f".{fmt}":
                target = Path(f"{target}.{fmt}")
            token = secrets.token_urlsafe(18)
            entry = {
                "target": target,
                "format": fmt,
                "sort": sort,
                "pinned_ids": pinned,
                "specs": specs,
            }
            with self._export_lock:
                while len(self._export_tokens) >= MAX_EXPORT_TOKENS:
                    _, evicted = self._export_tokens.popitem(last=False)
                    self._discard_export_entry(evicted)
                self._export_tokens[token] = entry
                committed = True
            return {"token": token, "path": str(target)}
        finally:
            # Release pins on cancellation or any exception before token ownership
            # is recorded, otherwise the retired snapshot stays pinned forever.
            if not committed:
                self._unpin_panels(pinned)

    def cancel_export(self, token: str = "", overwrite_token: str = "") -> bool:
        """Release pinned snapshots for an abandoned export preparation."""
        removed = False
        with self._export_lock:
            if token and token in self._export_tokens:
                self._discard_export_entry(self._export_tokens.pop(token))
                removed = True
            if overwrite_token and overwrite_token in self._export_overwrite_tokens:
                self._discard_export_entry(
                    self._export_overwrite_tokens.pop(overwrite_token)
                )
                removed = True
        return removed

    def export_results(
        self, token: Any = "", overwrite_token: Any = ""
    ) -> dict[str, Any]:
        """Write a previously prepared export token to its chosen target and sidecar."""
        from cpe.export.safe import check_input_collisions

        force = False
        with self._export_lock:
            if isinstance(overwrite_token, str) and overwrite_token:
                store = self._export_overwrite_tokens
                key = overwrite_token
                force = True
            elif isinstance(token, str) and token:
                store = self._export_tokens
                key = token
            else:
                return {"error": "bad_request"}
            entry = store.get(key)
            if entry is None:
                return {"error": "export_token_missing"}
            if entry.get("kind", "snapshot") != "snapshot":
                return {"error": "bad_request"}
            store.pop(key, None)

        target: Path = entry["target"]
        raw_fmt = entry["format"]
        sort: str = entry["sort"]
        pinned: list[str] = entry["pinned_ids"]
        specs: list[dict[str, Any]] = entry["specs"]
        keep_pinned = False
        try:
            if raw_fmt not in ("csv", "jsonl"):
                return {"error": "bad_request"}
            fmt: Literal["csv", "jsonl"] = "jsonl" if raw_fmt == "jsonl" else "csv"
            panel_snapshots: list[dict[str, Any]] = []
            for spec in specs:
                if spec["kind"] in ("review", "itkc"):
                    panel_snapshots.append(spec["snapshot"])
                else:
                    panel_sort = spec.get("sort", sort)
                    snap = self._result_snapshots.export_view(
                        spec["snapshot_id"], panel_sort
                    )
                    if "error" in snap:
                        if snap["error"] == "bad_sort":
                            return {"error": "bad_sort"}
                        return {"error": "snapshot_not_found"}
                    panel_snapshots.append(snap)

            paths = snapshot_export.output_paths(target, profile="gui", format=fmt)
            protected = self._protected_paths(panel_snapshots)
            try:
                check_input_collisions(paths, protected)
            except OSError:
                return {"error": "export_collision"}

            combined = {"sort": sort, "panels": panel_snapshots}
            try:
                written = snapshot_export.write(
                    combined,
                    target,
                    profile="gui",
                    format=fmt,
                    force=force,
                    protected=protected,
                )
            except FileExistsError:
                if force:
                    return {"error": "export_failed"}
                next_overwrite = secrets.token_urlsafe(18)
                with self._export_lock:
                    while len(self._export_overwrite_tokens) >= MAX_EXPORT_TOKENS:
                        _, evicted = self._export_overwrite_tokens.popitem(last=False)
                        self._discard_export_entry(evicted)
                    self._export_overwrite_tokens[next_overwrite] = entry
                keep_pinned = True
                return {
                    "error": "export_exists",
                    "path": str(target),
                    "overwrite_token": next_overwrite,
                }
            except IsADirectoryError:
                return {"error": "export_path_invalid"}
            except ValueError:
                return {"error": "export_failed"}
            except OSError as exc:
                detail = str(exc)
                if "overlaps an input file" in detail:
                    return {"error": "export_collision"}
                if "directory link" in detail or "parent reference" in detail:
                    return {"error": "export_path_invalid"}
                return {"error": "export_failed"}
            return {
                **written,
                "path": str(target),
                "panels": len(panel_snapshots),
            }
        finally:
            if not keep_pinned:
                self._unpin_panels(pinned)

    def pick_collation_export_path(
        self, request: Any = None, file_label: str = ""
    ) -> dict[str, Any]:
        """Prepare a witness collation export and open the OS Save dialog."""
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        fmt = request.get("format", "md")
        mode = request.get("mode", "")
        if fmt not in ("md", "csv") or mode not in ("candidates", "pasted"):
            return {"error": "bad_request"}
        options = request.get("options")
        if options is not None and not isinstance(options, dict):
            return {"error": "bad_request"}
        ignore_punctuation = (
            bool(options.get("ignore_punctuation", False))
            if isinstance(options, dict)
            else False
        )
        group_variants = (
            bool(options.get("group_variants", False))
            if isinstance(options, dict)
            else False
        )
        variants = self._active_compare_variant_table()

        if mode == "candidates":
            ids = request.get("ids")
            if (
                not isinstance(ids, list)
                or not compare.MIN_COMPARE_CANDIDATES
                <= len(ids)
                <= compare.MAX_COMPARE_CANDIDATES
                or not all(isinstance(id_, str) and id_ for id_ in ids)
                or len(set(ids)) != len(ids)
            ):
                return {"error": "bad_request"}
            with self._compare_lock:
                review_revision = self._compare_review_revision
            cache_key = (
                tuple(ids),
                ignore_punctuation,
                group_variants,
                variants,
                review_revision,
            )
            cached = self._cached_comparison("candidates", cache_key)
            if cached is not None:
                ordered, comparison = cached
            else:
                try:
                    entries = self._review.items("candidate", ids)
                except (OSError, sqlite3.Error, ValueError):
                    return {"error": "review_storage"}
                by_id = {entry["id"]: entry for entry in entries}
                ordered = [by_id[id_] for id_ in ids if id_ in by_id]
                if len(ordered) != len(ids):
                    return {"error": "review_unavailable"}
                try:
                    comparison = self._run_comparison(
                        lambda cancel: compare.compare_candidates_many(
                            ordered,
                            ignore_punctuation=ignore_punctuation,
                            variants=variants,
                            group_variants=group_variants,
                            cancel=cancel,
                        )
                    )
                except AlignmentWorkerError:
                    return {"error": "paste_compare_failed"}
                if comparison is None:
                    return {"cancelled": True}
                if not comparison.get("available"):
                    return _unavailable_comparison_error(comparison)
                self._store_comparison(
                    "candidates",
                    cache_key,
                    (ordered, comparison),
                    expected_revision=review_revision,
                )
            witnesses = collation.witnesses_from_candidates(ordered, comparison)
        else:
            texts = request.get("texts")
            if (
                not isinstance(texts, list)
                or not compare.MIN_COMPARE_CANDIDATES
                <= len(texts)
                <= compare.MAX_COMPARE_CANDIDATES
                or not all(isinstance(text, str) for text in texts)
                or not texts[0]
            ):
                return {"error": "bad_request"}
            pasted_key: tuple[Any, ...] = (
                tuple(texts),
                ignore_punctuation,
                group_variants,
                variants,
            )
            cached = self._cached_comparison("pasted", pasted_key)
            if cached is not None:
                comparison = cached
            else:
                try:
                    comparison = self._run_comparison(
                        lambda cancel: compare.compare_texts_against_base(
                            texts[0],
                            texts[1:],
                            ignore_punctuation=ignore_punctuation,
                            variants=variants,
                            group_variants=group_variants,
                            cancel=cancel,
                        )
                    )
                except AlignmentWorkerError:
                    return {"error": "paste_compare_failed"}
                if comparison is None:
                    return {"cancelled": True}
                if not comparison.get("available"):
                    return _unavailable_comparison_error(comparison)
                self._store_comparison("pasted", pasted_key, comparison)
            witnesses = collation.witnesses_from_pasted(texts, comparison)

        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, fmt.upper())
        chosen = self._window.create_file_dialog(
            webview.FileDialog.SAVE,
            save_filename=f"cpe-collation.{fmt}",
            file_types=(f"{label} (*.{fmt})",),
        )
        if not chosen:
            return {"cancelled": True}
        raw_path = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        if not raw_path:
            return {"cancelled": True}
        target = Path(str(raw_path))
        if target.suffix.lower() != f".{fmt}":
            target = Path(f"{target}.{fmt}")
        token = secrets.token_urlsafe(18)
        entry = {
            "kind": "collation",
            "target": target,
            "format": fmt,
            "mode": mode,
            "witnesses": witnesses,
            "comparison": comparison,
            "pinned_ids": [],
        }
        with self._export_lock:
            while len(self._export_tokens) >= MAX_EXPORT_TOKENS:
                _, evicted = self._export_tokens.popitem(last=False)
                self._discard_export_entry(evicted)
            self._export_tokens[token] = entry
        return {"token": token, "path": str(target)}

    def _store_export_token(
        self, entry: dict[str, Any], *, overwrite: bool = False
    ) -> str:
        token = secrets.token_urlsafe(18)
        with self._export_lock:
            store = self._export_overwrite_tokens if overwrite else self._export_tokens
            while len(store) >= MAX_EXPORT_TOKENS:
                _, evicted = store.popitem(last=False)
                self._discard_export_entry(evicted)
            store[token] = entry
        return token

    def _consume_export_entry(
        self, token: Any, overwrite_token: Any, *, expected_kind: str
    ) -> tuple[dict[str, Any] | None, bool, str]:
        force = False
        with self._export_lock:
            if isinstance(overwrite_token, str) and overwrite_token:
                store = self._export_overwrite_tokens
                key = overwrite_token
                force = True
            elif isinstance(token, str) and token:
                store = self._export_tokens
                key = token
            else:
                return None, False, "bad_request"
            entry = store.get(key)
            if entry is None:
                return None, force, "export_token_missing"
            if entry.get("kind", "snapshot") != expected_kind:
                return None, force, "bad_request"
            store.pop(key, None)
            return entry, force, ""

    @staticmethod
    def _export_os_error(exc: OSError) -> str:
        detail = str(exc)
        if "overlaps an input file" in detail:
            return "export_collision"
        if "directory link" in detail or "parent reference" in detail:
            return "export_path_invalid"
        return "export_failed"

    def export_collation(
        self, token: Any = "", overwrite_token: Any = ""
    ) -> dict[str, Any]:
        """Write a previously prepared witness collation to its chosen target."""
        entry, force, error = self._consume_export_entry(
            token, overwrite_token, expected_kind="collation"
        )
        if error:
            return {"error": error}
        assert entry is not None
        target: Path = entry["target"]
        fmt = str(entry["format"])
        mode = str(entry["mode"])
        witnesses: list[dict[str, Any]] = entry["witnesses"]
        comparison: dict[str, Any] = entry["comparison"]
        try:
            written = collation.write_collation(
                target,
                fmt=fmt,
                witnesses=witnesses,
                comparison=comparison,
                mode=mode,
                force=force,
                protected_paths=self._protected_paths(),
            )
        except FileExistsError:
            if force:
                return {"error": "export_failed"}
            next_overwrite = self._store_export_token(entry, overwrite=True)
            return {
                "error": "export_exists",
                "path": str(target),
                "overwrite_token": next_overwrite,
            }
        except IsADirectoryError:
            return {"error": "export_path_invalid"}
        except ValueError:
            return {"error": "export_failed"}
        except OSError as exc:
            error = self._export_os_error(exc)
            return {"error": error}
        return {**written, "path": str(target)}

    def pick_review_backup_export_path(self, file_label: str = "") -> dict[str, Any]:
        """Prepare a full review-notebook backup JSON and open the OS Save dialog."""
        try:
            backup = self._review.prepare_backup()
        except review_backup.BackupLimit:
            return {"error": "review_backup_limit"}
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            return {"error": "review_storage"}
        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, "JSON")
        chosen = self._window.create_file_dialog(
            webview.FileDialog.SAVE,
            save_filename="cpe-review-backup.json",
            file_types=(f"{label} (*.json)",),
        )
        if not chosen:
            return {"cancelled": True}
        raw_path = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        if not raw_path:
            return {"cancelled": True}
        target = Path(str(raw_path))
        if target.suffix.lower() != ".json":
            target = Path(f"{target}.json")
        token = self._store_export_token(
            {
                "kind": "review_backup",
                "target": target,
                "data": backup,
                "pinned_ids": [],
            }
        )
        return {"token": token, "path": str(target)}

    def export_review_backup(
        self, token: Any = "", overwrite_token: Any = ""
    ) -> dict[str, Any]:
        """Write a previously prepared review backup JSON to disk safely."""
        from cpe.export.safe import check_input_collisions, staged

        entry, force, error = self._consume_export_entry(
            token, overwrite_token, expected_kind="review_backup"
        )
        if error:
            return {"error": error}
        assert entry is not None
        target: Path = entry["target"]
        data: review_backup.Archive = entry["data"]
        protected = [
            *self._protected_paths(),
            self._review.path,
            self._preferences.path,
        ]
        try:
            check_input_collisions([target], protected)
            with staged([target], force=force) as [temporary]:
                with temporary.open("wb") as handle:
                    data.write(handle)
        except FileExistsError:
            if force:
                return {"error": "export_failed"}
            next_overwrite = self._store_export_token(entry, overwrite=True)
            return {
                "error": "export_exists",
                "path": str(target),
                "overwrite_token": next_overwrite,
            }
        except IsADirectoryError:
            return {"error": "export_path_invalid"}
        except OSError as exc:
            error = self._export_os_error(exc)
            return {"error": error}
        return {
            "written": [str(target)],
            "path": str(target),
            "candidates": data.candidates,
            "searches": data.searches,
        }

    def _restore_saved_normalization(
        self, base_settings: Settings
    ) -> tuple[Options, Path | None, bool]:
        return _restore_saved_normalization(self._preferences, base_settings)

    @staticmethod
    def _serialize_normalization(
        options: Options, variants_path: Path | None
    ) -> dict[str, Any]:
        effective_path = variants_path if options.variants is not None else None
        data: dict[str, Any] = {
            "variation_selectors": options.variation_selectors,
            "whitespace": options.whitespace,
            "line_breaks": options.line_breaks,
            "notes": options.notes,
            "note_open": options.note_open or "",
            "note_close": options.note_close or "",
            "variants_path": str(effective_path) if effective_path is not None else "",
        }
        if options.variants is not None and effective_path is None:
            data["variants"] = options.variants.to_mapping()
        return data

    def normalization_settings(self) -> dict[str, Any]:
        """Return active local normalization options and variant table status."""
        with self._libraries.lock:
            opts = self._libraries.current.settings.normalization
            v_path = self._norm_variants_path
            v_missing = self._norm_variants_missing
        table = opts.variants
        return {
            "variation_selectors": opts.variation_selectors,
            "whitespace": opts.whitespace,
            "line_breaks": opts.line_breaks,
            "notes": opts.notes,
            "note_open": opts.note_open or "",
            "note_close": opts.note_close or "",
            "variant_table": (
                {
                    "id": table.id,
                    "version": table.version,
                    "count": len(table.map),
                    "path": str(v_path) if v_path is not None else "",
                    "name": v_path.name if v_path is not None else "",
                }
                if table is not None
                else None
            ),
            "variants_missing": v_missing,
        }

    def _apply_normalization(
        self,
        new_options: Options,
        variants_path: Path | None,
        *,
        draft: _VariantDraft | None = None,
    ) -> dict[str, Any]:
        with self._libraries.normalization_change() as plan:
            if plan is None:
                return {"error": "local_busy"}
            changed = variants_path != self._norm_variants_path or not plan.matches(
                new_options
            )
            try:
                rebuilt = plan.rebuild(new_options) if changed else None
            except (InputError, NormalizationError, OSError):
                return {"error": "normalization_conflict"}

            # A path is persisted for restart. Never install a different mapping
            # from the one the researcher saw when choosing that file.
            if draft is not None and draft.table is new_options.variants:
                try:
                    path, table = _read_normalization_table(draft.path)
                except (OSError, RuntimeError, NormalizationError):
                    return {"error": "variant_selection_changed"}
                if path != draft.path or table != draft.table:
                    return {"error": "variant_selection_changed"}

            def persist() -> str | None:
                if draft is not self._norm_variant_draft:
                    return "variant_selection_changed"
                serialized = self._serialize_normalization(new_options, variants_path)
                if (
                    changed
                    or self._norm_variants_missing
                    or self._preferences.load().get("local_normalization") != serialized
                ):
                    try:
                        self._preferences.update({"local_normalization": serialized})
                    except OSError:
                        return "preferences_write_failed"
                self._norm_variants_path = variants_path
                self._norm_variants_missing = False
                self._norm_variant_draft = None
                return None

            error = self._libraries.publish_normalization(plan, rebuilt, persist)
            if error:
                return {"error": error}
            if changed:
                self.invalidate_searches(self.search_generation() + 1)
        return {
            "changed": changed,
            "generation": self.search_generation(),
            "settings": self.normalization_settings(),
            "local": self.local_libraries(),
            "library": self.library(),
        }

    def update_normalization_settings(self, payload: Any = None) -> dict[str, Any]:
        """Validate, apply, and persist local normalization settings."""
        if not isinstance(payload, dict):
            return {"error": "bad_request"}
        vs = payload.get("variation_selectors", "keep")
        ws = payload.get("whitespace", "keep")
        lb = payload.get("line_breaks", "delete")
        notes = payload.get("notes", "barrier")
        raw_open = payload.get("note_open", "")
        raw_close = payload.get("note_close", "")
        clear_variants = payload.get("clear_variants", False)
        token = payload.get("variant_token")
        if (
            not isinstance(clear_variants, bool)
            or (
                "variant_token" in payload
                and (clear_variants or not isinstance(token, str) or not token)
            )
            or {"variants_path", "variant_table", "variants"}.intersection(payload)
        ):
            return {"error": "bad_request"}
        if (
            vs not in ("keep", "delete")
            or ws not in ("keep", "delete")
            or lb not in ("keep", "delete")
            or notes not in ("barrier", "join")
            or not isinstance(raw_open, str)
            or not isinstance(raw_close, str)
            or len(raw_open) > MAX_MARKER_CHARS
            or len(raw_close) > MAX_MARKER_CHARS
        ):
            return {"error": "normalization_invalid"}
        note_open = raw_open or None
        note_close = raw_close or None
        with self._libraries.lock:
            current_opts = self._libraries.current.settings.normalization
            current_table = None if clear_variants else current_opts.variants
            current_path = None if clear_variants else self._norm_variants_path
            draft = self._norm_variant_draft
            if token is not None:
                if draft is None or token != draft.token:
                    return {"error": "variant_selection_changed"}
                current_table = draft.table
                current_path = draft.path
        try:
            new_opts = Options(
                variation_selectors=vs,
                whitespace=ws,
                line_breaks=lb,
                notes=notes,
                note_open=note_open,
                note_close=note_close,
                variants=current_table,
                annotation_open=current_opts.annotation_open,
                annotation_close=current_opts.annotation_close,
            )
        except NormalizationError:
            return {"error": "normalization_invalid"}
        return self._apply_normalization(new_opts, current_path, draft=draft)

    def pick_normalization_variants(self, file_label: str = "") -> dict[str, Any]:
        """Stage a native file choice without changing searches or preferences."""
        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, "Variant table")
        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=(f"{label} (*.toml)",)
        )
        if not chosen:
            return {"cancelled": True}
        raw = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        if not raw:
            return {"cancelled": True}
        try:
            path, table = _read_normalization_table(Path(str(raw)))
        except (OSError, RuntimeError, NormalizationError):
            return {"error": "bad_variant_table"}
        draft = _VariantDraft(uuid.uuid4().hex, path, table)
        with self._libraries.lock:
            self._norm_variant_draft = draft
        return {
            "variant_token": draft.token,
            "variant_table": {
                "name": path.name,
                "id": table.id,
                "version": table.version,
                "count": len(table.map),
            },
        }

    def discard_normalization_variants(self, token: str) -> None:
        """Release only the requested draft. A late cancel must keep a newer pick."""
        with self._libraries.lock:
            draft = self._norm_variant_draft
            if draft is not None and draft.token == token:
                self._norm_variant_draft = None

    @staticmethod
    def _sanitize_preset_builder(raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            return None
        scope = raw.get("scope", "sentence")
        window = str(raw.get("window", ""))
        if scope not in ("sentence", "clause", "window") or len(window) > 16:
            return None
        steps_raw = raw.get("steps")
        if not isinstance(steps_raw, list) or not 1 <= len(steps_raw) <= 20:
            return None
        steps: list[dict[str, str]] = []
        for step in steps_raw:
            if not isinstance(step, dict):
                return None
            term = str(step.get("term", ""))
            min_gap = str(step.get("min", ""))
            max_gap = str(step.get("max", ""))
            exclusion = str(step.get("exclusion", ""))
            if (
                len(term) > 200
                or len(min_gap) > 16
                or len(max_gap) > 16
                or len(exclusion) > 200
            ):
                return None
            steps.append(
                {
                    "term": term,
                    "min": min_gap,
                    "max": max_gap,
                    "exclusion": exclusion,
                }
            )
        return {"steps": steps, "scope": scope, "window": window}

    def _load_pattern_presets(self) -> list[dict[str, Any]]:
        raw = self._preferences.load().get("pattern_presets")
        if not isinstance(raw, list):
            return []
        cleaned: list[dict[str, Any]] = []
        for item in raw[:MAX_PATTERN_PRESETS]:
            if not isinstance(item, dict):
                continue
            pid = item.get("id")
            name = item.get("name")
            expr = item.get("expression")
            if (
                isinstance(pid, str)
                and pid
                and isinstance(name, str)
                and name.strip()
                and isinstance(expr, str)
                and expr.strip()
            ):
                builder = self._sanitize_preset_builder(item.get("builder"))
                cleaned.append(
                    {
                        "id": pid,
                        "name": name.strip()[:MAX_PRESET_NAME_CHARS],
                        "expression": expr.strip()[:MAX_PRESET_EXPR_CHARS],
                        **({"builder": builder} if builder is not None else {}),
                    }
                )
        return cleaned

    def pattern_presets(self) -> dict[str, Any]:
        """Return saved Pattern DSL presets."""
        return {"presets": self._load_pattern_presets()}

    def save_pattern_preset(self, payload: Any = None) -> dict[str, Any]:
        """Validate and persist a named Pattern DSL preset."""
        if not isinstance(payload, dict):
            return {"error": "bad_preset"}
        raw_name = payload.get("name")
        raw_expr = payload.get("expression")
        if not isinstance(raw_name, str) or not isinstance(raw_expr, str):
            return {"error": "bad_preset"}
        name = raw_name.strip()
        expr = raw_expr.strip()
        if (
            not name
            or len(name) > MAX_PRESET_NAME_CHARS
            or not expr
            or len(expr) > MAX_PRESET_EXPR_CHARS
        ):
            return {"error": "bad_preset"}
        try:
            parse_pattern_dsl(expr)
        except DslError:
            return {"error": "bad_preset"}
        builder = self._sanitize_preset_builder(payload.get("builder"))
        if payload.get("builder") is not None and builder is None:
            return {"error": "bad_preset"}
        presets = self._load_pattern_presets()
        existing_idx = next(
            (idx for idx, entry in enumerate(presets) if entry["name"] == name), None
        )
        if existing_idx is None and len(presets) >= MAX_PATTERN_PRESETS:
            return {"error": "preset_limit"}
        preset_id = (
            presets[existing_idx]["id"]
            if existing_idx is not None
            else secrets.token_hex(8)
        )
        entry: dict[str, Any] = {
            "id": preset_id,
            "name": name,
            "expression": expr,
            **({"builder": builder} if builder is not None else {}),
        }
        if existing_idx is not None:
            presets[existing_idx] = entry
        else:
            presets.append(entry)
        try:
            self._preferences.update({"pattern_presets": presets})
        except OSError:
            return {"error": "preferences_write_failed"}
        return {"preset": entry, "presets": presets}

    def delete_pattern_preset(self, preset_id: Any = "") -> dict[str, Any]:
        """Remove a saved Pattern DSL preset by id."""
        if not isinstance(preset_id, str) or not preset_id:
            return {"error": "bad_request"}
        presets = self._load_pattern_presets()
        updated = [entry for entry in presets if entry["id"] != preset_id]
        if len(updated) == len(presets):
            return {"error": "bad_preset"}
        try:
            self._preferences.update({"pattern_presets": updated})
        except OSError:
            return {"error": "preferences_write_failed"}
        return {"presets": updated}

    def read_local_context(self, request: Any = None) -> dict[str, Any]:
        """Return a bounded verbatim excerpt around a matched local snapshot row."""
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        source_id = request.get("source_id")
        snapshot_id = request.get("snapshot_id")
        row_id = request.get("row_id")
        before_raw = request.get("before_chars", DEFAULT_LOCAL_CONTEXT_RADIUS)
        after_raw = request.get("after_chars", DEFAULT_LOCAL_CONTEXT_RADIUS)
        if (
            not isinstance(source_id, str)
            or not source_id
            or not isinstance(snapshot_id, str)
            or not snapshot_id
            or not isinstance(row_id, str)
            or not row_id
            or type(before_raw) is not int
            or type(after_raw) is not int
            or before_raw < 0
            or after_raw < 0
        ):
            return {"error": "bad_request"}
        if source_id not in LOCAL_SOURCES:
            return {"error": "local_context_unsupported"}

        before_chars = min(before_raw, MAX_LOCAL_CONTEXT_RADIUS)
        after_chars = min(after_raw, MAX_LOCAL_CONTEXT_RADIUS)

        snapshot = self._result_snapshots.select_row(
            snapshot_id, row_id, context_only=True
        )
        if "error" in snapshot or snapshot.get("source_id") != source_id:
            return {"error": "snapshot_not_found"}
        rows = snapshot.get("rows")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return {"error": "snapshot_not_found"}
        record = rows[0].get("record")
        if not isinstance(record, Mapping):
            return {"error": "local_context_unavailable"}
        text_id = record.get("text_id")
        segment = record.get("segment")
        src = segment.get("src") if isinstance(segment, Mapping) else None
        if (
            not isinstance(text_id, str)
            or not text_id
            or not isinstance(src, list)
            or len(src) != 2
            or type(src[0]) is not int
            or type(src[1]) is not int
        ):
            return {"error": "local_context_unavailable"}
        start, end = src

        with self._libraries.lock:
            if source_id in self._libraries.errors:
                return {"error": "local_context_stale"}
            lib = self._libraries.loaded.get(source_id)
            if lib is None and source_id == self._libraries.active:
                lib = self._libraries.current
            if lib is None:
                return {"error": "local_context_stale"}
            text = lib.texts_by_id.get(text_id)
            if text is None:
                return {"error": "local_context_stale"}

        inputs = snapshot.get("inputs")
        if isinstance(inputs, Sequence) and not isinstance(inputs, (str, bytes)):
            for entry in inputs:
                if isinstance(entry, Mapping) and entry.get("text_id") == text_id:
                    snap_sha = entry.get("sha256")
                    if isinstance(snap_sha, str) and snap_sha != text.local.sha256:
                        return {"error": "local_context_stale"}
                    break

        ref = text.local.reference
        if start < 0 or end < start or end > len(ref):
            return {"error": "local_context_stale"}
        win_start = max(0, start - before_chars)
        win_end = min(len(ref), end + after_chars)
        return {
            "source_id": source_id,
            "text_id": text.local.text_id,
            "title": text.title,
            "work_source": text.local.source,
            "edition": text.local.edition,
            "era": text.era,
            "before_text": ref[win_start:start],
            "match_text": ref[start:end],
            "after_text": ref[end:win_end],
            "window_start": win_start,
            "window_end": win_end,
            "match_start": start,
            "match_end": end,
            "total_chars": len(ref),
            "has_more_before": win_start > 0,
            "has_more_after": win_end < len(ref),
        }

    def import_review_backup(
        self, mode: Any = "merge", file_label: str = ""
    ) -> dict[str, Any]:
        """Import a saved review notebook JSON backup via OS Open dialog."""
        if mode not in ("merge", "replace"):
            return {"error": "bad_request"}
        if self._window is None:
            return {"cancelled": True}
        import webview

        label = _safe_file_type_label(file_label, "JSON")
        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            file_types=(f"{label} (*.json)",),
        )
        if not chosen:
            return {"cancelled": True}
        raw_path = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
        if not raw_path:
            return {"cancelled": True}
        path = Path(str(raw_path))
        try:
            counts = self._review.import_backup_file(path, mode=mode)
        except review_backup.BackupLimit:
            return {"error": "review_backup_limit"}
        except (ValueError, RecursionError):
            return {"error": "bad_review_backup"}
        except (OSError, sqlite3.Error):
            return {"error": "review_storage"}
        self._bump_compare_review_revision()
        return {"imported": counts}


def page() -> str:
    """Inline diagnostic snapshot; the runtime opens the local asset entrypoint."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    style = (STATIC / "style.css").read_text(encoding="utf-8")
    html = html.replace(
        '<link rel="stylesheet" href="style.css">', f"<style>\n{style}</style>"
    )
    # NavigateToString rejects oversized HTML before the page or bridge starts.
    html = html.replace('src="../assets/home-icon.png"', "")
    for name in (
        "search-lifecycle.js",
        "result-state.js",
        "app.js",
        "review.js",
        "reading.js",
    ):
        script = (STATIC / name).read_text(encoding="utf-8")
        html = html.replace(
            f'<script src="{name}"></script>', f"<script>\n{script}</script>"
        )
    return html


def _restore_saved_normalization(
    preferences: Preferences, base_settings: Settings
) -> tuple[Options, Path | None, bool]:
    raw = preferences.load().get("local_normalization")
    if not isinstance(raw, dict):
        return base_settings.normalization, None, False
    raw_vpath = raw.get("variants_path")
    table: VariantTable | None = None
    v_path: Path | None = None
    v_missing = False
    if isinstance(raw_vpath, str) and raw_vpath.strip():
        candidate = Path(raw_vpath)
        try:
            if (
                candidate.is_file()
                and candidate.stat().st_size <= MAX_VARIANT_TABLE_BYTES
            ):
                table = load_variant_table(candidate)
                v_path = candidate.resolve()
            else:
                v_missing = True
        except (OSError, RuntimeError, NormalizationError):
            table = None
            v_path = None
            v_missing = True
    elif isinstance(raw.get("variants"), dict):
        raw_variants = raw["variants"]
        if set(raw_variants) == {"id", "version", "map"} and isinstance(
            raw_variants["map"], dict
        ):
            try:
                table = variant_table(
                    raw_variants.get("id"),
                    raw_variants.get("version"),
                    raw_variants["map"],
                )
            except NormalizationError:
                table = None
    try:
        note_open = raw.get("note_open") or None
        note_close = raw.get("note_close") or None
        options = replace(
            base_settings.normalization,
            variation_selectors=raw.get("variation_selectors", "keep"),
            whitespace=raw.get("whitespace", "keep"),
            line_breaks=raw.get("line_breaks", "delete"),
            notes=raw.get("notes", "barrier"),
            note_open=note_open if isinstance(note_open, str) else None,
            note_close=note_close if isinstance(note_close, str) else None,
            variants=table,
        )
        replace(base_settings, normalization=options)
        return options, v_path, v_missing
    except (NormalizationError, TypeError, ValueError):
        if table is not None:
            v_missing = True
        return base_settings.normalization, None, v_missing


def start_library(
    paths: list[Path], settings: Settings, preferences: Preferences
) -> tuple[Library, str]:
    """The texts given on the command line, else the folder opened last time.

    Saved local normalization preferences are restored before the initial load
    so startup normalizes texts once and preserves the incremental file cache.
    A remembered folder that can no longer be read starts an empty library instead of
    failing: the window can still open another folder.
    """
    effective_settings = settings
    if settings.normalization == Options():
        restored_opts, _v_path, _v_missing = _restore_saved_normalization(
            preferences, settings
        )
        if restored_opts != settings.normalization:
            effective_settings = replace(settings, normalization=restored_opts)
    if paths:
        paths = [path.absolute() for path in paths]
        folder = ""
        if len(paths) == 1:
            try:
                folder = str(paths[0]) if paths[0].is_dir() else ""
            except OSError:
                folder = ""
        try:
            return Library.load(paths, effective_settings), folder
        except NormalizationError:
            if effective_settings == settings:
                raise
            return Library.load(paths, settings), folder
    folder = preferences.get("folder")
    if folder:
        try:
            return library_service.load_folder(folder, effective_settings), folder
        except NormalizationError:
            if effective_settings != settings:
                try:
                    return library_service.load_folder(folder, settings), folder
                except (InputError, NormalizationError, OSError):
                    pass
        except (InputError, OSError):
            # A remembered folder that now conflicts with the settings starts empty,
            # like an unreadable one. Explicit paths above stay strict so cpe.cli can
            # report the invalid text and exit instead of opening an empty window.
            pass
    return Library([], effective_settings), ""


def open_window(library: Library, folder: str = "", debug: bool = False) -> None:
    import webview

    api = Api(library, folder=folder)
    # A local asset URL keeps fonts, CSS and script outside NavigateToString.
    api._window = webview.create_window(
        api.catalog(api.saved_language() or "en")["app.title"],
        url=(STATIC / "index.html").as_uri(),
        js_api=api,
        width=1180,
        height=860,
        min_size=(360, 480),
    )
    # Only Linux (Qt) takes the PNG as window icon. On Windows pywebview builds a
    # System.Drawing.Icon from it, which accepts only .ico and crashed the window at
    # start; Windows and macOS show the executable's icon (scripts/build_exe.py).
    icon = HERE / "assets" / "icon.png"
    use_icon = sys.platform.startswith("linux") and icon.exists()
    webview.start(debug=debug, icon=str(icon) if use_icon else None)
    # The window is gone, but a comparison call's thread (pywebview does not
    # make it a daemon) would keep the process alive until its alignment ends.
    # Cancelling ends that thread, which terminates the worker; compare_worker's
    # atexit handler ends an idle worker.
    api.cancel_comparison()
