"""Institute original-text releases (ZIP or XML files) converted into the text folder.

Inspected releases from NIKH, ITKC, AKS and NAHF are recognised from the first
XML root and release identity. Source-specific readers retain their own scope,
so sharing an XML shape does not grant another release the same interpretation.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import IO, Any

from cpe.cancellation import Checkpoint
from cpe.http import MAX_XML_DEPTH as MAX_XML_DEPTH
from cpe.http import XmlDepthError
from cpe.http import parse_xml_bounded as parse_xml_bounded
from cpe.local.file_lock import FileBusyError, exclusive
from cpe.local.paths import is_directory_link, resolve_path
from cpe.local.txt import (
    BUNDLE_SUFFIX,
    MANIFEST_SUFFIX,
    InputError,
    _unique_object,
    iter_bundle_ids,
    parse_bundle_id_line,
    parse_manifest_bytes,
    validate_bundle_record,
)


@dataclass(frozen=True)
class ValidatedBundle:
    """A spooled JSONL bundle validated as it was written, bound to its SHA-256."""

    path: Path
    ordered_ids: tuple[str, ...]
    sha256: bytes
    size: int
    flat: bool


_BUNDLE_JSON_ENCODE = json.JSONEncoder(ensure_ascii=False).encode
_FLAT_SCALAR_TYPES = frozenset((str, int, bool, type(None)))


def _is_flat_record(record: Mapping[str, Any]) -> bool:
    for key, value in record.items():
        if type(key) is not str or type(value) not in _FLAT_SCALAR_TYPES:
            return False
    return True


def _validate_and_encode_record(
    record: Mapping[str, Any], name: str
) -> tuple[bool, str]:
    flat = _is_flat_record(record)
    if flat:
        try:
            validate_bundle_record(record, name)
        except InputError:
            raise ReleaseError("release_unreadable") from None
    return flat, _BUNDLE_JSON_ENCODE(record) + "\n"


class ValidatedBundleWriter:
    """Validate flat bundle records and hash bytes while streaming to a spool file."""

    def __init__(self, path: Path, name: str, id_prefix: str) -> None:
        self._path = path
        self._name = name
        self._id_prefix = id_prefix
        self._stream: IO[bytes] | None = None
        self._opened = False
        self._digest = hashlib.sha256()
        self._size = 0
        self._ordered_ids: list[str] = []
        self._flat = True

    def _ensure_open(self) -> IO[bytes]:
        if self._stream is None:
            self._stream = self._path.open("ab" if self._opened else "wb")
            self._opened = True
        return self._stream

    def release_fd(self) -> None:
        """Close the open file descriptor without finalizing the bundle."""
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def write_record(self, record: Mapping[str, Any]) -> None:
        text_id = record.get("text_id")
        if not isinstance(text_id, str) or not text_id.startswith(self._id_prefix):
            raise ReleaseError("release_existing_conflict")
        is_flat, line = _validate_and_encode_record(record, self._name)
        if not is_flat:
            self._flat = False
        encoded = line.encode("utf-8")
        self._ensure_open().write(encoded)
        self._digest.update(encoded)
        self._size += len(encoded)
        self._ordered_ids.append(text_id)

    def close(self) -> ValidatedBundle:
        self.release_fd()
        return ValidatedBundle(
            self._path,
            tuple(self._ordered_ids),
            self._digest.digest(),
            self._size,
            self._flat,
        )

    def __enter__(self) -> ValidatedBundleWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.release_fd()


@dataclass
class _TargetLockEntry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiters: int = 0


_TARGET_LOCKS_GUARD = threading.Lock()
_TARGET_LOCKS: dict[str, _TargetLockEntry] = {}
_ACTIVE_SAVE_LOCKS = 0


class _SaveLockStatus:
    """Read-only view of whether any per-target publication lock is held.

    Validation helpers run before acquiring a target lock so disk parsing never
    blocks other threads targeting the same work folder.
    """

    def locked(self) -> bool:
        with _TARGET_LOCKS_GUARD:
            return _ACTIVE_SAVE_LOCKS > 0


_SAVE_LOCK = _SaveLockStatus()


def _target_lock_key(target: Path) -> str:
    """Canonical in-process lock key for a work directory target.

    Resolving the parent handles symlinks and relative segments even when target
    does not yet exist; leaving target.name unresolved keeps a symlinked target
    slot distinct from its link target so conflict checks still see it.

    Two spellings that open the same `.lock` file must give one key. Otherwise
    both threads pass the in-process lock, and the second `exclusive` call
    locks that file through another descriptor and reports local_busy instead
    of waiting. normcase folds case on Windows and nothing on POSIX. macOS
    volumes are case- and normalization-insensitive by default, so `Work` and
    `work`, or the NFC and NFD spellings of a Hangul name, are one folder there
    and the key is folded to match. On a case-sensitive APFS volume this also
    joins two distinct folders under one key, which only makes them wait for
    each other.
    """
    try:
        parent = resolve_path(target.parent)
    except OSError:
        parent = target.parent.absolute()
    key = os.path.normcase(str(parent / target.name))
    if sys.platform == "darwin":
        key = unicodedata.normalize("NFD", unicodedata.normalize("NFD", key).casefold())
    return key


@contextmanager
def _target_locks(targets: Iterable[Path]) -> Iterator[None]:
    """Acquire per-target in-process locks in deterministic canonical order.

    Serializes concurrent in-process publications to the same work folder while
    allowing independent work folders to run in parallel. Deterministic sorting
    prevents lock-order deadlocks across overlapping multi-work publishes, and
    reference counting drops idle entries so path keys do not accumulate.
    """
    global _ACTIVE_SAVE_LOCKS
    keys = sorted(
        {_target_lock_key(target) for target in targets},
        key=lambda key: (key.casefold(), key),
    )
    entries: list[tuple[str, _TargetLockEntry]] = []
    acquired: list[tuple[str, _TargetLockEntry]] = []
    with _TARGET_LOCKS_GUARD:
        for key in keys:
            entry = _TARGET_LOCKS.get(key)
            if entry is None:
                entry = _TargetLockEntry()
                _TARGET_LOCKS[key] = entry
            entry.waiters += 1
            entries.append((key, entry))
    try:
        for key, entry in entries:
            entry.lock.acquire()
            with _TARGET_LOCKS_GUARD:
                _ACTIVE_SAVE_LOCKS += 1
            acquired.append((key, entry))
        yield
    finally:
        for _key, entry in reversed(acquired):
            with _TARGET_LOCKS_GUARD:
                _ACTIVE_SAVE_LOCKS -= 1
            entry.lock.release()
        with _TARGET_LOCKS_GUARD:
            for key, entry in entries:
                entry.waiters -= 1
                if entry.waiters == 0 and _TARGET_LOCKS.get(key) is entry:
                    del _TARGET_LOCKS[key]


# A release ZIP is read into memory member by member. These bounds stop a damaged
# or hostile archive from exhausting the window; they are well above the largest
# inspected institute volume. The Sillok release 15053647 is 143 MB compressed but
# 853 MB of XML across 673 members, so the total bound is 1 GiB; members are still
# read one at a time and each stays under the 32 MiB member bound.
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_STANDALONE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
MAX_COMPRESSION_RATIO = 100
_READ_CHUNK = 64 * 1024
_WHITESPACE_RUN = re.compile(r"[ \t\r\n]+")


def strip_xml_indentation(value: str | None) -> str:
    """Remove every [ \\t\\r\\n] run containing a newline in linear time.

    Inline space runs without a newline (including separators inserted for
    kspace markers) are preserved verbatim. Matching [ \\t\\r\\n]+ once per
    run avoids quadratic backtracking on long whitespace runs without newlines.
    """
    if not value or "\n" not in value:
        return value or ""
    return _WHITESPACE_RUN.sub(
        lambda match: "" if "\n" in match.group(0) else match.group(0), value
    )


def strip_note_brackets(note: str) -> str:
    """Drop the 【 】 that enclose a whole note.

    Brackets that only begin and end the note as two separate groups, as in
    【甲】乙【丙】, belong to its text and stay.
    """
    if not (note.startswith("【") and note.endswith("】")):
        return note
    depth = 0
    for char in note[:-1]:
        depth += (char == "【") - (char == "】")
        if depth == 0:
            return note
    return note[1:-1]


# ZIP opening and decompression errors only, never publication errors.
ZIP_READ_ERRORS = (
    OSError,
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    NotImplementedError,
    RuntimeError,
    EOFError,
    zlib.error,
)


_FileStamp = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class _BundleReceipt:
    stamp: _FileStamp
    ids: set[str]


_receipts: ContextVar[dict[Path, _BundleReceipt] | None] = ContextVar(
    "bundle_receipts", default=None
)


@contextmanager
def _capture_bundle_receipts() -> Iterator[dict[Path, _BundleReceipt]]:
    """Use receipts only within the batch operation that created its staging files."""
    receipts: dict[Path, _BundleReceipt] = {}
    token = _receipts.set(receipts)
    try:
        yield receipts
    finally:
        _receipts.reset(token)


def _bundle_stamp(path: Path) -> _FileStamp | None:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def is_release_member(name: str) -> bool:
    """A ZIP member that can hold a release XML document.

    macOS writes its resource forks under __MACOSX/ and as ._name companions. They
    are not release text, and __MACOSX sorts before ordinary folders, so keeping
    them would make the first XML look unreadable.
    """
    normalized = name.replace("\\", "/")
    if normalized.endswith("/") or not normalized.lower().endswith(".xml"):
        return False
    parts = normalized.split("/")
    if "__MACOSX" in parts:
        return False
    return not parts[-1].startswith("._")


class ReleaseError(ValueError):
    """A file that is not a readable release; `code` is the page's catalog suffix."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class ReleaseControl:
    """Thread-safe progress and cancellation, independent of the import lock."""

    cancel: threading.Event = field(default_factory=threading.Event)
    _lock: Any = field(default_factory=threading.Lock, repr=False)
    _progress: dict[str, Any] = field(
        default_factory=lambda: {
            "phase": "waiting",
            "received": 0,
            "total": 0,
            "member": "",
            "done_files": 0,
            "total_files": 0,
            "size_known": False,
        }
    )

    def checkpoint(self) -> None:
        if self.cancel.is_set():
            raise ReleaseError("release_cancelled")

    def update(self, **values: Any) -> None:
        self.checkpoint()
        with self._lock:
            self._progress.update(values)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {**self._progress, "cancelling": self.cancel.is_set()}


