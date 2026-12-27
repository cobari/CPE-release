"""Headless access to the existing 3.3 library and import application services."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from cpe import atomic
from cpe.application.library_service import LibrarySlot
from cpe.diagnostics import log_failure
from cpe.gui.app import LANGUAGES, LOCAL_SOURCES, MAX_PATTERN_FILE_BYTES, Api
from cpe.gui.local_context import (
    DEFAULT_LOCAL_CONTEXT_RADIUS,
    excerpt,
    matched_span,
)
from cpe.gui.preferences import Preferences
from cpe.gui.search_session import ItkcSearchSession
from cpe.gui.service import Library, is_library_input
from cpe.gui.sort_scope import SORTS, sort_scope
from cpe.local.import_providers import (
    IMPORT_PROVIDERS,
    OFFLINE_PROVIDERS,
    PREVIEW_PROVIDERS,
)
from cpe.local.paths import is_directory_link, is_within
from cpe.local.search import SearchOutputs
from cpe.local.txt import InputError
from cpe.match.engine import Settings
from cpe.match.run import Outputs
from cpe.mcp.identity import staged_rows
from cpe.mcp.policy import PathPolicy, PolicyError, host_path
from cpe.mcp.response import RESPONSE_LIMIT, response_limit_error, wire_size
from cpe.mcp.service import SearchService
from cpe.mcp.snapshots import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_RETENTION_BYTES,
    format_limit,
    json_size,
    present_sort_scope,
    valid_page_size,
    with_sort_warning,
)
from cpe.normalize.options import NormalizationError, options_from_mapping
from cpe.sources import EXTERNAL_ONLY_SOURCES


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _stat_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_mode,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        getattr(info, "st_reparse_tag", 0),
    )


def _history_entries(directory: Path) -> tuple[tuple[str, tuple[int, ...]], ...]:
    with os.scandir(directory) as listing:
        return tuple(
            sorted(
                (entry.name, _stat_stamp(entry.stat(follow_symlinks=False)))
                for entry in listing
            )
        )


def _external_history_signature(folder: Path) -> tuple[Any, ...] | None:
    """Stat-only signature of external import books and parts without reading files."""
    from cpe.local.external_store import BOOK_NAME

    try:
        folder_info = folder.lstat()
        if is_directory_link(folder, folder_info):
            return None
        if (folder / "import-receipt.json").exists():
            roots = [folder] if re.fullmatch(BOOK_NAME, folder.name) else []
        else:
            with os.scandir(folder) as listing:
                roots = sorted(
                    (
                        Path(entry.path)
                        for entry in listing
                        if re.fullmatch(BOOK_NAME, entry.name)
                    ),
                    key=lambda path: path.name,
                )
        books: list[tuple[Any, ...]] = []
        for target in roots:
            target_info = folder_info if target == folder else target.lstat()
            if is_directory_link(target, target_info):
                return None
            stamp = _stat_stamp(target_info)
            if not stat.S_ISDIR(target_info.st_mode):
                books.append((target.name, stamp, ()))
                continue
            entries = _history_entries(target)
            parts = [(target.name, stamp, entries)]
            for name, _ in entries:
                if not name.startswith("part-"):
                    continue
                part = target / name
                # Windows DirEntry.stat can omit file identity fields.
                part_info = part.lstat()
                if is_directory_link(part, part_info):
                    return None
                children = (
                    _history_entries(part) if stat.S_ISDIR(part_info.st_mode) else ()
                )
                parts.append((name, _stat_stamp(part_info), children))
            books.append((target.name, stamp, tuple(parts)))
        return (_stat_stamp(folder_info), tuple(books))
    except OSError:
        return None


def _export_error(error: OSError, outputs: Sequence[Path], *, force: bool) -> str:
    """Name an export failure the caller can act on.

    A parent folder that is really a file also raises FileExistsError. Without
    the check of the outputs it would invite a retry with force, which fails.
    """
    if isinstance(error, IsADirectoryError):
        return "export_path_invalid"
    if (
        isinstance(error, FileExistsError)
        and not force
        and any(path.exists() or path.is_symlink() for path in outputs)
    ):
        return "export_exists"
    return "export_failed"


class WorkspacePreferences(Preferences):
    """MCP-owned preferences; never consult or write the desktop GUI profile."""

    def __init__(self, path: Path | None = None) -> None:
        self._state_path = path
        self._state_lock = threading.RLock()
        self._data: dict[str, Any] = {}
        # Library settings of the file that this start could not fully open.
        # They stay in the file until a library action writes new ones.
        self._unopened: dict[str, Any] = {}
        if path is not None and path.exists():
            try:
                value = json.loads(path.read_text(encoding="utf-8-sig"))
            except RecursionError:
                raise ValueError("MCP workspace state nesting depth exceeded") from None
            if not isinstance(value, dict):
                raise ValueError("MCP workspace state must be an object")
            self._data = {
                k: v
                for k, v in value.items()
                if k
                in {
                    "local_folders",
                    "active_local",
                    "folder",
                    "sources",
                    "source_options",
                    "language",
                    "result_sort",
                    "normalization",
                }
            }

    def load(self) -> dict[str, Any]:
        with self._state_lock:
            return copy.deepcopy(self._data)

    def get(self, key: str) -> str:
        value = self.load().get(key, "")
        return value if isinstance(value, str) else ""

    def set(self, key: str, value: str) -> None:
        self.update({key: value})

    def update(self, values: dict[str, Any]) -> None:
        with self._state_lock:
            candidate = {**self._data, **copy.deepcopy(values)}
            unopened = {} if "local_folders" in values else self._unopened
            if self._state_path is not None:
                path = self._state_path
                stored = {**candidate, **unopened, **values}
                content = (
                    json.dumps(
                        {k: v for k, v in stored.items() if k != "ctp_key"},
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n"
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic.write_text(path, content, prefix=".mcp-state-")
            # Only after the write: a failed one leaves the saved folders in the
            # file, and the next unrelated setting must still carry them over.
            self._data = candidate
            self._unopened = unopened

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._state_lock:
            before = copy.deepcopy(self._data)
            unopened = self._unopened
            path = self._state_path
            self._state_path = None
            try:
                yield
                self._state_path = path
                self.update({})
            except BaseException:
                self._data = before
                self._unopened = unopened
                raise
            finally:
                self._state_path = path


class Workspace:
    """Reuse headless GUI operations behind an explicit host path/network policy."""

    def __init__(
        self,
        library: Library,
        *,
        input_paths: Iterable[Path] = (),
        read_roots: Iterable[Path] = (),
        write_roots: Iterable[Path] = (),
        protected_paths: Iterable[Path] = (),
        enabled_imports: Iterable[str] = (),
        state_path: Path | None = None,
        ctp_key: str = "",
        clients: Mapping[str, Any] | None = None,
        restore_normalization: bool = True,
        disclosure: Any = None,
        verified_libraries: Iterable[Path] = (),
        verified_slots: Iterable[Path] = (),
    ) -> None:
        paths = tuple(input_paths)
        self._input_paths = paths
        self._state_path = state_path
        self.disclosure = disclosure
        self.policy = PathPolicy((*paths, *read_roots), write_roots)
        self._protected_paths = tuple(
            host_path(path, allow_unc=True) for path in protected_paths
        )
        verified_init: set[Path] = set(verified_libraries)
        for path in paths:
            checked = self.policy.check(path)
            if checked not in verified_init:
                verified_init.add(self.policy.check_library(path))
        self.preferences = WorkspacePreferences(state_path)
        self._enabled_imports = frozenset(enabled_imports)
        if self._enabled_imports - set(IMPORT_PROVIDERS):
            raise ValueError("unknown import provider")
        self._lock = threading.RLock()
        self._startup_verified_slots: set[Path] = set(verified_slots)
        self._external_history_cache: (
            tuple[tuple[Path, tuple[Any, ...], Any], dict[str, Any]] | None
        ) = None
        self._blocked_local: dict[str, tuple[str, str]] = {}
        saved = self.preferences.load()
        folders = saved.get("local_folders", {})
        if isinstance(folders, dict):
            clean_folders: dict[str, str] = {}
            for code, path in folders.items():
                if code not in LOCAL_SOURCES or not isinstance(path, str):
                    raise ValueError("invalid saved local library")
                try:
                    checked = self.policy.check(path)
                    if checked not in verified_init:
                        verified_init.add(self.policy.check_library(path))
                except PolicyError as error:
                    self._blocked_local[code] = (path, error.code)
                else:
                    clean_folders[code] = path
            if self._blocked_local:
                # Do not let Api restore a saved slot that the current host
                # roots do not open. Keep the blocked path only as status.
                data = self.preferences.load()
                self.preferences._unopened = {
                    key: data[key]
                    for key in ("local_folders", "active_local", "folder")
                    if key in data
                }
                data["local_folders"] = clean_folders
                active = data.get("active_local")
                if active not in clean_folders:
                    active = next(
                        (code for code in LOCAL_SOURCES if code in clean_folders), ""
                    )
                    data["active_local"] = active
                data["folder"] = clean_folders.get(active, "")
                self.preferences._data = data
        normalization = saved.get("normalization")
        if normalization is not None and restore_normalization:
            settings = replace(
                library.settings, normalization=options_from_mapping(normalization)
            )
            library = library.renormalize(settings)
        # A single startup directory is a writable-import target only when the
        # separate write policy permits it; explicit file inputs remain a library.
        folder = (
            str(paths[0].resolve()) if len(paths) == 1 and paths[0].is_dir() else ""
        )
        if ctp_key:
            self.preferences._data["ctp_key"] = ctp_key
        self.api = Api(library, self.preferences, folder)
        self.libraries = self.api._libraries
        for code, (blocked_path, error_code) in self._blocked_local.items():
            if code in self.libraries.loaded:
                continue
            with self.libraries.lock:
                self.libraries.paths.setdefault(code, blocked_path)
                self.libraries.errors[code] = error_code
        for name, client in (clients or {}).items():
            if name in {"portal", "ctp", "rise"}:
                setattr(self.api, "_" + name, client)
        self._epoch = 0
        self._itkc: ItkcSearchSession | None = None
        self._itkc_operation_lock = threading.Lock()
        self._itkc_bytes = 0
        self._itkc_generation = 0
        self._clear_itkc_requested = ""
        self._clear_worker: threading.Thread | None = None
        self._clear_worker_lock = threading.Lock()
        self._closed = threading.Event()
        self._release_jobs_lock = threading.Lock()
        self._release_job_ids: deque[str] = deque(maxlen=64)
        self._sync_release_active = False
        self._catalogs: dict[str, dict[str, Any]] = {}
        self._search_service: Any = None

    def attach_service(self, service: Any) -> None:
        self._search_service = service

    def cached_catalog(
        self,
        kind: str,
        source: str,
        site: str = "",
        provider_page: int = 1,
        resource_id: str = "",
        catalog_id: str = "",
        refresh: bool = False,
        *,
        window: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        view = self._catalog_view(
            kind, source, site, provider_page, resource_id, catalog_id, refresh
        )
        if window is None:
            return copy.deepcopy(view)
        from cpe.mcp.tools import page

        return page(view, *window)

    def _catalog_view(
        self,
        kind: str,
        source: str,
        site: str = "",
        provider_page: int = 1,
        resource_id: str = "",
        catalog_id: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        key = json.dumps(
            [kind, source, site, provider_page, resource_id], ensure_ascii=False
        )
        now = time.monotonic()
        with self._lock:
            self._catalogs = {
                id_: item
                for id_, item in self._catalogs.items()
                if now - item["accessed"] <= 900
            }
            if catalog_id and not refresh:
                item = self._catalogs.get(catalog_id)
                if item is None or item["key"] != key:
                    return {"error": "catalog_expired"}
                item["accessed"] = now
                return {**item["data"], "catalog_id": catalog_id}
            if not refresh:
                for id_, item in self._catalogs.items():
                    if item["key"] == key:
                        item["accessed"] = now
                        return {**item["data"], "catalog_id": id_}
        data = (
            self.registry.catalog(source, site)
            if kind == "source"
            else self.import_catalog(source, provider_page, resource_id)
        )
        if "error" in data:
            return data
        size = json_size(data)
        if size > 8 * 1024 * 1024:
            return {"error": "catalog_storage_limit"}
        detached = copy.deepcopy(data)
        now = time.monotonic()
        with self._lock:
            self._catalogs = {
                id_: item
                for id_, item in self._catalogs.items()
                if now - item["accessed"] <= 900 and item["key"] != key
            }
            while self._catalogs and (
                len(self._catalogs) >= 8
                or sum(item["bytes"] for item in self._catalogs.values()) + size
                > 8 * 1024 * 1024
            ):
                oldest = min(
                    self._catalogs, key=lambda id_: self._catalogs[id_]["accessed"]
                )
                del self._catalogs[oldest]
            id_ = "catalog_" + secrets.token_urlsafe(18)
            self._catalogs[id_] = {
                "key": key,
                "data": detached,
                "bytes": size,
                "accessed": now,
            }
            return {**data, "catalog_id": id_}

    def attach_registry(self, registry: Any) -> None:
        from cpe.mcp.sources import SOURCE_IDS

        self.registry = registry
        for source in SOURCE_IDS:
            if source not in EXTERNAL_ONLY_SOURCES and registry.enabled(source):
                name = "sillok" if source == "sillok" else source
                if hasattr(self.api, name + "_client"):
                    setattr(
                        self.api, name + "_client", partial(registry.client, source)
                    )

    @property
    def settings(self) -> Settings:
        return self.libraries.current.settings

    def search_defaults(self) -> tuple[list[str], dict[str, str], str]:
        """Snapshot selected sources, provider options, and saved sort order."""
        with self.libraries.lock:
            sources = self.libraries.selected.copy()
        return sources, self.libraries.source_options(), self.api.saved_sort()

    def _authorized_slot(self, source_id: str) -> LibrarySlot:
        slot = self.libraries.snapshot(source_id)
        if slot.path:
            try:
                self.policy.check(slot.path)
            except PolicyError as error:
                return slot.failed(error.code)
        return slot

    def library_status(self, source_id: str) -> dict[str, Any]:
        slot = self._authorized_slot(source_id)
        return {"configured": slot.configured, "load_error": slot.error}

    def _clear_startup_verified_slots(self) -> None:
        with self._lock:
            self._startup_verified_slots.clear()

    def library(self, source_id: str) -> Library | None:
        return self.library_slot(source_id).library

    def library_slot(self, source_id: str) -> LibrarySlot:
        """Load once for search. Only an explicit library action retries a failure."""
        if source_id not in LOCAL_SOURCES:
            return LibrarySlot()
        with self._lock:
            slot = self._authorized_slot(source_id)
        if slot.error or slot.library is not None or not slot.path:
            return slot
        try:
            self.policy.check_library(slot.path)
        except PolicyError as error:
            return slot.failed(error.code)
        result = self.libraries.load_local(source_id)
        with self._lock:
            current = self._authorized_slot(source_id)
        if current.error or not current.configured:
            return current
        if "error" in result:
            return current.failed(result["error"])
        loaded = self.libraries.reconcile(source_id, current.library)
        # Normalization or an import can publish a new revision during the read.
        # Check its error and path together before exposing any cached data.
        final = self._authorized_slot(source_id)
        if loaded is None and not final.error and final.configured:
            return final.failed("load_failed")
        return final

    def describe(self) -> dict[str, Any]:
        from cpe.mcp.build_info import embedded_build_info

        registry = getattr(self, "registry", None)
        return {
            **self.libraries.local_libraries(),
            "build": embedded_build_info(),
            "language": self.api.saved_language(),
            "sort": self.api.saved_sort(),
            "source_options": self.libraries.source_options(),
            "normalization": self.normalization(),
            "epoch": self._epoch,
            "capabilities": {
                **self.policy.describe(),
                # A workspace described before attach_registry opens no source.
                "enabled_online": list(registry.enabled_online)
                if registry is not None
                else [],
                "enabled_imports": sorted(self._enabled_imports),
                **(
                    {"source_text": self.disclosure.describe()}
                    if self.disclosure
                    else {}
                ),
            },
            "ctp_key_set": self.api.ctp_key_set(),
        }

    def normalization(self) -> dict[str, Any]:
        from cpe.export.run_file import normalization_section

        return normalization_section(self.settings.normalization)

    def manage_library(
        self, action: str, source_id: str = "local", path: str = ""
    ) -> dict[str, Any]:
        if action == "list":
            return self.libraries.local_libraries()
        if source_id not in LOCAL_SOURCES:
            return {"error": "bad_request"}
        if action == "open":
            try:
                target = self.policy.check(path)
                with self._lock:
                    preverified = target in self._startup_verified_slots
                    if preverified:
                        self._startup_verified_slots.discard(target)
                if not preverified:
                    target = self.policy.check_library(path)
            except PolicyError as error:
                return {"error": error.code}
            answer = self.libraries.open_folder(str(target), source_id)
            if "error" not in answer:
                with self._lock:
                    self._changed()
            return answer
        if action not in {"load", "reload", "activate", "remove"}:
            return {"error": "bad_request"}
        with self._lock:
            with self.libraries.lock:
                stored = self.libraries.paths.get(source_id)
        if stored and action != "remove":
            try:
                self.policy.check_library(stored)
            except PolicyError as error:
                return {"error": error.code}
        result: dict[str, Any] = getattr(self.libraries, action + "_local")(source_id)
        if "error" not in result:
            if action in {"load", "activate"}:
                with self.libraries.lock:
                    loaded = self.libraries.loaded.get(source_id)
                self.libraries.reconcile(source_id, loaded)
            if action in {"reload", "remove"}:
                with self._lock:
                    self._changed()
        return result

    def _configuration_error(
        self,
        sources: list[str] | None,
        *,
        normalizing: bool,
        language: str | None = None,
        sort: str | None = None,
    ) -> str | None:
        if normalizing:
            if self._search_service is not None and (
                self._search_service.manage_searches("list")["active_operation"]
                is not None
            ):
                return "search_busy"
            if self._any_release_active():
                return "release_busy"
        if language is not None and language not in LANGUAGES:
            return "bad_language"
        if sort is not None and sort not in SORTS:
            return "bad_sort"
        if sources is not None and any(
            code not in LOCAL_SOURCES and not self.registry.enabled(code)
            for code in sources
        ):
            return "source_disabled"
        return None

    def _save_configuration(
        self,
        sources: list[str] | None,
        source_options: dict[str, str] | None,
        values: dict[str, Any],
    ) -> str | None:
        # The caller holds the workspace and library locks in that order.
        # A failed write rolls back selected sources as well as preferences.
        prior = self.libraries.selected.copy()
        try:
            with self.preferences.transaction():
                if sources is not None or source_options is not None:
                    answer = self.libraries.set_sources(
                        sources if sources is not None else prior, source_options
                    )
                    if "error" in answer:
                        raise PolicyError(str(answer["error"]))
                self.preferences.update(values)
        except PolicyError as error:
            self.libraries.selected = prior
            return error.code
        except OSError:
            self.libraries.selected = prior
            return "preferences_write_failed"
        return None

    def configure(
        self,
        *,
        sources: list[str] | None = None,
        source_options: dict[str, str] | None = None,
        sort: str | None = None,
        language: str | None = None,
        normalization: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with ExitStack() as guards:
            with self._lock:
                error = self._configuration_error(
                    sources,
                    normalizing=normalization is not None,
                    language=language,
                    sort=sort,
                )
                if error:
                    return {"error": error}
                values: dict[str, Any] = {}
                if language is not None:
                    values["language"] = language
                if sort is not None:
                    values["result_sort"] = sort
                if normalization is not None:
                    values["normalization"] = normalization
                persist = partial(
                    self._save_configuration, sources, source_options, values
                )
                if normalization is None:
                    with self.libraries.lock:
                        error = persist()
                    return {"error": error} if error else self.describe()
                plan = guards.enter_context(self.libraries.normalization_change())
                if plan is None:
                    return {"error": "local_busy"}

            try:
                rebuilt = plan.rebuild(options_from_mapping(normalization))
            except (NormalizationError, InputError):
                return {"error": "bad_normalization"}

            # The rebuild runs without the workspace lock. An operation may
            # have started or a source may have been disabled in the meantime.
            with self._lock:
                error = self._configuration_error(sources, normalizing=True)
                if error:
                    return {"error": error}
                with self.libraries.lock:
                    error = self.libraries.publish_normalization(plan, rebuilt, persist)
                    if error:
                        return {"error": error}
                    self.registry.settings = rebuilt.current.settings
                self._changed()
        return self.describe()

    def _check_destination(self, folder: str, *, write: bool = True) -> Path:
        if not folder:
            raise PolicyError("release_no_folder")
        path = Path(folder).expanduser()
        resolved = self.policy.check(path, write=write)
        # Check the lexical folder too so a junction inside a granted root
        # cannot hide behind policy resolution.
        if is_directory_link(path):
            raise PolicyError("external_history_conflict")
        return resolved

    def _destination(self, *, write: bool = True) -> Path:
        with self.libraries.lock:
            folder = self.libraries.folder
        return self._check_destination(folder, write=write)

    def _protected_inputs(self, outputs: Sequence[Path] = ()) -> list[Path]:
        """Paths an export must not write, including any of ``outputs`` that a
        folder scan would read as a library input inside a configured library
        folder, whether or not it exists yet.

        Loaded texts alone are not enough: a slot restored from saved state is
        not read until it is searched, a folder that failed to load has no
        texts, skipped files and files added after a load are not in
        ``Library.texts``, yet the next load reads every one of them. A new
        ``.txt``, ``.md`` or ``.texts.jsonl`` output there would be read the same
        way on the next load and mix exported results into the corpus.
        """
        with self.libraries.lock:
            paths = [
                text.local.path
                for library in self.libraries.loaded.values()
                for text in library.texts
            ]
            folders = [Path(path) for path in self.libraries.paths.values() if path]
        for path in self._input_paths:
            (folders if path.is_dir() else paths).append(path)
        roots = []
        for folder in folders:
            try:
                roots.append(folder.resolve())
            except (OSError, RuntimeError):
                continue
        paths.extend(
            output
            for output in outputs
            if is_library_input(output.name)
            and any(is_within(root, output) for root in roots)
        )
        paths.extend(self._protected_paths)
        if self._state_path is not None:
            paths.append(self._state_path)
        registry = getattr(self, "registry", None)
        itkc_log = getattr(registry, "_itkc_log", None)
        if itkc_log is not None:
            paths.append(Path(itkc_log))
        return paths

    def _changed(self) -> None:
        self._epoch += 1
        self._external_history_cache = None
        if self._search_service is not None:
            self._search_service.cancel_active()
        if self._itkc is not None:
            self._itkc.cancel()

    def _schedule_clear_worker(self) -> None:
        """Clear whichever ITKC session has an explicit pending clear."""
        with self._clear_worker_lock:
            worker = self._clear_worker
            if worker is not None and worker.is_alive():
                return
            worker = threading.Thread(
                target=self._clear_when_free,
                name="cpe-mcp-itkc-clear",
                daemon=True,
            )
            self._clear_worker = worker
            worker.start()

    def _clear_when_free(self) -> None:
        try:
            while not self._closed.is_set():
                if not self._lock.acquire(timeout=0.1):
                    continue
                try:
                    with self._clear_worker_lock:
                        pending = self._clear_itkc_requested
                        session = self._itkc
                        if session is not None and session.id == pending:
                            session.cancel()
                            self._itkc = None
                            self._itkc_bytes = 0
                            self._itkc_generation += 1
                            self._clear_itkc_requested = ""
                            cleared = True
                        else:
                            cleared = False
                    if cleared:
                        return
                    if pending and (session is None or session.id != pending):
                        # A superseded clear must not clear a replacement
                        # session without a new explicit pending request.
                        with self._clear_worker_lock:
                            if self._clear_itkc_requested == pending:
                                self._clear_itkc_requested = ""
                        return
                    return
                finally:
                    self._lock.release()
        finally:
            with self._clear_worker_lock:
                if self._clear_worker is threading.current_thread():
                    self._clear_worker = None
                pending = self._clear_itkc_requested
                session = self._itkc
            if (
                not self._closed.is_set()
                and pending
                and session is not None
                and session.id == pending
            ):
                self._schedule_clear_worker()

    def _on_release_done(
        self, answer: dict[str, Any], *, sync_on_cancel: bool = False
    ) -> None:
        if isinstance(answer, dict) and (
            "error" not in answer
            or (sync_on_cancel and answer.get("error") == "release_cancelled")
        ):
            with self._lock:
                self._changed()

    def _release_busy(self) -> bool:
        return self.api._release_jobs.busy()

    def _any_release_active(self) -> bool:
        with self._release_jobs_lock:
            return self._sync_release_active or self._release_busy()

    def _start_release_job(
        self, run: Any, *, sync_on_cancel: bool = False
    ) -> dict[str, Any]:
        with self._release_jobs_lock:
            if self._closed.is_set():
                return {"error": "release_cancelled"}
            if self._sync_release_active:
                return {"error": "release_busy"}
            answer = self.api._release_jobs.start(
                run,
                on_done=lambda ans: self._on_release_done(
                    ans, sync_on_cancel=sync_on_cancel
                ),
            )
            job_id = answer.get("job")
            if isinstance(job_id, str) and job_id:
                self._release_job_ids.append(job_id)
            return answer

    def _begin_sync_release(self) -> bool:
        with self._release_jobs_lock:
            if self._sync_release_active or self._release_busy():
                return False
            self._sync_release_active = True
            return True

    def _end_sync_release(self) -> None:
        with self._release_jobs_lock:
            self._sync_release_active = False

    def _is_release_job(self, job_id: str) -> bool:
        if not job_id:
            return False
        if job_id.startswith("rel_"):
            return True
        with self._release_jobs_lock:
            return job_id in self._release_job_ids

    def import_local(
        self, path: str, *, batch: bool = False, background: bool = False
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed.is_set():
                return {"error": "release_cancelled"}
            try:
                target = self.policy.check(path)
                dest = self._destination()
            except PolicyError as error:
                return {"error": error.code}
            if background:
                # A job could only fail later with the same answer.
                if refused := self.libraries.destination_error(str(dest)):
                    return refused
                run = (
                    (
                        lambda control: self.api._import_release_directory(
                            str(target), str(dest), control=control
                        )
                    )
                    if batch
                    else (
                        lambda control: self.api._import_release_file(
                            str(target), str(dest), control=control
                        )
                    )
                )
                return self._start_release_job(run, sync_on_cancel=batch)
            if not self._begin_sync_release():
                return {"error": "release_busy"}
        try:
            answer = (
                self.api.import_release_directory(str(target), str(dest))
                if batch
                else self.api.import_release_file(str(target), str(dest))
            )
        finally:
            self._end_sync_release()
        if "error" not in answer or (
            batch and answer.get("error") == "release_cancelled"
        ):
            with self._lock:
                self._changed()
        return answer

    def import_remote(
        self, provider: str, identifier: str, *, background: bool = False
    ) -> dict[str, Any]:
        if provider not in {"portal", "ctp"}:
            return {"error": "bad_request"}
        if provider not in self._enabled_imports:
            return {"error": "import_disabled"}
        if provider == "ctp" and background:
            return {"error": "bad_request"}
        with self._lock:
            if self._closed.is_set():
                return {"error": "release_cancelled"}
            try:
                dest = self._destination()
            except PolicyError as error:
                return {"error": error.code}
            if provider == "portal" and background:
                if refused := self.libraries.destination_error(str(dest)):
                    return refused
                return self._start_release_job(
                    lambda control: self.api._import_dataset(
                        identifier, str(dest), control=control
                    )
                )
            if not self._begin_sync_release():
                return {"error": "release_busy"}
        try:
            answer = (
                self.api.import_dataset(identifier, str(dest))
                if provider == "portal"
                else self.api.import_ctp(identifier, str(dest), reset_cap=False)
            )
        finally:
            self._end_sync_release()
        if "error" not in answer:
            with self._lock:
                self._changed()
        return answer

    def preview_import(
        self, provider: str, address: str, revision: str = ""
    ) -> dict[str, Any]:
        if provider not in PREVIEW_PROVIDERS:
            return {"error": "bad_request"}
        if provider not in self._enabled_imports:
            return {"error": "import_disabled"}
        if provider in OFFLINE_PROVIDERS:
            try:
                address = str(self.policy.check_library(address))
            except PolicyError as error:
                return {"error": error.code}
        if self._closed.is_set():
            return {"error": "external_cancelled"}
        return self.api.start_external_preview(provider, address, revision)

    def _history_view(self) -> dict[str, Any]:
        """Capture an immutable-by-convention view for projection after unlocking."""
        with self._lock:
            with self.libraries.lock:
                folder = self.libraries.folder
            history_fn = self.api.external_history
        if folder:
            try:
                resolved = self._check_destination(folder, write=False)
            except PolicyError as error:
                return {"error": error.code}
            signature = _external_history_signature(resolved)
            if signature is not None:
                with self._lock:
                    cached = self._external_history_cache
                    if cached is not None and cached[0] == (
                        resolved,
                        signature,
                        history_fn,
                    ):
                        return cached[1]
            # Pass the verified folder explicitly when calling Api.external_history
            # so an A -> B -> A active-folder switch during unlocked I/O can never
            # read B's history or poison A's cache entry.
            explicit_folder = (
                getattr(history_fn, "__func__", None) is Api.external_history
            )
            answer = history_fn(resolved) if explicit_folder else history_fn()
            if (
                signature is not None
                and isinstance(answer, dict)
                and "error" not in answer
                and not any(
                    isinstance(book, dict) and "error" in book
                    for book in answer.get("books", ())
                )
            ):
                post_signature = _external_history_signature(resolved)
                if post_signature == signature:
                    detached = copy.deepcopy(answer)
                    with self._lock:
                        if explicit_folder:
                            self._external_history_cache = (
                                (resolved, signature, history_fn),
                                detached,
                            )
                        else:
                            with self.libraries.lock:
                                current_folder = self.libraries.folder
                            if current_folder == folder:
                                self._external_history_cache = (
                                    (resolved, signature, history_fn),
                                    detached,
                                )
        else:
            answer = history_fn()
        return answer

    def import_action(
        self,
        action: str,
        *,
        token: str = "",
        unit_id: str = "",
        job_id: str = "",
        kind: str = "auto",
        selected: list[str] | None = None,
        edition: str = "",
        researcher_confirmed: bool = False,
        history_window: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        if kind not in {"auto", "external", "release"}:
            return {"error": "bad_request"}
        use_release = kind == "release" or (
            kind == "auto" and self._is_release_job(job_id)
        )
        if action == "progress":
            if use_release:
                return self.api.release_progress(job_id)
            answer = self.api.external_progress(job_id)
            return (
                self.disclosure.import_metadata(answer) if self.disclosure else answer
            )
        if action == "cancel":
            if use_release:
                return {"cancelled": self.api.cancel_release_import(job_id)}
            return {"cancelled": self.api.cancel_external(job_id)}
        if action == "unit":
            with self.api._external_lock:
                pending = self.api._external_pending
                if pending is None or not token or token != self.api._external_token:
                    return {"error": "external_stale"}
                scope = "import:" + pending.provider if pending is not None else ""
                if self.disclosure is not None and not self.disclosure.allows(scope):
                    return {
                        "error": "source_text_disabled",
                        "disclosure": self.disclosure.describe(scope),
                    }
                unit = next(
                    (unit for unit in pending.units if unit.id == unit_id), None
                )
                if unit is None:
                    return {"error": "external_selection"}
                # The pending provider and unit must be checked under one lock;
                # Api.external_unit acquires this non-reentrant lock itself.
                answer = {"text": unit.text, "source": unit.source}
                if self.disclosure is not None:
                    answer["disclosure"] = self.disclosure.describe(scope)
                return answer
        if action == "discard":
            return {"discarded": self.api.discard_external(token)}
        if action == "history":
            answer = self._history_view()
            if (
                history_window is not None
                and isinstance(answer.get("books"), list)
                and "error" not in answer
            ):
                from cpe.mcp.tools import page

                return page(
                    answer,
                    *history_window,
                    project=self.disclosure.import_metadata
                    if self.disclosure
                    else None,
                )
            return (
                self.disclosure.import_metadata(answer)
                if self.disclosure
                else copy.deepcopy(answer)
            )
        if action == "report":
            with self.libraries.operation():
                try:
                    self._destination()
                except PolicyError as error:
                    return {"error": error.code}
                return self.api.save_external_report(token)
        if action == "commit":
            with self.libraries.operation():
                try:
                    self._destination()
                except PolicyError as error:
                    return {"error": error.code}
                answer = self.api.import_external(
                    token, selected or [], edition, researcher_confirmed is True
                )
            if "error" not in answer:
                with self._lock:
                    self._changed()
            return answer
        return {"error": "bad_request"}

    def import_catalog(
        self, provider: str, page: int = 1, resource_id: str = ""
    ) -> dict[str, Any]:
        if provider == "portal":
            return {"datasets": self.api.datasets()}
        if provider == "rise":
            if provider not in self._enabled_imports:
                return {"error": "import_disabled"}
            return (
                self.api.rise_sections(resource_id)
                if resource_id
                else self.api.rise_books(page)
            )
        return {"error": "bad_request"}

    def run_export(
        self,
        mode: str,
        inputs: list[str],
        output_prefix: str,
        *,
        first: str = "",
        second: str = "",
        query: str = "",
        pattern_file: str = "",
        expression: str = "",
        a_min: int = 1,
        a_max: int = 20,
        b_min: int = 1,
        b_max: int = 20,
        scope: str = "sentence",
        run_id: str = "mcp",
        force: bool = False,
    ) -> dict[str, Any]:
        from cpe.export.safe import check_input_collisions
        from cpe.itkc.query import QueryError
        from cpe.itkc.regex_worker import WorkerStartError
        from cpe.local.search import search_files
        from cpe.match.dsl import DslError
        from cpe.match.pair import pair_spec
        from cpe.match.pattern_file import PatternFileError, from_mapping
        from cpe.match.run import match_files, match_specs, outputs_for

        written: tuple[Path, ...] = ()
        try:
            paths = [self.policy.check_library(path) for path in inputs]
            if not paths:
                return {"error": "inputs_required"}
            if not all(path.is_file() for path in paths):
                return {"error": "inputs_not_files"}
            prefix = self.policy.check(output_prefix, write=True)
            outputs: Outputs | SearchOutputs
            outputs = outputs_for(prefix)
            written = (outputs.csv, outputs.jsonl, outputs.run)
            for path in written:
                self.policy.check(path, write=True)
            with self._lock:
                settings = self.settings
            check_input_collisions(written, self._protected_inputs(written))
            if scope not in {"sentence", "clause"}:
                return {"error": "bad_request"}
            if mode == "words":
                records, outputs = search_files(
                    query, paths, prefix, run_id, settings, scope, force=force
                )
                count = len(records)
            elif mode == "dsl" and pattern_file:
                source = self.policy.check(pattern_file)
                if not source.is_file():
                    return {"error": "pattern_read_failed"}
                results, outputs = match_files(
                    source, paths, prefix, run_id, settings, force=force
                )
                count = len(results)
            else:
                if mode == "pair":
                    spec = pair_spec(
                        first, second, (a_min, a_max), (b_min, b_max), scope
                    )
                elif mode == "dsl" and expression:
                    spec = from_mapping(
                        {"id": "mcp-pattern", "expr": expression}, "MCP expression"
                    )
                else:
                    return {"error": "bad_request"}
                results, outputs = match_specs(
                    [spec],
                    Path("mcp-pattern"),
                    spec.pattern.canonical().encode("utf-8"),
                    paths,
                    prefix,
                    run_id,
                    settings,
                    force=force,
                )
                count = len(results)
        except PolicyError as error:
            return {"error": error.code}
        except (
            InputError,
            NormalizationError,
            QueryError,
            DslError,
            PatternFileError,
        ):
            return {"error": "bad_query_or_input"}
        except WorkerStartError:
            return {"error": "source_internal"}
        except OSError as error:
            return {"error": _export_error(error, written, force=force)}
        files = [
            {
                "path": str(path),
                "bytes": path.stat().st_size,
                "sha256": _file_sha256(path),
            }
            for path in (outputs.csv, outputs.jsonl, outputs.run)
        ]
        return {"count": count, "files": files, "mode": mode}

    def export_snapshot(
        self, service: Any, search_id: str, output_prefix: str, *, force: bool = False
    ) -> dict[str, Any]:
        from cpe.export.snapshot import write
        from cpe.match.run import outputs_for

        written: tuple[Path, ...] = ()
        try:
            prefix = self.policy.check(output_prefix, write=True)
            outputs = outputs_for(prefix)
            written = (outputs.csv, outputs.jsonl, outputs.run)
            for path in written:
                self.policy.check(path, write=True)
            view = getattr(service, "snapshot_view", None)
            snapshot: dict[str, Any]
            if callable(view):
                try:
                    snapshot = view(search_id, defer_records=True, lazy_rows=True)
                except TypeError:
                    snapshot = view(search_id, defer_records=True)
            else:
                snapshot = service.snapshot(search_id)
            if "error" in snapshot:
                return snapshot
            if self.disclosure is not None:
                # Filter before rendering any records. Projection and export
                # both leave retained rows and their nested values untouched.
                snapshot = self.disclosure.search(snapshot, owned_rows=True)
            protected = self._protected_inputs(written)
            pattern_file = snapshot["query"].get("pattern_file")
            if pattern_file:
                protected.append(Path(pattern_file))
            return write(
                snapshot, prefix, profile="mcp", force=force, protected=protected
            )
        except PolicyError as error:
            return {"error": error.code}
        except OSError as error:
            return {"error": _export_error(error, written, force=force)}

    def read_local_context(
        self,
        service: SearchService,
        search_id: str,
        row_id: str,
        before_chars: int = DEFAULT_LOCAL_CONTEXT_RADIUS,
        after_chars: int = DEFAULT_LOCAL_CONTEXT_RADIUS,
    ) -> dict[str, Any]:
        """Read more of the local text around one result, as the desktop does."""
        selected = service.select_row(search_id, row_id)
        if "error" in selected:
            return selected
        source_id = selected["source_id"]
        if source_id not in LOCAL_SOURCES:
            return {"error": "local_context_unsupported"}
        if self.disclosure is not None and not self.disclosure.allows(source_id):
            return {
                "error": "source_text_disabled",
                "disclosure": self.disclosure.describe(source_id),
            }
        span = matched_span(selected["record"])
        if span is None or selected["text_sha256"] is None:
            return {"error": "local_context_unavailable"}
        slot = self.library_slot(source_id)
        if slot.library is None:
            return {"error": slot.error or "local_unconfigured"}
        answer = excerpt(
            slot.library,
            source_id,
            span,
            selected["text_sha256"],
            before_chars,
            after_chars,
        )
        if "error" not in answer and self.disclosure is not None:
            answer["disclosure"] = self.disclosure.describe(source_id)
        return answer

    def search_dsl(
        self,
        *,
        service: SearchService,
        source_id: str = "local",
        expression: str = "",
        pattern_file: str = "",
        sort: str = "source",
        page_size: int = DEFAULT_PAGE_SIZE,
        checkpoint: Any = None,
    ) -> dict[str, Any]:
        from cpe.export.run_file import normalization_section
        from cpe.mcp.patterns import search

        if source_id not in LOCAL_SOURCES or bool(expression) == bool(pattern_file):
            return {"error": "bad_request"}
        if sort not in SORTS:
            return {"error": "bad_sort"}
        if not valid_page_size(page_size):
            return {"error": "bad_page_size"}
        check = checkpoint or (lambda: None)
        operation = service.begin_operation(check, source_id, "dsl")
        if operation is None:
            return {"error": "search_busy"}
        check = operation.check
        try:
            check()
            slot = self.library_slot(source_id)
            library = slot.library
            if library is None:
                return {"error": slot.error or "local_unconfigured"}
            norm = normalization_section(library.settings.normalization)
            pattern_path = self.policy.check(pattern_file) if pattern_file else None
            content: bytes | None = None
            if pattern_path is not None:
                try:
                    if not pattern_path.is_file():
                        return {"error": "pattern_read_failed"}
                    if pattern_path.stat().st_size > MAX_PATTERN_FILE_BYTES:
                        return {"error": "pattern_file_large"}
                    with pattern_path.open("rb") as handle:
                        content = handle.read(MAX_PATTERN_FILE_BYTES + 1)
                except OSError:
                    return {"error": "pattern_read_failed"}
                if len(content) > MAX_PATTERN_FILE_BYTES:
                    return {"error": "pattern_file_large"}
            matcher_scope = service.withheld_matcher_scope(source_id, "dsl")
            include_records = not matcher_scope
            answer = search(
                library,
                expression=expression,
                pattern_content=content,
                checkpoint=check,
                include_records=include_records,
                defer_records=include_records,
                references_only=bool(matcher_scope),
            )
            if "error" in answer:
                return answer
            answer["source"] = {
                "name": source_id,
                "text_count": len(library.texts),
                "skipped_count": len(library.skipped),
            }
            query = {
                "source_id": source_id,
                "normalization": norm,
                "expression": expression,
                "pattern_file": pattern_file,
                "pattern_sha256": hashlib.sha256(content).hexdigest()
                if content
                else None,
                "sort": sort,
            }
            check()
            return service.publish_results(
                operation,
                source_id,
                query,
                page_size,
                answer,
                owned_rows=True,
                library=library,
            )
        except PolicyError as error:
            return {"error": error.code}
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            log_failure("search_dsl")
            return {"error": "source_internal"}
        finally:
            service.finish_operation(operation)

    def itkc_search(
        self,
        action: str,
        *,
        request: dict[str, Any] | None = None,
        job_id: str = "",
        revision: int = 0,
        group: str = "likely",
        start: int = 0,
        sort: str = "source",
        page_size: int = DEFAULT_PAGE_SIZE,
        checkpoint: Any = None,
        service: SearchService | None = None,
        sort_received: bool = False,
    ) -> dict[str, Any]:
        from cpe.gui import online

        if not self.registry.enabled("itkc"):
            return {"error": "source_disabled"}
        policy = self.disclosure
        include_records = policy is None or policy.allows("itkc")
        if action == "clear":
            session = self._itkc
            if session is None or session.id != job_id:
                return {"error": "bad_request"}
            session.cancel()
            with self._clear_worker_lock:
                self._clear_itkc_requested = session.id
            if not self._lock.acquire(blocking=False):
                self._schedule_clear_worker()
                return {"id": job_id, "state": "cancelling", "clear_pending": True}
            try:
                with self._clear_worker_lock:
                    if self._itkc is session:
                        self._itkc = None
                        self._itkc_bytes = 0
                        self._itkc_generation += 1
                    self._clear_itkc_requested = ""
                return {"id": job_id, "state": "cleared", "cleared": True}
            finally:
                self._lock.release()
        if action in {"cancel", "status", "page"}:
            session = self._itkc
            if session is None or session.id != job_id:
                return {"error": "bad_request"}
            if action == "cancel":
                session.cancel()
            if action in {"cancel", "status"}:
                return session.metadata()
            if not valid_page_size(page_size):
                return {"error": "bad_page_size"}
            if sort not in SORTS or not isinstance(sort_received, bool):
                return {"error": "bad_request"}
            # The staged collections are bounded first pages, so the GUI keeps
            # them in provider order unless the researcher opts in to sorting
            # the collected rows. Inspect revision metadata first so only the
            # chosen order and bounded page_size slice are copied once.
            meta = session.revision_metadata(revision)
            if "counts" not in meta:
                return meta
            scope = sort_scope(
                sort,
                local=False,
                received=sum(meta["counts"].values()),
                coverage=meta,
                received_opt_in=sort_received,
            )
            answer = session.page(
                revision,
                group,
                start,
                scope["applied"],
                include_records=include_records,
                limit=page_size,
            )
            if "rows" in answer:
                answer["sort_scope"], sort_warning = present_sort_scope(scope)
                answer["warnings"] = with_sort_warning(
                    answer.get("warnings", []), sort_warning
                )
            if "rows" in answer:
                from cpe.mcp.evidence import annotate_row

                rows = staged_rows(answer["rows"], in_place=True)
                if include_records:
                    rows = [annotate_row(row, group) for row in rows]
                if policy is not None:
                    answer["disclosure"] = policy.describe("itkc")
                answer["rows"] = rows
                answer["next_start"] = (
                    start + len(rows)
                    if start + len(rows) < answer["counts"][group]
                    else None
                )
                limit = (
                    min(service.response_byte_budget, RESPONSE_LIMIT)
                    if service is not None
                    else RESPONSE_LIMIT
                )
                if wire_size(answer) > limit:
                    return response_limit_error(
                        {"id": job_id},
                        revision=revision,
                        try_smaller_page=True,
                    )
            return answer
        if action not in {"start", "advance"}:
            return {"error": "bad_request"}
        if not self._itkc_operation_lock.acquire(blocking=False):
            return {"error": "search_busy"}
        if not self._lock.acquire(blocking=False):
            self._itkc_operation_lock.release()
            return {"error": "search_busy"}

        def analyze(
            request: dict[str, Any],
            client: Any,
            settings: Settings,
            *,
            checkpoint: Any = None,
            collections: Sequence[str] = (),
        ) -> dict[str, Any]:
            def check() -> None:
                if checkpoint is not None:
                    checkpoint()
                if outer_checkpoint is not None:
                    outer_checkpoint()

            answer = online.search_itkc(
                request,
                client,
                settings,
                checkpoint=check,
                include_records=include_records,
                collections=collections,
            )
            if policy is not None and not include_records:
                scope = (
                    "literal_occurrence"
                    if request.get("mode") == "words"
                    else "structural_candidate"
                )
                for group_name in ("likely", "less"):
                    if group_name in answer:
                        answer[group_name] = [
                            policy.search_row(
                                row, "itkc", group_name, matcher_scope=scope
                            )
                            for row in answer[group_name]
                        ]
            return answer

        outer_checkpoint = checkpoint
        session = None
        prior_session: ItkcSearchSession | None = None
        prior_bytes = self._itkc_bytes
        prior_generation = self._itkc_generation
        prior_revision: int | None = None
        try:
            if checkpoint is not None:
                checkpoint()
            if action == "start":
                query = copy.deepcopy(request or {})
                _, error = online.itkc_plan(query)
                if error is not None:
                    return {"error": error}
                settings_data = self.settings.to_mapping()
                limit = (
                    service.max_retained_bytes
                    if service is not None
                    else DEFAULT_RETENTION_BYTES
                )
                pre_bytes = (
                    json_size({"request": query, "settings": settings_data}) + 512
                )
                if pre_bytes > limit:
                    return {
                        "error": "storage_limit",
                        "bytes": pre_bytes,
                        "limit": limit,
                        "hint": (
                            "Staged ITKC search state exceeded the "
                            f"{format_limit(limit)} memory limit "
                            "(large request or settings payload). "
                            "Shorten the query or clear the staged session via "
                            'itkc_search(action="clear").'
                        ),
                    }
                try:
                    client = self.registry.client("itkc")
                except ValueError as error:
                    return {"error": str(error)}
                prior_session = self._itkc
                prior_bytes = self._itkc_bytes
                prior_generation = self._itkc_generation
                self._itkc_generation += 1
                generation, epoch = self._itkc_generation, self._epoch

                prior_revision = None
                session = ItkcSearchSession(
                    "itkc_" + secrets.token_urlsafe(18),
                    query,
                    self.settings,
                    client,
                    generation,
                    lambda value: (
                        value == self._itkc_generation and epoch == self._epoch
                    ),
                    analyzer=analyze,
                    sizer=json_size,
                )
                self._itkc = session
            else:
                if self._itkc is None or self._itkc.id != job_id:
                    return {"error": "bad_request"}
                # The analyzer uses this action's cancellation checkpoint,
                # rather than the completed start request's event.
                prior_session = None
                prior_bytes = 0
                prior_generation = self._itkc_generation
                session = self._itkc
                with session._snapshot_lock:
                    prior_revision = session.revision

                session._analyzer = analyze

            # The ITKC guard owns start/advance until reconciliation. Other
            # workspace actions remain usable during provider I/O and matching.
            self._lock.release()
            try:
                answer = (
                    session.start()
                    if action == "start"
                    else session.advance(session.generation)
                )
            finally:
                self._lock.acquire()
            if self._itkc is not session:
                if prior_session is not None:
                    prior_session.cancel()
                return {"id": session.id, "state": "cleared", "cleared": True}
            with self._clear_worker_lock:
                clear_requested = self._clear_itkc_requested == self._itkc.id
                if clear_requested:
                    self._clear_itkc_requested = ""
            if clear_requested:
                id_ = self._itkc.id
                if prior_session is not None:
                    prior_session.cancel()
                self._itkc = None
                self._itkc_bytes = 0
                self._itkc_generation += 1
                return {"id": id_, "state": "cleared", "cleared": True}
            with self._itkc._snapshot_lock:
                # Read only scalar metadata and the immutable Snapshot reference
                # under _snapshot_lock; cumulative array bytes were already
                # measured per batch outside both locks in _step_locked.
                session_error = self._itkc._error
                older_revisions = max(len(self._itkc._snapshots) - 1, 0)
                latest_snap = self._itkc._snapshots.get(self._itkc.revision)
            settings_data = self._itkc._settings.to_mapping()
            snap_bytes = 0
            if latest_snap is not None:
                snap_shell = {
                    "revision": latest_snap.revision,
                    "completed": latest_snap.completed,
                    "likely": [],
                    "less": [],
                    "source": [],
                    "state": latest_snap.state,
                    "coverage": latest_snap.coverage,
                }
                snap_bytes = (
                    json_size(snap_shell)
                    + latest_snap.likely_bytes
                    + latest_snap.less_bytes
                    + latest_snap.source_bytes
                )
            retained = (
                json_size(
                    {
                        "request": self._itkc._request,
                        "settings": settings_data,
                        "id": self._itkc.id,
                        "generation": self._itkc.generation,
                        "error": session_error,
                        "older_revisions": older_revisions,
                    }
                )
                + 512
                + snap_bytes
            )
            limit = (
                service.max_retained_bytes
                if service is not None
                else DEFAULT_RETENTION_BYTES
            )
            if retained > limit:
                self._rollback_itkc_locked(
                    session,
                    prior_session,
                    prior_bytes,
                    prior_generation,
                    prior_revision,
                )
                return {
                    "error": "storage_limit",
                    "bytes": retained,
                    "limit": limit,
                    "hint": (
                        f"Staged ITKC search rows exceeded the {format_limit(limit)} "
                        "memory limit (usually a broad short query). Narrow the "
                        "query, clear the staged session via "
                        'itkc_search(action="clear"), '
                        "or inspect saved local releases."
                    ),
                }
            if prior_session is not None:
                prior_session.cancel()
            self._itkc_bytes = retained
            if service is not None:
                service.reserve_external(retained)
            return answer
        except InterruptedError:
            return {"error": "search_cancelled"}
        except Exception:
            log_failure("check")
            self._rollback_itkc_locked(
                session,
                prior_session,
                prior_bytes,
                prior_generation,
                prior_revision,
            )
            return {"error": "source_internal"}
        finally:
            self._lock.release()
            self._itkc_operation_lock.release()

    def _rollback_itkc_locked(
        self,
        session: ItkcSearchSession | None,
        prior_session: ItkcSearchSession | None,
        prior_bytes: int,
        prior_generation: int,
        prior_revision: int | None,
    ) -> None:
        if session is None:
            return
        if prior_revision is not None:
            if self._itkc is session:
                session.rollback_to(prior_revision)
            return
        session.cancel()
        if self._itkc is session:
            if prior_session is not None and not self._closed.is_set():
                self._itkc = prior_session
                self._itkc_bytes = prior_bytes
                self._itkc_generation = prior_generation
            else:
                if prior_session is not None:
                    prior_session.cancel()
                self._itkc = None
                self._itkc_bytes = 0
        elif prior_session is not None:
            prior_session.cancel()

    def close(self) -> None:
        with self._lock:
            self._closed.set()
            worker = self._clear_worker
            itkc = self._itkc
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1)
        if itkc is not None:
            itkc.cancel()
        self.api.close()
