"""Output files that are checked before writing and replaced only when complete."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from cpe.local.file_lock import exclusive
from cpe.local.paths import resolve_path


def check_prefix(prefix: Path) -> None:
    """--out is a file-name prefix; a folder or drive root has no name to extend."""
    if prefix.name in {"", ".", ".."}:
        raise IsADirectoryError(f"{prefix}: --out needs a file name prefix")


def _resolve_path(path: Path) -> Path:
    """Resolve a path and translate symlink-loop RuntimeError to OSError."""
    return resolve_path(path)


def _file_identity(path: Path) -> tuple[int, int] | None:
    """The (device, inode) of an existing file, or None when it cannot be told.

    Spelling comparison alone misses aliases: os.path.normcase folds case only on
    Windows, so on a case-insensitive macOS volume ``Out.csv`` and ``out.csv``
    name one file, and a hard link names it under any spelling. Some filesystems
    report inode 0 for every file; that value would make unrelated files equal.
    """
    try:
        status = path.stat()
    except OSError:
        return None
    if status.st_ino == 0:
        return None
    return status.st_dev, status.st_ino


@dataclass(frozen=True, slots=True)
class PreparedInputs:
    """Deduplicated input paths and file identities for repeated collision checks."""

    sources: frozenset[str]
    identities: frozenset[tuple[int, int]]


def prepare_input_collisions(
    inputs: Iterable[Path] | PreparedInputs,
) -> PreparedInputs:
    """Resolve and stat each distinct input path once for collision checks."""
    if isinstance(inputs, PreparedInputs):
        return inputs
    seen_inputs: set[str] = set()
    seen_resolved: set[str] = set()
    sources: set[str] = set()
    identities: set[tuple[int, int]] = set()
    for path in inputs:
        raw = str(path)
        if raw in seen_inputs:
            continue
        seen_inputs.add(raw)
        resolved = str(_resolve_path(path))
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        sources.add(os.path.normcase(resolved))
        identity = _file_identity(path)
        if identity is not None:
            identities.add(identity)
    return PreparedInputs(
        sources=frozenset(sources),
        identities=frozenset(identities),
    )


def check_input_collisions(
    outputs: Sequence[Path], inputs: Iterable[Path] | PreparedInputs
) -> None:
    """Keep an output replacement from destroying one of its input files."""
    prepared = prepare_input_collisions(inputs)
    if not prepared.sources and not prepared.identities:
        return
    for path in outputs:
        if os.path.normcase(str(_resolve_path(path))) in prepared.sources or (
            prepared.identities and _file_identity(path) in prepared.identities
        ):
            raise OSError(f"{path}: output path overlaps an input file")


def check_outputs(paths: Sequence[Path], *, force: bool) -> None:
    """Refuse to replace an existing output unless the caller asked for it.

    A CSV often carries a researcher's annotations; a silent rerun would lose
    them. The caller decides with --force.
    """
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            raise IsADirectoryError(f"{path} is a directory")
        if not force and (path.exists() or path.is_symlink()):
            raise FileExistsError(f"{path} already exists; use --force to replace it")


def _lock_path(path: Path) -> tuple[tuple[str, str], Path]:
    """Lock the directory entry being replaced, including a final symlink.

    The parent directory must already exist. The lock file sits in that real
    directory and is named after the folded entry name only, so every spelling
    that reaches one entry (a symlinked, case-variant or differently normalized
    directory, or a case or normalization variant of the name on a Windows or
    default macOS volume) reaches one lock file. The returned key identifies the
    directory by device and inode for the same reason. On a case-sensitive volume
    the folding only makes case-variant names exclude each other; AGENTS.md
    "Portability (Linux, macOS, Windows)" already forbids creating such names.
    """
    directory = _resolve_path(path.parent)
    name = unicodedata.normalize("NFC", path.name).casefold()
    identity = _file_identity(directory)
    place = (
        f"{identity[0]}:{identity[1]}"
        if identity is not None
        else os.path.normcase(str(directory))
    )
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    return (place, name), directory / f".cpe-output-{digest}.lock"


def _hide_lock(path: Path) -> None:
    """Keep a lock file out of an ordinary Windows folder view.

    It must stay on disk (see ``exclusive``) beside the reader's own exports,
    and a leading dot hides it only on other systems.
    """
    if sys.platform == "win32":
        import ctypes

        hidden = 0x2
        ctypes.windll.kernel32.SetFileAttributesW(str(path), hidden)


@contextmanager
def staged(paths: Sequence[Path], *, force: bool = True) -> Iterator[list[Path]]:
    """Paths to write first; targets are replaced only after every writer returns.

    Existing outputs stay at their paths, untouched, while the writers run, so a
    writer that fails or a process killed mid-write leaves the researcher's files
    where they were. Only after the block returns is each previous file moved to
    a temporary backup name and replaced at once; if any backup or replacement
    fails, every output already handled is put back, so the set is published
    whole or not at all. Cleanup failures are not part of the result. Every
    output's restoration is attempted; failed restores report backup paths.

    ``force=False`` is checked again inside the output lock, both before the
    writers run and just before publishing. The earlier ``check_outputs`` call
    remains an early failure, but a process that does not take these locks could
    create the file while the caller computes or writes its results; the inner
    checks close that window. Per-path locks also exclude publishers whose output
    sets only partially overlap.

    A process killed while publishing can leave a ``.backup-`` file; it is never
    deleted by a later run, so the previous set can be restored by hand.
    """
    paths = tuple(paths)
    if not paths:
        yield []
        return
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
    locks = sorted(_lock_path(path) for path in paths)
    if len({key for key, _ in locks}) != len(paths):
        raise ValueError("output paths must be distinct")
    with ExitStack() as stack:
        for _, lock_path in locks:
            stack.enter_context(exclusive(lock_path))
            _hide_lock(lock_path)
        check_outputs(paths, force=force)
        temporary: list[Path] = []
        backups: list[tuple[Path | None, Path]] = []
        stamp = f"{os.getpid()}-{time.time_ns()}"
        try:
            for path in paths:
                handle, created = tempfile.mkstemp(
                    dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
                )
                os.close(handle)
                temporary.append(Path(created))
            yield temporary
            check_outputs(paths, force=force)
            # A previous file leaves its path only right before its replacement.
            # Moving it aside before the writers ran would leave the output
            # absent, and only under a hidden backup name, for the whole write
            # if the process were killed.
            for temporary_path, path in zip(temporary, paths, strict=True):
                if path.exists() or path.is_symlink():
                    backup_path = path.with_name(f".{path.name}.backup-{stamp}")
                    path.rename(backup_path)
                    backups.append((backup_path, path))
                else:
                    backups.append((None, path))
                os.replace(temporary_path, path)
        except BaseException as failure:
            restore_errors = []
            for backup, path in backups:
                try:
                    if backup is None:
                        path.unlink(missing_ok=True)
                    else:
                        os.replace(backup, path)
                except OSError as error:
                    detail = f"{path}: {error}"
                    if backup is not None:
                        detail += f" (previous output: {backup})"
                    restore_errors.append(detail)
            if restore_errors:
                raise OSError(
                    f"output rollback failed after {failure}; "
                    + "; ".join(restore_errors)
                ) from failure
            raise
        else:
            for backup, _ in backups:
                if backup is not None:
                    # Publication already succeeded; a failed cleanup must not
                    # turn the whole output set into a reported failure.
                    try:
                        backup.unlink(missing_ok=True)
                    except OSError:
                        pass
        finally:
            for temporary_path in temporary:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
