"""Shared parameterized reader for verified AKS military register XML releases.

Inspected structures and per-release exclusions are recorded in
docs/research/staged-gate-korean-xml-releases.md. Each register profile carries
its own explicit XML wrapper mode, identity pattern, inline allow-list, and
non-colliding text ID namespace. Unresolved glyphs (`imghj`), notes (`note`),
editorial revisions (`re`), ambiguous spacing (`dspace`), tables, mixed script
or placeholders, and any unlisted inline element exclude the complete article
and record its ID and reason in `import-report.json`.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cpe.aks._common import (
    Excluded,
    ReleaseSpec,
    finalize_title_body,
    import_articles,
    strip_xml_indentation,
)
from cpe.local.releases import (
    ReleaseDocument,
)

_ITEM_ATTRIBUTES = frozenset({"id", "기사서지ID", "genre", "form", "type"})
SUNMUYEONG_NAME_ATTRIBUTES = frozenset(
    {"pid", "UCI", "type", "created", "countPid", "identifier"}
)
_CHONGYUNGCHEONG_NAME_ATTRIBUTES = frozenset(
    {"NO", "NNO", "PID", "UCI", "검증", "속성", "식별자"}
)


@dataclass(frozen=True)
class RegisterProfile:
    """Explicit structural contract for one inspected AKS register release."""

    pk: str
    slug: str
    book: str
    edition: str
    wrapper: Literal["direct_item", "escaped_article"]
    root_tag: str
    id_pattern: re.Pattern[str]
    inline_text_tags: frozenset[str]
    scope: str
    allow_missing_type: bool = False
    allow_paragraph: bool = False
    allow_br: bool = False
    allow_kspace: bool = False
    allow_page_imgid: bool = False
    name_attributes: frozenset[str] | None = None
    exclude_duplicate_ids: bool = False
    strict_title_children: bool = False
    invalid_type_reason: str = "unsupported_item_type"

    @property
    def source(self) -> str:
        return f"https://www.data.go.kr/data/{self.pk}/fileData.do"

    @property
    def prefix(self) -> str:
        return f"aks:{self.slug}:"

    @property
    def importer_name(self) -> str:
        return f"aks-{self.slug}"


EOYEONGCHEONG = RegisterProfile(
    pk="15052759",
    slug="eoyeongcheong",
    book="御營廳謄錄",
    edition="AKS Jangseogak, release 15052759 (20200929)",
    wrapper="direct_item",
    root_tag="어영청등록",
    id_pattern=re.compile(r"(?:23349|2349)_[0-9]+_[0-9]+"),
    inline_text_tags=frozenset({"spbook"}),
    allow_br=True,
    allow_kspace=True,
    scope=(
        "Explicit item/title/body only; spbook text kept, empty br/page layout "
        "markers dropped, kspace becomes one space, and tables, dspace, "
        "unresolved glyphs or unverified structures exclude whole articles. "
        "Text outside items is not imported."
    ),
)

HUNGUK = RegisterProfile(
    pk="15052760",
    slug="hunguk",
    book="訓局謄錄",
    edition="AKS Jangseogak, release 15052760 (20200929)",
    wrapper="direct_item",
    root_tag="훈국등록",
    id_pattern=re.compile(r"23(?:398|399|400)_[0-9]+_[0-9]+"),
    inline_text_tags=frozenset(
        {"system", "spbook", "particle", "state", "gover", "duties"}
    ),
    allow_missing_type=True,
    allow_br=True,
    allow_kspace=True,
    allow_page_imgid=True,
    exclude_duplicate_ids=True,
    scope=(
        "Explicit item/title/body only; verified inline containers kept, empty "
        "br/page markers dropped, kspace becomes one space, and revisions (re), "
        "dspace, notes, unresolved glyphs, duplicate upstream IDs or unverified "
        "structures exclude whole articles. Text outside items is not imported."
    ),
)

CHONGYUNGCHEONG = RegisterProfile(
    pk="15052762",
    slug="chongyungcheong",
    book="摠戎廳謄錄",
    edition="AKS Jangseogak, release 15052762 (20200929), K2-3381",
    wrapper="escaped_article",
    root_tag="자료",
    id_pattern=re.compile(r"23381_[0-9]{3}_[0-9]{4}"),
    inline_text_tags=frozenset({"duties", "geo", "building", "spbook"}),
    allow_paragraph=True,
    allow_br=True,
    allow_kspace=True,
    name_attributes=_CHONGYUNGCHEONG_NAME_ATTRIBUTES,
    scope=(
        "Supplied body order; line and page markers are layout, kspace becomes "
        "one space, and notes, revisions (re), dspace, unresolved glyphs or "
        "unverified structures exclude whole articles."
    ),
)

HOWICHEONG = RegisterProfile(
    pk="15052763",
    slug="howicheong",
    book="扈衛廳謄錄",
    edition="AKS Jangseogak, release 15052763 (20200929), K2-3390",
    wrapper="escaped_article",
    root_tag="자료",
    id_pattern=re.compile(r"23390_[0-9]{3}_[0-9]{4}"),
    inline_text_tags=frozenset({"duties", "geo", "gover"}),
    allow_paragraph=True,
    allow_br=True,
    allow_kspace=True,
    name_attributes=SUNMUYEONG_NAME_ATTRIBUTES,
    scope=(
        "Supplied body order; line and page markers are layout, kspace becomes "
        "one space, and notes, dspace, unresolved glyphs or unverified "
        "structures exclude whole articles."
    ),
)

DIRECT_PROFILES: dict[str, RegisterProfile] = {
    EOYEONGCHEONG.root_tag: EOYEONGCHEONG,
    HUNGUK.root_tag: HUNGUK,
}

ESCAPED_PREFIX_PROFILES: dict[str, RegisterProfile] = {
    "23381_": CHONGYUNGCHEONG,
    "23390_": HOWICHEONG,
}

ALL_PROFILES: tuple[RegisterProfile, ...] = (
    EOYEONGCHEONG,
    HUNGUK,
    CHONGYUNGCHEONG,
    HOWICHEONG,
)


def _clean(value: str | None) -> str:
    """Remove XML line breaks and their indentation per text node.

    Cleaning per node preserves spaces inserted for `kspace` markers so an
    adjacent line-break run never swallows the separator.
    """
    return strip_xml_indentation(value)


def _check_empty_layout(element: ET.Element, reason: str) -> None:
    if len(element) or (element.text or "").strip(" \t\r\n"):
        raise Excluded(reason)


def _check_page(element: ET.Element, profile: RegisterProfile) -> None:
    allowed = {"id", "imgid"} if profile.allow_page_imgid else {"id"}
    if (
        "id" not in element.attrib
        or not element.get("id")
        or set(element.attrib) - allowed
    ):
        raise Excluded("unsupported_page_marker")
    _check_empty_layout(element, "unsupported_page_marker")


def _check_kspace(element: ET.Element) -> None:
    indent = element.get("indent", "")
    if set(element.attrib) - {"indent"} or not (
        indent.isascii() and indent.isdecimal()
    ):
        raise Excluded("unsupported_kspace")
    _check_empty_layout(element, "unsupported_kspace")


def _check_paragraph(element: ET.Element) -> None:
    if element.get("align") != "left" or set(element.attrib) - {"align", "indent"}:
        raise Excluded("unsupported_paragraph")
    if "indent" in element.attrib:
        indent = element.get("indent", "")
        if not (indent.isascii() and indent.isdecimal()):
            raise Excluded("unsupported_paragraph")


def _check_name(element: ET.Element, allowed_attrs: frozenset[str]) -> None:
    if set(element.attrib) - allowed_attrs:
        raise Excluded("unsupported_name")
    if "type" in element.attrib and element.get("type") != "성명":
        raise Excluded("unsupported_name")


def _text(element: ET.Element, profile: RegisterProfile) -> str:
    parts = [_clean(element.text)]
    for child in element:
        tag = child.tag
        if tag == "page":
            _check_page(child, profile)
        elif tag == "br" and profile.allow_br:
            if child.attrib:
                raise Excluded("unsupported_line_break")
            _check_empty_layout(child, "unsupported_line_break")
        elif tag == "kspace" and profile.allow_kspace:
            _check_kspace(child)
            parts.append(" ")
        elif tag == "p" and profile.allow_paragraph:
            _check_paragraph(child)
            parts.append(_text(child, profile))
        elif tag == "name" and profile.name_attributes is not None:
            _check_name(child, profile.name_attributes)
            parts.append(_text(child, profile))
        elif tag in profile.inline_text_tags:
            if child.attrib:
                raise Excluded("unsupported_inline")
            parts.append(_text(child, profile))
        else:
            raise Excluded("unsupported_inline")
        parts.append(_clean(child.tail))
    return "".join(parts)


def _item(item: ET.Element, profile: RegisterProfile) -> tuple[str, str]:
    item_type = item.get("type")
    if item_type is None:
        if not profile.allow_missing_type:
            raise Excluded(profile.invalid_type_reason)
    elif item_type != "일반본문":
        raise Excluded(profile.invalid_type_reason)
    if set(item.attrib) - _ITEM_ATTRIBUTES:
        raise Excluded("unsupported_item_structure")
    if [child.tag for child in item] != ["title", "body"]:
        raise Excluded("unsupported_item_structure")
    if any(
        (value or "").strip() for value in (item.text, *[child.tail for child in item])
    ):
        raise Excluded("text_outside_title_body")
    if item.find(".//imghj") is not None:
        raise Excluded("unresolved_glyph")
    if item.find(".//note") is not None:
        raise Excluded("unsupported_note")
    title, body = item
    if title.attrib or body.attrib:
        raise Excluded("unsupported_item_structure")
    if profile.strict_title_children and len(title):
        raise Excluded("unsupported_item_structure")
    if len(title):
        heading = _text(title, profile).strip(" \t\r\n")
    else:
        heading = _clean(title.text).strip(" \t\r\n")
    text = _text(body, profile).strip(" \t\r\n")
    return finalize_title_body(heading, text)


def import_register(
    found: Iterable[ReleaseDocument], folder: Path, profile: RegisterProfile
) -> dict[str, object]:
    """Convert one verified AKS register release into `folder/aks-<slug>/`."""
    return import_articles(
        found,
        folder,
        ReleaseSpec(
            importer_name=profile.importer_name,
            book=profile.book,
            source=profile.source,
            edition=profile.edition,
            prefix=profile.prefix,
            id_pattern=profile.id_pattern,
            parse_item=lambda item: _item(item, profile),
            scope=profile.scope,
            root_tag=profile.root_tag,
            direct=profile.wrapper == "direct_item",
            exclude_duplicate_ids=profile.exclude_duplicate_ids,
        ),
    )
