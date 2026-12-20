"""Searches behind the GUI: a loaded library of local texts and the two search modes.

The GUI shows what the CSV shows (spec 11): marked segment, one sentence of
context each way, slot strings. Results are grouped as likely or less likely by
structural signals only (docs/decisions.md "Results that are clearly not the
structure are shown slightly lower"). Errors are returned as codes; the page turns
them into catalog text (AGENTS.md "Language").
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple

from cpe.cancellation import Checkpoint
from cpe.export import csv_out, jsonl
from cpe.export.deferred import DeferredOccurrenceRecord, DeferredResultRecord
from cpe.itkc.query import QueryError
from cpe.itkc.query import parse as parse_query
from cpe.local.literal_index import LiteralIndex
from cpe.local.paths import is_directory_link, is_within
from cpe.local.search import (
    DisplayOccurrence,
    candidate_term_groups,
    normalize_query,
    occurrence_display,
    reference_segments,
    search_text,
)
from cpe.local.txt import (
    BUNDLE_SUFFIX,
    InputError,
    LocalText,
    manifest_path,
    parse_manifest_bytes,
    parse_text_bytes,
    read,
    read_bundle,
    text_options,
)
from cpe.match.dsl import DslError
from cpe.match.engine import (
    PreparedPattern,
    Settings,
    TextInput,
    check_variants,
    clause_delimiters,
    match_batches,
    prepare_pattern,
    sentence_delimiters,
)
from cpe.match.pair import pair_spec
from cpe.match.pattern_file import PatternFileError
from cpe.match.result import Result
from cpe.normalize.options import NormalizationError, normalize, note_spans
from cpe.normalize.text import NormalizedText

_ORIG_READ = read
_ORIG_READ_BUNDLE = read_bundle
_INCREMENTAL_STATE = threading.local()


_HASH_CHUNK = 64 * 1024
# Guard against filesystem timestamp granularity and same-tick overwrites
# (Git's "racy-git" window): 2 seconds covers FAT (2 s), HFS+/ext3 (1 s),
# Windows timer ticks (~15.6 ms), and Linux coarse clocks (~4 ms).
_RACY_TIMESTAMP_WINDOW_NS = 2_000_000_000
# (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns on POSIX or None on Windows).
# On Windows, st_ctime_ns is creation time rather than metadata change time, so an
# in-place same-size overwrite that manually resets mtime to an older timestamp
# cannot be detected by stat alone; callers needing byte-level proof in that
# scenario must pass strict_verify=True.
_StatFingerprint = tuple[int, int, int, int, int | None]
# True where a stat fingerprint can match a file whose bytes changed: on Windows
# a same-size overwrite with its mtime restored keeps size and mtime, and no
# change time is available. A user-requested rescan must then hash every file
# (strict_verify=True), or the edit stays invisible until the size changes.
STAT_MISSES_RESTORED_MTIME = os.name == "nt"


class _FileCacheEntry(NamedTuple):
    file_sha: str
    manifest_sha: str | None
    texts: tuple[Text, ...]
    file_stat: _StatFingerprint | None = None
    manifest_stat: _StatFingerprint | None = None
    verified_at_ns: int = 0


class _FolderScan(NamedTuple):
    files: list[Path]
    manifests: list[Path]
    unreadable: list[str]
    file_stats: dict[Path, os.stat_result]
    manifest_stats: dict[str, os.stat_result]
    manifest_unverified: set[str]


def _now_ns() -> int:
    return time.time_ns()


def _stat_fingerprint(st: os.stat_result) -> _StatFingerprint:
    return (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        None if os.name == "nt" else st.st_ctime_ns,
    )


def _fingerprints_match(
    cached: _StatFingerprint | None,
    current: _StatFingerprint | None,
) -> bool:
    if cached is None or current is None:
        return False
    if cached == current:
        return True
    # On Windows, DirEntry.stat() from os.scandir omits st_dev and st_ino
    # (returning 0, 0) to avoid opening a file handle, whereas os.stat/os.fstat
    # populate both. Compare size and timestamps when one side lacks device/inode.
    if os.name == "nt" and (
        (cached[0] == 0 and cached[1] == 0) or (current[0] == 0 and current[1] == 0)
    ):
        return cached[2:] == current[2:]
    return False


def _is_settled(fp: _StatFingerprint, observed_at_ns: int) -> bool:
    """True when timestamps sit before `observed_at_ns` outside the racy window."""
    if observed_at_ns - fp[3] < _RACY_TIMESTAMP_WINDOW_NS:
        return False
    ctime_ns = fp[4]
    if ctime_ns is not None and observed_at_ns - ctime_ns < _RACY_TIMESTAMP_WINDOW_NS:
        return False
    return True


def _stat_path(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:
        return None


def _stat_optional(path: Path) -> tuple[os.stat_result | None, bool]:
    """Stat an optional sidecar file; return `(None, True)` only when absent."""
    try:
        return os.stat(path), True
    except FileNotFoundError:
        return None, True
    except OSError:
        return None, False


def _caseless_path_key(key: str) -> str:
    """Fold a scan key so names a case-insensitive filesystem may equate collide.

    Used only to pick which manifest misses deserve a real `os.stat`; the stat,
    not this fold, decides whether the sidecar exists. Folding too much costs one
    extra stat. Folding too little (two names the filesystem equates but this
    keeps apart) lets a cached text without a manifest ignore a newly added one.
    """
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", key).casefold())


def _verified_parsed_fingerprint(
    before: os.stat_result | None,
    after: os.stat_result | None,
    byte_count: int,
) -> _StatFingerprint | None:
    """Keep a stat fingerprint only when metadata stayed stable across the read."""
    if before is None or after is None:
        return None
    fp_before = _stat_fingerprint(before)
    fp_after = _stat_fingerprint(after)
    if fp_before != fp_after or after.st_size != byte_count:
        return None
    return fp_after


def _read_bytes_with_stat(path: Path) -> tuple[bytes, _StatFingerprint | None]:
    """Read `path` and return its bytes plus a TOCTOU-checked stat fingerprint."""
    with path.open("rb") as stream:
        st_before = os.fstat(stream.fileno())
        data = stream.read()
        st_after = os.fstat(stream.fileno())
    return data, _verified_parsed_fingerprint(st_before, st_after, len(data))


def _read_optional_bytes_with_stat(
    path: Path,
) -> tuple[bytes | None, _StatFingerprint | None]:
    """Read an optional sidecar file; return `(None, None)` when absent."""
    try:
        return _read_bytes_with_stat(path)
    except FileNotFoundError:
        return None, None


def _can_reuse_by_stat(
    cached: _FileCacheEntry,
    file_fp: _StatFingerprint | None,
    manifest_fp: _StatFingerprint | None,
    *,
    is_bundle: bool,
    manifest_stat_reliable: bool,
    scan_started_ns: int,
    strict_verify: bool,
) -> bool:
    if strict_verify:
        return False
    if not _fingerprints_match(cached.file_stat, file_fp):
        return False
    assert cached.file_stat is not None and file_fp is not None
    if not (
        _is_settled(cached.file_stat, cached.verified_at_ns)
        and _is_settled(file_fp, scan_started_ns)
    ):
        return False
    if is_bundle:
        return cached.manifest_sha is None
    if not manifest_stat_reliable:
        return False
    if cached.manifest_sha is None:
        return cached.manifest_stat is None and manifest_fp is None
    if not _fingerprints_match(cached.manifest_stat, manifest_fp):
        return False
    assert cached.manifest_stat is not None and manifest_fp is not None
    return _is_settled(cached.manifest_stat, cached.verified_at_ns) and _is_settled(
        manifest_fp, scan_started_ns
    )


def _read_bundle_with_stat(
    path: Path,
) -> tuple[list[LocalText], str, _StatFingerprint | None]:
    """Read a bundle, hash its bytes, and keep stat only when stable across the read."""
    st_before = _stat_path(path)
    digest = hashlib.sha256()
    read_size = 0

    def on_bytes(chunk: bytes) -> None:
        nonlocal read_size
        read_size += len(chunk)
        digest.update(chunk)

    local_texts = read_bundle(path, on_bytes=on_bytes)
    st_after = _stat_path(path)
    return (
        local_texts,
        digest.hexdigest(),
        _verified_parsed_fingerprint(st_before, st_after, read_size),
    )


def _prefer_richer_fingerprint(
    cached: _StatFingerprint | None,
    current: _StatFingerprint | None,
) -> _StatFingerprint | None:
    """Keep device/inode from os.fstat when Windows scandir matches on size/mtime."""
    if (
        cached is not None
        and _fingerprints_match(cached, current)
        and (cached[0] != 0 or cached[1] != 0)
    ):
        return cached
    return current


def _sha256_stream(path: Path, *, required: bool = False) -> str | None:
    """SHA-256 of `path` read in bounded chunks; None when it is absent.

    With `required`, an absent file raises `OSError` instead (a main text file
    that vanished is unreadable, not "no manifest").
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(_HASH_CHUNK):
                digest.update(chunk)
    except FileNotFoundError:
        if required:
            raise
        return None
    return digest.hexdigest()


