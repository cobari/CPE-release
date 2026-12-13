"""A conservative subset of AKS Geumwiyeong Deungnok release 15052758.

The inspected file structure and exclusions are recorded in
docs/research/aks-geumwiyeong-import.md. Unknown editorial structures exclude
their complete item; they never disappear from an otherwise accepted body.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

from cpe.aks._common import (
    Excluded,
    ReleaseSpec,
    finalize_title_body,
    import_articles,
    strip_xml_indentation,
    validate_item_envelope,
)
from cpe.local.releases import ReleaseDocument

ROOT = "금위영등록"
BOOK = "禁衛營謄錄"
SOURCE = "https://www.data.go.kr/data/15052758/fileData.do"
EDITION = "AKS Jangseogak, release 15052758 (20200929)"
PREFIX = "aks:geumwiyeong:"
_ID = re.compile(r"[0-9]+(?:_[0-9]+)+")


def _text(element: ET.Element) -> str:
    parts = [element.text or ""]
    for child in element:
        if child.tag == "imghj":
            raise Excluded("unresolved_glyph")
        if child.tag == "page":
            if len(child) or (child.text or "").strip(" \t\r\n"):
                raise Excluded("nonempty_page_marker")
        elif child.tag == "building":
            parts.append(_text(child))
        else:
            raise Excluded("unsupported_inline")
        parts.append(child.tail or "")
    return "".join(parts)


def _item(item: ET.Element) -> tuple[str, str]:
    title_el, body_el = validate_item_envelope(item)
    title = strip_xml_indentation(_text(title_el)).strip(" \t\r\n")
    body = strip_xml_indentation(_text(body_el)).strip(" \t\r\n")
    return finalize_title_body(title, body)


def import_documents(
    found: Iterable[ReleaseDocument], folder: Path
) -> dict[str, object]:
    return import_articles(
        found,
        folder,
        ReleaseSpec(
            importer_name="aks-geumwiyeong",
            root_tag=ROOT,
            direct=True,
            book=BOOK,
            source=SOURCE,
            edition=EDITION,
            prefix=PREFIX,
            id_pattern=_ID,
            invalid_id_error="release_existing_conflict",
            parse_item=_item,
            scope="Explicit item/title/body only; text outside items is not imported.",
        ),
    )
