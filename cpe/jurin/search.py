"""Read the first page of Kanbun catalogue references from Jurin DB.

Its main keyword also matches bibliographic fields. Keep each reference
separate from the plain-text, punctuated and facsimile layers. See
docs/research/jurin-search-window.md for edition and field checks.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from dataclasses import dataclass

from cpe._archive_page import FORBIDDEN as FORM_SYNTAX
from cpe._archive_page import MAX_BYTES, children
from cpe.cancellation import Checkpoint
from cpe.html_tree import HtmlTree, Node
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

BASE = "https://www2.sal.tohoku.ac.jp/jurin/"
SEARCH_URL = BASE + "database.cgi"
PROVIDER = "日本儒林叢書全文データベース"
MAX_CHARS = 50
PAGE_ITEMS = 10
FORBIDDEN = FORM_SYNTAX + "."
_READER = re.compile(
    r"https?://www2\.sal\.tohoku\.ac\.jp/jurin/database_touten\.cgi"
    r"\?key=(DATA\.[0-9]{7}_([0-9]{3}))"
)
_LOCATION = re.compile(
    r".+・巻(?:0[1-9]|1[0-4])・編[0-9]{2}（写真版：page=([0-9]{1,3})）"
)


class JurinError(RuntimeError):
    """The Kanbun form or first page could not be verified."""


class JurinCapReached(RuntimeError):
    """The session limit prevented another search."""


@dataclass(frozen=True)
class Item:
    key: str
    title: str
    author: str
    date: str
    location: str

    @property
    def url(self) -> str:
        return f"{BASE}database_touten.cgi?key={self.key}"


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _count(root: Node, term: str) -> int:
    centers = [n for n in root.walk() if n.tag == "center"]
    if not centers or any(n.explicitly_hidden() for n in centers[0].walk()):
        raise JurinError("search_layout")
    counts = re.fullmatch(
        r"日本儒林叢書テキストデータベース\s+検索条件："
        + re.escape(term)
        + r" 漢文\s+([1-9][0-9]{0,8}) 件のデータのうち "
        r"(0|[1-9][0-9]{0,8}) 件該当しました。\s+検索画面に戻る",
        centers[0].text(),
    )
    if not counts or int(counts[2]) > int(counts[1]):
        raise JurinError("search_layout")
    total = int(counts[2])
    if total:
        if len(centers) != 1:
            raise JurinError("search_layout")
    elif (
        len(centers) != 2
        or centers[1].explicitly_hidden()
        or centers[1].text() != "該当するものがありませんでした"
    ):
        raise JurinError("search_layout")
    return total


def _item(header: Node) -> Item:
    # The provider leaves paragraph tags open. Each body can contain the
    # next result in the parsed tree. Read only direct heading siblings.
    row = header.parent
    if row is None or row.explicitly_hidden():
        raise JurinError("search_layout")
    parts = children(row)
    if (
        [n.tag for n in parts] != ["b", "input", "input", "p"]
        or parts[0] is not header
        or any(n.explicitly_hidden() for n in parts[:3])
        or [n.attrs.get("value") for n in parts[1:3]] != ["読点", "PDF"]
        or children(header)
    ):
        raise JurinError("search_layout")
    # Read a single identifier from the button. Never execute the handler,
    # pass its URL through to the user or follow the PDF control.
    links = re.findall(
        r"""window\.open\(["']([^"']+)["']\)""", parts[1].attrs.get("onclick", "")
    )
    reader = _READER.fullmatch(links[0]) if len(links) == 1 else None
    lines = [s.strip() for s in header.text().splitlines() if s.strip()]
    if (
        not reader
        or len(lines) != 2
        or any(len(s) > 2048 or has_unsafe_query_chars(s) for s in lines)
    ):
        raise JurinError("search_layout")
    author, _, title_date = lines[0].partition("：")
    title, _, date = title_date.rpartition(" (成立：")
    place = _LOCATION.fullmatch(lines[1])
    if (
        not author.strip()
        or not title.strip()
        or not date.endswith(")")
        or not date[:-1].strip()
        or not place
        or int(place[1]) != int(reader[2])
    ):
        raise JurinError("search_layout")
    return Item(reader[1], title.strip(), author.strip(), date[:-1].strip(), lines[1])


def parse(raw: bytes, term: str) -> Fetched:
    tree = HtmlTree(JurinError, parents=True)
    try:
        tree.feed(raw.decode("cp932"))
        tree.close()
    except (ValueError, AssertionError) as exc:
        raise JurinError("search_layout") from exc
    if not tree.closed:
        raise JurinError("search_layout")
    total = _count(tree.root, term)
    headers = [
        n
        for n in tree.root.walk()
        if n.tag == "b" and n.parent is not None and n.parent.tag == "p"
    ]
    if len(headers) != min(total, PAGE_ITEMS):
        raise JurinError("search_layout")
    items = tuple(_item(header) for header in headers)
    if len({item.key for item in items}) != len(items):
        raise JurinError("search_layout")
    return Fetched(items, total)


def _query(term: str) -> str:
    if (
        not isinstance(term, str)
        or not 1 <= len(term) <= MAX_CHARS
        or has_unsafe_query_chars(term)
        or term.casefold() in {"and", "or", "not"}
        or any(char.isspace() or char in FORBIDDEN for char in term)
    ):
        raise JurinError("search_query")
    try:
        if term.encode("cp932").decode("cp932") != term:
            raise JurinError("search_query")
    except UnicodeError as exc:
        raise JurinError("search_query") from exc
    # The keyword and unselected classification fields share the same name.
    return urllib.parse.urlencode(
        [
            ("IDv001", term),
            ("IDn001", "and"),
            ("keys15", ""),
            ("keys13", ""),
            ("IDv001", ""),
            ("equal21", "漢文"),
            ("print", str(PAGE_ITEMS)),
        ],
        encoding="cp932",
    )


class JurinClient(RateLimitedSearchClient):
    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _allowed_hosts = ("www2.sal.tohoku.ac.jp",)
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler
    _transport_error = JurinError
    _cap_error = JurinCapReached

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        request = urllib.request.Request(SEARCH_URL + "?" + _query(term))
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