@contextmanager
def incremental_previous(
    previous: Library | None, *, strict_verify: bool = False
) -> Iterator[None]:
    """Supply a prior `Library` snapshot for `Library.load` on the current thread.

    Set `strict_verify=True` to bypass the stat-fingerprint fast path and always
    verify cached entries via SHA-256.
    """
    stack: list[tuple[Library | None, bool]] | None = getattr(
        _INCREMENTAL_STATE, "previous_stack", None
    )
    if stack is None:
        stack = []
        _INCREMENTAL_STATE.previous_stack = stack
    stack.append((previous, strict_verify))
    try:
        yield
    finally:
        stack.pop()


# Text files a folder contributes, searched in all its subfolders (Excel and other
# formats are not read: researcher decision).
TEXT_SUFFIXES = (".txt", ".md")


def is_library_input(name: str) -> bool:
    """Whether a folder scan reads a file of this name as a text or a bundle.

    MCP export refusal (``cpe.mcp.workspace.Workspace._protected_inputs``) uses
    the same test; if the two disagree, an export can replace a source file that
    the next folder load reads.
    """
    lowered = name.lower()
    return lowered.endswith(TEXT_SUFFIXES) or lowered.endswith(BUNDLE_SUFFIX)


# Signals that put a result in the less-likely group; the page shows each as a label.
ADJACENT = "adjacent"
INDETERMINATE = "indeterminate"
STATE_BUDGET = "state_budget"
RESULT_BUDGET = "result_budget"
SKIPS_NEARER = "skips_nearer"
CROSSES_CLAUSE = "crosses_clause"
CLASSIFICATION_UNREVIEWED = "classification_unreviewed"

