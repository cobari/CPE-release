"""Immutable import parts: add missing units without rewriting earlier imports."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from cpe.local.external import Download, ExternalError
from cpe.local.file_lock import FileBusyError, exclusive
from cpe.local.paths import is_directory_link, is_within
from cpe.local.txt import InputError, parse_bundle_entries

BOOK_NAME = (
    r"(?:(?:gutenberg|ndl)-[1-9][0-9]{0,11}"
    r"|(?:cbeta|dunhuang|dmct|nikh-partial|rise|shijing-net)-[a-f0-9]{24})"
)


def _text_id(provider: str, book_id: str, unit_id: str) -> str:
    # XML IDs can repeat across works/revisions; the input checksum keeps those
    # records distinct while their original XML locators remain in the receipt.
    namespace = (
        f"{provider}:{book_id}:"
        if provider
        in {"cbeta", "dunhuang", "dmct", "nikh-partial", "rise", "shijing-net"}
        else f"{provider}:"
    )
    return namespace + unit_id


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_directory(root: Path, path: Path) -> None:
    # Directory junctions are not symlinks on Windows; either form can redirect
    # history reads or publication outside the selected import folder.
    try:
        resolved_root = root.resolve()
    except (OSError, RuntimeError):
        raise ExternalError("external_history_conflict") from None
    if is_directory_link(path) or not is_within(resolved_root, path):
        raise ExternalError("external_history_conflict")


def saved_edition(target: Path) -> str | None:
    """Return the saved book's edition from its receipt without hashing parts."""
    if not re.fullmatch(BOOK_NAME, target.name):
        return None
    try:
        if not target.is_dir():
            return None
        _check_directory(target.parent, target)
        receipt_path = target / "import-receipt.json"
        if receipt_path.is_symlink() or not receipt_path.is_file():
            return None
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (
            not isinstance(receipt, dict)
            or receipt.get("original_reviewed") is not True
            or f"{receipt.get('provider')}-{receipt.get('id')}" != target.name
        ):
            return None
        edition = receipt.get("edition")
        if not isinstance(edition, str) or not edition.strip():
            return None
        return edition
    except (OSError, ValueError, KeyError, TypeError, ExternalError, RecursionError):
        return None


