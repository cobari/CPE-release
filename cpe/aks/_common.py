"""Shared release mechanics for AKS Jangseogak XML importers.

Each dataset importer supplies its own wrapper/item structure and inline element
rules; this module implements the common envelope checks, exclusion signaling,
record construction, and bundle/report writing.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cpe.http import has_xml_dtd_or_entity
from cpe.local.releases import (
    ReleaseDocument,
    ReleaseError,
    ValidatedBundle,
    ValidatedBundleWriter,
    bundle_name,
    parse_xml_bounded,
    save_streamed_bundles,
    unpack_document,
)
from cpe.local.releases import strip_xml_indentation as strip_xml_indentation

REVIEW_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af■□]")


class Excluded(Exception):
    """Raised when an article contains an unverified structure and must be skipped."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_page_marker(element: ET.Element) -> None:
    """Validate that a `<page>` marker is an empty id-bearing layout tag."""
    if (
        set(element.attrib) != {"id"}
        or not element.get("id")
        or len(element)
        or (element.text or "").strip(" \t\r\n")
    ):
        raise Excluded("unsupported_page_marker")


def validate_item_envelope(
    item: ET.Element,
    *,
    allowed_attributes: frozenset[str] | None = None,
    check_note: bool = False,
    strict_children: bool = False,
    invalid_type_reason: str = "unsupported_item_type",
) -> tuple[ET.Element, ET.Element]:
    """Validate the common `<item>` envelope and return its `(title, body)` elements."""
    if item.get("type") != "일반본문" or (
        allowed_attributes is not None and bool(set(item.attrib) - allowed_attributes)
    ):
        raise Excluded(invalid_type_reason)
    if [child.tag for child in item] != ["title", "body"]:
        raise Excluded("unsupported_item_structure")
    if any(
        (value or "").strip() for value in (item.text, *[child.tail for child in item])
    ):
        raise Excluded("text_outside_title_body")
    if item.find(".//imghj") is not None:
        raise Excluded("unresolved_glyph")
    if check_note and item.find(".//note") is not None:
        raise Excluded("unsupported_note")
    title, body = item
    if strict_children and (title.attrib or len(title) or body.attrib):
        raise Excluded("unsupported_item_structure")
    return title, body


def finalize_title_body(heading: str, text: str) -> tuple[str, str]:
    """Reject mixed-script, placeholder, or empty bodies after extraction."""
    if REVIEW_RE.search(heading + text):
        raise Excluded("mixed_script_or_placeholder_review")
    if not text:
        raise Excluded("empty_body")
    return heading, text


def build_record(
    *,
    prefix: str,
    item_id: str,
    book: str,
    title: str,
    source: str,
    edition: str,
    body: str,
) -> dict[str, Any]:
    """Build one serialized article record for an AKS release bundle."""
    return {
        "text_id": prefix + item_id,
        "title": " · ".join(part for part in (book, title) if part),
        "source": source,
        "edition": edition,
        "range": "excerpt",
        "boundary_start": "truncated",
        "boundary_end": "truncated",
        "text": body,
    }


@dataclass(frozen=True)
class ReleaseSpec:
    importer_name: str
    book: str
    source: str
    edition: str
    prefix: str
    id_pattern: re.Pattern[str]
    parse_item: Callable[[ET.Element], tuple[str, str]]
    scope: str
    root_tag: str
    direct: bool
    exclude_duplicate_ids: bool = False
    invalid_id_error: str = "release_unknown"


def _direct_item_ids(root: ET.Element, profile: ReleaseSpec) -> list[str]:
    if any(child.tag != "item" for child in root):
        raise ReleaseError("release_unknown")
    found_ids: list[str] = []
    for item in root:
        id_ = item.get("기사서지ID", "")
        if not profile.id_pattern.fullmatch(id_):
            raise ReleaseError(profile.invalid_id_error)
        found_ids.append(id_)
    return found_ids


def _escaped_article_ids(root: ET.Element, profile: ReleaseSpec) -> list[str]:
    if root.attrib or (root.text or "").strip():
        raise ReleaseError("release_unknown")
    found_ids: list[str] = []
    for article in root:
        if (
            article.tag != "기사"
            or article.attrib
            or [child.tag for child in article] != ["AA20_NO", "AA25_XMLCONTENTS"]
            or any(child.attrib or len(child) for child in article)
            or any(
                (value or "").strip()
                for value in (
                    article.text,
                    article.tail,
                    *[child.tail for child in article],
                )
            )
        ):
            raise ReleaseError("release_unknown")
        id_ = (article[0].text or "").strip(" \t\r\n")
        if not profile.id_pattern.fullmatch(id_):
            raise ReleaseError(profile.invalid_id_error)
        found_ids.append(id_)
    return found_ids