_BUDGET_REASON_CODES = {
    "state_budget": STATE_BUDGET,
    "result_budget": RESULT_BUDGET,
}


def edge_flags(
    edges: csv_out.ContextEdges, boundary_start: str, boundary_end: str
) -> dict[str, bool]:
    """Distinguish added edge marks from literal ellipses and omitted sentences."""
    return {
        "segment_start_mark": boundary_start == "truncated",
        "segment_end_mark": boundary_end == "truncated",
        "context_start_mark": edges.start_edge,
        "context_end_mark": edges.end_edge,
        "omitted_before": edges.omitted_before,
        "omitted_after": edges.omitted_after,
    }


def snippet_edges(truncated: bool, *, marked: bool) -> dict[str, Any]:
    """The ``edges`` entry of an online row whose snippet CPE cut at its limit.

    ``marked`` says the adapter appended `…` to the cut, which the window then
    drops by ``segment_end_mark``; either way it labels the left-out text. A
    snippet the provider shortened itself carries no entry: what it cut is not
    known.
    """
    if not truncated:
        return {}
    return {
        "edges": {
            "segment_start_mark": False,
            "segment_end_mark": marked,
            "context_start_mark": False,
            "context_end_mark": False,
            "omitted_before": False,
            "omitted_after": True,
        }
    }


def indeterminate_reason_code(result: Result) -> str:
    """Map an indeterminate match record to its GUI reason key."""
    return _BUDGET_REASON_CODES.get(result.indeterminate_reason or "", INDETERMINATE)


@dataclass(frozen=True)
class Text:
    local: LocalText
    settings: Settings
    # When the text dates from, as its source records it (see cpe.itkc.adapter).
    era: dict[str, Any] | None = None

    @cached_property
    def normalized(self) -> NormalizedText:
        return normalize(
            self.local.reference, text_options(self.local, self.settings.normalization)
        )

    @cached_property
    def view(self) -> csv_out.TextView:
        local = self.local
        return csv_out.text_view(
            local.reference,
            self.normalized,
            sentence_delimiters(
                self.settings, local.full_stop, local.halfwidth_punctuation
            ),
            local.boundary_start,
            local.boundary_end,
        )

    @property
    def title(self) -> str:
        return self.local.title or self.local.text_id

    @property
    def link(self) -> str:
        """The source's web address (manifest `source` or a DB record), if it is one."""
        source = self.local.source
        return source if source.startswith(("https://", "http://")) else ""

    @cached_property
    def _matcher_input(self) -> TextInput:
        local = self.local
        result = TextInput(
            local.text_id,
            self.normalized,
            local.range,
            local.boundary_start,
            local.boundary_end,
            local.punctuation,
            local.full_stop,
            local.halfwidth_punctuation,
        )
        # The view was split with this snapshot's settings. A caller using
        # different delimiters must retrieve a separate split from TextInput.
        delimiters = sentence_delimiters(
            self.settings, local.full_stop, local.halfwidth_punctuation
        )
        view = self.view
        result.reuse_segments(delimiters, view.sentences, view.starts)
        return result

    def matcher_input(self, settings: Settings | None = None) -> TextInput:
        """Reuse segment metadata, keeping match state local to each search."""
        if (
            settings is not None
            and settings.normalization != self.settings.normalization
        ):
            return Text(self.local, settings, self.era)._matcher_input
        return self._matcher_input