def _read_part(
    part: Path,
    root: Path,
    *,
    verified_inodes: dict[tuple[int, int, int, int], str] | None = None,
    verified_downloads: dict[str, Path] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    _check_directory(root, part)
    try:
        bundle = part / "originals.texts.jsonl"
        if bundle.is_symlink() or (part / "import-receipt.json").is_symlink():
            raise ValueError
        receipt = json.loads((part / "import-receipt.json").read_text(encoding="utf-8"))
        if (
            not isinstance(receipt, dict)
            or receipt.get("original_reviewed") is not True
        ):
            raise ValueError
        bundle_content = bundle.read_bytes()
        if (
            "bundle_sha256" in receipt
            and receipt["bundle_sha256"] != hashlib.sha256(bundle_content).hexdigest()
        ):
            raise ValueError
        # Parts are written by this program without a byte-order mark. One that
        # carries a BOM was rewritten elsewhere and is refused, although
        # parse_bundle_entries itself would accept the BOM.
        if bundle_content.startswith(codecs.BOM_UTF8):
            raise ValueError
        _, records = parse_bundle_entries(bundle, bundle_content)
        provider, id_ = receipt["provider"], receipt["id"]
        if not re.fullmatch(BOOK_NAME, f"{provider}-{id_}"):
            raise ValueError
        selected = receipt["selected"]
        if (
            not isinstance(selected, list)
            or not selected
            or not all(isinstance(unit, str) for unit in selected)
        ):
            raise ValueError
        if len(selected) != len(set(selected)) or len(records) != len(selected):
            raise ValueError
        if {record["text_id"] for record in records} != {
            _text_id(provider, id_, unit) for unit in selected
        }:
            raise ValueError
        if (
            not isinstance(receipt.get("edition"), str)
            or not receipt["edition"].strip()
        ):
            raise ValueError
        if any(
            record.get("edition") != receipt["edition"]
            or not isinstance(record.get("title"), str)
            or not isinstance(record.get("source"), str)
            for record in records
        ):
            raise ValueError
        downloads = receipt["downloads"]
        if not isinstance(downloads, list) or not downloads:
            raise ValueError
        for number, entry in enumerate(downloads, 1):
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                raise ValueError
            raw = part / f"download-{number}.source"
            if raw.is_symlink():
                raise ValueError
            info = raw.lstat()
            inode_key = (
                (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if info.st_ino != 0
                else None
            )
            if (
                inode_key is not None
                and verified_inodes is not None
                and inode_key in verified_inodes
            ):
                digest = verified_inodes[inode_key]
            else:
                digest = _file_sha256(raw)
                if inode_key is not None and verified_inodes is not None:
                    verified_inodes[inode_key] = digest
            if digest != entry["sha256"]:
                raise ValueError
            if verified_downloads is not None:
                verified_downloads.setdefault(digest, raw)
        return records, receipt
    except (OSError, ValueError, KeyError, TypeError, InputError, RecursionError):
        raise ExternalError("external_history_conflict") from None


def _book(
    target: Path,
    *,
    verified_downloads: dict[str, Path] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    paths = [target]
    _check_directory(target.parent, target)
    paths += sorted(target.glob("part-*"))
    records: dict[str, dict[str, Any]] = {}
    receipts: list[dict[str, Any]] = []
    verified_inodes: dict[tuple[int, int, int, int], str] = {}
    for part in paths:
        found, receipt = _read_part(
            part,
            target,
            verified_inodes=verified_inodes,
            verified_downloads=verified_downloads,
        )
        if f"{receipt['provider']}-{receipt['id']}" != target.name:
            raise ExternalError("external_history_conflict")
        if receipts and any(
            receipt[key] != receipts[0][key] for key in ("provider", "id", "edition")
        ):
            raise ExternalError("external_history_conflict")
        for record in found:
            if record["text_id"] in records:
                raise ExternalError("external_history_conflict")
            records[record["text_id"]] = record
        receipts.append({**receipt, "part": part.name})
    return records, receipts


def has_history(folder: Path) -> bool:
    """Return True if folder holds an external import entry without hashing sources."""
    if not folder.is_dir():
        raise ExternalError("release_no_folder")
    if (folder / "import-receipt.json").exists():
        return bool(re.fullmatch(BOOK_NAME, folder.name))
    return any(re.fullmatch(BOOK_NAME, entry.name) for entry in folder.iterdir())


def history(folder: Path) -> list[dict[str, Any]]:
    """Return local provenance without making any provider request."""
    if not folder.is_dir():
        raise ExternalError("release_no_folder")
    roots = (
        [folder]
        if (folder / "import-receipt.json").exists()
        else sorted(folder.iterdir())
    )
    result = []
    for target in roots:
        if not re.fullmatch(BOOK_NAME, target.name):
            continue
        try:
            records, receipts = _book(target)
            first = next(iter(records.values()))
            title = first["title"]
            # Fragment titles include their locator. History names the witness
            # even when the first selected fragment came from its last line.
            if receipts[0]["provider"] in {"dunhuang", "dmct", "shijing-net"}:
                details = receipts[0].get("details")
                if not isinstance(details, dict) or not isinstance(
                    details.get("source_title"), str
                ):
                    raise ExternalError("external_history_conflict")
                title = details["source_title"]
            result.append(
                {
                    "book": target.name,
                    "title": title,
                    "edition": receipts[0]["edition"],
                    "units": len(records),
                    "parts": len(receipts),
                    "receipts": receipts,
                    "sources": sorted(
                        {record["source"] for record in records.values()}
                    ),
                    "folder": str(target),
                }
            )
        except ExternalError as error:
            result.append(
                {"book": target.name, "error": error.code, "folder": str(target)}
            )
    return result


def save_report(download: Download, folder: Path) -> Path:
    """Save preview diagnostics without admitting any units into the library."""
    if not download.details.get("policy"):
        raise ExternalError("external_offline_format")
    if not folder.is_dir():
        raise ExternalError("release_no_folder")
    name = f"{download.provider}-{download.id}"
    if not re.fullmatch(BOOK_NAME, name):
        raise ExternalError("external_offline_format")
    report = {
        "provider": download.provider,
        "id": download.id,
        "edition": download.edition,
        "accepted": len(download.units),
        "saved": 0,
        "downloads": [
            {"url": url, "sha256": hashlib.sha256(raw).hexdigest()}
            for url, raw in download.payloads
        ],
        **download.details,
    }
    content = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode()
    reports = folder / ".external-reports"
    _check_directory(folder, reports)
    if reports.exists() and not reports.is_dir():
        raise ExternalError("external_history_conflict")
    reports.mkdir(exist_ok=True)
    digest = hashlib.sha256(content).hexdigest()[:24]
    path = reports / f"{name}-{digest}.json"
    try:
        with exclusive(reports / ".report.lock"):
            _check_directory(folder, reports)
            if path.exists() or path.is_symlink():
                if path.is_symlink() or path.read_bytes() != content:
                    raise ExternalError("external_history_conflict")
            else:
                with tempfile.TemporaryDirectory(
                    prefix=".report-", dir=reports
                ) as temporary:
                    stage = Path(temporary) / path.name
                    stage.write_bytes(content)
                    _check_directory(folder, reports)
                    stage.rename(path)
    except FileBusyError:
        raise ExternalError("external_busy") from None
    return path


def save(
    download: Download, selected: list[str], folder: Path, edition: str, reviewed: bool
) -> dict[str, Any]:
    if not reviewed or not edition.strip():
        raise ExternalError("external_review")
    chosen = set(selected)
    if not chosen or not chosen <= {unit.id for unit in download.units}:
        raise ExternalError("external_selection")
    if not folder.is_dir():
        raise ExternalError("release_no_folder")
    name = f"{download.provider}-{download.id}"
    if not re.fullmatch(BOOK_NAME, name):
        raise ExternalError("external_offline_format")
    if len({unit.id for unit in download.units}) != len(download.units):
        raise ExternalError("external_offline_format")
    target = folder / name
    _check_directory(folder, target)
    lock = folder / f".external-{name}.lock"
    try:
        with exclusive(lock):
            return _save_locked(download, chosen, target, edition.strip())
    except FileBusyError:
        raise ExternalError("external_busy") from None


def _save_locked(
    download: Download, chosen: set[str], target: Path, edition: str
) -> dict[str, Any]:
    _check_directory(target.parent, target)
    previous: dict[str, dict[str, Any]] = {}
    verified_downloads: dict[str, Path] = {}
    if target.exists() or target.is_symlink():
        if not (target / "import-receipt.json").is_file():
            raise ExternalError("external_exists")
        previous, receipts = _book(target, verified_downloads=verified_downloads)
        if any(
            receipts[0][key] != value
            for key, value in (
                ("provider", download.provider),
                ("id", download.id),
                ("edition", edition),
            )
        ):
            raise ExternalError("external_edition_conflict")
    title = download.title + (" [NDL OCR]" if download.provider == "ndl" else "")
    incoming = [
        {
            "text_id": _text_id(download.provider, download.id, unit.id),
            "text": unit.text,
            "source": unit.source,
            "edition": edition,
            "range": "excerpt",
            "boundary_start": "truncated",
            "boundary_end": "truncated",
            "punctuation": "pause",
            "full_stop": "reading",
            "text_type": "original",
            **{
                key: value
                for key, value in unit.metadata.items()
                if key
                in {
                    "era",
                    "year",
                    "year_end",
                    "note_open",
                    "note_close",
                    "halfwidth_punctuation",
                    "layer",
                }
            },
            # A witness fragment or commentary unit needs a locator on its row.
            "title": f"{title} · {unit.id}"
            if download.provider in {"dunhuang", "dmct", "shijing-net"}
            else title,
        }
        for unit in download.units
    ]
    # Downloads describe the complete supported book snapshot. A saved page that
    # disappears (including newly empty OCR) must not survive a later addition.
    if not previous.keys() <= {record["text_id"] for record in incoming}:
        raise ExternalError("external_text_conflict")
    # Compare overlapping units even when they were not selected for this import.
    for record in incoming:
        old = previous.get(record["text_id"])
        if old is not None and old != record:
            raise ExternalError("external_text_conflict")
    selected_ids = {
        _text_id(download.provider, download.id, unit_id) for unit_id in chosen
    }
    records = [
        record
        for record in incoming
        if record["text_id"] in selected_ids and record["text_id"] not in previous
    ]
    skipped = len(chosen) - len(records)
    if not records:
        return {
            "title": download.title,
            "units": 0,
            "skipped": skipped,
            "folder": str(target),
        }
    saved_ids = {record["text_id"] for record in records}
    payload_digests = [
        (url, raw, hashlib.sha256(raw).hexdigest()) for url, raw in download.payloads
    ]
    receipt = {
        "provider": download.provider,
        "id": download.id,
        "edition": edition,
        "selected": [
            unit.id
            for unit in download.units
            if _text_id(download.provider, download.id, unit.id) in saved_ids
        ],
        "original_reviewed": True,
        "ocr": download.provider == "ndl",
        "details": download.details,
        "downloads": [
            {"url": url, "sha256": digest} for url, _, digest in payload_digests
        ],
    }
    content = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    ).encode("utf-8")
    receipt["bundle_sha256"] = hashlib.sha256(content).hexdigest()
    receipt_bytes = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )
    digest = hashlib.sha256(content + receipt_bytes).hexdigest()[:24]
    destination = target / f"part-{digest}" if previous else target
    _check_directory(target if previous else target.parent, destination)
    with tempfile.TemporaryDirectory(
        prefix=".external-", dir=target.parent
    ) as temporary:
        stage = Path(temporary) / destination.name
        stage.mkdir()
        (stage / "originals.texts.jsonl").write_bytes(content)
        (stage / "import-receipt.json").write_bytes(receipt_bytes)
        if download.details:
            report = {
                "accepted": len(download.units),
                "saved": len(records),
                **download.details,
            }
            (stage / "import-report.json").write_bytes(
                (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode(
                    "utf-8"
                )
            )
        for number, (_, raw, payload_sha) in enumerate(payload_digests, 1):
            target_raw = stage / f"download-{number}.source"
            existing = verified_downloads.get(payload_sha)
            linked = False
            if existing is not None:
                try:
                    if not existing.is_symlink() and existing.lstat().st_size == len(
                        raw
                    ):
                        os.link(existing, target_raw)
                        linked = True
                except OSError:
                    linked = False
            if not linked:
                target_raw.write_bytes(raw)
        _check_directory(target.parent, target)
        _check_directory(target if previous else target.parent, destination)
        if destination.exists() or destination.is_symlink():
            raise ExternalError("external_exists")
        os.rename(stage, destination)
    return {
        "title": download.title,
        "units": len(records),
        "skipped": skipped,
        "folder": str(target),
    }
