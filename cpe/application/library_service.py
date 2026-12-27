"""Local folders, source selection and immutable library snapshots for both clients."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from cpe.gui.online import SOURCE_OPTION_KEYS, SOURCE_OPTION_MAX_LENGTH
from cpe.gui.preferences import Preferences
from cpe.gui.service import (
    STAT_MISSES_RESTORED_MTIME,
    Library,
    incremental_previous,
)
from cpe.kyudb.search import COLLECTIONS as KYUDB_COLLECTIONS
from cpe.local.txt import InputError
from cpe.match.engine import Settings
from cpe.normalize.options import NormalizationError, Options
from cpe.ryuoki.search import COLLECTIONS as RYUOKI_COLLECTIONS
from cpe.sinicacorp.search import COLLECTIONS as SINICACORP_COLLECTIONS
from cpe.sinoryukyu.search import COLLECTIONS as SINORYUKYU_COLLECTIONS
from cpe.sources import LOCAL_SOURCE_IDS as LOCAL_SOURCES
from cpe.sources import is_online_source as online_source


def _saved_source_option(key: str, value: object) -> str | None:
    """An empty string clears a saved filter. None marks an invalid value."""
    if not isinstance(value, str) or len(value) > SOURCE_OPTION_MAX_LENGTH:
        return None
    if key == "kyudb_collection" and value and value not in KYUDB_COLLECTIONS:
        return None
    if key == "sinoryukyu_collection" and value and value not in SINORYUKYU_COLLECTIONS:
        return None
    if key == "ryuoki_collection" and value and value not in RYUOKI_COLLECTIONS:
        return None
    if key == "sinicacorp_collection" and value and value not in SINICACORP_COLLECTIONS:
        return None
    return value


@dataclass(frozen=True)
class LibrarySlot:
    """One read of a slot. A failed slot can retain data only for recovery."""

    path: str = ""
    revision: int = 0
    library: Library | None = None
    error: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.path) or self.library is not None

    def failed(self, error: str) -> LibrarySlot:
        return replace(self, library=None, error=error)


@dataclass(frozen=True)
class NormalizedLibraries:
    current: Library
    loaded: dict[str, Library]


@dataclass(frozen=True)
class NormalizationPlan:
    """The exact input revisions captured before a potentially slow rebuild."""

    active: str
    current: Library
    slots: dict[str, LibrarySlot]

    def matches(self, options: Options) -> bool:
        return self.current.settings.normalization == options and all(
            slot.library.settings.normalization == options
            for slot in self.slots.values()
            if slot.library is not None
        )

    def rebuild(self, options: Options) -> NormalizedLibraries:
        settings = replace(self.current.settings, normalization=options)
        loaded = {
            code: slot.library.renormalize(settings)
            for code, slot in self.slots.items()
            if slot.library is not None
        }
        current = loaded.get(self.active)
        if current is None:
            current = self.current.renormalize(settings)
        return NormalizedLibraries(current, loaded)


def is_path_input(value: object) -> bool:
    """Reject malformed bridge paths before platform-specific filesystem calls."""
    return isinstance(value, str) and bool(value) and "\x00" not in value


def same_folder(first: Path, second: Path) -> bool:
    try:
        if first.resolve() == second.resolve():
            return True
        return first.samefile(second)
    except (OSError, RuntimeError, ValueError):
        return False


def load_folder(
    path: str,
    settings: Settings,
    *,
    previous: Library | None = None,
    verify_contents: bool = False,
) -> Library:
    """One folder as a library; a root that cannot be listed is a failed read.

    Library.load records an unlistable subfolder in `skipped` and keeps going,
    which suits a folder with one unreadable part. When the root itself cannot
    be listed (`skipped` holds "."), nothing was read, and opening, loading and
    rescanning must all report load_failed rather than an empty library.

    Explicit rescans and saved search restores require current content. Where a
    restored mtime can hide edits, verify_contents hashes every cached input.
    """
    if not is_path_input(path):
        raise OSError("invalid folder path")
    strict_verify = verify_contents and STAT_MISSES_RESTORED_MTIME
    with incremental_previous(previous, strict_verify=strict_verify):
        library = Library.load([Path(path)], settings)
    if "." in library.skipped:
        raise OSError(f"{path}: folder cannot be listed")
    return library


class LibraryService:
    """Own the slot lock, loaded revisions and active import destination.

    Disk reads run outside the lock. A read may publish only if the captured
    slot is still current. An import pins its destination with operation().
    """

    def __init__(
        self, library: Library, preferences: Preferences, folder: str = ""
    ) -> None:
        self._preferences = preferences
        self.current = library
        self.folder = folder
        self.lock = threading.RLock()
        self.busy = 0
        self.active = "local"
        self.loaded = {"local": library}
        self.paths = {"local": folder}
        self.errors: dict[str, str] = {}
        self.revisions: dict[str, int] = {}
        self._restore_local_libraries(library, folder)
        saved_sources = self._preferences.load().get("sources")
        self.selected = (
            list(dict.fromkeys(saved_sources))
            if isinstance(saved_sources, list)
            and 0 <= len(saved_sources) <= 4
            and all(
                isinstance(code, str) and (self.configured(code) or online_source(code))
                for code in saved_sources
            )
            else [self.active]
            if self.active
            else []
        )

    def _restore_local_libraries(self, library: Library, folder: str) -> None:
        # Texts or a folder given on the command line are this session's input;
        # remembering the last session's folders must not replace them.
        if library.texts and not folder:
            return
        data = self._preferences.load()
        saved = data.get("local_folders")
        if not isinstance(saved, dict):
            if folder or library.texts:
                return
            saved = {}
        if not saved and not folder and not library.texts:
            # No remembered folder and no command-line texts: the window starts
            # with no configured slot instead of an empty "local" row.
            # Removing the last folder leaves an explicit empty state; do not
            # revive the constructor's empty "local" slot on the next launch.
            self.loaded = {}
            self.paths = {}
            self.errors = {}
            self.active = ""
            self.current = Library([], library.settings)
            self.folder = ""
            return
        paths = {
            code: path
            for code, path in saved.items()
            if code in LOCAL_SOURCES and isinstance(path, str) and path
        }
        active = data.get("active_local")
        active = active if isinstance(active, str) and active in paths else "local"
        if not folder and paths:
            self.loaded = {}
            self.paths = {}
            self.active = active if active in paths else next(iter(paths), "local")
        if folder:
            target = Path(folder)
            active_path = paths.get(active)
            matched = (
                active
                if active_path
                and (active_path == folder or same_folder(Path(active_path), target))
                else next(
                    (
                        code
                        for code, path in paths.items()
                        if path == folder or same_folder(Path(path), target)
                    ),
                    None,
                )
            )
            if matched is not None:
                self.active = matched
                self.loaded = {matched: library}
                self.paths = {matched: folder}
        # Saved paths are checked for existence but not read: each slot loads when
        # it is searched, activated, or chosen for import. Only the active slot is
        # read before the window opens; the fallback path may read further slots
        # when the remembered active folder is unusable.
        for code, path in paths.items():
            # A folder given on the command line keeps its slot; the check is of
            # the path the slot holds, not of the stale saved one it replaced.
            held = self.paths.setdefault(code, path)
            if not is_path_input(held):
                is_directory = False
            else:
                try:
                    is_directory = Path(held).is_dir()
                except (OSError, ValueError):
                    is_directory = False
            if not is_directory:
                self.errors[code] = "load_failed"
        if self.active not in self.loaded:
            for code in (
                self.active,
                *(code for code in LOCAL_SOURCES if code != self.active),
            ):
                if code not in self.paths:
                    continue
                if self.load_slot(code, library.settings) is not None:
                    self.active = code
                    break
        self.current = self.loaded.get(self.active, library)
        self.folder = self.paths.get(self.active, "")
        if self.active in self.errors:
            self.folder = ""

    def configured(self, code: str) -> bool:
        """A slot is configured when it is loaded or has a saved folder."""
        return code in self.loaded or bool(self.paths.get(code))

    def snapshot(self, code: str) -> LibrarySlot:
        with self.lock:
            error = self.errors.get(code, "")
            return LibrarySlot(
                self.paths.get(code, ""),
                self.revisions.get(code, 0),
                None if error else self.loaded.get(code),
                error,
            )

    def _normalization_plan(self) -> NormalizationPlan:
        return NormalizationPlan(
            self.active,
            self.current,
            {code: self.snapshot(code) for code in LOCAL_SOURCES},
        )

    @contextmanager
    def normalization_change(self) -> Iterator[NormalizationPlan | None]:
        """Guard against folder replacement without blocking status reads."""
        with self.lock:
            plan = None if self.busy else self._normalization_plan()
            if plan is not None:
                self.busy += 1
        try:
            yield plan
        finally:
            if plan is not None:
                with self.lock:
                    self.busy -= 1

    def publish_normalization(
        self,
        plan: NormalizationPlan,
        rebuilt: NormalizedLibraries | None,
        persist: Callable[[], str | None],
    ) -> str | None:
        """Save settings and publish the rebuilt libraries under one revision check."""
        with self.lock:
            # An already authorized import can finish during the rebuild, even
            # for a slot that was empty or unreadable when the rebuild started.
            if self._normalization_plan() != plan:
                return "local_busy"
            error = persist()
            if error is not None:
                return error
            if rebuilt is not None:
                for code, library in rebuilt.loaded.items():
                    self.loaded[code] = library
                    self.revisions[code] = plan.slots[code].revision + 1
                self.current = rebuilt.current
            return None

    def load_slot(
        self, code: str, settings: Settings, *, retry: bool = False
    ) -> Library | None:
        """Read one saved slot without holding the lock across its disk work.

        A search or activation can start this while the settings screen asks
        `local_libraries()`; holding the lock for `Library.load` would make the
        screen look frozen. The install is conditional on the folder not having
        been replaced and on no import having started meanwhile.

        `retry` ignores the recorded error and the empty library that a failed
        read left behind while it reads, so an explicit retry can recover a
        folder that became readable again. Both are replaced only by a successful
        install; a failed or stale retry leaves the failed state as it was.
        """
        with self.lock:
            if code in self.errors and not retry:
                return None
            existing = self.loaded.get(code)
            if existing is not None and not (retry and code in self.errors):
                return existing
            path = self.paths.get(code, "")
            if not path or self.busy:
                return None
            # A retry may replace only the failed snapshot it started from. The
            # identity and revision catch a concurrent retry, a reload, or a
            # same-path replacement that installed a newer library while this
            # read was out of the lock.
            failed = existing
            revision = self.revisions.get(code, 0)
        try:
            library = load_folder(path, settings)
        except (InputError, OSError, NormalizationError):
            # A variant table that touches this folder's delimiters fails the read
            # like a bad manifest (cpe.match.engine check_variants); escaping as an
            # exception would leave the slot with no recorded error to retry from.
            with self.lock:
                if (
                    self.paths.get(code) == path
                    and not self.busy
                    and self.loaded.get(code) is failed
                    and self.revisions.get(code, 0) == revision
                    and self.current.settings is settings
                ):
                    if code not in self.loaded:
                        self.loaded[code] = Library([], settings)
                        self._record_unread_slot(code)
            return None
        while True:
            with self.lock:
                if self.busy or self.paths.get(code) != path:
                    return None
                current = self.loaded.get(code)
                if retry:
                    if current is not failed or self.revisions.get(code, 0) != revision:
                        return None
                elif code in self.errors:
                    return None
                elif current is not None:
                    return current
                current_settings = self.current.settings
                if current_settings is settings:
                    self.loaded[code] = library
                    self.errors.pop(code, None)
                    if code == self.active:
                        self.current = library
                        self.folder = path
                    return library
            try:
                library = library.renormalize(current_settings)
            except (InputError, NormalizationError):
                with self.lock:
                    if (
                        self.paths.get(code) == path
                        and not self.busy
                        and self.loaded.get(code) is failed
                        and self.revisions.get(code, 0) == revision
                        and self.current.settings is current_settings
                    ):
                        if code not in self.loaded:
                            self.loaded[code] = Library([], current_settings)
                            self._record_unread_slot(code)
                return None
            settings = current_settings

    def _record_unread_slot(self, code: str) -> None:
        """Mark a slot that holds no library because its folder could not be read.

        ``self.folder`` is where imports and reports are written, so it must not
        name such a folder. A failed refresh of an open library is different: the
        window keeps that library and its folder, and ``destination_error``
        refuses writes there.
        """
        self.errors[code] = "load_failed"
        if code == self.active:
            self.folder = ""

    def reconcile(self, code: str, loaded: Library | None) -> Library | None:
        """Keep a late read aligned with the active settings and its file cache."""
        if loaded is None:
            return None
        with self.lock:
            slot = self.snapshot(code)
            settings = self.current.settings
            if slot.library is not loaded or loaded.settings is settings:
                return slot.library
        try:
            rebuilt = loaded.renormalize(settings)
        except (InputError, NormalizationError):
            with self.lock:
                if self.snapshot(code) == slot and self.current.settings is settings:
                    self.loaded[code] = Library([], settings)
                    self._record_unread_slot(code)
            return None
        with self.lock:
            current = self.snapshot(code)
            if current != slot or self.current.settings is not settings:
                return current.library
            self.loaded[code] = rebuilt
            if code == self.active:
                self.current = rebuilt
            return rebuilt

    def destination_error(self, folder: str) -> dict[str, Any] | None:
        with self.lock:
            if any(
                code in self.errors and same_folder(Path(path), Path(folder))
                for code, path in self.paths.items()
                if path
            ):
                return {"error": "load_failed", "path": folder}
        return None

    @staticmethod
    def folder_preferences(paths: dict[str, str], active: str) -> dict[str, Any]:
        return {
            "local_folders": paths,
            "active_local": active,
            "folder": paths.get(active, ""),
        }

    def _remember_local(
        self, paths: dict[str, str], active: str, sources: list[str] | None = None
    ) -> bool:
        values = self.folder_preferences(paths, active)
        if sources is not None:
            values["sources"] = sources
        try:
            self._preferences.update(values)
        except OSError:
            return False
        return True

    def local_libraries(self) -> dict[str, Any]:
        """Four independent source slots; only the active one is an import target."""
        with self.lock:
            libraries = []
            for code in LOCAL_SOURCES:
                slot = self.snapshot(code)
                path = slot.path
                summary = (
                    slot.library.summary()
                    if slot.library is not None
                    else {"text_count": 0, "skipped": [], "skipped_count": 0}
                )
                libraries.append(
                    {
                        "id": code,
                        "folder": path,
                        "name": Path(path).name,
                        "configured": slot.configured,
                        "loaded": slot.library is not None,
                        "load_error": slot.error,
                        **summary,
                    }
                )
            return {
                "active": self.active,
                "busy": bool(self.busy),
                "selected": self.selected.copy(),
                "libraries": libraries,
            }

    def activate_local(self, source: str) -> dict[str, Any]:
        with self.lock:
            if self.busy:
                return {"error": "local_busy"}
            if source not in LOCAL_SOURCES or not self.configured(source):
                return {"error": "bad_request"}
            if source in self.errors:
                return {"error": "load_failed", "path": self.paths[source]}
            path = self.paths.get(source, "")
            library = self.loaded.get(source)
            settings = self.current.settings
        if library is None:
            library = self.load_slot(source, settings)
            if library is None:
                with self.lock:
                    if source in self.errors:
                        return {
                            "error": "load_failed",
                            "path": self.paths.get(source, ""),
                        }
                    if self.busy:
                        return {"error": "local_busy"}
                    return {"error": "bad_request"}
        with self.lock:
            if self.busy:
                return {"error": "local_busy"}
            if self.paths.get(source, "") != path or source not in self.loaded:
                return {"error": "bad_request"}
            library = self.loaded[source]
            if not self._remember_local(self.paths, source):
                return {"error": "preferences_write_failed"}
            self.active = source
            self.current = library
            self.folder = path
            return self.library()

    def load_local(self, source: str) -> dict[str, Any]:
        """Read one saved slot without making it the active import target.

        This is also the explicit retry: a slot whose earlier read failed is read
        again, so the page's Retry button can recover from a folder that became
        readable. The error stays recorded until a read succeeds, and the active
        target, the selection and the saved preferences are left alone.
        """
        with self.lock:
            if source not in LOCAL_SOURCES or not self.configured(source):
                return {"error": "bad_request"}
            if self.busy:
                return {"error": "local_busy"}
            retry = source in self.errors
            settings = self.current.settings
        library = self.load_slot(source, settings, retry=retry)
        if library is None:
            with self.lock:
                if source in self.errors:
                    return {
                        "error": "load_failed",
                        "path": self.paths.get(source, ""),
                    }
                if self.busy:
                    return {"error": "local_busy"}
                if source in self.loaded:
                    # Another caller loaded or replaced the slot while the retry
                    # read; report that state instead of a stale failure.
                    return self.local_libraries()
            return {"error": "bad_request"}
        return self.local_libraries()

    def reload_local(self, source: str) -> dict[str, Any]:
        """Rescan a saved folder, retaining the current snapshot on failure.

        This replaces only one library. Selection, import target and preferences
        stay unchanged, and disk work never holds the status snapshot lock.
        """
        with self.lock:
            if source not in LOCAL_SOURCES or not self.paths.get(source):
                return {"error": "bad_request"}
            if self.busy:
                return {"error": "local_busy"}
            path = self.paths[source]
            previous = self.loaded.get(source)
            revision = self.revisions.get(source, 0)
            settings = self.current.settings
        try:
            if not is_path_input(path) or not Path(path).is_dir():
                return {"error": "load_failed", "path": path}
            library = load_folder(
                path, settings, previous=previous, verify_contents=True
            )
        except (InputError, OSError, NormalizationError, ValueError):
            return {"error": "load_failed", "path": path}
        with self.lock:
            # A slow rescan must not overwrite a newer open, retry or import,
            # including removal followed by re-adding the same folder path.
            if (
                self.busy
                or self.paths.get(source) != path
                or self.loaded.get(source) is not previous
                or self.revisions.get(source, 0) != revision
                or self.current.settings is not settings
            ):
                return {"error": "local_busy"}
            self.loaded[source] = library
            self.errors.pop(source, None)
            self.revisions[source] = revision + 1
            if source == self.active:
                self.current = library
                self.folder = path
            return self.local_libraries()

    def remove_local(self, source: str) -> dict[str, Any]:
        """Remove one saved slot from search and import without touching its files.

        A fallback slot is read before the switch, so ``self.folder`` never names
        a folder that no read has checked while an import can start.
        """
        while True:
            with self.lock:
                if source not in LOCAL_SOURCES or not self.configured(source):
                    return {"error": "bad_request"}
                if self.busy:
                    return {"error": "local_busy"}
                paths = {
                    code: path for code, path in self.paths.items() if code != source
                }
                active = self.active
                if active == source:
                    active = next(
                        (
                            code
                            for code in LOCAL_SOURCES
                            if code in paths and code not in self.errors
                        ),
                        next((code for code in LOCAL_SOURCES if code in paths), ""),
                    )
                settings = self.current.settings
                if not active or active in self.errors or active in self.loaded:
                    return self._drop_slot(source, paths, active)
            # Either outcome is recorded, and an import that starts meanwhile
            # makes the next turn answer local_busy.
            self.load_slot(active, settings)

    def _drop_slot(
        self, source: str, paths: dict[str, str], active: str
    ) -> dict[str, Any]:
        """Commit a removal; the caller holds the lock and has read ``active``."""
        selected = [code for code in self.selected if code != source]
        active_folder = "" if active in self.errors else paths.get(active, "")
        try:
            self._preferences.update(
                {
                    "local_folders": paths,
                    "active_local": active,
                    "folder": active_folder,
                    "sources": selected,
                }
            )
        except OSError:
            return {"error": "preferences_write_failed"}
        self.paths = paths
        self.loaded.pop(source, None)
        self.errors.pop(source, None)
        # Keep a monotonic per-slot epoch across removal so a read that
        # started before this removal cannot install after a later re-add
        # of the same path (the ABA case).
        self.revisions[source] = self.revisions.get(source, 0) + 1
        self.selected = selected
        self.active = active
        self.folder = active_folder
        self.current = self.loaded.get(active) or Library([], self.current.settings)
        return self.local_libraries()

    @staticmethod
    def source_preferences(
        sources: Any, options: Any, local_configured: Callable[[str], bool]
    ) -> dict[str, Any] | None:
        if (
            not isinstance(sources, list)
            or not 0 <= len(sources) <= 4
            or not all(isinstance(code, str) for code in sources)
            or len(set(sources)) != len(sources)
            or any(
                not local_configured(code) and not online_source(code)
                for code in sources
            )
            or sum(
                1
                for code in sources
                if code == "docusky" or code.startswith("docusky:")
            )
            > 1
        ):
            return None
        values: dict[str, Any] = {"sources": sources}
        if options is not None:
            if not isinstance(options, dict) or set(options) - set(SOURCE_OPTION_KEYS):
                return None
            clean: dict[str, str] = {}
            for key in SOURCE_OPTION_KEYS:
                value = _saved_source_option(key, options.get(key, ""))
                if value is None:
                    return None
                clean[key] = value
            values["source_options"] = clean
        return values

    def set_sources(self, sources: Any, options: Any = None) -> dict[str, Any]:
        with self.lock:
            values = self.source_preferences(sources, options, self.configured)
            if values is None:
                return {"error": "bad_request"}
            try:
                self._preferences.update(values)
            except OSError:
                return {"error": "preferences_write_failed"}
            self.selected = sources.copy()
            return {"sources": sources.copy()}

    def source_options(self) -> dict[str, str]:
        """Restore valid filters independently so one bad value cannot hide others."""
        saved = self._preferences.load().get("source_options")
        if not isinstance(saved, dict):
            return {}
        return {
            key: value
            for key in SOURCE_OPTION_KEYS
            if (value := _saved_source_option(key, saved.get(key)))
        }

    @contextmanager
    def operation(self) -> Iterator[None]:
        # Folder changes cannot redirect an import while its network/disk work runs.
        # Searching the other immutable library snapshots remains available.
        with self.lock:
            self.busy += 1
        try:
            yield
        finally:
            with self.lock:
                self.busy -= 1

    def open_folder(self, folder: str, source: str = "") -> dict[str, Any]:
        """Replace one slot only after its folder and preferences both succeed."""
        with self.lock:
            if self.busy:
                return {"error": "local_busy"}
            chosen = source or self.active
            if not chosen:
                chosen = next(
                    (code for code in LOCAL_SOURCES if code not in self.paths),
                    "local",
                )
        return self._open_folder(folder, chosen)

    def _open_folder(self, folder: str, source: str) -> dict[str, Any]:
        if source not in LOCAL_SOURCES or not is_path_input(folder):
            return {"error": "bad_request"}
        stored = str(Path(folder).absolute())
        try:
            target = Path(stored).resolve()
            if not target.is_dir():
                return {"error": "load_failed", "path": folder}
        except (OSError, RuntimeError):
            return {"error": "load_failed", "path": folder}
        with self.lock:
            if self.busy:
                return {"error": "local_busy"}
            if any(
                code != source and path and same_folder(Path(path), target)
                for code, path in self.paths.items()
            ):
                return {"error": "local_duplicate", "path": folder}
            prior_path = self.paths.get(source)
            revision = self.revisions.get(source, 0)
            settings = self.current.settings
        try:
            # Reading a large folder must not hold the lock used by status snapshots.
            library = load_folder(stored, settings)
        except (InputError, OSError, NormalizationError):
            # The path is data, not text: the page words the error from its catalog.
            return {"error": "load_failed", "path": folder}
        with self.lock:
            if self.busy:
                return {"error": "local_busy"}
            if (
                self.paths.get(source) != prior_path
                or self.revisions.get(source, 0) != revision
                or self.current.settings is not settings
            ):
                # Another open changed this slot or the active library while the
                # folder was read; do not install a stale result.
                return {"error": "local_busy"}
            if any(
                code != source and path and same_folder(Path(path), target)
                for code, path in self.paths.items()
            ):
                return {"error": "local_duplicate", "path": folder}
            # Re-read paths and selection at commit: another slot may have changed.
            paths = {**self.paths, source: stored}
            selected = self.selected.copy()
            if not selected:
                selected = [source]
            if not self._remember_local(paths, source, selected):
                return {"error": "preferences_write_failed"}
            self.loaded[source] = library
            self.paths = paths
            self.errors.pop(source, None)
            self.revisions[source] = self.revisions.get(source, 0) + 1
            self.selected = selected
            self.active = source
            self.current, self.folder = library, stored
            return self.library()

    def refresh_import(self, folder: str) -> dict[str, Any]:
        """Refresh an import's destination slot without replacing another folder."""
        try:
            target = Path(folder).resolve()
        except (OSError, RuntimeError):
            return {"error": "load_failed", "path": folder}
        with self.lock:
            source = next(
                (
                    code
                    for code, path in self.paths.items()
                    if path and same_folder(Path(path), target)
                ),
                None,
            )
            if source is None:
                return {"error": "import_not_open", "path": folder}
            previous = self.loaded.get(source)
            revision = self.revisions.get(source, 0)
            settings = self.current.settings
        try:
            library = load_folder(folder, settings, previous=previous)
        except (InputError, OSError, NormalizationError):
            # The same failure set as load_slot: an import's own destination
            # that cannot be read back must answer the caller, not raise.
            with self.lock:
                if (
                    self.revisions.get(source, 0) == revision
                    and self.paths.get(source)
                    and same_folder(Path(self.paths[source]), target)
                ):
                    self.errors[source] = "load_failed"
            return {"error": "load_failed", "path": folder}
        while True:
            with self.lock:
                stored_path = self.paths.get(source, "")
                if (
                    self.revisions.get(source, 0) != revision
                    or not stored_path
                    or not same_folder(Path(stored_path), target)
                ):
                    return {"error": "local_busy"}
                current_settings = self.current.settings
                if current_settings == settings:
                    if not self._remember_local(self.paths, source):
                        return {"error": "preferences_write_failed"}
                    self.loaded[source] = library
                    self.errors.pop(source, None)
                    self.revisions[source] = revision + 1
                    self.active = source
                    self.current, self.folder = library, stored_path
                    return self.library()
            try:
                library = library.renormalize(current_settings)
            except (InputError, NormalizationError):
                with self.lock:
                    if (
                        self.revisions.get(source, 0) == revision
                        and self.paths.get(source)
                        and same_folder(Path(self.paths[source]), target)
                    ):
                        self.errors[source] = "load_failed"
                return {"error": "load_failed", "path": folder}
            settings = current_settings

    def library(self) -> dict[str, Any]:
        with self.lock:
            return {**self.current.summary(), "folder": self.folder}