class Library:
    """One independently searched local folder or explicit set of text inputs."""

    def __init__(
        self,
        texts: Sequence[Text],
        settings: Settings,
        skipped: Sequence[str] = (),
        *,
        _file_cache: dict[tuple[Path, str], _FileCacheEntry] | None = None,
    ) -> None:
        self.texts = list(texts)
        self._index = LiteralIndex()
        self.settings = settings
        # A variant table must not touch a delimiter of any loaded text, whatever
        # the path that built this library.
        check_variants(
            settings,
            (
                (
                    text.local.punctuation,
                    text.local.full_stop,
                    text.local.halfwidth_punctuation,
                )
                for text in self.texts
            ),
        )
        # Files and subfolders of an opened folder that could not be read (not UTF-8,
        # bad manifest, permission).
        self.skipped = list(skipped)
        self._file_cache: dict[tuple[Path, str], _FileCacheEntry] = dict(
            _file_cache or {}
        )
        # Built once by the GUI exporter; a Library is a loaded snapshot and is
        # replaced rather than mutated when settings or files change.
        self._export_provenance: dict[str, Any] | None = None

    @classmethod
    def load_incremental(
        cls,
        paths: Iterable[Path],
        settings: Settings | None = None,
        *,
        previous: Library | None = None,
        strict_verify: bool = False,
    ) -> Library:
        """Load `paths`, reusing unchanged folder entries from `previous`.

        By default, unchanged files whose stat fingerprints match outside the
        racy-timestamp window skip SHA-256 re-hashing. Pass `strict_verify=True`
        to force full SHA-256 verification (required on Windows to detect an
        in-place same-size overwrite that manually restores an older `mtime`,
        because Windows `st_ctime_ns` records creation time rather than metadata
        change time).
        """
        with incremental_previous(previous, strict_verify=strict_verify):
            return cls.load(paths, settings)

    @classmethod
    def load(
        cls,
        paths: Iterable[Path],
        settings: Settings | None = None,
    ) -> Library:
        """Explicit files are read strictly; folders leniently (see `skipped`).

        When invoked inside `incremental_previous(previous)` with matching
        normalization and sentence-delimiter settings, unchanged files reuse
        cached `Text` objects.
        """
        settings = settings or Settings()
        stack: list[tuple[Library | None, bool]] = getattr(
            _INCREMENTAL_STATE, "previous_stack", []
        )
        previous, strict_verify = stack[-1] if stack else (None, False)
        reuse_cache: dict[tuple[Path, str], _FileCacheEntry] = {}
        if (
            previous is not None
            and previous.settings.normalization == settings.normalization
            and previous.settings.sentence_delimiters == settings.sentence_delimiters
        ):
            reuse_cache = previous._file_cache
        file_cache: dict[tuple[Path, str], _FileCacheEntry] = {}
        use_byte_cache = read is _ORIG_READ and read_bundle is _ORIG_READ_BUNDLE
        use_scan_stats = (
            _folder_files is _ORIG_FOLDER_FILES
            and scan_library_folder is _ORIG_SCAN_LIBRARY_FOLDER
        )
        # Capture scan start before listing directories so files modified during
        # or just before the scan stay inside the racy-timestamp window.
        scan_started_ns = _now_ns()
        texts: list[Text] = []
        skipped: list[str] = []
        for path in paths:
            if not path.is_dir():
                texts.extend(text_from(local, settings) for local in _read_file(path))
                continue
            # One unreadable or unparsable file, or one unlistable subfolder, in a
            # folder is reported and skipped instead of keeping the whole folder
            # closed.
            if use_scan_stats:
                scanned = _scan_library_folder_with_stats(path)
                files = scanned.files
                unreadable = scanned.unreadable
                scan_file_stats: dict[Path, os.stat_result] | None = scanned.file_stats
                scan_manifest_stats: dict[str, os.stat_result] | None = (
                    scanned.manifest_stats
                )
                scan_manifest_unverified: set[str] = scanned.manifest_unverified
            else:
                files, unreadable = _folder_files(path)
                scan_file_stats = None
                scan_manifest_stats = None
                scan_manifest_unverified = set()
            # Built on the first manifest miss in this folder, so a folder whose
            # texts all have exactly spelled manifests never pays for it.
            scan_manifest_caseless: set[str] | None = None
            skipped.extend(unreadable)
            for file in files:
                relative = file.relative_to(path).as_posix()
                try:
                    if not use_byte_cache:
                        found: list[Text] = []
                        for local in _read_file(file):
                            if not local.id_from_manifest:
                                local = replace(local, text_id=relative)
                            found.append(text_from(local, settings))
                        texts.extend(found)
                        continue
                    is_bundle = file.name.lower().endswith(BUNDLE_SUFFIX)
                    cache_key = (file, relative)
                    cached = reuse_cache.get(cache_key)
                    if cached is not None:
                        file_st = (
                            scan_file_stats.get(file)
                            if scan_file_stats is not None
                            else _stat_path(file)
                        )
                        current_file_fp = (
                            None if file_st is None else _stat_fingerprint(file_st)
                        )
                        if is_bundle:
                            current_manifest_fp: _StatFingerprint | None = None
                            manifest_stat_reliable = True
                        elif scan_manifest_stats is not None:
                            manifest_key = os.path.normcase(str(manifest_path(file)))
                            if manifest_key in scan_manifest_unverified:
                                current_manifest_fp = None
                                manifest_stat_reliable = False
                            else:
                                manifest_st = scan_manifest_stats.get(manifest_key)
                                manifest_stat_reliable = True
                                # A fresh load opens `manifest_path(file)` itself, so
                                # on a filesystem that ignores case (macOS by
                                # default, where normcase folds nothing) it reads a
                                # sidecar listed under another spelling. A miss
                                # here must then stat that path, or the cached
                                # "no manifest" entry is reused and the sidecar
                                # ignored.
                                if manifest_st is None and (
                                    scan_manifest_stats or scan_manifest_unverified
                                ):
                                    if scan_manifest_caseless is None:
                                        scan_manifest_caseless = {
                                            _caseless_path_key(key)
                                            for key in (
                                                *scan_manifest_stats,
                                                *scan_manifest_unverified,
                                            )
                                        }
                                    if (
                                        _caseless_path_key(manifest_key)
                                        in scan_manifest_caseless
                                    ):
                                        manifest_st, manifest_stat_reliable = (
                                            _stat_optional(manifest_path(file))
                                        )
                                current_manifest_fp = (
                                    None
                                    if manifest_st is None
                                    else _stat_fingerprint(manifest_st)
                                )
                        else:
                            manifest_st, manifest_stat_reliable = _stat_optional(
                                manifest_path(file)
                            )
                            current_manifest_fp = (
                                None
                                if manifest_st is None
                                else _stat_fingerprint(manifest_st)
                            )
                        if _can_reuse_by_stat(
                            cached,
                            current_file_fp,
                            current_manifest_fp,
                            is_bundle=is_bundle,
                            manifest_stat_reliable=manifest_stat_reliable,
                            scan_started_ns=scan_started_ns,
                            strict_verify=strict_verify,
                        ):
                            texts.extend(cached.texts)
                            file_cache[cache_key] = cached
                            continue
                        # Hash by bounded chunks so an unchanged large file is never
                        # held in memory just to prove it is unchanged.
                        file_sha = _sha256_stream(file, required=True)
                        manifest_sha = (
                            None if is_bundle else _sha256_stream(manifest_path(file))
                        )
                        if (
                            cached.file_sha == file_sha
                            and cached.manifest_sha == manifest_sha
                        ):
                            texts.extend(cached.texts)
                            refreshed_file_fp = _prefer_richer_fingerprint(
                                cached.file_stat, current_file_fp
                            )
                            refreshed_manifest_fp = (
                                None
                                if is_bundle or manifest_sha is None
                                else _prefer_richer_fingerprint(
                                    cached.manifest_stat, current_manifest_fp
                                )
                            )
                            file_cache[cache_key] = _FileCacheEntry(
                                cached.file_sha,
                                cached.manifest_sha,
                                cached.texts,
                                refreshed_file_fp,
                                refreshed_manifest_fp,
                                scan_started_ns,
                            )
                            continue
                    # The cache records the hash and stat of the bytes actually
                    # parsed, not of the probe: a file edited between probe and read
                    # would otherwise be cached under metadata for unparsed content.
                    if is_bundle:
                        local_texts, file_sha, parsed_file_fp = _read_bundle_with_stat(
                            file
                        )
                        manifest_sha = None
                        parsed_manifest_fp: _StatFingerprint | None = None
                    else:
                        raw_bytes, parsed_file_fp = _read_bytes_with_stat(file)
                        manifest_bytes, parsed_manifest_fp = (
                            _read_optional_bytes_with_stat(manifest_path(file))
                        )
                        manifest_sha = (
                            None
                            if manifest_bytes is None
                            else hashlib.sha256(manifest_bytes).hexdigest()
                        )
                        parsed_text = parse_text_bytes(
                            file,
                            raw_bytes,
                            parse_manifest_bytes(manifest_path(file), manifest_bytes),
                        )
                        file_sha = parsed_text.sha256
                        local_texts = [parsed_text]
                        del raw_bytes
                    built: list[Text] = []
                    for local in local_texts:
                        if not local.id_from_manifest:
                            # Without a manifest id, the path inside the folder names
                            # the text, so equal file names in two subfolders stay
                            # distinct.
                            local = replace(local, text_id=relative)
                        built.append(text_from(local, settings))
                    built_tuple = tuple(built)
                    texts.extend(built_tuple)
                    assert file_sha is not None
                    file_cache[cache_key] = _FileCacheEntry(
                        file_sha,
                        manifest_sha,
                        built_tuple,
                        parsed_file_fp,
                        parsed_manifest_fp,
                        scan_started_ns,
                    )
                except (InputError, NormalizationError, OSError):
                    skipped.append(relative)
        ids = [text.local.text_id for text in texts]
        duplicates = sorted(text_id for text_id, n in Counter(ids).items() if n > 1)
        if duplicates:
            raise InputError(f"duplicate text_id: {', '.join(duplicates)}")
        return cls(texts, settings, skipped, _file_cache=file_cache)

    def renormalize(self, settings: Settings) -> Library:
        """Re-normalize loaded texts in memory while preserving era and file cache."""
        if (
            self.settings.normalization == settings.normalization
            and self.settings.sentence_delimiters == settings.sentence_delimiters
        ):
            return Library(
                self.texts, settings, self.skipped, _file_cache=self._file_cache
            )
        check_variants(
            settings,
            (
                (
                    text.local.punctuation,
                    text.local.full_stop,
                    text.local.halfwidth_punctuation,
                )
                for text in self.texts
            ),
        )
        rebuilt_texts = [
            text_from(text.local, settings, text.era) for text in self.texts
        ]
        rebuilt_by_old_id = {
            id(old): new for old, new in zip(self.texts, rebuilt_texts, strict=True)
        }
        rebuilt_cache: dict[tuple[Path, str], _FileCacheEntry] = {}
        for cache_key, entry in self._file_cache.items():
            rebuilt_cache[cache_key] = _FileCacheEntry(
                entry.file_sha,
                entry.manifest_sha,
                tuple(
                    rebuilt_by_old_id[id(item)]
                    if id(item) in rebuilt_by_old_id
                    else text_from(item.local, settings, item.era)
                    for item in entry.texts
                ),
                entry.file_stat,
                entry.manifest_stat,
                entry.verified_at_ns,
            )
        return Library(rebuilt_texts, settings, self.skipped, _file_cache=rebuilt_cache)

    @cached_property
    def texts_by_id(self) -> dict[str, Text]:
        index: dict[str, Text] = {}
        for text in self.texts:
            index.setdefault(text.local.text_id, text)
        return index

    def candidates(
        self,
        terms: Iterable[str] | Iterable[Sequence[str]],
        checkpoint: Checkpoint,
    ) -> Sequence[Text]:
        indices = self._index.candidates(
            terms,
            len(self.texts),
            lambda index: self.texts[index].normalized.text,
            checkpoint,
        )
        return self.texts if indices is None else [self.texts[i] for i in indices]

    def pattern_candidates(
        self, plans: Sequence[PreparedPattern], checkpoint: Checkpoint
    ) -> Sequence[Text]:
        # Only the first fixed element is always necessary. Filtering on later
        # elements can drop budget diagnostics (engine._safe_prefilter_depth).
        return self.candidates(
            (term for plan in plans for term in plan.pattern.fixed[0].options),
            checkpoint,
        )

    def describe(self) -> dict[str, Any]:
        """The full text list, for callers that need titles or ids.

        The window asks for `summary()` instead: sending every title over the
        bridge costs milliseconds per thousand texts and the page only needs counts.
        """
        return {
            "texts": [
                {"text_id": text.local.text_id, "title": text.title}
                for text in self.texts
            ],
            "skipped": self.skipped,
        }

    def summary(self) -> dict[str, Any]:
        """Counts and only the skipped paths the window can show.

        The page prints at most five skipped names; sending the whole list would
        make a folder with many unreadable files as expensive as the old describe().
        """
        return {
            "text_count": len(self.texts),
            "skipped": self.skipped[:5],
            "skipped_count": len(self.skipped),
        }