def _member_path(info: zipfile.ZipInfo) -> str:
    name = info.filename.replace(chr(92), "/")
    parts = name.split("/")
    if (
        not name
        or name.startswith("/")
        or ".." in parts
        or ":" in name
        or chr(0) in info.orig_filename
        or stat.S_ISLNK(info.external_attr >> 16)
    ):
        raise ReleaseError("release_unreadable")
    return "/".join(part for part in parts if part and part != ".")


def _check_duplicate_members(members: Iterable[zipfile.ZipInfo]) -> None:
    seen: set[str] = set()
    for count, info in enumerate(members, 1):
        if count > MAX_ARCHIVE_ENTRIES:
            raise ReleaseError("release_large")
        normalized = _member_path(info)
        if not normalized or normalized in seen:
            raise ReleaseError("release_unreadable")
        seen.add(normalized)


def read_zip_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
    total_remaining: int,
    checkpoint: Checkpoint = None,
) -> bytes:
    """Bound actual member reads and expansion before allocating the next chunk."""
    _member_path(info)
    if len(archive.infolist()) > MAX_ARCHIVE_ENTRIES:
        raise ReleaseError("release_large")
    limit = min(max_bytes, total_remaining)
    if limit < 0 or info.file_size > limit:
        raise ReleaseError("release_large")
    data = bytearray()
    with archive.open(info) as stream:
        while True:
            if checkpoint:
                checkpoint()
            chunk = stream.read(min(_READ_CHUNK, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit or (
                len(data) > 1024 * 1024
                and len(data) > MAX_COMPRESSION_RATIO * info.compress_size
            ):
                raise ReleaseError("release_large")
    if checkpoint:
        checkpoint()
    return bytes(data)


def documents(
    path: Path,
    *,
    checkpoint: Checkpoint = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> Generator[bytes, None, None]:
    """The XML documents in name order, with bounded reads and no extraction."""
    try:
        if checkpoint:
            checkpoint()
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                _check_duplicate_members(archive.infolist())
                members = [
                    info
                    for info in archive.infolist()
                    if is_release_member(info.filename)
                ]
                if sum(info.file_size for info in members) > MAX_TOTAL_BYTES:
                    raise ReleaseError("release_large")
                remaining = MAX_TOTAL_BYTES
                if progress:
                    progress(0, len(members), "")
                for index, info in enumerate(
                    sorted(members, key=lambda item: item.filename), 1
                ):
                    if checkpoint:
                        checkpoint()
                    data = read_zip_member(
                        archive,
                        info,
                        max_bytes=MAX_MEMBER_BYTES,
                        total_remaining=remaining,
                        checkpoint=checkpoint,
                    )
                    remaining -= len(data)
                    if progress:
                        progress(index, len(members), info.filename)
                    yield data
        else:
            if path.stat().st_size > MAX_STANDALONE_BYTES:
                raise ReleaseError("release_large")
            if progress:
                progress(0, 1, path.name)
            standalone = bytearray()
            with path.open("rb") as stream:
                while True:
                    if checkpoint:
                        checkpoint()
                    chunk = stream.read(
                        min(_READ_CHUNK, MAX_STANDALONE_BYTES + 1 - len(standalone))
                    )
                    if not chunk:
                        break
                    standalone.extend(chunk)
                    if len(standalone) > MAX_STANDALONE_BYTES:
                        raise ReleaseError("release_large")
            if progress:
                progress(1, 1, path.name)
            yield bytes(standalone)
        if checkpoint:
            checkpoint()
    except InterruptedError:
        raise
    except ZIP_READ_ERRORS:
        raise ReleaseError("release_unreadable") from None


ReleaseDocument = bytes | tuple[bytes, ET.Element]


def unpack_document(document: ReleaseDocument) -> tuple[bytes, ET.Element]:
    """Keep original bytes for provenance and reuse the routing parse when present."""
    if isinstance(document, bytes):
        return document, parse(document)
    return document


def parse(document: bytes) -> ET.Element:
    try:
        # A DOCTYPE may name an external DTD (history.dtd), which is never fetched:
        # ElementTree does not load external DTDs or entities.
        return parse_xml_bounded(document)
    except XmlDepthError:
        raise ReleaseError("release_unreadable") from None
    except ET.ParseError:
        pass
    except (LookupError, ValueError):
        # An encoding the parser cannot decode is not a ParseError: an unknown name
        # raises LookupError and a multi-byte one (EUC-KR) ValueError. Either would
        # stop cpe.local.batch `import_directory` at this file.
        raise ReleaseError("release_unreadable") from None
    try:
        return parse_xml_bounded(join_surrogates(document))
    except ET.ParseError:
        raise ReleaseError("release_unreadable") from None


# Digits are bounded so that a malformed reference never reaches int() unbounded.
_CHAR_REF = re.compile(rb"&#(x[0-9A-Fa-f]{1,6}|[0-9]{1,7});")


def _code_point(reference: bytes) -> int:
    return int(reference[1:], 16) if reference.startswith(b"x") else int(reference)


def join_surrogates(document: bytes) -> bytes:
    """The document with each UTF-16 surrogate pair of character references joined.

    Some releases write a character outside the Basic Multilingual Plane as two
    references, &#55381;&#56892; for U+2563C (조선왕조실록 15053647). XML forbids
    surrogate references, so without this the whole document is unreadable. Only a
    high surrogate directly followed by a low one is joined; a lone surrogate is left
    as it is and the document stays unreadable.
    """
    parts: list[bytes] = []
    last = 0
    references = list(_CHAR_REF.finditer(document))
    for high, low in zip(references, references[1:], strict=False):
        if high.start() < last or high.end() != low.start():
            continue
        first, second = _code_point(high.group(1)), _code_point(low.group(1))
        if 0xD800 <= first <= 0xDBFF and 0xDC00 <= second <= 0xDFFF:
            joined = 0x10000 + (first - 0xD800) * 0x400 + (second - 0xDC00)
            parts += [document[last : high.start()], b"&#%d;" % joined]
            last = low.end()
    parts.append(document[last:])
    return b"".join(parts)


def save_bundles(
    target: Path,
    groups: dict[str, list[dict[str, Any]]],
    id_prefix: str,
    *,
    report: str | None = None,
    keep_existing: bool = False,
    excluded_ids: frozenset[str] = frozenset(),
) -> None:
    """Stage and validate all volumes and the report before replacing the work.

    Existing unrelated files and volumes absent from this input are retained.
    Their IDs must be disjoint from both accepted and explicitly excluded IDs.
    Legacy article files have no ownership receipt, so conflicting IDs are refused.
    `keep_existing` makes an existing target that already holds exactly these bytes
    a no-op and any other existing target a conflict; the check runs under the same
    lock as the install, so another process cannot publish between them.
    """
    contents: dict[str, str] = {}
    ids: set[str] = set()
    group_ids: dict[str, set[str]] = {}
    ordered_ids: dict[str, tuple[str, ...]] = {}
    flat = True
    for group, records in groups.items():
        name = bundle_name(group)
        if name in contents:
            raise ReleaseError("release_existing_conflict")
        lines = []
        group_ids[name] = set()
        record_ids: list[str] = []
        for original in records:
            record = dict(original)
            text_id = record.get("text_id")
            if (
                not isinstance(text_id, str)
                or not text_id.startswith(id_prefix)
                or text_id in ids
            ):
                raise ReleaseError("release_existing_conflict")
            ids.add(text_id)
            group_ids[name].add(text_id)
            record_ids.append(text_id)
            is_flat, line = _validate_and_encode_record(record, name)
            if not is_flat:
                flat = False
            lines.append(line)
        ordered_ids[name] = tuple(record_ids)
        contents[name] = "".join(lines)
    if report is not None:
        contents["import-report.json"] = report
    _save_prepared_bundles(
        target,
        contents,
        id_prefix,
        group_ids,
        keep_existing,
        None,
        flat_records=flat,
        ordered_expected=ordered_ids,
        excluded_ids=excluded_ids,
    )


def save_streamed_bundles(
    target: Path,
    volume_files: Mapping[str, Path | ValidatedBundle],
    id_prefix: str,
    *,
    volume_ids: dict[str, set[str]] | None = None,
    excluded_ids: frozenset[str] = frozenset(),
    report: str | None = None,
    keep_existing: bool = False,
    checkpoint: Checkpoint = None,
) -> None:
    """Install pre-staged volume files under the existing release transaction."""
    contents: dict[str, str | Path | ValidatedBundle] = {}
    expected: dict[str, set[str]] | None = {} if volume_ids is not None else None
    for volume, source in volume_files.items():
        if checkpoint:
            checkpoint()
        name = bundle_name(volume)
        source_path = source.path if isinstance(source, ValidatedBundle) else source
        if (
            name in contents
            or is_directory_link(source_path)
            or not source_path.is_file()
        ):
            raise ReleaseError("release_existing_conflict")
        if volume_ids is not None and expected is not None and volume in volume_ids:
            expected[name] = volume_ids[volume]
        contents[name] = source
    if report is not None:
        contents["import-report.json"] = report
    _save_prepared_bundles(
        target,
        contents,
        id_prefix,
        expected,
        keep_existing,
        checkpoint,
        excluded_ids=excluded_ids,
    )


def _write_encoded_content(
    content: str, target: Path, checkpoint: Checkpoint
) -> tuple[bytes, int]:
    encoded = content.encode("utf-8")
    digest = hashlib.sha256(encoded).digest()
    with target.open("wb") as output:
        for offset in range(0, len(encoded), 65536):
            if checkpoint:
                checkpoint()
            output.write(encoded[offset : offset + 65536])
    return digest, len(encoded)


def _copy_and_validate_bundle(
    source: Path,
    target: Path,
    id_prefix: str,
    seen_ids: set[str],
    checkpoint: Checkpoint,
) -> tuple[bytes, int, set[str], tuple[str, ...]]:
    digest = hashlib.sha256()
    total = 0
    found: set[str] = set()
    ordered: list[str] = []
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    with source.open("rb") as incoming, target.open("wb") as output:
        for number, raw in enumerate(incoming, 1):
            if checkpoint:
                checkpoint()
            digest.update(raw)
            total += len(raw)
            output.write(raw)
            text_id = parse_bundle_id_line(source, number, raw, decoder)
            if text_id is None:
                continue
            if not text_id.startswith(id_prefix) or text_id in seen_ids:
                raise ReleaseError("release_existing_conflict")
            seen_ids.add(text_id)
            found.add(text_id)
            ordered.append(text_id)
    return digest.digest(), total, found, tuple(ordered)


def _save_prepared_bundles(
    target: Path,
    contents: Mapping[str, str | Path | ValidatedBundle],
    id_prefix: str,
    expected: Mapping[str, set[str]] | None,
    keep_existing: bool,
    checkpoint: Checkpoint,
    *,
    flat_records: bool = False,
    ordered_expected: Mapping[str, tuple[str, ...]] | None = None,
    excluded_ids: frozenset[str] = frozenset(),
) -> None:
    """Copy and validate new bytes before taking the publication lock."""
    if checkpoint:
        checkpoint()
    # The verified bytes and final staged work must be on the same volume to
    # move files directly. A caller-owned input can change after validation.
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".release-input-", dir=target.parent
    ) as tmp:
        source_dir = Path(tmp)
        staged: dict[str, Path] = {}
        groups: dict[str, set[str]] = {}
        ids: set[str] = set()
        prewarm: list[tuple[bytes, int, tuple[str, ...]]] = []
        for name, content in contents.items():
            path = source_dir / name
            is_bundle = name.endswith(BUNDLE_SUFFIX)
            if isinstance(content, ValidatedBundle):
                content_digest, content_size = _copy_content(
                    content.path, path, checkpoint
                )
                staged[name] = path
                if is_bundle:
                    if content.flat:
                        if (
                            content_digest != content.sha256
                            or content_size != content.size
                        ):
                            raise ReleaseError("release_unreadable")
                        found_valid: set[str] = set()
                        for text_id in content.ordered_ids:
                            if not text_id.startswith(id_prefix) or text_id in ids:
                                raise ReleaseError("release_existing_conflict")
                            ids.add(text_id)
                            found_valid.add(text_id)
                        if expected is not None and name in expected:
                            if expected[name] != found_valid:
                                raise ReleaseError("release_existing_conflict")
                        groups[name] = found_valid
                        prewarm.append(
                            (content_digest, content_size, content.ordered_ids)
                        )
                        continue
            elif isinstance(content, Path):
                if is_bundle:
                    try:
                        (
                            content_digest,
                            content_size,
                            found,
                            ordered_tuple,
                        ) = _copy_and_validate_bundle(
                            content, path, id_prefix, ids, checkpoint
                        )
                    except InputError:
                        raise ReleaseError("release_unreadable") from None
                    staged[name] = path
                    if expected is not None and expected.get(name) != found:
                        raise ReleaseError("release_existing_conflict")
                    groups[name] = found
                    prewarm.append((content_digest, content_size, ordered_tuple))
                    continue
                content_digest, content_size = _copy_content(content, path, checkpoint)
                staged[name] = path
            else:
                content_digest, content_size = _write_encoded_content(
                    content, path, checkpoint
                )
                staged[name] = path
                if is_bundle and flat_records and expected is not None:
                    groups[name] = expected[name]
                    ids.update(expected[name])
                    if ordered_expected is not None and name in ordered_expected:
                        prewarm.append(
                            (content_digest, content_size, ordered_expected[name])
                        )
                    continue
            if is_bundle:
                found = set()
                ordered_found: list[str] = []
                try:
                    for text_id in _bundle_ids(path, checkpoint):
                        if not text_id.startswith(id_prefix) or text_id in ids:
                            raise ReleaseError("release_existing_conflict")
                        ids.add(text_id)
                        found.add(text_id)
                        ordered_found.append(text_id)
                except InputError:
                    raise ReleaseError("release_unreadable") from None
                if expected is not None and expected.get(name) != found:
                    raise ReleaseError("release_existing_conflict")
                groups[name] = found
                prewarm.append((content_digest, content_size, tuple(ordered_found)))
        # Reserve excluded IDs for the locked check of all retained files.
        # A preflight scan would miss a volume restored from the backup.
        if not ids.isdisjoint(excluded_ids):
            raise ReleaseError("release_existing_conflict")
        ids.update(excluded_ids)
        with _target_locks((target,)):
            try:
                with exclusive(target.with_name(f".{target.name}.lock")):
                    current = keep_existing and _current(target, staged, checkpoint)
                    if checkpoint:
                        checkpoint()
                    if not current:
                        _install_bundles(target, staged, ids, groups, checkpoint)
            except FileBusyError:
                raise ReleaseError("local_busy") from None
        for bundle_digest, bundle_size, bundle_ids in prewarm:
            _store_retained_ids(bundle_digest, bundle_ids, bundle_size)


def publish_works(staged: Iterable[Path], folder: Path) -> None:
    """Move staged work folders into folder together, or leave folder unchanged.

    Each staged folder was written by save_bundles with keep_existing, so the
    same rule applies to its destination: one that already holds exactly the
    staged files stays as it is, and any other existing destination is a
    conflict. Every destination lock is held, in name order as in
    cpe.local.batch `_destination_locks`, and every destination is checked before
    the first move; a failed move moves the earlier ones back. Checking one
    destination after another's move would leave the earlier works published
    when a later one conflicts, which is the partial import this prevents.
    """
    pairs = [(work, folder / work.name) for work in staged]
    with _target_locks(target for _, target in pairs):
        try:
            with ExitStack() as stack:
                for _, target in sorted(
                    pairs, key=lambda pair: (pair[1].name.casefold(), pair[1].name)
                ):
                    stack.enter_context(
                        exclusive(target.with_name(f".{target.name}.lock"))
                    )
                moves = [
                    (work, target)
                    for work, target in pairs
                    if not _current(
                        target, {path.name: path for path in work.iterdir()}
                    )
                ]
                moved: list[tuple[Path, Path]] = []
                try:
                    for work, target in moves:
                        work.rename(target)
                        moved.append((work, target))
                except OSError:
                    for work, target in reversed(moved):
                        try:
                            target.rename(work)
                        except OSError:
                            # The original failure is what the caller reports.
                            pass
                    raise
        except FileBusyError:
            raise ReleaseError("local_busy") from None


def _same_content(
    path: Path, content: str | Path, checkpoint: Checkpoint = None
) -> bool:
    if isinstance(content, Path):
        if path.stat().st_size != content.stat().st_size:
            return False
        with path.open("rb") as first, content.open("rb") as second:
            while chunk := first.read(65536):
                if checkpoint:
                    checkpoint()
                if chunk != second.read(65536):
                    return False
            return not second.read(1)
    expected = content.encode("utf-8")
    if path.stat().st_size != len(expected):
        return False
    with path.open("rb") as stream:
        for offset in range(0, len(expected), 65536):
            if checkpoint:
                checkpoint()
            if stream.read(65536) != expected[offset : offset + 65536]:
                return False
        return not stream.read(1)


def _copy_content(
    source: Path, target: Path, checkpoint: Checkpoint
) -> tuple[bytes, int]:
    digest = hashlib.sha256()
    total = 0
    with source.open("rb") as incoming, target.open("wb") as output:
        while True:
            if checkpoint:
                checkpoint()
            chunk = incoming.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
            output.write(chunk)
    return digest.digest(), total


def _check_directory_slot(path: Path) -> None:
    """Require an existing target or .previous slot to be a real directory.

    A symlink, junction, or regular file at target or .previous would cause
    backup retirement or staging to raise unexpected OS errors or disturb
    unrelated files instead of raising release_existing_conflict.
    """
    if is_directory_link(path) or path.is_symlink():
        raise ReleaseError("release_existing_conflict")
    if path.exists() and not path.is_dir():
        raise ReleaseError("release_existing_conflict")


def _current(
    target: Path, contents: Mapping[str, str | Path], checkpoint: Checkpoint = None
) -> bool:
    """Whether target already holds exactly `contents`, restoring a stopped install.

    Called while the target's lock is held: another process publishing the same
    folder renames the old one to `.previous` and back, so inspecting that fixed
    name without the lock could move a folder still being published.
    """
    backup = target.with_name(f".{target.name}.previous")
    _check_directory_slot(target)
    _check_directory_slot(backup)
    if backup.exists():
        if target.exists():
            _retire_backup(backup)
            if backup.exists():
                raise ReleaseError("release_existing_conflict")
        else:
            backup.rename(target)
    if not target.exists():
        return False
    if (
        not target.is_dir()
        or {path.name for path in target.iterdir()} != contents.keys()
        or any(
            (target / name).is_symlink()
            or not (target / name).is_file()
            or not _same_content(target / name, value, checkpoint)
            for name, value in contents.items()
        )
    ):
        raise ReleaseError("release_existing_conflict")
    return True


def _require_regular_bundle(path: Path) -> None:
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            return
    except OSError:
        pass
    raise ReleaseError("release_existing_conflict")


_HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EXDEV", "EOPNOTSUPP", "ENOTSUP", "ENOSYS", "EPERM", "EACCES")
    if (code := getattr(errno, name, None)) is not None
)
_HARDLINK_UNSUPPORTED_WINERRORS = frozenset((1, 50))


def _raise_walk_error(error: OSError) -> None:
    raise error


def _stage_existing_tree(
    target: Path,
    staged: Path,
    skip_top_names: set[str],
    checkpoint: Checkpoint,
) -> None:
    """Stage unchanged files from target via hard links, falling back to copy2.

    Hard-linking avoids copying every retained bundle byte on incremental
    updates; incoming files are installed via Path.replace, so linked inodes are
    never mutated in place. Top-level entries in skip_top_names are omitted
    because contents will install their replacements directly. Symlinks stay
    symlinks so staging matches shutil.copytree(..., symlinks=True).
    """
    staged.mkdir()
    dir_stats: list[tuple[Path, Path]] = [(target, staged)]
    allow_link = True
    # A directory that cannot be listed must raise here. os.walk skips it by
    # default, which leaves its staged copy empty: the swap in _install_bundles
    # then publishes the target without those files and moves the originals into
    # the backup that _retire_backup deletes. Raising before the swap lets the
    # TemporaryDirectory in _install_bundles remove the partial staged tree and
    # leaves target untouched; cpe.local.release_jobs `convert_release` reports
    # the OSError as release_write_failed.
    for parent, directories, files in os.walk(
        target, followlinks=False, onerror=_raise_walk_error
    ):
        if checkpoint:
            checkpoint()
        parent_path = Path(parent)
        rel = parent_path.relative_to(target)
        is_root = rel == Path(".")
        dst_parent = staged if is_root else staged / rel
        if is_root and skip_top_names:
            directories[:] = [
                name
                for name in directories
                if os.path.normcase(name) not in skip_top_names
            ]
        for name in directories:
            src_dir = parent_path / name
            dst_dir = dst_parent / name
            if src_dir.is_symlink():
                os.symlink(os.readlink(src_dir), dst_dir)
            else:
                dst_dir.mkdir()
                dir_stats.append((src_dir, dst_dir))
        for name in files:
            if is_root and os.path.normcase(name) in skip_top_names:
                continue
            if checkpoint:
                checkpoint()
            src_file = parent_path / name
            dst_file = dst_parent / name
            if src_file.is_symlink():
                os.symlink(os.readlink(src_file), dst_file)
                continue
            if allow_link:
                try:
                    os.link(src_file, dst_file)
                    continue
                except OSError as error:
                    winerror = getattr(error, "winerror", None)
                    if (
                        error.errno in _HARDLINK_UNSUPPORTED_ERRNOS
                        or winerror in _HARDLINK_UNSUPPORTED_WINERRORS
                    ):
                        allow_link = False
            shutil.copy2(src_file, dst_file)
    for src_dir, dst_dir in reversed(dir_stats):
        shutil.copystat(src_dir, dst_dir, follow_symlinks=False)


def _install_bundles(
    target: Path,
    contents: Mapping[str, Path],
    ids: set[str],
    group_ids: dict[str, set[str]],
    checkpoint: Checkpoint = None,
) -> None:
    backup = target.with_name(f".{target.name}.previous")
    _check_directory_slot(target)
    _check_directory_slot(backup)
    if backup.exists():
        if target.exists():
            # A published target plus a leftover backup means only the old copy's
            # deletion failed; the target is the newer result. Retire the backup
            # instead of refusing every later import.
            _retire_backup(backup)
            if backup.exists():
                raise ReleaseError("release_existing_conflict")
        else:
            # A stopped process may have moved the old work before publishing the
            # new one. Restore it before starting another import.
            backup.rename(target)
    if target.is_dir():
        # A directory that cannot be listed must raise here, as in
        # _stage_existing_tree. Skipping it would pass a directory link or a
        # non-regular bundle inside it that staging, listing it once the error
        # clears, then copies into the published work.
        for parent, directories, files in os.walk(
            target, followlinks=False, onerror=_raise_walk_error
        ):
            for name in (*directories, *files):
                if name.endswith(BUNDLE_SUFFIX):
                    _require_regular_bundle(Path(parent) / name)
            if any(is_directory_link(Path(parent) / name) for name in directories):
                raise ReleaseError("release_existing_conflict")
    _check_article_files(target, ids)
    replaced_names: set[str] = set()
    if target.exists():
        for name in contents:
            existing = target / name
            if (
                is_directory_link(existing)
                or existing.is_symlink()
                or existing.is_dir()
            ):
                raise ReleaseError("release_existing_conflict")
            if existing.exists():
                if name.endswith(BUNDLE_SUFFIX):
                    try:
                        previous_ids = set(_retained_ids(existing, checkpoint))
                    except InputError:
                        raise ReleaseError("release_existing_conflict") from None
                    # A same-name bundle may receive a full replacement, a superset,
                    # or a subset when the importer deliberately excludes an article.
                    # A disjoint set is a different volume or split part and would drop
                    # every earlier article, so refuse it.
                    if previous_ids and not previous_ids & group_ids[name]:
                        raise ReleaseError("release_existing_conflict")
                replaced_names.add(os.path.normcase(name))
    with tempfile.TemporaryDirectory(prefix=".release-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        if target.exists():
            _stage_existing_tree(target, staged, replaced_names, checkpoint)
        else:
            staged.mkdir()
        for name, content in contents.items():
            path = staged / name
            if is_directory_link(path) or path.is_symlink() or path.is_dir():
                raise ReleaseError("release_existing_conflict")
            if checkpoint:
                checkpoint()
            content.replace(path)
        seen = set(ids)
        for bundle in staged.glob("*" + BUNDLE_SUFFIX):
            _require_regular_bundle(bundle)
            if bundle.name in contents:
                continue  # Already validated in the private input directory.
            try:
                bundle_ids = _retained_ids(bundle, checkpoint)
            except InputError:
                continue
            for text_id in bundle_ids:
                if text_id in seen:
                    raise ReleaseError("release_existing_conflict")
                seen.add(text_id)
        receipts = _receipts.get()
        prepared_receipts = {}
        if receipts is not None:
            for name, verified in group_ids.items():
                stamp = _bundle_stamp(staged / name)
                if stamp is not None:
                    prepared_receipts[target / name] = _BundleReceipt(stamp, verified)
        if checkpoint:
            checkpoint()
        _check_directory_slot(target)
        _check_directory_slot(backup)
        if target.exists():
            target.rename(backup)
        try:
            staged.rename(target)
        except OSError:
            if backup.exists():
                backup.rename(target)
            raise
        if receipts is not None:
            receipts.update(prepared_receipts)
        if backup.exists():
            _retire_backup(backup)
    # After publication, so a refused install leaves the parent folder as it was.
    _remove_abandoned_backups(target)


_RETAINED_IDS_LOCK = threading.Lock()
_RETAINED_IDS_MAX_ENTRIES = 2048
_RETAINED_IDS_MAX_ENTRY_IDS = 4096
_RETAINED_IDS_MAX_ENTRY_CHARS = 65536
_RETAINED_IDS_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_UNCACHEABLE_STAMPS_MAX = 256

# Guarded by _RETAINED_IDS_LOCK (held only for in-memory dict ops, never I/O).
# Retain IDs in order, including duplicates, never article text or paths.
# Timestamps alone cannot detect same-size edits, so lookups verify SHA-256.
_RETAINED_IDS: OrderedDict[bytes, tuple[str, ...]] = OrderedDict()
_RETAINED_CACHE_REF: int = id(_RETAINED_IDS)
_RETAINED_ENTRY_META: dict[bytes, tuple[int | None, int]] = {}
_RETAINED_SIZE_COUNTS: dict[int, int] = {}
_RETAINED_UNKNOWN_SIZES: int = 0
_RETAINED_TOTAL_BYTES: int = 0
_UNCACHEABLE_STAMPS: OrderedDict[_FileStamp, None] = OrderedDict()


def _retained_entry_bytes(ids: tuple[str, ...]) -> int:
    """Estimated in-memory footprint for one cached bundle's digest and IDs."""
    return 128 + len(ids) * 64 + sum(map(len, ids)) * 2


def _sync_retained_cache_locked() -> None:
    """Reconcile size and byte counters if _RETAINED_IDS was cleared or replaced."""
    global _RETAINED_CACHE_REF, _RETAINED_UNKNOWN_SIZES, _RETAINED_TOTAL_BYTES
    current_ref = id(_RETAINED_IDS)
    if current_ref == _RETAINED_CACHE_REF and len(_RETAINED_ENTRY_META) == len(
        _RETAINED_IDS
    ):
        return
    _RETAINED_CACHE_REF = current_ref
    if not _RETAINED_IDS:
        _RETAINED_ENTRY_META.clear()
        _RETAINED_SIZE_COUNTS.clear()
        _RETAINED_UNKNOWN_SIZES = 0
        _RETAINED_TOTAL_BYTES = 0
        _UNCACHEABLE_STAMPS.clear()
        return
    old_meta = _RETAINED_ENTRY_META.copy()
    _RETAINED_ENTRY_META.clear()
    _RETAINED_SIZE_COUNTS.clear()
    _RETAINED_UNKNOWN_SIZES = 0
    _RETAINED_TOTAL_BYTES = 0
    for key, ids in _RETAINED_IDS.items():
        prev = old_meta.get(key)
        file_size = prev[0] if prev is not None else None
        entry_bytes = _retained_entry_bytes(ids)
        _RETAINED_ENTRY_META[key] = (file_size, entry_bytes)
        _RETAINED_TOTAL_BYTES += entry_bytes
        if file_size is None:
            _RETAINED_UNKNOWN_SIZES += 1
        else:
            _RETAINED_SIZE_COUNTS[file_size] = (
                _RETAINED_SIZE_COUNTS.get(file_size, 0) + 1
            )


def _can_hit_retained_cache(file_size: int | None, stamp: _FileStamp | None) -> bool:
    """Whether a SHA-256 pre-read could match an entry in _RETAINED_IDS.

    Returning False skips the separate lookup read and falls through to the
    single-pass validation stream, so a false negative never weakens byte
    verification.
    """
    with _RETAINED_IDS_LOCK:
        _sync_retained_cache_locked()
        if not _RETAINED_IDS:
            return False
        if stamp is not None and stamp in _UNCACHEABLE_STAMPS:
            return False
        if file_size is None or _RETAINED_UNKNOWN_SIZES > 0:
            return True
        return file_size in _RETAINED_SIZE_COUNTS


def _lookup_retained_ids(key: bytes) -> tuple[str, ...] | None:
    with _RETAINED_IDS_LOCK:
        _sync_retained_cache_locked()
        result = _RETAINED_IDS.get(key)
        if result is not None:
            _RETAINED_IDS.move_to_end(key)
        return result


def _store_retained_ids(
    digest: bytes,
    ids: tuple[str, ...],
    file_size: int | None,
    stamp: _FileStamp | None = None,
) -> None:
    """Insert validated bundle IDs under entry-count and memory-budget caps."""
    global _RETAINED_UNKNOWN_SIZES, _RETAINED_TOTAL_BYTES
    if (
        len(ids) > _RETAINED_IDS_MAX_ENTRY_IDS
        or sum(map(len, ids)) > _RETAINED_IDS_MAX_ENTRY_CHARS
    ):
        if stamp is not None:
            with _RETAINED_IDS_LOCK:
                _sync_retained_cache_locked()
                _UNCACHEABLE_STAMPS[stamp] = None
                _UNCACHEABLE_STAMPS.move_to_end(stamp)
                while len(_UNCACHEABLE_STAMPS) > _UNCACHEABLE_STAMPS_MAX:
                    _UNCACHEABLE_STAMPS.popitem(last=False)
        return
    entry_bytes = _retained_entry_bytes(ids)
    if entry_bytes > _RETAINED_IDS_MAX_TOTAL_BYTES:
        return
    with _RETAINED_IDS_LOCK:
        _sync_retained_cache_locked()
        if stamp is not None:
            _UNCACHEABLE_STAMPS.pop(stamp, None)
        if digest in _RETAINED_IDS:
            prev_size, prev_bytes = _RETAINED_ENTRY_META.pop(digest, (None, 0))
            _RETAINED_TOTAL_BYTES -= prev_bytes
            if prev_size is None:
                _RETAINED_UNKNOWN_SIZES = max(0, _RETAINED_UNKNOWN_SIZES - 1)
            else:
                remaining = _RETAINED_SIZE_COUNTS.get(prev_size, 0) - 1
                if remaining > 0:
                    _RETAINED_SIZE_COUNTS[prev_size] = remaining
                else:
                    _RETAINED_SIZE_COUNTS.pop(prev_size, None)
        _RETAINED_IDS[digest] = ids
        _RETAINED_IDS.move_to_end(digest)
        _RETAINED_ENTRY_META[digest] = (file_size, entry_bytes)
        _RETAINED_TOTAL_BYTES += entry_bytes
        if file_size is None:
            _RETAINED_UNKNOWN_SIZES += 1
        else:
            _RETAINED_SIZE_COUNTS[file_size] = (
                _RETAINED_SIZE_COUNTS.get(file_size, 0) + 1
            )
        while _RETAINED_IDS and (
            len(_RETAINED_IDS) > _RETAINED_IDS_MAX_ENTRIES
            or _RETAINED_TOTAL_BYTES > _RETAINED_IDS_MAX_TOTAL_BYTES
        ):
            evicted_key, _ = _RETAINED_IDS.popitem(last=False)
            ev_size, ev_bytes = _RETAINED_ENTRY_META.pop(evicted_key, (None, 0))
            _RETAINED_TOTAL_BYTES -= ev_bytes
            if ev_size is None:
                _RETAINED_UNKNOWN_SIZES = max(0, _RETAINED_UNKNOWN_SIZES - 1)
            else:
                remaining = _RETAINED_SIZE_COUNTS.get(ev_size, 0) - 1
                if remaining > 0:
                    _RETAINED_SIZE_COUNTS[ev_size] = remaining
                else:
                    _RETAINED_SIZE_COUNTS.pop(ev_size, None)


def _retained_ids(path: Path, checkpoint: Checkpoint) -> tuple[str, ...]:
    """Reuse fully validated IDs only for identical existing volume bytes."""
    stamp = _bundle_stamp(path)
    file_size = stamp[2] if stamp is not None else None
    if file_size is None:
        try:
            file_size = path.stat().st_size
        except OSError:
            file_size = None

    if _can_hit_retained_cache(file_size, stamp):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(_READ_CHUNK):
                if checkpoint:
                    checkpoint()
                digest.update(chunk)
        cached = _lookup_retained_ids(digest.digest())
        if cached is not None:
            return cached

    # Hash the actual validation stream, independent of the lookup read.
    digest = hashlib.sha256()
    read_size = 0

    def record_bytes(chunk: bytes) -> None:
        nonlocal read_size
        read_size += len(chunk)
        digest.update(chunk)

    found = []
    for text_id in iter_bundle_ids(path, on_bytes=record_bytes):
        if checkpoint:
            checkpoint()
        found.append(text_id)
    result = tuple(found)
    _store_retained_ids(digest.digest(), result, read_size, stamp)
    return result


def _bundle_ids(path: Path, checkpoint: Checkpoint) -> Generator[str, None, None]:
    for text_id in iter_bundle_ids(path):
        if checkpoint:
            checkpoint()
        yield text_id


def _retire_backup(backup: Path) -> None:
    """Move a published backup out of its fixed name, then delete it.

    Windows can keep a just-replaced directory busy (antivirus, indexer). Deleting
    it in place would report a failed import after the new text is already
    published, and would leave the fixed name to block the next import. Renaming
    first frees that name; a failed delete leaves only an orphan directory, which
    _remove_abandoned_backups deletes in a later install once this process has
    exited. The orphan name must keep the form that function matches.
    """
    orphan = backup.with_name(f"{backup.name}.{os.getpid()}.{time.time_ns()}")
    try:
        backup.rename(orphan)
    except OSError:
        return
    try:
        shutil.rmtree(orphan, ignore_errors=True)
    except OSError:
        # Cleanup is not part of the import's result.
        pass


# The part _retire_backup appends to `.<target>.previous`: `.<pid>.<time_ns>`.
_ORPHAN_STAMP = re.compile(r"([0-9]+)\.[0-9]+")


def _remove_abandoned_backups(target: Path) -> None:
    """Delete target's orphan backups left by processes that have exited.

    Called with target's lock held. Every _retire_backup call for target runs
    under that lock, so no install is renaming or deleting these meanwhile.
    Only a real directory named exactly `.<target name>.previous.<pid>.<ns>`
    is matched, compared case-sensitively: the live target, the fixed
    `.previous` slot that _install_bundles restores, other works' backups and
    any other folder never match, and a link with that name is left rather
    than followed. A backup whose process is still running, this one included,
    is left: a handle that made its delete fail (antivirus, indexer) may still
    be open, and a later run retries. Failures leave the directory in place and
    never fail the install, whose work is already published.
    """
    prefix = re.escape(f".{target.name}.previous.")
    remove_abandoned_folders(target.parent, re.compile(prefix + _ORPHAN_STAMP.pattern))


def remove_abandoned_folders(parent: Path, pattern: re.Pattern[str]) -> None:
    """Delete folders whose name matches pattern and whose process has exited.

    The pattern's first group is the process ID in the name.
    """
    try:
        with os.scandir(parent) as entries:
            candidates = [
                (entry, found)
                for entry in entries
                if (found := pattern.fullmatch(entry.name))
            ]
    except OSError:
        return
    for entry, stamp in candidates:
        path = Path(entry.path)
        try:
            if not entry.is_dir(follow_symlinks=False) or is_directory_link(path):
                continue
        except OSError:
            continue
        if _process_running(int(stamp.group(1))):
            continue
        try:
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def _process_running(pid: int) -> bool:
    """Whether pid may be a running process; any doubt answers True.

    A reused pid of an exited process also answers True, which only keeps its
    backup longer. On Windows os.kill(pid, 0) would terminate the process, so
    the process handle is queried instead.
    """
    if pid <= 0 or pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        synchronize = 0x00100000
        query_limited_information = 0x1000
        error_invalid_parameter = 87
        wait_object_0 = 0
        if pid > 0xFFFFFFFF:
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(
            synchronize | query_limited_information, False, pid
        )
        if not handle:
            # Access denied and other refusals mean the process exists.
            return ctypes.get_last_error() != error_invalid_parameter
        try:
            result: int = kernel32.WaitForSingleObject(handle, 0)
            return result != wait_object_0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def bundle_name(group: str) -> str:
    """The file name save_bundles gives a group's bundle."""
    name = re.sub(r"[^a-z0-9]+", "-", group.lower()).strip("-") or "texts"
    return f"{name}{BUNDLE_SUFFIX}"


def _check_article_files(target: Path, ids: set[str]) -> None:
    """A matching ID is a conflict, not proof that the importer owns the file.

    Manifests are parsed by cpe.local.txt `parse_manifest_bytes`, the reader the
    library loads them with; a stricter reader here would miss an ID the library
    accepts (a manifest saved with a UTF-8 BOM) and let the import duplicate it.
    A manifest that reader refuses is skipped: the library skips its text too,
    so its ID never reaches the search.

    A directory that cannot be listed raises instead of being skipped, as in
    _stage_existing_tree: a skipped directory's conflicting manifest would be
    staged and published once the listing error clears. Path.rglob has no
    error hook and skips such directories, so this walks with os.walk and
    keeps rglob's default matching: names compared with os.path.normcase
    (case-insensitive on Windows only), symlinked directories not descended.
    """
    if not target.is_dir():
        return
    suffix = os.path.normcase(MANIFEST_SUFFIX)
    for parent, directories, files in os.walk(
        target, followlinks=False, onerror=_raise_walk_error
    ):
        for name in (*directories, *files):
            if not os.path.normcase(name).endswith(suffix):
                continue
            stem = name[: -len(MANIFEST_SUFFIX)]
            if not stem or stem in {".", ".."}:
                continue
            manifest = Path(parent) / name
            text = manifest.with_name(stem)
            try:
                content = parse_manifest_bytes(manifest, manifest.read_bytes())
            except (OSError, InputError):
                continue
            text_id = content.get("text_id")
            if isinstance(text_id, str) and text_id in ids and text.is_file():
                raise ReleaseError("release_existing_conflict")


def import_release(
    path: Path,
    folder: Path,
    *,
    checkpoint: Checkpoint = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, object]:
    """Convert a release into folder; {book, articles, folder} for the status line."""
    from cpe.local.titled_releases import NAHF_BY_ITEM, nahf_member_code

    if checkpoint:
        checkpoint()
    if path.is_file() and path.suffix.lower() == ".csv":
        from cpe.aks.diary_csv import import_csv

        return import_csv(path, folder, checkpoint=checkpoint)
    nahf_codes: set[str] = set()
    if path.is_file() and zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as archive:
                _check_duplicate_members(archive.infolist())
                names = archive.namelist()
        except ZIP_READ_ERRORS:
            # is_zipfile() only reads the end record; a damaged archive that still
            # passes it must reach the caller as an unreadable release, not as a
            # raw ZIP exception the page does not translate.
            raise ReleaseError("release_unreadable") from None
        for name in names:
            code = nahf_member_code(name)
            if code is not None:
                nahf_codes.add(code)
        if nahf_codes and (
            len(nahf_codes) > 1 or next(iter(nahf_codes)) not in {"dh", "jo", "jb"}
        ):
            from cpe.local.titled_releases import import_nahf_zip

            return import_nahf_zip(
                path, folder, checkpoint=checkpoint, progress=progress
            )
    with closing(documents(path, checkpoint=checkpoint, progress=progress)) as reader:
        first = next(reader, None)
        if first is None:
            raise ReleaseError("release_empty")
        root = parse(first)
        tag = root.tag
        book_name = root.get("name")
        identity = (
            (root.findtext("기사/AA20_NO") or "").strip()
            if tag == "자료"
            else root.get("id", "")
        )
        found: Iterable[ReleaseDocument] = chain(((first, root),), reader)
        del first, root
        if tag == "금위영등록":
            from cpe.aks import importer as aks

            return aks.import_documents(found, folder)
        if tag in ("어영청등록", "훈국등록"):
            from cpe.aks import register as aks_register

            return aks_register.import_register(
                found, folder, aks_register.DIRECT_PROFILES[tag]
            )
        if tag == "자료":
            # Inspected AKS escaped-article releases share the outer wrapper;
            # the explicit AA20_NO prefix selects the reader. Any unlisted
            # prefix falls through to the Jangyongyeong reader, which refuses it
            # with release_unknown rather than reinterpreting it.
            if identity.startswith("23335_"):
                from cpe.aks import sunmuyeong

                return sunmuyeong.import_documents(found, folder)
            from cpe.aks import register as aks_register

            for prefix, profile in aks_register.ESCAPED_PREFIX_PROFILES.items():
                if identity.startswith(prefix):
                    return aks_register.import_register(found, folder, profile)
            from cpe.aks import jangyongyeong

            return jangyongyeong.import_documents(found, folder)
        if tag == "아이템":
            from cpe.itkc import release as itkc

            return itkc.import_documents(found, folder)
        if tag == "item" or re.match(r"level\d+$", tag):
            if identity == "muds" or identity.startswith(
                (
                    "muds_",
                    "dh.d_",
                    "dh.k_",
                    "dh.m_",
                    "jb.",
                    "jo.",
                    *tuple(f"{code}." for code in NAHF_BY_ITEM),
                )
            ):
                from cpe.local import titled_releases

                return titled_releases.import_documents(found, folder)
            from cpe.nikh import importer as nikh

            saryo = book_name in (
                "한국사료총서",
                "法令集",
            ) or identity.startswith(("sa_", "jlawb_"))
            return nikh.import_documents_streamed(
                found, folder, saryo=saryo, checkpoint=checkpoint
            )
        raise ReleaseError("release_unknown")
