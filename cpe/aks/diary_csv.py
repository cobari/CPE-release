"""Conservative pure-Hanmun importer for AKS old-book diary CSV (15172682).

The October 2026 release mixes Literary Sinitic entries with Korean
translations inside the same `자료` column without XML tags. Following the
gojong-sidae-sa precedent, any row matching REVIEW_RE (Hangul or placeholder
boxes) or having an empty body is excluded whole and recorded in
import-report.json.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from cpe.aks._common import REVIEW_RE, build_record
from cpe.cancellation import Checkpoint
from cpe.local.releases import (
    MAX_STANDALONE_BYTES,
    ReleaseError,
    ValidatedBundleWriter,
    bundle_name,
    save_streamed_bundles,
)

PK = "15172682"
IMPORTER_NAME = "aks-old-book-diary-15172682"
BOOK = "한국학중앙연구원 고도서 일기기사 (15172682)"
SOURCE = "https://www.data.go.kr/data/15172682/fileData.do"
EDITION = "AKS old-book diary CSV, release 15172682 (20261007)"
PREFIX = "aks:"
REQUIRED_COLUMNS = (
    "권차아이디",
    "기사제목",
    "일미상제목",
    "재위년",
    "재위월",
    "재위일",
    "월미상제목",
    "자료",
)
_VOLUME_ID_COL = "권차아이디"
_VOLUME_TITLE_KEYS = ("서명", "권차명", "자료명", "도서명", "title")
# The form of the release's volume IDs, such as X000180_001.
_VOLUME_ID_FORM = "[A-Z][0-9]+_[0-9]+"


def is_diary_csv_header(raw_prefix: bytes) -> bool:
    """Quick prefix check used by portal.download() for CSV releases."""
    try:
        head = raw_prefix.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        head = raw_prefix.decode("utf-8-sig", errors="ignore")
    first_line = head.splitlines()[0] if head.splitlines() else ""
    try:
        header = tuple(cell.strip() for cell in next(csv.reader([first_line])))
    except (csv.Error, StopIteration):
        return False
    return _VOLUME_ID_COL in header and "자료" in header


def may_be_diary_csv(path: Path) -> bool:
    """Whether a folder import should try this CSV and report it if it fails.

    True also for a diary release damaged in its header or saved again in the
    encodings a spreadsheet program writes, so it is reported instead of being
    passed over like an unrelated CSV. A file that cannot be read may be one too.
    """
    try:
        with path.open("rb") as handle:
            prefix = handle.read(1024)
    except OSError:
        return True
    if is_diary_csv_header(prefix):
        return True
    for encoding in ("utf-8-sig", "cp949", "utf-16"):
        first_line = prefix.decode(encoding, errors="ignore").partition("\n")[0]
        if sum(column in first_line for column in REQUIRED_COLUMNS) >= 4:
            return True
    return False


def _read_bounded_csv_text(path: Path) -> tuple[bytes, str]:
    """Read a UTF-8 CSV within MAX_STANDALONE_BYTES and reject NUL bytes."""
    try:
        size = path.stat().st_size
    except OSError:
        raise ReleaseError("release_unreadable") from None
    if size > MAX_STANDALONE_BYTES:
        raise ReleaseError("release_large")
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_STANDALONE_BYTES + 1)
    except OSError:
        raise ReleaseError("release_unreadable") from None
    if len(raw) > MAX_STANDALONE_BYTES:
        raise ReleaseError("release_large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ReleaseError("release_unreadable") from None
    if "\0" in text:
        raise ReleaseError("release_unknown")
    return raw, text


def _reject_merged_records(volume_id: str, cells: Iterable[str]) -> None:
    """Refuse a row whose quoted cell swallowed the records after it.

    The strict reader refuses an unbalanced quote unless a stray quote ends a
    later record's cell in the same column: that is well-formed CSV with the
    right column count, and the later records would become part of this one's
    text. Only a line opening with a volume ID cell counts as a record. Commas or
    line breaks alone do not, because a quoted body may contain both.
    """
    if "\n" in volume_id or "\r" in volume_id:
        raise ReleaseError("release_unknown")
    known = _VOLUME_ID_FORM
    if volume_id:
        known += "|" + re.escape(volume_id)
    for cell in cells:
        if ("\n" in cell or "\r" in cell) and re.search(
            rf"[\r\n][ \t]*(?:{known})[ \t]*,", cell
        ):
            raise ReleaseError("release_unknown")


def load_volume_metadata(path: Path) -> dict[str, dict[str, str]]:
    """Load optional companion volume-metadata CSV (15172652) keyed by 권차아이디."""
    _, text = _read_bounded_csv_text(path)
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    result: dict[str, dict[str, str]] = {}
    try:
        if not reader.fieldnames or _VOLUME_ID_COL not in [
            name.strip() for name in reader.fieldnames if name
        ]:
            raise ReleaseError("release_unknown")
        for row in reader:
            cleaned = {
                (key.strip() if key else ""): (value.strip() if value else "")
                for key, value in row.items()
                if key is not None
            }
            volume_id = cleaned.get(_VOLUME_ID_COL, "")
            _reject_merged_records(volume_id, cleaned.values())
            if volume_id:
                result[volume_id] = cleaned
    except csv.Error:
        raise ReleaseError("release_unknown") from None
    return result


def _volume_label(
    volume_id: str, metadata: Mapping[str, Mapping[str, str]] | None
) -> str:
    if metadata and volume_id in metadata:
        entry = metadata[volume_id]
        for key in _VOLUME_TITLE_KEYS:
            value = entry.get(key, "").strip()
            if value:
                return f"{value} ({volume_id})"
    return volume_id


def _reign_label(year: str, month: str, day: str) -> str:
    parts = [part for part in (year, month, day) if part]
    return " · ".join(parts)


def import_csv(
    path: Path,
    folder: Path,
    *,
    checkpoint: Checkpoint = None,
    volume_metadata: Path | Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, object]:
    """Convert an AKS old-book diary CSV into folder/aks-old-book-diary-15172682/."""
    if checkpoint:
        checkpoint()
    raw, text = _read_bounded_csv_text(path)

    metadata_map: Mapping[str, Mapping[str, str]] | None
    if isinstance(volume_metadata, Path):
        metadata_map = load_volume_metadata(volume_metadata)
    else:
        metadata_map = volume_metadata

    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader)
    except (StopIteration, csv.Error):
        raise ReleaseError("release_unknown") from None
    if tuple(col.strip() for col in header) != REQUIRED_COLUMNS:
        raise ReleaseError("release_unknown")

    target = folder / IMPORTER_NAME
    folder.mkdir(parents=True, exist_ok=True)
    accepted = 0
    skipped: list[dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix=".aks-diary-", dir=folder) as tmp:
        volume_path = Path(tmp) / "articles.texts.jsonl"
        with ValidatedBundleWriter(
            volume_path, bundle_name("articles"), PREFIX
        ) as writer:
            try:
                for row_index, row in enumerate(reader, 1):
                    if checkpoint:
                        checkpoint()
                    if len(row) != len(REQUIRED_COLUMNS):
                        raise ReleaseError("release_unknown")
                    (
                        volume_id,
                        article_title,
                        unknown_day_title,
                        reign_year,
                        reign_month,
                        reign_day,
                        unknown_month_title,
                        body,
                    ) = (cell.strip() for cell in row)
                    _reject_merged_records(volume_id, row)
                    vid = volume_id or "unknown"
                    item_id = f"diary15172682:{vid}:{row_index}"
                    if not body:
                        skipped.append(
                            {"id": item_id, "reason": "empty_body", "source": SOURCE}
                        )
                        continue
                    if REVIEW_RE.search(body):
                        skipped.append(
                            {
                                "id": item_id,
                                "reason": "mixed_script_or_placeholder_review",
                                "source": SOURCE,
                            }
                        )
                        continue
                    title_parts = [
                        _volume_label(vid, metadata_map),
                        article_title,
                        unknown_day_title,
                        unknown_month_title,
                    ]
                    title = " · ".join(part for part in title_parts if part)
                    record: dict[str, Any] = build_record(
                        prefix=PREFIX,
                        item_id=item_id,
                        book=BOOK,
                        title=title,
                        source=SOURCE,
                        edition=EDITION,
                        body=body,
                    )
                    era = _reign_label(reign_year, reign_month, reign_day)
                    if era:
                        record["era"] = era
                    writer.write_record(record)
                    accepted += 1
            except csv.Error:
                raise ReleaseError("release_unknown") from None
            bundle = writer.close()
        if not accepted:
            raise ReleaseError("release_empty")

        report_body: dict[str, Any] = {
            "schema": 1,
            "importer": IMPORTER_NAME,
            "book": BOOK,
            "source": SOURCE,
            "input_sha256": [hashlib.sha256(raw).hexdigest()],
            "accepted": accepted,
            "skipped": len(skipped),
            "skipped_articles": skipped,
            "scope": (
                "Pure Literary Sinitic subset of AKS old-book diary CSV 15172682; "
                "rows matching Hangul/placeholder REVIEW_RE or with empty bodies "
                "are excluded whole."
            ),
        }
        report = json.dumps(report_body, ensure_ascii=False, indent=1) + "\n"
        save_streamed_bundles(
            target,
            {"articles": bundle},
            PREFIX,
            report=report,
            keep_existing=True,
        )

    return {
        "book": BOOK,
        "articles": accepted,
        "folder": str(target),
        "skipped_articles": len(skipped),
        "report": str(target / "import-report.json"),
    }
