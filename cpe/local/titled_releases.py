"""Source-scoped historical XML subsets from NIKH and NAHF.

Only these release identities enable title-bearing paragraphs and the observed
nontext link forms. A note either excludes its article, is dropped as modern
apparatus, or stays between note markers as original text, by collection and
type; no witness reading is chosen.
Format and edition evidence: docs/research/titled-history-releases.md and
docs/research/northern-joseon-import.md and
docs/research/foreign-histories-import.md.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from cpe.cancellation import Checkpoint
from cpe.local.releases import (
    MAX_MEMBER_BYTES,
    MAX_TOTAL_BYTES,
    ZIP_READ_ERRORS,
    ReleaseDocument,
    ReleaseError,
    ValidatedBundle,
    ValidatedBundleWriter,
    _check_duplicate_members,
    bundle_name,
    is_release_member,
    publish_works,
    read_zip_member,
    save_streamed_bundles,
    strip_xml_indentation,
    unpack_document,
)
from cpe.nikh.importer import NOTE_CLOSE, NOTE_OPEN

_LEVEL = re.compile(r"level[1-9][0-9]*$")
_REVIEW = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af□]")
_DATE = re.compile(r"^(-?\d{1,4})-\d{2}-\d{2}")


@dataclass(frozen=True)
class Profile:
    key: str
    book: str
    namespace: str
    source: str
    edition: str
    identity: re.Pattern[str]
    halfwidth: bool = False


DONGIN = Profile(
    "nikh-muds",
    "東人之文四六",
    "nikh:",
    "https://www.data.go.kr/data/15138770/fileData.do",
    "NIKH Dongin Jimun Saryuk, official XML release 20241015",
    re.compile(r"muds_(?:\d{3}(?:_\d{4})*|\$s\d{2})$"),
    True,
)
DONGMUN = Profile(
    "nahf-dongmunhwigo",
    "同文彙考",
    "nahf:",
    "https://www.data.go.kr/data/15051070/fileData.do",
    "NAHF Dongmun Hwigo, official XML release 20220830; NIKH 1978 base edition",
    re.compile(r"dh\.d_\d{4}(?:_\d{4})*$"),
)
NORTHERN = Profile(
    "nahf-joseon-northern",
    "조선시대북방사자료집",
    "nahf:",
    "https://www.data.go.kr/data/15051064/fileData.do",
    "NAHF Joseon Northern History Source Collection, official XML release 20220830",
    re.compile(r"jb\.d_\d{4}(?:_\d{4})*$"),
)
FOREIGN = Profile(
    "nahf-foreign-histories",
    "중국정사외국전",
    "nahf:",
    "https://www.data.go.kr/data/15051068/fileData.do",
    "NAHF Annotated Foreign Accounts in Chinese Official Histories, "
    "original jo.d series, official XML release 20220830",
    re.compile(r"jo\.d_\d{4}(?:_\d{4})*$"),
    True,
)
JC = Profile(
    "nahf-jocheong-border-talks",
    "조청국경회담자료집",
    "nahf:",
    "https://www.data.go.kr/data/15163258/fileData.do",
    "NAHF Jocheong Border Talks, original jc.d series, official XML release 20260901",
    re.compile(r"jc\.d_\d{4}(?:_\d{4})*$"),
    True,
)
JD = Profile(
    "nahf-chinese-official-histories-dongyi",
    "중국정사동이전",
    "nahf:",
    "https://www.data.go.kr/data/15163258/fileData.do",
    "NAHF Dongyi Accounts in Chinese Official Histories, "
    "original jd.d series, official XML release 20260901",
    re.compile(r"jd\.d_\d{4}(?:_\d{4})*$"),
    True,
)
SG = Profile(
    "nahf-siku-korean-ancient-history",
    "사고전서 속의 한국고대사",
    "nahf:",
    "https://www.data.go.kr/data/15163258/fileData.do",
    "NAHF Korean Ancient History in the Siku Quanshu, "
    "original sg.d series, official XML release 20260901",
    re.compile(r"sg\.d_\d{4}(?:_\d{4})*$"),
    True,
)
NAHF_SOURCE = "https://www.data.go.kr/data/15163258/fileData.do"


def _nahf_profile(code: str, key: str, book: str) -> Profile:
    return Profile(
        key,
        book,
        "nahf:",
        NAHF_SOURCE,
        f"NAHF East Asian Historical Sources, original {code}.d series, "
        "official XML release 20260901",
        re.compile(rf"{code}\.d_\d{{4}}(?:_\d{{4}})*$"),
        True,
    )


GD = _nahf_profile("gd", "nahf-gamgyesa", "감계사등록")
BD = _nahf_profile("bd", "nahf-baekdusan-border-stele", "백두산정계비자료집")
SS = _nahf_profile("ss", "nahf-shinsen-shoujiroku", "신찬성씨록")
JT = _nahf_profile("jt", "nahf-continuation-zizhi-tongjian", "속자치통감장편")
BH = _nahf_profile("bh", "nahf-balhae-sources", "발해사 자료집")
GB = _nahf_profile("gb", "nahf-gojoseon-dangun-buyeo", "고조선단군부여자료집")
CJ = _nahf_profile("cj", "nahf-qing-japan-korea-documents", "청계중일한관계사료")
SDMG = _nahf_profile("sdmg", "nahf-sadaemungwe", "사대문궤")
NS = _nahf_profile("ns", "nahf-nihon-shoki", "일본서기")
DH_DB = Profile(
    "nahf-15163258-dongmunhwigo",
    "동문휘고",
    "nahf15163258:",
    NAHF_SOURCE,
    "NAHF East Asian Historical Sources, original dh.d series, "
    "official XML release 20260901",
    re.compile(r"dh\.d_\d{4}(?:_\d{4})*$"),
)
JO_DB = Profile(
    "nahf-15163258-foreign-histories",
    "중국정사외국전",
    "nahf15163258:",
    NAHF_SOURCE,
    "NAHF East Asian Historical Sources, original jo.d series, "
    "official XML release 20260901",
    re.compile(r"jo\.d_\d{4}(?:_\d{4})*$"),
    True,
)
JB_DB = Profile(
    "nahf-15163258-joseon-northern",
    "조선시대북방사자료집",
    "nahf15163258:",
    NAHF_SOURCE,
    "NAHF East Asian Historical Sources, original jb.d series, "
    "official XML release 20260901",
    re.compile(r"jb\.d_\d{4}(?:_\d{4})*$"),
)
NAHF_BY_ITEM = {
    "jc": JC,
    "jd": JD,
    "sg": SG,
    "gd": GD,
    "bd": BD,
    "ss": SS,
    "jt": JT,
    "bh": BH,
    "gb": GB,
    "cj": CJ,
    "sdmg": SDMG,
    "ns": NS,
    "dh": DH_DB,
    "jo": JO_DB,
    "jb": JB_DB,
}
_NAHF_MEMBER_RE = re.compile(r"([a-z]+)\.d_\d{4}\.xml", re.IGNORECASE)


def nahf_member_code(name: str) -> str | None:
    if not is_release_member(name):
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    match = _NAHF_MEMBER_RE.fullmatch(base)
    if match is None:
        return None
    code = match.group(1).lower()
    return code if code in NAHF_BY_ITEM else None


NAHF_KEYS = frozenset(profile.key for profile in NAHF_BY_ITEM.values())
NAHF_AUTO_BY_ITEM = {
    code: profile
    for code, profile in NAHF_BY_ITEM.items()
    if code not in {"dh", "jo", "jb"}
}
NAHF_EXTENDED_KEYS = frozenset(
    profile.key
    for profile in (GD, BD, SS, JT, BH, GB, CJ, SDMG, NS, DH_DB, JO_DB, JB_DB)
)
JD_NOTE_TYPES = frozenset({"교감주", "각주"})
NAHF_NOTE_TYPES = {
    JC.key: frozenset({"교감주"}),
    JD.key: JD_NOTE_TYPES,
    SG.key: frozenset({"교감주"}),
    GD.key: frozenset({"교감주", "편자주"}),
    BD.key: frozenset({"교감주"}),
    JT.key: frozenset({"각주"}),
    BH.key: frozenset({"각주"}),
    GB.key: frozenset(),
    CJ.key: frozenset({"각주"}),
    SDMG.key: frozenset({"각주", "소자쌍행"}),
    NS.key: frozenset({"교감주"}),
    DH_DB.key: frozenset({"소자쌍행", "교감주"}),
    JO_DB.key: frozenset({"교감주", "번역주", "각주"}),
    JB_DB.key: frozenset({"소자쌍행", "교감주"}),
}
# Small double-line text is part of the source (諱, 臣, 禮物上同), not apparatus.
# Dropping it would lose source text and join the characters around it.
NAHF_ORIGINAL_NOTE = "소자쌍행"
NAHF_ORIGINAL_NOTE_KEYS = frozenset(
    key for key, types in NAHF_NOTE_TYPES.items() if NAHF_ORIGINAL_NOTE in types
)
NAHF_HEADING_ATTRS = {
    BD.key: ({"align": "left", "type": "주제목"},),
    BH.key: (
        {"align": "left", "type": "주제목"},
        {"align": "left", "type": "소제목"},
    ),
    SS.key: ({"type": "주제목"},),
    SDMG.key: ({"type": "소제목"},),
    CJ.key: (
        {"align": "left", "type": "주제목"},
        {"align": "left", "type": "소제목"},
        {"type": "중제목"},
    ),
    NS.key: ({"align": "left", "type": "주제목"},),
    DH_DB.key: ({"align": "left", "type": "주제목"},),
    JB_DB.key: (
        {"align": "left", "type": "주제목"},
        {"align": "left", "type": "소제목"},
    ),
}
NAHF_EMPH_KEYS = frozenset({GD.key, BH.key, GB.key, JB_DB.key})
NAHF_LINK_KEYS = frozenset({JC.key, BD.key, CJ.key, DH_DB.key})
NAHF_PREFIX_RELAXED = frozenset({JD.key}) | NAHF_EXTENDED_KEYS
NAHF_ANNEX_KEYS = frozenset({CJ.key})
JC_INDEX_KINDS = frozenset({"이름", "지명", "서명", "관서"})
NAHF_INDEX_KINDS = {
    DH_DB.key: frozenset({"이름", "지명", "서명", "관서", "기타"}),
}


class _Excluded(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _profile(root: ET.Element) -> Profile:
    id_ = root.get("id", "")
    if root.tag == "item" and id_ == "muds":
        if root.get("org") == "국사편찬위원회" and root.get("name") == DONGIN.book:
            return DONGIN
    if root.tag == "level1" and re.fullmatch(r"muds_\d{3}", id_):
        return DONGIN
    if root.tag == "item" and re.fullmatch(r"dh\.[dkm]_\d{4}", id_):
        if (
            root.get("org") == "동북아역사재단"
            and root.get("itemID") == "dh"
            and root.get("itemName") == "동문휘고"
        ):
            return DONGMUN
    if root.tag == "item" and id_ == "jb.d":
        if (
            root.get("org") == "동북아역사재단"
            and root.get("itemID") == "jb"
            and root.get("itemName") == NORTHERN.book
            and root.get("name") == NORTHERN.book
        ):
            return NORTHERN
    if root.tag == "item" and re.fullmatch(r"jo\.[dk]_\d{4}", id_):
        if (
            root.get("org") == "동북아역사재단"
            and root.get("itemID") == "jo"
            and root.get("itemName") == FOREIGN.book
        ):
            return FOREIGN
    if root.tag == "item":
        for code, candidate in NAHF_AUTO_BY_ITEM.items():
            if (
                id_ == f"{code}.d"
                and root.get("org") == "동북아역사재단"
                and root.get("itemID") == code
                and root.get("itemName") == candidate.book
            ):
                return candidate
    raise ReleaseError("release_unknown")


def _layout(value: str | None) -> bool:
    return not (value or "").strip(" \t\r\n")


def _link(element: ET.Element, parent: str, profile: Profile) -> None:
    if profile == DONGIN:
        if (
            parent == "text"
            and set(element.attrib) == {"uri", "value"}
            and element.get("uri") == "hoi"
            and element.get("value")
            and not len(element)
        ):
            return
    elif (
        profile == DONGMUN
        and parent == "pTitle"
        and not element.attrib
        and _layout(element.text)
        and len(element)
        and all(
            child.tag == "linkid"
            and set(child.attrib) == {"id", "title"}
            and child.get("id")
            and not len(child)
            and _layout(child.text)
            and _layout(child.tail)
            for child in element
        )
    ):
        return
    raise _Excluded("unsupported_link")


def _note(note: ET.Element, profile: Profile) -> str:
    """An accepted note: original text between note markers, or "" for apparatus."""
    if note.get("type") != NAHF_ORIGINAL_NOTE:
        return ""
    content = note[0] if len(note) == 1 else None
    if (
        content is None
        or content.tag != "noteContent"
        or content.attrib
        or not _layout(note.text)
        or not _layout(content.tail)
        # The loader rejects nested note markers.
        or any(
            inner.get("type") == NAHF_ORIGINAL_NOTE
            for inner in content.iter("annotation")
        )
    ):
        raise _Excluded("original_note_structure")
    text = strip_xml_indentation(_inline_with_prose(content, profile)[0])
    text = text.strip(" \t\r\n")
    if not text:
        raise _Excluded("original_note_structure")
    return NOTE_OPEN + text + NOTE_CLOSE


def _inline_with_prose(
    element: ET.Element, profile: Profile, *, in_title: bool = False
) -> tuple[str, bool]:
    parts = [element.text or ""]
    has_prose = not in_title and bool((element.text or "").strip())
    for child in element:
        if child.tag == "pTitle" and element.tag == "paragraph":
            if profile == FOREIGN:
                raise _Excluded("unsupported_heading")
            if profile == JC:
                if child.attrib != {"align": "left"}:
                    raise _Excluded("unsupported_heading")
            elif profile == JD:
                if child.attrib not in (
                    {"type": "주제목", "align": "left"},
                    {"type": "소제목", "align": "left"},
                ):
                    raise _Excluded("unsupported_heading")
            elif profile.key in NAHF_HEADING_ATTRS:
                if child.attrib not in NAHF_HEADING_ATTRS[profile.key]:
                    raise _Excluded("unsupported_heading")
            else:
                attrs = {"type": "주제목"}
                if profile != DONGIN:
                    attrs["align"] = "left"
                if child.attrib != attrs:
                    raise _Excluded("unsupported_heading")
            title_text, _ = _inline_with_prose(child, profile, in_title=True)
            parts.append(title_text)
        elif child.tag == "index" and profile != DONGIN:
            kinds: set[str]
            if profile.key in NAHF_KEYS:
                kinds = set(NAHF_INDEX_KINDS.get(profile.key, JC_INDEX_KINDS))
            elif profile == DONGMUN:
                kinds = {"이름", "지명", "서명", "관서", "기타"}
            else:
                kinds = {"이름", "지명", "서명"}
            if set(child.attrib) != {"type"} or child.get("type") not in kinds:
                raise _Excluded("unsupported_index")
            if len(child):
                note_types = NAHF_NOTE_TYPES.get(profile.key, frozenset())
                for note in child:
                    if note.tag != "annotation" or note.get("type") not in note_types:
                        raise _Excluded("unsupported_index")
                index_text = child.text or ""
                parts.append(index_text)
                if not in_title and index_text.strip():
                    has_prose = True
                for note in child:
                    parts.append(_note(note, profile))
                    note_tail = note.tail or ""
                    parts.append(note_tail)
                    if not in_title and note_tail.strip():
                        has_prose = True
            else:
                index_text = child.text or ""
                parts.append(index_text)
                if not in_title and index_text.strip():
                    has_prose = True
        elif child.tag == "annotation" and profile.key in NAHF_NOTE_TYPES:
            if child.get("type") not in NAHF_NOTE_TYPES[profile.key]:
                raise _Excluded("unsupported_note")
            # A note alone is not prose: many headings carry only their writer.
            parts.append(_note(child, profile))
        elif child.tag == "name" and profile in (JC, GB):
            allowed = (
                {"align": "left"}
                if profile == JC
                else {"align": "right", "role": "저필자"}
            )
            if child.attrib != allowed or len(child):
                raise _Excluded("unsupported_inline")
            text = child.text or ""
            parts.append(text)
            if not in_title and text.strip():
                has_prose = True
        elif child.tag == "emph" and (profile == JC or profile.key in NAHF_EMPH_KEYS):
            emph_attrs = (
                ({"type": "bold", "align": "left"},)
                if profile == JC
                else (
                    {"type": "bold", "align": "left"},
                    {"type": "bold", "align": "right"},
                )
            )
            if child.attrib not in emph_attrs or len(child):
                raise _Excluded("unsupported_inline")
            text = child.text or ""
            parts.append(text)
            if not in_title and text.strip():
                has_prose = True
        elif child.tag in ("link", "linkid") and profile.key in NAHF_LINK_KEYS:
            pass
        elif child.tag == "pDate" and profile == BH:
            if child.attrib != {"align": "left", "type": "작성일"} or len(child):
                raise _Excluded("unsupported_inline")
            text = child.text or ""
            parts.append(text)
            if not in_title and text.strip():
                has_prose = True
        elif child.tag == "quotation" and profile == BH:
            if child.attrib or len(child):
                raise _Excluded("unsupported_inline")
            text = child.text or ""
            parts.append(text)
            if not in_title and text.strip():
                has_prose = True
        elif child.tag == "br" and not child.attrib and not len(child):
            if not _layout(child.text):
                raise _Excluded("unsupported_inline")
        elif child.tag == "link":
            _link(child, element.tag, profile)
        else:
            raise _Excluded("unsupported_inline")
        tail = child.tail or ""
        parts.append(tail)
        if not in_title and tail.strip():
            has_prose = True
    return "".join(parts), has_prose


def _nahf_paragraph_ok(attributes: dict[str, str]) -> bool:
    if set(attributes) - {"align", "indent"}:
        return False
    if attributes.get("align", "left") not in {"left", "right", "center"}:
        return False
    if "indent" in attributes and not re.fullmatch(r"[1-9]", attributes["indent"]):
        return False
    return True


def _body(text: ET.Element, profile: Profile) -> str:
    note_types = NAHF_NOTE_TYPES.get(profile.key)
    has_bad_note = False
    for node in text.iter():
        if node.tag == "newChar":
            raise _Excluded("unresolved_glyph")
        if node.tag == "annotation" and (
            note_types is None or node.get("type") not in note_types
        ):
            has_bad_note = True
    if has_bad_note:
        raise _Excluded("unsupported_note")
    if profile.key in NAHF_ORIGINAL_NOTE_KEYS and any(
        mark in part for part in text.itertext() for mark in (NOTE_OPEN, NOTE_CLOSE)
    ):
        raise _Excluded("note_marker_in_source")
    if text.attrib or not _layout(text.text):
        raise _Excluded("unsupported_body_structure")
    paragraphs: list[str] = []
    has_prose = False
    contents = 0
    for child in text:
        if not _layout(child.tail):
            raise _Excluded("text_outside_paragraphs")
        if child.tag == "link":
            _link(child, "text", profile)
            continue
        if child.tag == "content":
            if child.attrib or not _layout(child.text):
                raise _Excluded("unsupported_body_structure")
            contents += 1
        elif child.tag == "annex" and profile.key in NAHF_ANNEX_KEYS:
            if child.attrib or not _layout(child.text):
                raise _Excluded("unsupported_body_structure")
        else:
            raise _Excluded("unsupported_body_structure")
        for paragraph in child:
            if profile == JC:
                if (
                    paragraph.tag != "paragraph"
                    or paragraph.attrib not in ({"align": "left"}, {"align": "right"})
                    or not _layout(paragraph.tail)
                ):
                    raise _Excluded("unsupported_paragraph")
            elif profile.key in NAHF_EXTENDED_KEYS:
                if (
                    paragraph.tag != "paragraph"
                    or not _nahf_paragraph_ok(paragraph.attrib)
                    or not _layout(paragraph.tail)
                ):
                    raise _Excluded("unsupported_paragraph")
            else:
                paragraph_attrs = {} if profile == DONGIN else {"align": "left"}
                if (
                    paragraph.tag != "paragraph"
                    or paragraph.attrib != paragraph_attrs
                    or not _layout(paragraph.tail)
                ):
                    raise _Excluded("unsupported_paragraph")
            raw_para, para_has_prose = _inline_with_prose(paragraph, profile)
            # Title-only cross references do not establish that article's body.
            has_prose = has_prose or para_has_prose
            value = strip_xml_indentation(raw_para).strip(" \t\r\n")
            paragraphs.append(value)
    if contents != 1:
        raise _Excluded("unsupported_body_structure")
    body = "\n".join(value for value in paragraphs if value)
    if not has_prose:
        raise _Excluded("title_only_or_empty_body")
    if _REVIEW.search(body):
        raise _Excluded("mixed_script_or_placeholder_review")
    if "&#" in body:
        raise _Excluded("literal_character_reference")
    return body


def _title(level: ET.Element) -> str:
    title = level.find("front/biblioData/title/mainTitle")
    if title is None:
        return ""
    if len(title) or title.attrib:
        raise _Excluded("unsupported_title")
    return strip_xml_indentation(title.text).strip(" \t\r\n")


def import_documents(
    found: Iterable[ReleaseDocument], folder: Path, expected: Profile | None = None
) -> dict[str, object]:
    profile: Profile | None = None
    accepted = 0
    skipped: list[dict[str, str]] = []
    excluded_documents: list[dict[str, str]] = []
    hashes: list[str] = []
    seen: set[str] = set()
    documents_seen: set[str] = set()
    volume_ids: dict[str, set[str]] = {}
    with tempfile.TemporaryDirectory(prefix="cpe-titled-") as temporary:
        spool = Path(temporary)
        volume_files: dict[str, Path] = {}
        writers: dict[str, ValidatedBundleWriter] = {}

        def emit_record(volume: str, record: dict[str, Any]) -> None:
            nonlocal accepted
            assert profile is not None
            writer = writers.get(volume)
            if writer is None:
                path = spool / f"volume-{len(volume_files)}.texts.jsonl"
                volume_files[volume] = path
                writer = ValidatedBundleWriter(
                    path, bundle_name(volume), profile.namespace
                )
                writers[volume] = writer
            writer.write_record(record)
            volume_ids.setdefault(volume, set()).add(record["text_id"])
            accepted += 1

        def visit(level: ET.Element, titles: list[str], volume: str) -> None:
            assert profile is not None
            id_ = level.get("id", "")
            if not profile.identity.fullmatch(id_):
                raise ReleaseError("release_unknown")
            try:
                title = _title(level)
                here = [*titles, *([title] if title else [])]
            except _Excluded:
                here = []
                # An unsupported ancestor title also excludes its descendants.
                for entry in level.iter():
                    if entry.find("text") is not None:
                        skipped.append(
                            {"id": entry.get("id", ""), "reason": "unsupported_title"}
                        )
                return
            texts = level.findall("text")
            if texts:
                try:
                    if len(texts) != 1:
                        raise _Excluded("unsupported_body_structure")
                    body = _body(texts[0], profile)
                except _Excluded as error:
                    skipped.append({"id": id_, "reason": error.reason})
                else:
                    record: dict[str, Any] = {
                        "text_id": profile.namespace + id_,
                        "title": " · ".join([profile.book, *here]),
                        "source": profile.source,
                        "edition": profile.edition,
                        "range": "excerpt",
                        "boundary_start": "truncated",
                        "boundary_end": "truncated",
                        "text": body,
                    }
                    if profile.key in NAHF_ORIGINAL_NOTE_KEYS:
                        record["note_open"] = NOTE_OPEN
                        record["note_close"] = NOTE_CLOSE
                    if profile.halfwidth:
                        record["halfwidth_punctuation"] = True
                    date = level.find("front/biblioData/date/dateOccured")
                    if date is not None:
                        if len(date):
                            skipped.append({"id": id_, "reason": "unsupported_date"})
                        else:
                            match = _DATE.match(date.get("date", ""))
                            if match and int(match[1]) != 9999:
                                record["year"] = int(match[1])
                            if date.text:
                                record["era"] = date.text.strip()
                            emit_record(volume, record)
                    else:
                        emit_record(volume, record)
            for child in level:
                if _LEVEL.fullmatch(child.tag):
                    if profile.key not in NAHF_PREFIX_RELAXED and not child.get(
                        "id", ""
                    ).startswith(id_ + "_"):
                        raise ReleaseError("release_unknown")
                    visit(child, here, volume)

        try:
            for document in found:
                raw, root = unpack_document(document)
                del document
                if expected is not None:
                    if root.tag != "item" or root.get("itemName") != expected.book:
                        raise ReleaseError("release_unknown")
                    current = expected
                else:
                    current = _profile(root)
                if profile is not None and current != profile:
                    raise ReleaseError("release_unknown")
                profile = current
                hashes.append(hashlib.sha256(raw).hexdigest())
                del raw
                root_id = root.get("id", "")
                doc_key = root_id
                if profile.key in NAHF_KEYS:
                    level1_ids = [
                        child.get("id", "") for child in root if child.tag == "level1"
                    ]
                    doc_key = root_id + ":" + ",".join(level1_ids)
                if doc_key in documents_seen:
                    raise ReleaseError("release_existing_conflict")
                documents_seen.add(doc_key)
                if (profile == DONGMUN and not root_id.startswith("dh.d_")) or (
                    profile == FOREIGN and not root_id.startswith("jo.d_")
                ):
                    excluded_documents.append(
                        {"id": root_id, "reason": "translation_or_modified_layer"}
                    )
                    del root
                    continue
                for element in root.iter():
                    if _LEVEL.fullmatch(element.tag):
                        id_ = element.get("id", "")
                        if not profile.identity.fullmatch(id_):
                            raise ReleaseError("release_unknown")
                        if id_ in seen:
                            raise ReleaseError("release_existing_conflict")
                        seen.add(id_)
                if root.tag == "item" and any(
                    child.tag != "front" and not _LEVEL.fullmatch(child.tag)
                    for child in root
                ):
                    raise ReleaseError("release_unknown")
                if root.tag == "level1":
                    visit(root, [], root_id)
                else:
                    for child in root:
                        if _LEVEL.fullmatch(child.tag):
                            if profile in (DONGMUN, FOREIGN) and (
                                child.tag != "level1" or child.get("id") != root_id
                            ):
                                raise ReleaseError("release_unknown")
                            if profile == NORTHERN and (
                                child.tag != "level1"
                                or not re.fullmatch(r"jb\.d_\d{4}", child.get("id", ""))
                            ):
                                raise ReleaseError("release_unknown")
                            if profile == JC and (
                                child.tag != "level1"
                                or not re.fullmatch(r"jc\.d_\d{4}", child.get("id", ""))
                            ):
                                raise ReleaseError("release_unknown")
                            visit(
                                child,
                                [],
                                root_id
                                if profile in (DONGMUN, FOREIGN)
                                else child.get("id", ""),
                            )
                for writer in writers.values():
                    writer.release_fd()
                del root
            if profile is None or not accepted:
                raise ReleaseError("release_empty")
            publish_files: dict[str, Path | ValidatedBundle] = {
                volume: writer.close() for volume, writer in writers.items()
            }
            report = (
                json.dumps(
                    {
                        "schema": 1,
                        "importer": profile.key,
                        "book": profile.book,
                        "source": profile.source,
                        "input_sha256": hashes,
                        "accepted": accepted,
                        "skipped": len(skipped),
                        "skipped_articles": skipped,
                        "excluded_documents": excluded_documents,
                    },
                    ensure_ascii=False,
                    indent=1,
                )
                + "\n"
            )
            target = folder / profile.key
            save_streamed_bundles(
                target,
                publish_files,
                profile.namespace,
                volume_ids=volume_ids,
                report=report,
                keep_existing=True,
            )
        finally:
            for writer in writers.values():
                writer.release_fd()
    return {
        "book": profile.book,
        "articles": accepted,
        "folder": str(target),
        "skipped_articles": len(skipped),
        "report": str(target / "import-report.json"),
    }


def import_nahf_zip(
    path: Path,
    folder: Path,
    *,
    checkpoint: Checkpoint = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, object]:
    """The supported .d collections in a NAHF 15163258 ZIP, ignoring others.

    Every collection is converted into a staging folder first and published by
    publish_works only after all of them succeeded, so an unknown collection, a
    conflict or a stop leaves folder as it was.
    """
    profiles = dict(NAHF_BY_ITEM)
    if checkpoint:
        checkpoint()
    # Only reading the archive is "unreadable". Staging and publishing write
    # into folder and let OSError through, which callers report as a write
    # failure like every other release route; catching OSError around the
    # whole block would blame the ZIP for a full disk or a locked destination.
    try:
        archive = zipfile.ZipFile(path)
    except ZIP_READ_ERRORS:
        raise ReleaseError("release_unreadable") from None
    with archive:
        _check_duplicate_members(archive.infolist())
        groups: dict[str, list[zipfile.ZipInfo]] = {}
        for info in archive.infolist():
            code = nahf_member_code(info.filename)
            if code is not None and code in profiles:
                groups.setdefault(code, []).append(info)
        if not groups:
            raise ReleaseError("release_empty")
        members = [info for code in groups for info in groups[code]]
        # The archive is read member by member; the same bounds protect this
        # route as the single-document release route in cpe.local.releases.
        if sum(info.file_size for info in members) > MAX_TOTAL_BYTES:
            raise ReleaseError("release_large")
        if any(info.file_size > MAX_MEMBER_BYTES for info in members):
            raise ReleaseError("release_large")
        remaining = [MAX_TOTAL_BYTES]
        done = [0]
        if progress:
            progress(0, len(members), "")

        def read_member(info: zipfile.ZipInfo) -> bytes:
            # Members are read lazily while import_documents writes the
            # staging folder, so read errors are classified here, at the read.
            try:
                data = read_zip_member(
                    archive,
                    info,
                    max_bytes=MAX_MEMBER_BYTES,
                    total_remaining=remaining[0],
                    checkpoint=checkpoint,
                )
            except ZIP_READ_ERRORS:
                raise ReleaseError("release_unreadable") from None
            remaining[0] -= len(data)
            done[0] += 1
            if progress:
                progress(done[0], len(members), info.filename)
            return data

        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".release-", dir=folder) as temp:
            stage = Path(temp)
            staged = [
                import_documents(
                    (
                        read_member(info)
                        for info in sorted(groups[code], key=lambda item: item.filename)
                    ),
                    stage,
                    expected=profiles[code],
                )
                for code in sorted(groups)
            ]
            if checkpoint:
                checkpoint()
            works = [Path(str(result["folder"])) for result in staged]
            publish_works(works, folder)
    results = [
        {
            **result,
            "folder": str(folder / work.name),
            "report": str(folder / work.name / "import-report.json"),
        }
        for result, work in zip(staged, works, strict=True)
    ]
    if len(results) == 1:
        return results[0]
    return {
        "book": " · ".join(str(result["book"]) for result in results),
        "articles": sum(cast(int, result["articles"]) for result in results),
        "folder": str(folder),
        "skipped_articles": sum(
            cast(int, result["skipped_articles"]) for result in results
        ),
        "reports": [result["report"] for result in results],
    }
