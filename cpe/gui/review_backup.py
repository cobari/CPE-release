"""Bounded UTF-8 JSON backups for the desktop review notebook."""

from __future__ import annotations

import json
from collections.abc import Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

SCHEMA = "cpe.review-backup/1"
ARCHIVE_SCHEMA = "cpe.review-backup/2"
MAX_PART_BYTES = 20 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_ITEMS = 100_000

_HEADER = b'{"schema":"' + ARCHIVE_SCHEMA.encode("ascii") + b'","parts":[\n'
_FOOTER = b"\n]}\n"
_PREFIX = b'{"schema":"' + SCHEMA.encode("ascii") + b'","candidates":['
_MIDDLE = b'],"searches":['
_END = b"]}"
_EMPTY_BYTES = len(_PREFIX + _MIDDLE + _END)


class BackupLimit(ValueError):
    """An entry, part or whole archive exceeds a restore limit."""


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class Archive:
    """Retain the exact validated bytes across the save and overwrite dialogs."""

    parts: tuple[bytes, ...]
    candidates: int
    searches: int

    def write(self, stream: BinaryIO) -> None:
        if len(self.parts) == 1:
            stream.write(self.parts[0])
            stream.write(b"\n")
            return
        stream.write(_HEADER)
        for index, part in enumerate(self.parts):
            if index:
                stream.write(b",\n")
            stream.write(part)
        stream.write(_FOOTER)

    def as_mapping(self) -> dict[str, Any]:
        parts = [json.loads(part) for part in self.parts]
        if len(parts) == 1:
            return dict(parts[0])
        return {"schema": ARCHIVE_SCHEMA, "parts": parts}


def prepare(
    entries: Iterable[tuple[str, Mapping[str, Any]]], *, max_items: int
) -> Archive:
    """Pack whole entries into bounded parts, preserving order within each list."""
    parts: list[bytes] = []
    groups: dict[str, list[bytes]] = {"candidate": [], "search": []}
    totals = {"candidate": 0, "search": 0}
    part_bytes = _EMPTY_BYTES
    count = total_bytes = 0

    def finish_part() -> None:
        nonlocal part_bytes, count, total_bytes
        part = b"".join(
            (
                _PREFIX,
                b",".join(groups["candidate"]),
                _MIDDLE,
                b",".join(groups["search"]),
                _END,
            )
        )
        total_bytes += len(part) + (2 if parts else 0)
        if total_bytes > MAX_ARCHIVE_BYTES:
            raise BackupLimit("review archive exceeds byte limit")
        parts.append(part)
        groups["candidate"].clear()
        groups["search"].clear()
        part_bytes = _EMPTY_BYTES
        count = 0

    for kind, entry in entries:
        if sum(totals.values()) >= MAX_ARCHIVE_ITEMS:
            raise BackupLimit("review archive exceeds item limit")
        item = _encode(entry)
        if _EMPTY_BYTES + len(item) + 1 > MAX_PART_BYTES:
            raise BackupLimit("single review entry exceeds part limit")
        group = groups[kind]
        # Each part must also fit by itself as a version-1 file with a final LF.
        if (
            count >= max_items
            or part_bytes + bool(group) + len(item) + 1 > MAX_PART_BYTES
        ):
            finish_part()
        part_bytes += bool(group) + len(item)
        group.append(item)
        count += 1
        totals[kind] += 1
    finish_part()
    envelope_bytes = 1 if len(parts) == 1 else len(_HEADER) + len(_FOOTER)
    if total_bytes + envelope_bytes > MAX_ARCHIVE_BYTES:
        raise BackupLimit("review archive exceeds byte limit")
    return Archive(tuple(parts), totals["candidate"], totals["search"])


def mapping_parts(data: Any) -> Iterator[Any]:
    """Accept the same single or multipart shape as the on-disk archive."""
    if not isinstance(data, Mapping) or data.get("schema") != ARCHIVE_SCHEMA:
        if isinstance(data, Mapping) and len(_encode(data)) > MAX_PART_BYTES:
            raise BackupLimit("review backup exceeds byte limit")
        yield data
        return
    parts = data.get("parts")
    if not isinstance(parts, list) or len(parts) < 2:
        raise ValueError("invalid review archive")
    size = len(_HEADER) + len(_FOOTER) + 2 * (len(parts) - 1)
    for part in parts:
        _require_nonempty_part(part)
        encoded_size = len(_encode(part))
        size += encoded_size
        if encoded_size > MAX_PART_BYTES or size > MAX_ARCHIVE_BYTES:
            raise BackupLimit("review archive exceeds byte limit")
        yield part


def _require_nonempty_part(part: Any) -> None:
    if not isinstance(part, Mapping) or not (
        part.get("candidates") or part.get("searches")
    ):
        raise ValueError("empty review archive part")


def read_file(path: Path) -> Generator[Any, None, None]:
    """Keep file errors distinct from SQLite storage failures during import."""
    try:
        if not path.is_file():
            raise ValueError("not a review backup file")
        if path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise BackupLimit("review archive exceeds byte limit")
        with path.open("rb") as stream:
            yield from read_parts(stream)
    except OSError as error:
        raise ValueError("cannot read review backup file") from error


def read_parts(stream: BinaryIO) -> Iterator[Any]:
    """Read one JSON document with a bounded decoder for each version-2 part."""
    first = stream.readline(MAX_PART_BYTES + 1)
    if first.removeprefix(b"\xef\xbb\xbf") not in (_HEADER, _HEADER[:-1] + b"\r\n"):
        payload = first + stream.read(MAX_PART_BYTES + 1 - len(first))
        if len(payload) > MAX_PART_BYTES:
            raise BackupLimit("review backup exceeds byte limit")
        data = json.loads(payload.decode("utf-8-sig"))
        if isinstance(data, Mapping) and data.get("schema") == ARCHIVE_SCHEMA:
            yield from mapping_parts(data)
        else:
            yield data
        return
    # A physical line boundary in the archive cannot occur inside an entry.
    # The encoder escapes embedded newlines, including those in research notes.
    size = len(first)
    count = 0
    while True:
        # The longest separator is a comma followed by CRLF. Count the raw
        # bytes against the archive limit before removing the separator.
        line = stream.readline(MAX_PART_BYTES + 3)
        size += len(line)
        if size > MAX_ARCHIVE_BYTES:
            raise BackupLimit("review archive exceeds byte limit")
        more = line.endswith((b",\n", b",\r\n"))
        ending = 2 if line.endswith(b"\r\n") else 1
        payload = line[: -(ending + int(more))]
        if len(payload) > MAX_PART_BYTES:
            raise BackupLimit("review backup part exceeds byte limit")
        if not line.endswith(b"\n"):
            raise ValueError("invalid review archive part")
        part = json.loads(payload.decode("utf-8"))
        _require_nonempty_part(part)
        yield part
        count += 1
        if not more:
            break
    trailer = stream.read(len(_FOOTER) + 1)
    if count < 2 or trailer not in (_FOOTER[1:], _FOOTER[1:-1] + b"\r\n"):
        raise ValueError("invalid review archive ending")
    if size + len(trailer) > MAX_ARCHIVE_BYTES:
        raise BackupLimit("review archive exceeds byte limit")
