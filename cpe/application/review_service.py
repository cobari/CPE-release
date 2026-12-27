"""Bind saved searches to their submitted inputs and prepare safe restoration."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.application import library_service
from cpe.application.library_service import LibraryService
from cpe.gui import review
from cpe.gui.service import Library
from cpe.gui.sort_scope import SORTS
from cpe.local.paths import resolve_path
from cpe.match.engine import Settings
from cpe.sources import LOCAL_SOURCE_IDS, is_online_source

# Filters that published versions wrote into every saved search and backup but
# no source accepts now. A key retired from SOURCE_OPTION_KEYS must be listed
# here, or searches that carry it can no longer be restored.
RETIRED_SOURCE_OPTION_KEYS = frozenset({"historydb_item"})


def valid_draft(draft: Any) -> bool:
    if not isinstance(draft, dict) or not isinstance(draft.get("query"), dict):
        return False
    sources = draft.get("sources")
    return (
        isinstance(sources, list)
        and 1 <= len(sources) <= 4
        and all(isinstance(code, str) for code in sources)
        and draft.get("sort") in SORTS
        and draft["query"].get("mode") in ("words", "pair", "pattern")
        and isinstance(draft.get("options"), dict)
        and isinstance(draft.get("builder"), dict)
        and ("generation" not in draft or type(draft["generation"]) is int)
    )


def _current_options(options: Any) -> Any:
    """Drop retired filters only; unknown keys still reach validation."""
    if not isinstance(options, dict):
        return options
    return {
        key: value
        for key, value in options.items()
        if key not in RETIRED_SOURCE_OPTION_KEYS
    }


def _query(request: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("mode", "first", "second", "query", "expression", "pattern_token")
    return {key: request[key] for key in keys if key in request}


def _binding(library: Library, folder: str) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "folder": str(Path(folder).absolute()) if folder else "",
        "sha256": review.library_fingerprint(library),
    }
    if not folder:
        files: list[str] = []
        for path in dict.fromkeys(text.local.path for text in library.texts):
            try:
                files.append(str(resolve_path(path)))
            except OSError:
                files.append(str(path))
        binding["files"] = list(dict.fromkeys(files))
    return binding


@dataclass(frozen=True)
class SubmittedSearch:
    """Only the latest run holds references to its loaded library snapshots."""

    generation: int | None
    query: dict[str, Any]
    settings: Settings
    sources: frozenset[str]
    libraries: dict[str, tuple[Library, str]]

    @classmethod
    def for_panel(
        cls,
        previous: SubmittedSearch | None,
        request: Mapping[str, Any],
        source: str,
        settings: Settings,
        library: Library | None,
        folder: str,
    ) -> SubmittedSearch:
        generation = request.get("generation")
        query = _query(request)
        sources = frozenset({source})
        libraries: dict[str, tuple[Library, str]] = {}
        if (
            previous is not None
            and generation is not None
            and previous.generation == generation
            and previous.query == query
            and previous.settings == settings
        ):
            sources |= previous.sources
            libraries.update(previous.libraries)
        if library is not None:
            libraries[source] = (library, folder)
        return cls(generation, query, settings, sources, libraries)

    @classmethod
    def for_draft(
        cls,
        submitted: SubmittedSearch | None,
        draft: dict[str, Any],
        settings: Settings,
        libraries: Mapping[str, Library],
        paths: Mapping[str, str],
    ) -> SubmittedSearch | None:
        sources = frozenset(draft["sources"])
        query = _query(draft["query"])
        if (
            submitted is not None
            and submitted.generation == draft.get("generation")
            and submitted.query == query
            and submitted.sources == sources
        ):
            return submitted
        # The desktop always supplies a generation. A missing or mismatched
        # submission must never be reconstructed from the current controls.
        if "generation" in draft:
            return None
        # Direct callers can also save an unsubmitted setup.
        local: dict[str, tuple[Library, str]] = {}
        for code in sources:
            if code in LOCAL_SOURCE_IDS:
                if code not in libraries:
                    return None
                local[code] = (libraries[code], paths.get(code, ""))
            elif not is_online_source(code):
                return None
        return cls(None, query, settings, sources, local)

    def payload(
        self, draft: dict[str, Any], pattern: dict[str, str] | None
    ) -> dict[str, Any]:
        # Fingerprinting a large corpus is deferred to Save. The loaded library
        # is immutable and remains valid if that folder slot has been replaced.
        query = dict(draft["query"])
        query.pop("pattern_token", None)
        return {
            "sources": draft["sources"],
            "options": draft["options"],
            "sort": draft["sort"],
            "query": query,
            "builder": draft["builder"],
            "pattern": pattern,
            "libraries": {
                code: _binding(*self.libraries[code])
                for code in draft["sources"]
                if code in self.libraries
            },
            "settings": review.capture_settings(self.settings),
        }


@dataclass
class RestorePlan:
    """Keep disk reads and change prompts separate from the settings commit."""

    settings: Settings
    bindings: Mapping[str, Mapping[str, Any]]
    loaded: dict[str, Library]
    folders: dict[str, str]
    revisions: dict[str, int]
    errors: dict[str, str]
    fresh: dict[str, Library] = field(default_factory=dict)
    new_paths: dict[str, str] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)
    different_input: bool = False
    all_can_reopen: bool = True
    all_have_current: bool = True

    def change_notice(self) -> dict[str, Any]:
        return {
            "error": "review_changed",
            "changed": self.changed,
            "different_input": self.different_input,
            "can_reopen": bool(self.bindings)
            and self.all_can_reopen
            and (self.different_input or not self.all_have_current),
            "has_current": self.all_have_current,
        }

    def target_paths(self) -> dict[str, str]:
        paths = self.folders.copy()
        for code, path in self.new_paths.items():
            if path:
                paths[code] = path
            else:
                paths.pop(code, None)
        return paths


class ReviewService:
    """Reconcile the saved inputs without changing live slots before acceptance."""

    def __init__(self, libraries: LibraryService) -> None:
        self.libraries = libraries

    @staticmethod
    def _same_file_list(first: Sequence[Path], second: Sequence[str]) -> bool:
        try:
            first_resolved = list(
                dict.fromkeys(resolve_path(path) for path in dict.fromkeys(first))
            )
            second_resolved = list(
                dict.fromkeys(
                    resolve_path(Path(path)) for path in dict.fromkeys(second)
                )
            )
        except (OSError, RuntimeError, ValueError):
            return False
        return first_resolved == second_resolved

    @staticmethod
    def _saved_folder_conflicts(
        code: str,
        folder: str,
        folders: Mapping[str, str],
        saved_libraries: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        target = Path(folder)
        if any(
            other_code != code
            and other_code not in saved_libraries
            and other_path
            and library_service.same_folder(Path(other_path), target)
            for other_code, other_path in folders.items()
        ):
            return True
        return any(
            other_code != code
            and isinstance(other_binding.get("folder"), str)
            and other_binding["folder"]
            and library_service.same_folder(Path(other_binding["folder"]), target)
            for other_code, other_binding in saved_libraries.items()
        )

    @staticmethod
    def _validate_saved_binding(
        binding: Any,
    ) -> tuple[str, list[str] | None, str]:
        if not isinstance(binding, Mapping):
            raise TypeError("invalid binding")
        saved_folder = binding.get("folder")
        sha256 = binding.get("sha256")
        if not isinstance(saved_folder, str) or not isinstance(sha256, str):
            raise TypeError("invalid binding fields")
        raw_files = binding.get("files")
        saved_files: list[str] | None = None
        if raw_files is not None:
            if not isinstance(raw_files, list) or not all(
                isinstance(item, str) and item for item in raw_files
            ):
                raise TypeError("invalid binding files")
            saved_files = raw_files
        return saved_folder, saved_files, sha256

    def _load_saved_binding(
        self,
        code: str,
        saved_folder: str,
        saved_files: list[str] | None,
        folders: Mapping[str, str],
        loaded: Mapping[str, Library],
        saved_libraries: Mapping[str, Mapping[str, Any]],
        settings: Settings,
    ) -> tuple[Library, str] | dict[str, Any]:
        cur_folder = folders.get(code, "")
        cur_lib = loaded.get(code)
        if saved_folder:
            saved_path = Path(saved_folder)
            if not saved_path.is_absolute():
                return {"error": "review_unavailable"}
            if self._saved_folder_conflicts(
                code, saved_folder, folders, saved_libraries
            ):
                return {"error": "local_duplicate", "path": saved_folder}
            if not saved_path.is_dir():
                return {"error": "review_unavailable"}
            previous = (
                cur_lib
                if cur_folder
                and (
                    cur_folder == saved_folder
                    or library_service.same_folder(Path(cur_folder), saved_path)
                )
                else None
            )
            return self._load_current(saved_folder, previous, settings), saved_folder
        if saved_files:
            paths = dict.fromkeys(Path(item) for item in saved_files)
            if not paths or any(
                not path.is_absolute() or not path.exists() for path in paths
            ):
                return {"error": "review_unavailable"}
            previous = cur_lib if not cur_folder else None
            return Library.load_incremental(paths, settings, previous=previous), ""
        return {"error": "review_unavailable"}

    def _matches_input(
        self,
        saved_folder: str,
        saved_files: list[str] | None,
        folder: str,
        previous: Library | None,
    ) -> bool:
        if saved_folder:
            saved_path = Path(saved_folder)
            return (
                saved_path.is_absolute()
                and bool(folder)
                and (
                    folder == saved_folder
                    or library_service.same_folder(Path(folder), saved_path)
                )
            )
        if folder or previous is None:
            return False
        if saved_files is None:
            return bool(previous.texts)
        return all(
            Path(item).is_absolute() for item in saved_files
        ) and self._same_file_list(
            [text.local.path for text in previous.texts], saved_files
        )

    def _can_reopen(
        self,
        code: str,
        folder: str,
        files: list[str] | None,
        plan: RestorePlan,
    ) -> bool:
        if folder:
            path = Path(folder)
            return (
                path.is_absolute()
                and path.is_dir()
                and not self._saved_folder_conflicts(
                    code, folder, plan.folders, plan.bindings
                )
            )
        return bool(files) and all(
            Path(item).is_absolute() and Path(item).exists() for item in files or ()
        )

    @staticmethod
    def _load_current(
        folder: str, previous: Library | None, settings: Settings
    ) -> Library:
        if folder:
            return library_service.load_folder(
                folder, settings, previous=previous, verify_contents=True
            )
        assert previous is not None
        paths = dict.fromkeys(text.local.path for text in previous.texts)
        return Library.load_incremental(paths, settings, previous=previous)

    def prepare(
        self, bindings: Any, settings: Settings, accept_changes: bool, mode: str
    ) -> RestorePlan | dict[str, Any]:
        if not isinstance(bindings, Mapping) or any(
            code not in LOCAL_SOURCE_IDS for code in bindings
        ):
            raise TypeError("invalid saved libraries")
        service = self.libraries
        with service.lock:
            if service.busy:
                return {"error": "local_busy"}
            plan = RestorePlan(
                settings,
                bindings,
                service.loaded.copy(),
                service.paths.copy(),
                service.revisions.copy(),
                service.errors.copy(),
            )

        # Validate the whole set before checking for conflicts between bindings.
        inputs = {
            code: self._validate_saved_binding(binding)
            for code, binding in bindings.items()
        }
        checking = mode == "auto" and not accept_changes
        for code, (saved_folder, saved_files, expected_sha) in inputs.items():
            previous = plan.loaded.get(code)
            folder = plan.folders.get(code, "")
            has_input = bool(folder) or (previous is not None and bool(previous.texts))
            if (
                checking
                and has_input
                and not self._matches_input(saved_folder, saved_files, folder, previous)
            ):
                plan.different_input = True
                plan.changed.append(code)
                if not self._can_reopen(code, saved_folder, saved_files, plan):
                    plan.all_can_reopen = False
                continue

            if mode == "reopen" or not has_input:
                if checking:
                    plan.all_have_current = False
                outcome = self._load_saved_binding(
                    code,
                    saved_folder,
                    saved_files,
                    plan.folders,
                    plan.loaded,
                    bindings,
                    settings,
                )
                if isinstance(outcome, dict):
                    return outcome
                library, target = outcome
            else:
                library = self._load_current(folder, previous, settings)
                target = folder
            plan.fresh[code] = library
            plan.new_paths[code] = target
            if (
                not accept_changes
                and mode != "current"
                and review.library_fingerprint(library) != expected_sha
            ):
                plan.changed.append(code)
        return plan

    @staticmethod
    def _duplicate_path(paths: Mapping[str, str]) -> str:
        seen: list[Path] = []
        for path in paths.values():
            if path:
                candidate = Path(path)
                if any(library_service.same_folder(candidate, other) for other in seen):
                    return path
                seen.append(candidate)
        return ""

    def publish(
        self,
        plan: RestorePlan,
        saved: dict[str, Any],
        persist: Callable[[dict[str, Any]], None],
    ) -> dict[str, Any]:
        """Commit only if the slots read for the prompt still belong to this run."""
        if plan.changed:
            return plan.change_notice()
        for code, library in plan.loaded.items():
            if code not in plan.fresh and library.settings != plan.settings:
                plan.fresh[code] = library.renormalize(plan.settings)
        service = self.libraries
        with service.lock:
            if (
                service.busy
                or plan.loaded != service.loaded
                or plan.folders != service.paths
                or plan.revisions != service.revisions
                or plan.errors != service.errors
            ):
                return {"error": "local_busy"}
            paths = plan.target_paths()
            duplicate = self._duplicate_path(paths)
            if duplicate:
                return {"error": "local_duplicate", "path": duplicate}
            libraries = {**plan.loaded, **plan.fresh}
            values = service.source_preferences(
                saved["sources"],
                _current_options(saved["options"]),
                lambda code: code in libraries or bool(paths.get(code)),
            )
            if values is None:
                return {"error": "bad_request"}

            active = service.active
            if active not in libraries:
                active = next(
                    (code for code in saved["sources"] if code in libraries),
                    next(iter(libraries), ""),
                )
            if any(plan.new_paths.values()) and any(
                path != plan.folders.get(code, "")
                for code, path in plan.new_paths.items()
            ):
                persisted = {code: path for code, path in paths.items() if path}
                selected = active if active in persisted else next(iter(persisted), "")
                values.update(service.folder_preferences(persisted, selected))

            # The bridge persists normalization with the same preference write.
            # A failed write must leave all live inputs and selections intact.
            try:
                persist(values)
            except OSError:
                return {"error": "preferences_write_failed"}
            service.loaded.update(plan.fresh)
            service.paths = paths
            for code in plan.bindings:
                service.errors.pop(code, None)
            service.selected = saved["sources"].copy()
            service.active = active
            service.folder = paths.get(active, "")
            for code in plan.fresh:
                service.revisions[code] = service.revisions.get(code, 0) + 1
            service.current = service.loaded.get(active) or Library([], plan.settings)
            return {}