def _read_file(path: Path) -> list[LocalText]:
    """One text from a .txt or .md file, or every text of a bundle (spec 7.1)."""
    if path.name.lower().endswith(BUNDLE_SUFFIX):
        return read_bundle(path)
    return [read(path)]


def _folder_files(folder: Path) -> tuple[list[Path], list[str]]:
    """The .txt and .md files and text bundles under a folder in path order, plus the
    relative paths of subfolders that could not be listed.

    Hidden components are left out. Directory symlinks and Windows junctions are
    not followed: a loop through one would
    scan until it failed rather than finish, and a link pointing outside the
    folder would load texts the researcher did not open. The resolved path is
    also checked against the opened root, so another outside-root reparse form is
    skipped even when the link-type check misses it. A subfolder that cannot be
    listed, or an entry that disappears while the scan runs, is reported instead
    of aborting the whole folder; `Library.load` records its path in `skipped`.
    Unlike directory links, readable file symlinks remain permitted in GUI
    `Library.load`, whereas MCP enforces `PathPolicy.check_library`.
    """
    files, _, unreadable = scan_library_folder(folder)
    return files, unreadable


def _scan_library_folder_with_stats(
    folder: Path, *, include_manifests: bool = False
) -> _FolderScan:
    from cpe.local.txt import MANIFEST_SUFFIX

    manifests: list[Path] = []
    files: list[Path] = []
    unreadable: list[str] = []
    file_stats: dict[Path, os.stat_result] = {}
    manifest_stats: dict[str, os.stat_result] = {}
    manifest_unverified: set[str] = set()
    try:
        root_resolved = folder.resolve()
    except (OSError, RuntimeError):
        root_resolved = folder.absolute()
    pending = [folder]
    while pending:
        directory = pending.pop()
        try:
            # scandir returns each entry's type with the listing (and, on Windows,
            # its stat data), so a large or network folder is not stat-ed per test.
            with os.scandir(directory) as listing:
                entries = list(listing)
        except OSError:
            unreadable.append(directory.relative_to(folder).as_posix())
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            path = Path(entry.path)
            is_manifest_name = entry.name.lower().endswith(MANIFEST_SUFFIX)
            try:
                # Follows symlinks, so a broken link is reported as unreadable.
                st = entry.stat()
            except OSError:
                unreadable.append(path.relative_to(folder).as_posix())
                if is_manifest_name:
                    manifest_unverified.add(os.path.normcase(str(path)))
                continue
            if entry.is_dir():
                # `entry.stat()` above already reported a broken link as
                # unreadable. A live directory link or an outside-root path is
                # skipped silently, like the documented directory-symlink rule.
                if is_manifest_name:
                    manifest_unverified.add(os.path.normcase(str(path)))
                try:
                    link_stat = entry.stat(follow_symlinks=False)
                except OSError:
                    unreadable.append(path.relative_to(folder).as_posix())
                    continue
                if is_directory_link(path, link_stat) or not is_within(
                    root_resolved, path
                ):
                    continue
                pending.append(path)
            elif entry.is_file():
                if is_library_input(entry.name):
                    files.append(path)
                    file_stats[path] = st
                elif is_manifest_name:
                    manifest_stats[os.path.normcase(str(path))] = st
                    if include_manifests:
                        manifests.append(path)
            elif is_manifest_name:
                manifest_unverified.add(os.path.normcase(str(path)))
    return _FolderScan(
        sorted(files),
        sorted(manifests),
        sorted(unreadable),
        file_stats,
        manifest_stats,
        manifest_unverified,
    )


