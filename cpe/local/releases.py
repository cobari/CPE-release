"""Institute original-text releases (ZIP or XML files) converted into the text folder.

Inspected releases from NIKH, ITKC, AKS and NAHF are recognised from the first
XML root and release identity. Source-specific readers retain their own scope,
so sharing an XML shape does not grant another release the same interpretation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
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
from typing import Any

from cpe.cancellation import Checkpoint
from cpe.local.file_lock import FileBusyError, exclusive
from cpe.local.paths import is_directory_link
from cpe.local.txt import (
    BUNDLE_SUFFIX,
    MANIFEST_SUFFIX,
    InputError,
    iter_bundle_ids,
    parse_manifest_bytes,
    validate_bundle_record,
)

_SAVE_LOCK = threading.Lock()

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
        return ET.fromstring(document)
    except ET.ParseError:
        pass
    try:
        return ET.fromstring(join_surrogates(document))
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
) -> None:
    """Stage and validate all volumes and the report before replacing the work.

    Existing unrelated files and volumes absent from this input are retained.
    Legacy article files have no ownership receipt, so conflicting IDs are refused.
    `keep_existing` makes an existing target that already holds exactly these bytes
    a no-op and any other existing target a conflict; the check runs under the same
    lock as the install, so another process cannot publish between them.
    """
    contents: dict[str, str] = {}
    ids: set[str] = set()
    group_ids: dict[str, set[str]] = {}
    flat = True
    for group, records in groups.items():
        name = bundle_name(group)
        if name in contents:
            raise ReleaseError("release_existing_conflict")
        lines = []
        group_ids[name] = set()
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
            # Only native scalar fields round-trip without coercing keys or
            # containers. Reparse any more complex JSON via the ordinary reader.
            if all(
                type(k) is str and type(v) in (str, int, bool, type(None))
                for k, v in record.items()
            ):
                try:
                    validate_bundle_record(record, name)
                except InputError:
                    raise ReleaseError("release_unreadable") from None
            else:
                flat = False
            lines.append(json.dumps(record, ensure_ascii=False) + "\n")
        contents[name] = "".join(lines)
    if report is not None:
        contents["import-report.json"] = report
    _save_prepared_bundles(
        target, contents, id_prefix, group_ids, keep_existing, None, flat_records=flat
    )


def save_streamed_bundles(
    target: Path,
    volume_files: dict[str, Path],
    id_prefix: str,
    *,
    volume_ids: dict[str, set[str]] | None = None,
    report: str | None = None,
    keep_existing: bool = False,
    checkpoint: Checkpoint = None,
) -> None:
    """Install pre-staged volume files under the existing release transaction."""
    contents: dict[str, str | Path] = {}
    expected: dict[str, set[str]] | None = {} if volume_ids is not None else None
    for volume, source in volume_files.items():
        if checkpoint:
            checkpoint()
        name = bundle_name(volume)
        if name in contents or is_directory_link(source) or not source.is_file():
            raise ReleaseError("release_existing_conflict")
        if volume_ids is not None and expected is not None and volume in volume_ids:
            expected[name] = volume_ids[volume]
        contents[name] = source
    if report is not None:
        contents["import-report.json"] = report
    _save_prepared_bundles(
        target, contents, id_prefix, expected, keep_existing, checkpoint
    )


def _save_prepared_bundles(
    target: Path,
    contents: Mapping[str, str | Path],
    id_prefix: str,
    expected: Mapping[str, set[str]] | None,
    keep_existing: bool,
    checkpoint: Checkpoint,
    *,
    flat_records: bool = False,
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
        for name, content in contents.items():
            path = source_dir / name
            if isinstance(content, Path):
                _copy_content(content, path, checkpoint)
            else:
                path.write_text(content, encoding="utf-8", newline="")
            staged[name] = path
            if name.endswith(BUNDLE_SUFFIX):
                if flat_records and isinstance(content, str) and expected is not None:
                    if not _same_content(path, content, checkpoint):
                        raise ReleaseError("release_unreadable")
                    groups[name] = expected[name]
                    ids.update(expected[name])
                    continue
                found: set[str] = set()
                try:
                    for text_id in _bundle_ids(path, checkpoint):
                        if not text_id.startswith(id_prefix) or text_id in ids:
                            raise ReleaseError("release_existing_conflict")
                        ids.add(text_id)
                        found.add(text_id)
                except InputError:
                    raise ReleaseError("release_unreadable") from None
                if expected is not None and expected.get(name) != found:
                    raise ReleaseError("release_existing_conflict")
                groups[name] = found
        with _SAVE_LOCK:
            try:
                with exclusive(target.with_name(f".{target.name}.lock")):
                    current = keep_existing and _current(target, staged, checkpoint)
                    if checkpoint:
                        checkpoint()
                    if not current:
                        _install_bundles(target, staged, ids, groups, checkpoint)
            except FileBusyError:
                raise ReleaseError("local_busy") from None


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
    with _SAVE_LOCK:
        try:
            with ExitStack() as stack:
                for _, target in sorted(pairs, key=lambda pair: pair[1].name):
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


def _copy_content(source: Path, target: Path, checkpoint: Checkpoint) -> None:
    with source.open("rb") as incoming, target.open("wb") as output:
        while True:
            if checkpoint:
                checkpoint()
            chunk = incoming.read(65536)
            if not chunk:
                break
            output.write(chunk)


def _check_directory_slot(path: Path) -> None:
    """Require an existing target or .previous slot to be a real directory.

    A symlink, junction, or regular file at target or .previous would cause
    backup retirement or shutil.copytree to raise unexpected OS errors or
    disturb unrelated files instead of raising release_existing_conflict.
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
        for parent, directories, files in os.walk(target, followlinks=False):
            for name in (*directories, *files):
                if name.endswith(BUNDLE_SUFFIX):
                    _require_regular_bundle(Path(parent) / name)
            if any(is_directory_link(Path(parent) / name) for name in directories):
                raise ReleaseError("release_existing_conflict")
    _check_article_files(target, ids)
    with tempfile.TemporaryDirectory(prefix=".release-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        if target.exists():
            shutil.copytree(target, staged, symlinks=True)
        else:
            staged.mkdir()
        for name, content in contents.items():
            path = staged / name
            if is_directory_link(path) or path.is_symlink() or path.is_dir():
                raise ReleaseError("release_existing_conflict")
            if path.exists() and name.endswith(BUNDLE_SUFFIX):
                try:
                    previous_ids = set(_bundle_ids(path, checkpoint))
                except InputError:
                    raise ReleaseError("release_existing_conflict") from None
                # A same-name bundle may receive a full replacement, a superset,
                # or a subset when the importer deliberately excludes an article.
                # A disjoint set is a different volume or split part and would drop
                # every earlier article, so refuse it.
                if previous_ids and not previous_ids & group_ids[name]:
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


# Accessed only under _SAVE_LOCK. Retain IDs in order, including duplicates,
# never article text or paths. Timestamps alone cannot detect same-size edits.
_RETAINED_IDS: OrderedDict[bytes, tuple[str, ...]] = OrderedDict()


def _retained_ids(path: Path, checkpoint: Checkpoint) -> tuple[str, ...]:
    """Reuse fully validated IDs only for identical existing volume bytes."""
    if _RETAINED_IDS:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(_READ_CHUNK):
                if checkpoint:
                    checkpoint()
                digest.update(chunk)
        key = digest.digest()
        if key in _RETAINED_IDS:
            _RETAINED_IDS.move_to_end(key)
            return _RETAINED_IDS[key]

    # Hash the actual validation stream, independent of the lookup read.
    digest = hashlib.sha256()
    found = []
    for text_id in iter_bundle_ids(path, on_bytes=digest.update):
        if checkpoint:
            checkpoint()
        found.append(text_id)
    result = tuple(found)
    if len(result) <= 4096 and sum(map(len, result)) <= 65536:
        _RETAINED_IDS[digest.digest()] = result
        if len(_RETAINED_IDS) > 64:
            _RETAINED_IDS.popitem(last=False)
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
    first frees that name; a failed delete leaves only an orphan directory.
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
    """
    for manifest in target.rglob("*" + MANIFEST_SUFFIX):
        text = manifest.with_name(manifest.name.removesuffix(MANIFEST_SUFFIX))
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
    from cpe.local.titled_releases import NAHF_BY_ITEM

    if checkpoint:
        checkpoint()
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
            base = name.replace("\\", "/").rsplit("/", 1)[-1]
            if not base.lower().endswith(".xml"):
                continue
            code = base.split(".", 1)[0]
            if code in NAHF_BY_ITEM and base.startswith(f"{code}.d_"):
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
