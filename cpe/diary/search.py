"""Read one article page from the Korean Studies Institute diary database.

See docs/research/diary-search-window.md for the GS tab and source boundaries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from cpe._archive_page import MAX_BYTES as MAX_BYTES
from cpe._archive_page import ArchiveClient, ArchivePage, children
from cpe.cancellation import Checkpoint
from cpe.html_tree import Node

BASE = "https://diary.ugyo.net"
SEARCH_URL = BASE + "/search/list"
PAGE_ITEMS = 20
_ARTICLE = re.compile(r"ACKS_DY_[0-9]{8}_[0-9]{4}_[0-9]{3}_[0-9]{5}")


class DiaryError(RuntimeError):
    """The diary search or its article list could not be verified."""


class DiaryCapReached(RuntimeError):
    """The session limit prevented another request."""


@dataclass(frozen=True)
class Item:
    record_id: str
    title: str
    snippet: str
    truncated: bool

    @property
    def url(self) -> str:
        return f"{BASE}/inLink?dataId={self.record_id}"


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _count(page: ArchivePage, section: str) -> int:
    tab = page.one(
        n
        for n in page.root.walk()
        if n.tag == "a" and n.attrs.get("data-sec-id") == section
    )
    digits = tab.attrs.get("data-sec-count", "")
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", digits):
        raise DiaryError("search_layout")
    total = int(digits)
    if section and (
        not tab.parent
        or not tab.parent.has_class("selected")
        or tab.text() != f"기사({total:,})"
    ):
        raise DiaryError("search_layout")
    return total


def _anchor(node: Node, record_id: str) -> Node:
    links = children(node)
    if (
        len(links) != 1
        or links[0].tag != "a"
        or links[0].attrs.get("data-rec-type") != "GS"
        or links[0].attrs.get("data-rec-id") != record_id
        or links[0].text() != node.text()
    ):
        raise DiaryError("search_layout")
    return links[0]


def _item(page: ArchivePage, row: Node, ordinal: int) -> Item:
    record_id = row.attrs.get("data-rec-id", "")
    cells = children(row)
    if (
        not _ARTICLE.fullmatch(record_id)
        or row.attrs.get("data-solr-id") != record_id
        or row.attrs.get("data-sec-id") != "GS"
        or row.attrs.get("data-cur-pos") != str(ordinal)
        or len(cells) != 3
        or any(cell.tag != "td" for cell in cells)
        or cells[0].text() != str(ordinal)
    ):
        raise DiaryError("search_layout")
    fields = children(cells[1])
    if (
        len(fields) != 2
        or not fields[0].has_class("list__title")
        or not fields[1].has_class("list__txt")
    ):
        raise DiaryError("search_layout")
    title = page.title(_anchor(fields[0], record_id))
    snippet, truncated = page.excerpt(_anchor(fields[1], record_id))
    return Item(record_id, title, snippet, truncated)


def parse(raw: bytes, term: str) -> Fetched:
    page = ArchivePage(raw, DiaryError, highlight="hl1")
    overall = _count(page, "")
    total = _count(page, "GS")
    content = page.one(n for n in page.root.walk() if n.has_class("content--bottom"))
    heading = page.one(n for n in content.walk() if n.tag == "h2")
    section = page.one(n for n in content.walk() if n.has_class("search-section"))
    label = page.one(n for n in section.walk() if n.tag == "h3")
    if (
        total > overall
        or heading.text()
        != f'"{term}"에 대해 총 {overall:,}건의 자료가 검색되었습니다.'
        or label.text() != f"기사 ({total:,})"
    ):
        raise DiaryError("search_layout")
    table = page.one(
        n for n in section.walk() if n.tag == "table" and n.has_class("wtable--article")
    )
    rows = [n for n in table.walk() if n.tag == "tr"]
    if len(rows) != min(PAGE_ITEMS, total):
        raise DiaryError("search_layout")
    if not total:
        notice = page.one(n for n in section.walk() if n.tag == "td")
        if (
            not notice.has_class("tal")
            or notice.text() != "검색결과가 존재하지 않습니다."
        ):
            raise DiaryError("search_layout")
    items = tuple(_item(page, row, index) for index, row in enumerate(rows, 1))
    if len({item.record_id for item in items}) != len(items):
        raise DiaryError("search_layout")
    return Fetched(items, total)


class DiaryClient(ArchiveClient):
    _cap_error = DiaryCapReached
    _transport_error = DiaryError
    _allowed_hosts = ("diary.ugyo.net",)

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        fields = {"q": f"query†{term}", "secId": "GS"}
        return parse(self._first_page(term, SEARCH_URL, fields, checkpoint), term)