def scan_library_folder(
    folder: Path, *, include_manifests: bool = False
) -> tuple[list[Path], list[Path], list[str]]:
    """Enumerate readable inputs for GUI loading and offline diagnostics.

    MCP path authorization is separate and must precede this tolerant scan.
    """
    scanned = _scan_library_folder_with_stats(
        folder, include_manifests=include_manifests
    )
    return scanned.files, scanned.manifests, scanned.unreadable


_ORIG_FOLDER_FILES = _folder_files
_ORIG_SCAN_LIBRARY_FOLDER = scan_library_folder


def text_from(
    local: LocalText, settings: Settings, era: dict[str, Any] | None = None
) -> Text:
    """Validate a text and retain its original snapshot for deferred search views."""
    if local.text_type != "original":
        # Spec 3.6: only original text is matched in MVP.
        raise InputError(f"{local.path}: text_type {local.text_type!r} not matched")
    if era is None and (
        local.era or local.year is not None or local.year_end is not None
    ):
        # A local text's era comes from its manifest (docs/spec/m0-spec.md 7.1).
        era = {
            "kind": "manifest",
            "label": local.era,
            "from": local.year,
            "to": local.year_end,
            "year": local.year,
        }
    text = Text(local, settings, era)
    if local.path.name.lower().endswith(BUNDLE_SUFFIX):
        # Invalid note boundaries reject the whole bundle at load time. Build
        # position maps and sentence views only when a search needs them.
        note_spans(local.reference, text_options(local, settings.normalization))
    else:
        _ = text.normalized
    return text


