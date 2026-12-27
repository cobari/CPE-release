"""Read one page of the four-institute Korean private-record search.

See docs/research/regional-search-window.md for the verified reader actions
and the distinction between text fragments and descriptive summaries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from cpe._archive_page import MAX_BYTES as MAX_BYTES
from cpe._archive_page import ArchiveClient, ArchivePage, children
from cpe.cancellation import Checkpoint
from cpe.html_tree import Node

BASE = "https://record.or.kr"
SEARCH_URL = BASE + "/ela/search/elasticlist"
PAGE_ITEMS = 20
_INSTITUTIONS = {
    "한국국학진흥원": "ksi",
    "한국유교문화진흥원": "ikcc",
    "한국학호남진흥원": "hiks",
    "율곡국학진흥원": "yulgok",
}
_LOCATOR = re.compile(
    r"locateToOriSite\('([A-Za-z0-9_.祭文-]{1,160})', '([^']{1,32})', this\)"
)
_KSI_VIEWERS = {
    "ACKS_DY_": "https://diary.ugyo.net/item?cate=book#node?cate=book&dataId=",
    "ACKS_MT_": "https://book.ugyo.net/item?cate=book#node?cate=book&dataId=",
    "ACKS_DM_": "https://doc.ugyo.net/item?#node?dataId=",
}


class RegionalError(RuntimeError):
    """The search or the returned citations could not be verified."""


class RegionalCapReached(RuntimeError):
    """The session limit prevented another request."""


@dataclass(frozen=True)
class Item:
    archive: str
    record_id: str
    institution: str
    title: str
    record_type: str
    category: str
    author: str
    url: str
    snippet: str
    truncated: bool


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _reader_url(archive: str, record_id: str) -> str:
    # The portal passes an institution and local ID to its reader action.
    # Build the fixed destinations without executing page scripts or analytics.
    if record_id.startswith(tuple(_KSI_VIEWERS)) and archive != "ksi":
        raise RegionalError("search_layout")
    if record_id.startswith("HIKS_") and archive != "hiks":
        raise RegionalError("search_layout")
    if archive == "hiks" and record_id.startswith("HIKS_"):
        key = record_id.replace("祭文", "", 1)
        if re.fullmatch(r"HIKS_[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", key):
            return "http://db.hiks.or.kr/munjung/node.do?&dataId=" + key
    elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", record_id):
        if archive == "ksi":
            for prefix, url in _KSI_VIEWERS.items():
                if record_id.startswith(prefix) and len(record_id) > len(prefix):
                    return url + record_id
            key = record_id.partition("_")[0]
            if key.isdecimal():
                return (
                    "https://search.koreastudy.or.kr/search/view?schc_data_bnd_id="
                    + key
                )
        elif archive == "ikcc":
            return "https://archives.ikcc.or.kr/kstudies/" + record_id
        elif archive == "yulgok":
            return f"https://db.yulgok.or.kr/inLink?dataId={record_id}_001"
    raise RegionalError("search_layout")


def _fields(page: ArchivePage, row: Node) -> dict[str, str]:
    meta = page.one(n for n in row.walk() if n.has_class("meta"))
    fields: dict[str, str] = {}
    for pair in children(meta):
        cells = children(pair)
        if pair.tag != "dl" or [c.tag for c in cells] != ["dt", "dd"]:
            raise RegionalError("search_layout")
        key = cells[0].text().removesuffix(":").strip()
        if key in fields:
            raise RegionalError("search_layout")
        fields[key] = page.title(cells[1]) if cells[1].text() else ""
    if "유형" not in fields or "유형분류" not in fields:
        raise RegionalError("search_layout")
    return fields


def _item(page: ArchivePage, row: Node, term: str) -> Item:
    brief = page.one(n for n in children(row) if n.has_class("brief"))
    area = page.one(n for n in children(brief) if n.has_class("text_area"))
    title = page.one(n for n in children(area) if n.has_class("title"))
    name = page.one(n for n in title.walk() if n.tag == "a" and n.has_class("name"))
    owner = page.one(n for n in title.walk() if n.tag == "a" and n is not name)
    action = _LOCATOR.fullmatch(name.attrs.get("onclick", ""))
    if not action or name.attrs.get("data-q") != term or name.attrs.get("href") != "#":
        raise RegionalError("search_layout")
    record_id, institution = action.groups()
    archive = _INSTITUTIONS.get(institution)
    if (
        archive is None
        or page.title(owner) != institution
        or owner.attrs.get("onclick") != f"connectDataStat('{record_id}')"
    ):
        raise RegionalError("search_layout")
    fields = _fields(page, area)
    detail = page.one(
        n for n in children(brief) if n.tag == "a" and n.has_class("btn_area")
    )
    if detail.attrs.get("data-q") != term or detail.attrs.get("onclick") != (
        f"setDetailData('{record_id}', '{institution}', "
        f"'{fields['유형']}', '{fields['유형분류']}', this)"
    ):
        raise RegionalError("search_layout")
    descriptions = [n for n in children(area) if n.tag == "p" and n.has_class("desc")]
    if len(descriptions) != 1:
        raise RegionalError("search_layout")
    # The same field also holds summaries and modern descriptions.
    # Only the inspected HIKS text-record family supplied Han excerpts.
    snippet, truncated = "", False
    if archive == "hiks" and ".TXT." in record_id:
        snippet, truncated = page.excerpt(descriptions[0])
    return Item(
        archive,
        record_id,
        institution,
        page.title(name),
        fields["유형"],
        fields["유형분류"],
        fields.get("저자", ""),
        _reader_url(archive, record_id),
        snippet,
        truncated,
    )


def parse(raw: bytes, term: str) -> Fetched:
    page = ArchivePage(raw, RegionalError, highlight="srt-word")
    for field, expected in (("query", term), ("outerDBChk", "N")):
        control = page.one(
            n
            for n in page.root.walk()
            if n.tag == "input" and n.attrs.get("id") == field
        )
        if control.attrs.get("value") != expected:
            raise RegionalError("search_layout")
    results = page.one(n for n in page.root.walk() if n.has_class("search_wrap"))
    heading = page.one(n for n in results.walk() if n.has_class("result_txt"))
    echo = page.one(n for n in heading.walk() if n.tag == "strong")
    if echo.text() != term:
        raise RegionalError("search_layout")
    # The empty form nests the page-size selector inside the status paragraph.
    message = heading.raw_text(skip=("select",)).strip()
    if message == f"{term} 으로 검색된 결과가 없습니다.":
        if any(
            n.classes() & {"result_li_02", "brief", "paging_wrap"}
            for n in results.walk()
        ):
            raise RegionalError("search_layout")
        return Fetched((), 0)
    digits = page.one(n for n in heading.walk() if n.tag == "em").text()
    if (
        not re.fullmatch(r"[1-9][0-9]{0,8}", digits)
        or message != f"{term} 으로 검색된 결과 {digits}건입니다."
    ):
        raise RegionalError("search_layout")
    total = int(digits)
    listing = page.one(n for n in results.walk() if n.has_class("result_li_02"))
    rows = [n for n in children(listing) if n.has_class("group")]
    if len(rows) != min(total, PAGE_ITEMS):
        raise RegionalError("search_layout")
    if total > PAGE_ITEMS or any(n.has_class("paging_wrap") for n in results.walk()):
        paging = page.one(n for n in results.walk() if n.has_class("paging_wrap"))
        count = page.one(n for n in paging.walk() if n.has_class("total"))
        current = page.one(n for n in paging.walk() if n.has_class("active"))
        if count.text() != f"총 {digits} 건" or current.text() != "1":
            raise RegionalError("search_layout")
    items = tuple(_item(page, row, term) for row in rows)
    if len({(item.archive, item.record_id) for item in items}) != len(items):
        raise RegionalError("search_layout")
    return Fetched(items, total)


class RegionalClient(ArchiveClient):
    _cap_error = RegionalCapReached
    _transport_error = RegionalError
    _allowed_hosts = ("record.or.kr",)

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        return parse(self._first_page(term, SEARCH_URL, {"q": term}, checkpoint), term)