def _escaped_item(article: ET.Element, id_: str) -> ET.Element:
    inner = article[1].text or ""
    if has_xml_dtd_or_entity(inner):
        raise Excluded("malformed_inner_xml")
    try:
        item = parse_xml_bounded(inner)
    except (ET.ParseError, ValueError):
        raise Excluded("malformed_inner_xml") from None
    if item.tag != "item" or item.get("기사서지ID") != id_:
        raise ReleaseError("release_unknown")
    return item


def _article_record(item: ET.Element, profile: ReleaseSpec, id_: str) -> dict[str, Any]:
    title, body = profile.parse_item(item)
    return build_record(
        prefix=profile.prefix,
        item_id=id_,
        book=profile.book,
        title=title,
        source=profile.source,
        edition=profile.edition,
        body=body,
    )


def import_articles(
    found: Iterable[ReleaseDocument], folder: Path, profile: ReleaseSpec
) -> dict[str, object]:
    """Convert one verified AKS register release into `folder/aks-<slug>/`."""
    target = folder / profile.importer_name
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".aks-", dir=folder) as tmp:
        volume, accepted, skipped_count, report = _write_articles(
            found, profile, Path(tmp)
        )
        save_streamed_bundles(
            target,
            {"articles": volume},
            profile.prefix,
            report=report,
            keep_existing=True,
        )
    return {
        "book": profile.book,
        "articles": accepted,
        "folder": str(target),
        "skipped_articles": skipped_count,
        "report": str(target / "import-report.json"),
    }


def _write_articles(
    found: Iterable[ReleaseDocument], profile: ReleaseSpec, spool: Path
) -> tuple[ValidatedBundle, int, int, str]:
    volume = spool / "articles.texts.jsonl"
    seen: set[str] = set()
    duplicates: set[str] = set()
    outcomes: list[tuple[str, str | None]] = []
    inputs: list[str] = []
    outside = 0
    direct = profile.direct
    with ValidatedBundleWriter(
        volume, bundle_name("articles"), profile.prefix
    ) as writer:
        for document in found:
            raw, root = unpack_document(document)
            if root.tag != profile.root_tag:
                raise ReleaseError("release_unknown")
            inputs.append(hashlib.sha256(raw).hexdigest())
            if direct:
                outside += int(bool((root.text or "").strip()))
                ids = _direct_item_ids(root, profile)
            else:
                ids = _escaped_article_ids(root, profile)
            for article, id_ in zip(root, ids, strict=True):
                if direct:
                    outside += int(bool((article.tail or "").strip()))
                if id_ in seen:
                    if not profile.exclude_duplicate_ids:
                        raise ReleaseError("release_existing_conflict")
                    duplicates.add(id_)
                    outcomes.append((id_, "duplicate_source_id"))
                    continue
                seen.add(id_)
                try:
                    item = article if direct else _escaped_item(article, id_)
                    record = _article_record(item, profile, id_)
                except Excluded as error:
                    outcomes.append((id_, error.reason))
                else:
                    writer.write_record(record)
                    outcomes.append((id_, None))
            del root, document, raw
        bundle = writer.close()

    # A later file can disqualify an earlier row. Keep report order and
    # rewrite the spool only if an already written row must be removed.
    skipped: list[dict[str, str]] = []
    remove: set[int] = set()
    written = 0
    for id_, reason in outcomes:
        if reason is None:
            if id_ in duplicates:
                remove.add(written)
            written += 1
        if id_ in duplicates:
            reason = "duplicate_source_id"
        if reason is not None:
            skipped.append({"id": id_, "reason": reason, "source": profile.source})
    accepted = written - len(remove)
    if not accepted:
        raise ReleaseError("release_empty")
    if remove:
        filtered = spool / "filtered.texts.jsonl"
        digest = hashlib.sha256()
        total_size = 0
        with volume.open("rb") as source, filtered.open("wb") as output:
            for index, row in enumerate(source):
                if index not in remove:
                    output.write(row)
                    digest.update(row)
                    total_size += len(row)
        filtered_ids = tuple(
            text_id
            for index, text_id in enumerate(bundle.ordered_ids)
            if index not in remove
        )
        bundle = ValidatedBundle(
            filtered, filtered_ids, digest.digest(), total_size, bundle.flat
        )

    report_body: dict[str, Any] = {
        "schema": 1,
        "importer": profile.importer_name,
        "book": profile.book,
        "source": profile.source,
        "input_sha256": inputs,
        "accepted": accepted,
        "skipped": len(skipped),
        "skipped_articles": skipped,
    }
    if profile.direct:
        report_body["outside_item_fragments"] = outside
    report_body["scope"] = profile.scope

    report = json.dumps(report_body, ensure_ascii=False, indent=1) + "\n"
    return bundle, accepted, len(skipped), report
