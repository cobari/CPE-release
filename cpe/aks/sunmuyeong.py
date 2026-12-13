"""Selected AKS Sunmuyeong Deungnok articles from official release 15052764.

The inspected wrapper, container mapping and exclusions are recorded in
docs/research/aks-sunmuyeong-import.md. Line and page markers are layout; a
spacing marker stands for a space, and unverified structures exclude complete
articles instead of disappearing from an accepted body.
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

BOOK = "巡撫營謄錄"
SOURCE = "https://www.data.go.kr/data/15052764/fileData.do"
EDITION = "AKS Jangseogak, release 15052764 (20200929), K2-3335"
PREFIX = "aks:sunmuyeong:"
_ID = re.compile(r"23335_[0-9]{3}_[0-9]{4}")
_ITEM_ATTRIBUTES = frozenset({"id", "기사서지ID", "genre", "form", "type"})
# A name may carry the institute's entity metadata; the attributes are not body
# text, so they are checked and then left out of the saved string.
_NAME_ATTRIBUTES = frozenset(
    {"pid", "UCI", "type", "created", "countPid", "identifier"}
)


def _clean(value: str | None) -> str:
    """One text node without XML line breaks and their indentation.

    Removal happens per node so a space inserted for a `kspace` marker is never
    swallowed together with an adjacent line-break run.
    """
    return strip_xml_indentation(value)


def _line_break(element: ET.Element) -> None:
    if element.attrib or len(element) or (element.text or "").strip(" \t\r\n"):
        raise Excluded("unsupported_line_break")


def _spacing(element: ET.Element) -> None:
    indent = element.get("indent", "")
    if (
        set(element.attrib) - {"indent"}
        or not (indent.isascii() and indent.isdecimal())
        or len(element)
        or (element.text or "").strip(" \t\r\n")
    ):
        raise Excluded("unsupported_kspace")


def _paragraph(element: ET.Element) -> None:
    if element.get("align") != "left" or set(element.attrib) - {"align", "indent"}:
        raise Excluded("unsupported_paragraph")
    if "indent" in element.attrib:
        indent = element.get("indent", "")
        if not (indent.isascii() and indent.isdecimal()):
            raise Excluded("unsupported_paragraph")


def _name(element: ET.Element) -> None:
    if set(element.attrib) - _NAME_ATTRIBUTES:
        raise Excluded("unsupported_name")
    if element.get("type", "성명") != "성명":
        raise Excluded("unsupported_name")


def _text(element: ET.Element) -> str:
    parts = [_clean(element.text)]
    for child in element:
        if child.tag == "br":
            _line_break(child)
        elif child.tag == "page":
            validate_page_marker(child)
        elif child.tag == "kspace":
            _spacing(child)
            # The marker stands where the transcription keeps a space; writing one
            # space keeps the neighbouring characters from becoming adjacent.
            parts.append(" ")
        elif child.tag == "p":
            _paragraph(child)
            parts.append(_text(child))
        elif child.tag == "name":
            _name(child)
            parts.append(_text(child))
        elif child.tag in ("duties", "geo", "building"):
            if child.attrib:
                raise Excluded("unsupported_inline")
            parts.append(_text(child))
        elif child.tag == "note":
            raise Excluded("unsupported_note")
        elif child.tag == "imghj":
            raise Excluded("unresolved_glyph")
        else:
            raise Excluded("unsupported_inline")
        parts.append(_clean(child.tail))
    return "".join(parts)


def _item(item: ET.Element) -> tuple[str, str]:
    title, body = validate_item_envelope(
        item,
        allowed_attributes=_ITEM_ATTRIBUTES,
        check_note=True,
        strict_children=True,
        invalid_type_reason="unsupported_item_structure",
    )
    heading = _clean(title.text).strip(" \t\r\n")
    text = _text(body).strip(" \t\r\n")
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
            importer_name="aks-sunmuyeong",
            book=BOOK,
            source=SOURCE,
            edition=EDITION,
            prefix=PREFIX,
            id_pattern=_ID,
            parse_item=_item,
            scope=(
                "Supplied body order; line and page markers are layout, a spacing "
                "marker becomes one space, and notes, unresolved glyphs or "
                "unverified structures exclude whole articles."
            ),
        ),
    )
