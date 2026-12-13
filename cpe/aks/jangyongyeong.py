"""Selected AKS Jangyongyeong Gosa articles from official release 15052761.

The inspected wrapper and conservative body mapping are recorded in
docs/research/aks-jangyongyeong-import.md. Notes and unverified inline structures
exclude complete articles; they never join previously separated body text.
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
    validate_page_marker,
)
from cpe.local.releases import ReleaseDocument

BOOK = "壯勇營故事"
SOURCE = "https://www.data.go.kr/data/15052761/fileData.do"
EDITION = "AKS Jangseogak, release 15052761 (20200929), K2-3368"
PREFIX = "aks:jangyongyeong:"
_ID = re.compile(r"23368_[0-9]{3}_[0-9]{4}")


def _text(element: ET.Element) -> str:
    parts = [element.text or ""]
    for child in element:
        if child.tag == "page":
            validate_page_marker(child)
        elif child.tag == "p" and child.attrib == {"align": "left"}:
            parts.append(_text(child))
        elif child.tag == "quo" and child.attrib in ({"genre": ""}, {"genre": " "}):
            parts.append(_text(child))
        else:
            raise Excluded("unsupported_inline")
        parts.append(child.tail or "")
    return "".join(parts)


def _item(item: ET.Element) -> tuple[str, str]:
    title, body = validate_item_envelope(
        item,
        check_note=True,
        strict_children=True,
        invalid_type_reason="unsupported_item_type",
    )
    heading = strip_xml_indentation(title.text).strip(" \t\r\n")
    text = strip_xml_indentation(_text(body)).strip(" \t\r\n")
    return finalize_title_body(heading, text)


def import_documents(
    found: Iterable[ReleaseDocument], folder: Path
) -> dict[str, object]:
    return import_articles(
        found,
        folder,
        ReleaseSpec(
            root_tag="자료",
            direct=False,
            importer_name="aks-jangyongyeong",
            book=BOOK,
            source=SOURCE,
            edition=EDITION,
            prefix=PREFIX,
            id_pattern=_ID,
            parse_item=_item,
            scope=(
                "Supplied body order; notes and unverified structures "
                "exclude whole articles."
            ),
        ),
    )
