"""Institute for the Translation of Korean Classics original-text XML releases.

ITKC publishes edited originals on data.go.kr as ZIPs of XML with Korean element
names (checked on 2026-10-10 with the 고전원문 release 15022432, 古芸堂筆記): one
document per volume under 아이템 > 레벨1 (the work: titles, author with life years) >
레벨2 (volume) > 레벨3 (piece), each piece's text in 본문정보/내용/단락. The researcher
downloads the ZIP; this module writes the pieces, one per bundle line, into the
open text folder, which is then searched as local text (docs/decisions.md "Research
use through the tool: which terms matter").

What is source text:
- 단락 text, including <고유명사> (names) and the text a <주석> wraps: 주석 marks the
  source characters a collation note is about, and the note itself sits apart in
  주석정보, which is left out;
- <원주>: the original interlinear note, which the release writes inside 【 】; it is
  written between note markers instead, so it stays a barrier (spec 2.5);
- left out: 해설정보 (the modern edition's 범례 and introduction), 주석정보,
  연계정보 (links to the translation), <페이지> page markers.
These editions punctuate with fullwidth modern marks (，。：“”), so 。 is read as a
full stop (the manifest default), unlike the 句讀 。 of ITKC's database originals.
"""

from __future__ import annotations

import json
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.itkc.client import FIELD_DATA_ID
from cpe.itkc.search_cli import make_link
from cpe.local.releases import (
    ReleaseDocument,
    ReleaseError,
    ValidatedBundle,
    ValidatedBundleWriter,
    bundle_name,
    save_bundles,
    save_streamed_bundles,
    strip_note_brackets,
    strip_xml_indentation,
    unpack_document,
)

NOTE_OPEN, NOTE_CLOSE = "〘", "〙"
REPORT_NAME = "import-report.json"
_LEVEL = re.compile(r"레벨\d+$")
# Skipped inside a paragraph: page markers and line breaks carry no text.
_SILENT = frozenset({"페이지", "br"})
_ALLOWED_CONTAINERS = frozenset({"고유명사", "주석"})
HALFWIDTH_MARKS = frozenset(",｡")


class _UnknownElementError(ValueError):
    """An unrecognized element; `reason` is the code the import report records."""

    def __init__(self, tag: str, reason: str = "unsupported_inline") -> None:
        super().__init__(f"{reason}: {tag}")
        self.tag = tag
        self.reason = reason


@dataclass(frozen=True)
class Author:
    name: str
    born: int | None
    died: int | None


@dataclass(frozen=True)
class Piece:
    piece_id: str
    titles: list[str]
    text: str
    author: Author | None
    # The volume (레벨2) id; one bundle file is written per volume.
    volume: str


@dataclass(frozen=True)
class Release:
    work_id: str
    book: str
    collection: str
    pieces: list[Piece]
    # Pieces left out whole, with the reason and element that excluded them.
    skipped: list[dict[str, str]] = field(default_factory=list)


def _title(level: ET.Element, kind: str | None = None) -> str:
    for title in level.findall("메타정보/제목정보/제목"):
        if kind is None or title.get("type") == kind:
            return strip_xml_indentation("".join(title.itertext())).strip(" \t\r\n")
    return ""


def _year(element: ET.Element | None) -> int | None:
    value = (element.get("서기년", "") if element is not None else "").strip()
    # isascii() + isdecimal(): restrict to ASCII digits and cap length before int().
    if not value or len(value) > 1000 or not (value.isascii() and value.isdecimal()):
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return None if parsed in (0, 9999) else parsed


def _author(level: ET.Element) -> Author | None:
    person = level.find("메타정보/저자정보/저자")
    if person is None:
        return None
    name = (person.findtext("한자성명") or person.findtext("한글성명") or "").strip(
        " \t\r\n"
    )
    if not name:
        return None
    return Author(name, _year(person.find("생년")), _year(person.find("몰년")))