def search_pair(
    library: Library,
    first: str,
    second: str,
    *,
    checkpoint: Checkpoint = None,
    include_records: bool = False,
    defer_records: bool = False,
    references_only: bool = False,
) -> dict[str, Any]:
    """Two-box search (spec 14.1): FIRST {A} SECOND {B}, FIRST always first."""
    if references_only and include_records:
        raise ValueError("References exclude canonical records")
    first, second = first.strip(), second.strip()
    if not first or not second:
        return {"error": "empty"}
    try:
        spec = pair_spec(first, second)
    except DslError:
        return {"error": "bad_box"}
    options = library.settings.normalization
    likely: list[dict[str, Any]] = []
    less: list[dict[str, Any]] = []
    try:
        prepared = [prepare_pattern(spec, options)]
        seconds = set(prepared[0].pattern.fixed[1].options)
        candidates = library.pattern_candidates(prepared, checkpoint)
        inputs = (text.matcher_input(library.settings) for text in candidates)
        for index, results in match_batches(
            inputs, [spec], prepared, library.settings, checkpoint
        ):
            text = candidates[index]
            if references_only:
                rows = pattern_references(
                    text, results, library.settings, {spec.id: seconds}, checkpoint
                )
            else:
                rows = _pair_rows(
                    text,
                    results,
                    library.settings,
                    seconds,
                    checkpoint,
                    include_records,
                    defer_records=defer_records,
                )
            for row in rows:
                (less if row["reasons"] else likely).append(row)
            del results
    except PatternFileError:
        return {"error": "bad_box"}
    return {"mode": "pair", "likely": likely, "less": less}


def pattern_reasons(
    result: Result,
    text: Text,
    seconds: set[str] | None,
    marks: frozenset[str],
) -> list[str]:
    """Use the same classification for displayed and reference-only rows."""
    reasons = []
    if result.kind == ADJACENT:
        reasons.append(ADJACENT)
    elif result.kind == INDETERMINATE:
        reasons.append(indeterminate_reason_code(result))
    # Only pair-like patterns have one internal slot to which both checks apply.
    if seconds is None:
        reasons.append(CLASSIFICATION_UNREVIEWED)
    elif result.slots:
        slot = result.slots[0]
        a_norm = text.normalized.text[slot.start : slot.end]
        if any(literal in a_norm for literal in seconds):
            reasons.append(SKIPS_NEARER)
        if any(mark in a_norm for mark in marks):
            reasons.append(CROSSES_CLAUSE)
    return reasons


def pattern_references(
    text: Text,
    results: list[Result],
    settings: Settings,
    spec_seconds: dict[str, set[str]],
    checkpoint: Checkpoint,
) -> Iterator[dict[str, Any]]:
    """Skip context, highlights and slot strings when a host withholds them."""
    marks = clause_delimiters(
        settings, text.local.punctuation, text.local.halfwidth_punctuation
    )
    for result in results:
        if checkpoint:
            checkpoint()
        yield {
            "id": result.result_id,
            "text_id": result.text_id,
            "title": text.title,
            "link": text.link,
            "era": text.era,
            "kind": result.kind,
            "reasons": pattern_reasons(
                result, text, spec_seconds.get(result.pattern_id), marks
            ),
        }


def _pair_rows(
    text: Text,
    results: list[Result],
    settings: Settings,
    seconds: set[str],
    checkpoint: Checkpoint,
    include_records: bool,
    *,
    defer_records: bool = False,
) -> Iterator[dict[str, Any]]:
    """Share highlights and rendered context only within the current text."""
    paired: dict[tuple[int, int], set[tuple[int, int]]] = {}
    for result in results:
        key = (result.segment.start, result.segment.end)
        paired.setdefault(key, set()).update(
            (hit.src.start, hit.src.end) for hit in result.fixed
        )
    paired_sets = {key: frozenset(spans) for key, spans in paired.items()}
    rendered: dict[tuple[int, int], tuple[str, str, str, csv_out.ContextEdges]] = {}
    marks = clause_delimiters(
        settings, text.local.punctuation, text.local.halfwidth_punctuation
    )
    for result in results:
        if checkpoint:
            checkpoint()
        key = (result.segment.start, result.segment.end)
        if key not in rendered:
            view = text.view
            before, after, edges = csv_out.context_with_edges(
                view,
                result.segment.start,
                result.segment.end,
                result.segment_src.start,
                result.segment_src.end,
            )
            rendered[key] = (
                before,
                csv_out.segment_display(
                    result,
                    view.reference,
                    paired_sets[key],
                    view.hidden,
                    paired_includes_fixed=True,
                ),
                after,
                edges,
            )
        row = _pair_row(
            result,
            text,
            paired_sets[key],
            seconds,
            marks,
            rendered=rendered[key],
        )
        if include_records:
            row["record"] = (
                DeferredResultRecord(result)
                if defer_records
                else jsonl.to_record(result)
            )
        yield row


