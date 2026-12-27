"""Read the first page of Jodo-shu Zensho references.

The provider expands spelling variants and includes notes in the line display.
See docs/research/jozen-search-window.md for edition and citation boundaries.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from dataclasses import dataclass

from cpe._archive_page import FORBIDDEN as FORM_SYNTAX
from cpe._archive_page import MAX_BYTES, ArchivePage, children
from cpe.cancellation import Checkpoint
from cpe.html_tree import Node
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

BASE = "https://jodoshuzensho.jp/jozensearch_post/search/"
SEARCH_URL = BASE + "connect_jozen_DB.php"
PROVIDER = "浄土宗総合研究所"
MAX_CHARS = 50
PAGE_ITEMS = 50
FORBIDDEN = FORM_SYNTAX + "."
_LINE = re.compile(r"(?:[JZ](?:0[1-9]|1[0-9])|J20)_[0-9]{4}[AB][0-9]{2}")
_HEADINGS = ["巻_頁段行", "画像", "書名", "著者・巻数", "本文"]


class JozenError(RuntimeError):
    """The form or returned page could not be verified."""


class JozenCapReached(RuntimeError):
    """The search would exceed the session limit."""


@dataclass(frozen=True)
class Item:
    line: str
    title: str
    author_volume: str

    @property
    def url(self) -> str:
        return f"{BASE}detail.php?lineno={self.line}"


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _count(page: ArchivePage, term: str) -> int:
    target = page.one(n for n in page.root.walk() if n.attrs.get("id") == "resultbox")
    labels = [n for n in target.walk() if n.tag == "li"]
    # The second label is a provider expression. Only the first echoes the
    # submitted term. Never treat the expression as a literal or evaluate it.
    if len(labels) != 2 or page.title(labels[0]) != term:
        raise JozenError("search_layout")
    counts = [
        n.text()
        for n in page.root.walk()
        if n.tag == "p" and n.has_class("rlt1") and not n.explicitly_hidden()
    ]
    if len(counts) != 2 or counts[0] != counts[1]:
        raise JozenError("search_layout")
    match = re.fullmatch(
        r"検索結果：全(0|[1-9][0-9]{0,8})件（\s*(1〜\s*)?([0-9]{1,2})件を表示）",
        counts[0],
    )
    if match is None:
        raise JozenError("search_layout")
    total = int(match[1])
    # A complete small result shows only the number displayed. The first
    # page of a larger result also gives a one-based range.
    if (
        (total > PAGE_ITEMS and not match[2])
        or (not total and match[2])
        or match[3] != str(min(total, PAGE_ITEMS))
    ):
        raise JozenError("search_layout")
    return total


def _item(page: ArchivePage, row: Node, term: str) -> Item:
    cells = children(row)
    if len(cells) != len(_HEADINGS) or any(cell.tag != "td" for cell in cells):
        raise JozenError("search_layout")
    anchor = page.one(children(cells[0]))
    line = page.title(anchor)
    if (
        anchor.tag != "a"
        or not _LINE.fullmatch(line)
        or cells[0].text() != line
        or anchor.attrs.get("href") != f"detail.php?lineno={line}&okikae={term}"
    ):
        raise JozenError("search_layout")
    # The final column combines two lines, interlinear notes and readings.
    # Keep only the catalogue fields and the independently usable locator.
    author = page.title(cells[3]) if cells[3].text() else ""
    return Item(line, page.title(cells[2]), author)


def parse(raw: bytes, term: str) -> Fetched:
    page = ArchivePage(raw, JozenError, highlight="")
    total = _count(page, term)
    table = page.one(
        n for n in page.root.walk() if n.tag == "table" and n.has_class("result_table")
    )
    rows = [n for n in table.walk() if n.tag == "tr"]
    if len(rows) != 1 + min(PAGE_ITEMS, total):
        raise JozenError("search_layout")
    headers = children(rows[0])
    if (
        any(h.tag != "th" for h in headers)
        or [page.title(h) for h in headers] != _HEADINGS
    ):
        raise JozenError("search_layout")
    items = tuple(_item(page, row, term) for row in rows[1:])
    if len({item.line for item in items}) != len(items):
        raise JozenError("search_layout")
    return Fetched(items, total)


class JozenClient(RateLimitedSearchClient):
    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _allowed_hosts = ("jodoshuzensho.jp",)
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler
    _transport_error = JozenError
    _cap_error = JozenCapReached

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        if (
            not isinstance(term, str)
            or not 1 <= len(term) <= MAX_CHARS
            or has_unsafe_query_chars(term)
            or term.casefold() in {"and", "or", "not"}
            or any(char.isspace() or char in FORBIDDEN for char in term)
        ):
            raise JozenError("search_query")
        request = urllib.request.Request(
            SEARCH_URL, data=urllib.parse.urlencode({"keywd": term}).encode("ascii")
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