def _inline(element: ET.Element) -> str:
    parts = [element.text or ""]
    for child in element:
        if child.tag == "원주":
            note = strip_note_brackets(_inline(child).strip(" \t\r\n"))
            # Note markers do not nest. An inner note keeps its place in other
            # brackets, as in the NIKH releases.
            note = note.replace(NOTE_OPEN, "〔").replace(NOTE_CLOSE, "〕")
            parts.append(NOTE_OPEN + note + NOTE_CLOSE)
        elif child.tag in _SILENT:
            pass
        elif child.tag == "kh.td":
            # Cells are inline in the source. A space keeps them apart after
            # strip_xml_indentation removes line breaks; a newline here would be
            # deleted and glue the cell to the next character.
            parts.append(_inline(child) + " ")
        elif child.tag in _ALLOWED_CONTAINERS:
            parts.append(_inline(child))
        else:
            raise _UnknownElementError(child.tag)
        parts.append(child.tail or "")
    return strip_xml_indentation("".join(parts))


def _pieces(
    level: ET.Element,
    titles: list[str],
    author: Author | None,
    out: list[Piece],
    skipped: list[dict[str, str]],
    volume: str,
) -> None:
    title = _title(level)
    here = [*titles, title] if title else titles
    own = _author(level)
    if own is not None and author is not None and own.name == author.name:
        # Pieces name their writer without life years; the work's entry has them.
        own = author
    body = level.find("본문정보/내용")
    if body is not None:
        try:
            # Only paragraphs are body text. An unrecognized child could hold text
            # or join neighbors, so the piece is left out whole rather than read
            # around it, and the report says why.
            unknown = [
                child.tag for child in body if child.tag not in ("단락", "단락제목")
            ]
            if unknown:
                raise _UnknownElementError(unknown[0], "unsupported_body_element")
            for paragraph in body:
                if any(
                    mark in part
                    for part in paragraph.itertext()
                    for mark in (NOTE_OPEN, NOTE_CLOSE)
                ):
                    # The markers would turn source text into a note, or leave a
                    # note open and keep the whole volume from loading.
                    raise _UnknownElementError(paragraph.tag, "note_marker_in_source")
            paragraphs = [_inline(p).strip(" \t\r\n") for p in body]
            text = "\n".join(p for p in paragraphs if p)
            if text:
                out.append(
                    Piece(level.get("id", ""), here, text, own or author, volume)
                )
        except _UnknownElementError as error:
            # Articles with unresolved or unknown elements are excluded whole to
            # prevent silent deletion and joining of distinct characters; the
            # import report counts them instead of reporting a clean run.
            skipped.append(
                {
                    "id": level.get("id", ""),
                    "reason": error.reason,
                    "element": error.tag,
                }
            )
    for child in level:
        if _LEVEL.match(child.tag):
            _pieces(child, here, own or author, out, skipped, volume)


def read_documents(found: Iterable[ReleaseDocument]) -> Release:
    """The work, titles and pieces of a release, and the pieces left out."""
    works: dict[str, tuple[str, Author | None]] = {}
    pieces: list[Piece] = []
    skipped: list[dict[str, str]] = []
    collection = ""
    for document in found:
        _, root = unpack_document(document)
        if root.tag != "아이템":
            raise ReleaseError("release_unknown")
        collection = collection or root.get("name", "")
        for work in root:
            if not _LEVEL.match(work.tag):
                continue
            work_id = work.get("id", "")
            # Only the work's first document carries its titles and author; the
            # volume documents repeat the id alone.
            title = _title(work, "한자서명") or _title(work)
            if title:
                works[work_id] = (title, _author(work))
            book, author = works.setdefault(work_id, ("", None))
            for volume in work:
                if _LEVEL.match(volume.tag):
                    _pieces(
                        volume,
                        [],
                        author,
                        pieces,
                        skipped,
                        volume.get("id", ""),
                    )
    if len(works) > 1:
        raise ReleaseError("release_multiple_works")
    if not pieces:
        raise ReleaseError("release_empty")
    work_id = next(iter(works), "itkc")
    work_author = works.get(work_id, ("", None))[1]
    if work_author is not None:
        pieces = [
            Piece(
                piece.piece_id,
                piece.titles,
                piece.text,
                work_author
                if piece.author is None or piece.author.name == work_author.name
                else piece.author,
                piece.volume,
            )
            for piece in pieces
        ]
    return Release(
        work_id,
        works.get(work_id, ("", None))[0],
        collection,
        pieces,
        skipped,
    )