def _pair_row(
    result: Result,
    text: Text,
    paired: frozenset[tuple[int, int]],
    seconds: set[str],
    marks: frozenset[str],
    *,
    rendered: tuple[str, str, str, csv_out.ContextEdges] | None = None,
) -> dict[str, Any]:
    view = text.view
    if rendered is None:
        before, after, edges = csv_out.context_with_edges(
            view,
            result.segment.start,
            result.segment.end,
            result.segment_src.start,
            result.segment_src.end,
        )
        segment_shown = csv_out.segment_display(
            result, view.reference, paired, view.hidden
        )
    else:
        before, segment_shown, after, edges = rendered
    reasons = pattern_reasons(result, text, seconds, marks)
    a_shown = ""
    if result.slots:
        slot = result.slots[0]
        a_shown = csv_out.shown(
            view.reference, slot.src.start, slot.src.end, view.hidden
        )
    b_shown: list[str] = []
    if result.open_slot is not None:
        b = result.open_slot.b_start.src
        b_shown = [
            csv_out.shown(view.reference, b, rep.end.src, view.hidden)
            for rep in result.open_slot.representatives
        ]
    return {
        "id": result.result_id,
        "text_id": result.text_id,
        "title": text.title,
        "link": text.link,
        "era": text.era,
        "kind": result.kind,
        "before": before,
        "segment": segment_shown,
        "after": after,
        "edges": edge_flags(
            edges, result.segment.boundary_start, result.segment.boundary_end
        ),
        "a": a_shown,
        "b": b_shown,
        "reasons": reasons,
    }


def search_words(
    library: Library,
    query: str,
    *,
    checkpoint: Checkpoint = None,
    include_records: bool = False,
    defer_records: bool = False,
    references_only: bool = False,
) -> dict[str, Any]:
    """One-box word search (spec 14.2): every sentence that satisfies the query."""
    if references_only and include_records:
        raise ValueError("References exclude canonical records")
    query = query.strip()
    if not query:
        return {"error": "empty"}
    try:
        tree = normalize_query(parse_query(query), library.settings.normalization)
    except QueryError:
        return {"error": "bad_query"}
    rows: list[dict[str, Any]] = []
    # Convert one text's records before searching the next, so record metadata
    # for the entire library is not retained beside the finished display rows.
    try:
        for text in library.candidates(candidate_term_groups(tree), checkpoint):
            if checkpoint:
                checkpoint()
            view = text.view
            title = text.title
            link = text.link
            era = text.era
            records: Iterable[
                DisplayOccurrence | DeferredOccurrenceRecord | dict[str, Any] | None
            ]
            if references_only:
                records = (
                    None
                    for _ in reference_segments(
                        tree,
                        text.normalized,
                        view.sentences,
                        checkpoint=checkpoint,
                        segment_starts=view.starts,
                    )
                )
            else:
                records = search_text(
                    tree,
                    query,
                    text.local,
                    text.normalized,
                    library.settings,
                    "sentence",
                    checkpoint=checkpoint,
                    segments=view.sentences,
                    segment_starts=view.starts,
                    display_only=not include_records,
                    defer_records=include_records and defer_records,
                )
            for record in records:
                result_id = f"r{len(rows) + 1:06d}"
                row: dict[str, Any] = {
                    "id": result_id,
                    "text_id": text.local.text_id,
                    "title": title,
                    "link": link,
                    "era": era,
                    "kind": "occurrence",
                }
                stored_record: Any = None
                if record is not None:
                    if isinstance(record, DisplayOccurrence):
                        boundary_start = record.boundary_start
                        boundary_end = record.boundary_end
                    elif isinstance(record, DeferredOccurrenceRecord):
                        boundary_start = record.boundary_start
                        boundary_end = record.boundary_end
                        stored_record = record.with_result_id(result_id)
                    else:
                        record["result_id"] = result_id
                        seg_info = record["segment"]
                        boundary_start = seg_info["boundary_start"]
                        boundary_end = seg_info["boundary_end"]
                        stored_record = record
                    before, segment_shown, after, edges = occurrence_display(
                        record, view
                    )
                    row.update(
                        before=before,
                        segment=segment_shown,
                        after=after,
                        edges=edge_flags(edges, boundary_start, boundary_end),
                        a="",
                        b=[],
                    )
                row["reasons"] = []
                if include_records:
                    row["record"] = stored_record
                rows.append(row)
    except QueryError:
        return {"error": "query_limit"}
    return {"mode": "words", "likely": rows, "less": []}