def _resolve_author(
    piece_author: Author | None, work_author: Author | None
) -> Author | None:
    if work_author is not None and (
        piece_author is None or piece_author.name == work_author.name
    ):
        return work_author
    return piece_author


def _piece_record(
    piece: Piece, book: str, edition: str, work_author: Author | None = None
) -> dict[str, Any]:
    titles = piece.titles
    if book and not (titles and titles[0].startswith(book)):
        titles = [book, *titles]
    record: dict[str, Any] = {
        "text_id": "itkc:" + piece.piece_id,
        "title": " · ".join(titles),
        "source": make_link({FIELD_DATA_ID: piece.piece_id}),
        "edition": edition,
        "note_open": NOTE_OPEN,
        "note_close": NOTE_CLOSE,
    }
    if any(mark in piece.text for mark in HALFWIDTH_MARKS):
        # Some editions punctuate with halfwidth , and ｡ (嶺南人物考); they are
        # read as punctuation like the NIKH releases (spec 3.9).
        record["halfwidth_punctuation"] = True
    author = _resolve_author(piece.author, work_author)
    if author is not None and (author.born or author.died):
        # The writer's life, the only date these releases give a piece.
        record["era"] = author.name
        record["year"] = author.born or author.died
        if author.born and author.died:
            record["year_end"] = author.died
    record["text"] = piece.text
    return record


def _work_edition(collection: str) -> str:
    return " ".join(part for part in ("한국고전번역원", collection) if part)


def _target_dir(folder: Path, work_id: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", work_id.removeprefix("ITKC_").lower()).strip("-")
    return folder / f"itkc-{slug}"


def save(
    work_id: str,
    book: str,
    collection: str,
    pieces: list[Piece],
    folder: Path,
    *,
    report: str | None = None,
) -> Path:
    """One text bundle per volume under folder/itkc-<work>/ (spec 7.1)."""
    target = _target_dir(folder, work_id)
    edition = _work_edition(collection)
    groups: dict[str, list[dict[str, Any]]] = {}
    for piece in pieces:
        groups.setdefault(piece.volume, []).append(_piece_record(piece, book, edition))
    save_bundles(target, groups, "itkc:", report=report)
    return target


def _report_content(book: str, accepted: int, skipped: list[dict[str, str]]) -> str:
    """The import report beside the bundles: counts and the pieces left out.

    It holds no source text, absolute path or time, so importing the same release
    again writes the same bytes.
    """
    report = {
        "schema": 1,
        "importer": "itkc",
        "book": book,
        "accepted": accepted,
        "skipped": len(skipped),
        "skipped_articles": [
            {**item, "source": make_link({FIELD_DATA_ID: item["id"]})}
            for item in skipped
        ],
    }
    return json.dumps(report, ensure_ascii=False, indent=1) + "\n"


def _rebuild_record(
    old: dict[str, Any],
    titles: list[str],
    piece_author: Author | None,
    book: str,
    work_author: Author | None,
    edition: str,
) -> dict[str, Any]:
    effective_titles = (
        [book, *titles]
        if book and not (titles and titles[0].startswith(book))
        else titles
    )
    record: dict[str, Any] = {
        "text_id": old["text_id"],
        "title": " · ".join(effective_titles),
        "source": old["source"],
        "edition": edition,
        "note_open": NOTE_OPEN,
        "note_close": NOTE_CLOSE,
    }
    if old.get("halfwidth_punctuation"):
        record["halfwidth_punctuation"] = True
    author = _resolve_author(piece_author, work_author)
    if author is not None and (author.born or author.died):
        record["era"] = author.name
        record["year"] = author.born or author.died
        if author.born and author.died:
            record["year_end"] = author.died
    record["text"] = old["text"]
    return record


def import_documents(
    found: Iterable[ReleaseDocument], folder: Path
) -> dict[str, object]:
    """Stream pieces per XML document into spooled volume bundles."""
    works: dict[str, tuple[str, Author | None]] = {}
    skipped: list[dict[str, str]] = []
    collection = ""
    accepted = 0
    volume_ids: dict[str, set[str]] = {}
    volume_meta: dict[str, list[tuple[list[str], Author | None]]] = {}
    # The one metadata every record of a volume was written with, or None once two
    # documents disagreed: such a volume is always rewritten, since comparing only
    # its first document with the final values would keep the others' metadata.
    written_meta: dict[str, tuple[str, Author | None, str] | None] = {}
    with tempfile.TemporaryDirectory(prefix="cpe-itkc-") as temporary:
        spool = Path(temporary)
        volume_files: dict[str, Path] = {}
        writers: dict[str, ValidatedBundleWriter] = {}
        try:
            for document in found:
                _, root = unpack_document(document)
                del document
                if root.tag != "아이템":
                    raise ReleaseError("release_unknown")
                collection = collection or root.get("name", "")
                edition = _work_edition(collection)
                for work in root:
                    if not _LEVEL.match(work.tag):
                        continue
                    work_id = work.get("id", "")
                    title = _title(work, "한자서명") or _title(work)
                    if title:
                        works[work_id] = (title, _author(work))
                    book, author = works.setdefault(work_id, ("", None))
                    doc_pieces: list[Piece] = []
                    for volume in work:
                        if _LEVEL.match(volume.tag):
                            _pieces(
                                volume,
                                [],
                                author,
                                doc_pieces,
                                skipped,
                                volume.get("id", ""),
                            )
                    for piece in doc_pieces:
                        vol = piece.volume
                        writer = writers.get(vol)
                        if writer is None:
                            path = spool / f"volume-{len(volume_files)}.texts.jsonl"
                            volume_files[vol] = path
                            writer = ValidatedBundleWriter(
                                path, bundle_name(vol), "itkc:"
                            )
                            writers[vol] = writer
                            written_meta[vol] = (book, author, edition)
                        elif written_meta[vol] != (book, author, edition):
                            written_meta[vol] = None
                        writer.write_record(_piece_record(piece, book, edition, author))
                        volume_meta.setdefault(vol, []).append(
                            (piece.titles, piece.author)
                        )
                        volume_ids.setdefault(vol, set()).add("itkc:" + piece.piece_id)
                        accepted += 1
                    del doc_pieces
                for writer in writers.values():
                    writer.release_fd()
                del root
            if len(works) > 1:
                raise ReleaseError("release_multiple_works")
            if not accepted:
                raise ReleaseError("release_empty")
            work_id = next(iter(works), "itkc")
            final_book, final_author = works.get(work_id, ("", None))
            final_edition = _work_edition(collection)
            final_meta = (final_book, final_author, final_edition)
            publish_files: dict[str, Path | ValidatedBundle] = {}
            for vol, path in list(volume_files.items()):
                if written_meta[vol] == final_meta:
                    publish_files[vol] = writers[vol].close()
                    continue
                writers[vol].release_fd()
                destination = spool / f"{path.stem}.rewritten.texts.jsonl"
                metas = volume_meta[vol]
                with (
                    path.open(encoding="utf-8", newline="") as source,
                    ValidatedBundleWriter(
                        destination, bundle_name(vol), "itkc:"
                    ) as writer,
                ):
                    for index, line in enumerate(source):
                        old = json.loads(line)
                        titles, piece_author = metas[index]
                        writer.write_record(
                            _rebuild_record(
                                old,
                                titles,
                                piece_author,
                                final_book,
                                final_author,
                                final_edition,
                            )
                        )
                    validated = writer.close()
                path.unlink(missing_ok=True)
                destination.replace(path)
                publish_files[vol] = ValidatedBundle(
                    path,
                    validated.ordered_ids,
                    validated.sha256,
                    validated.size,
                    validated.flat,
                )
            target = _target_dir(folder, work_id)
            save_streamed_bundles(
                target,
                publish_files,
                "itkc:",
                volume_ids=volume_ids,
                report=_report_content(final_book, accepted, skipped),
            )
        finally:
            for writer in writers.values():
                writer.release_fd()
    return {
        "book": final_book,
        "articles": accepted,
        "folder": str(target),
        # Pieces left out; distinct from a batch's count of files skipped.
        "skipped_articles": len(skipped),
        "report": str(target / REPORT_NAME),
    }
