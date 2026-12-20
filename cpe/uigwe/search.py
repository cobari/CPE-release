"""Read one page of Oegyujanggak Uigwe original-text references.

The page-wide total combines multiple indexes, including modern Korean.
Only the active original-text tab and its own table identify this result set.
See docs/research/uigwe-search-window.md for the checked form and rights.
"""

from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from cpe.html_tree import HtmlTree, Node
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

BASE = "https://www.museum.go.kr/uigwe"
SEARCH_URL = BASE + "/search/search"
PAGE_ITEMS = 10
MAX_CHARS = 80
MAX_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
FORBIDDEN = """+-|{}()@"'?*/\\[]<>=!~^:$&%_#"""
Transport = Callable[[urllib.request.Request, float], bytes]
_ACTION = re.compile(
    r"javascript:goView\('c','(uig_[0-9]{3})','([^']{1,80})',"
    r"'(uig_[0-9]{3}(?:_[0-9]{4}){1,4})'\);?"
)
_COUNT = r"(0|[1-9][0-9]{0,8})"
_HEADINGS = ["번호", "의궤명", "간행년도", "본문내용"]


class UigweError(RuntimeError):
    """The keyword or the provider response could not be verified."""


class UigweCapReached(RuntimeError):
    """The session limit prevented a new request."""


@dataclass(frozen=True)
class Item:
    book_id: str
    content_id: str
    title: str
    date: str
    snippet: str
    truncated: bool
    url: str


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _one(nodes: Iterable[Node]) -> Node:
    values = list(nodes)
    if len(values) != 1:
        raise UigweError("search_layout")
    return values[0]


def _children(node: Node) -> list[Node]:
    return [part for part in node.parts if isinstance(part, Node)]


def _state(root: Node, term: str) -> tuple[Node, int]:
    active = _one(n for n in root.walk() if n.has_class("menuon"))
    tab = re.fullmatch(r"원문\s*\(" + _COUNT + r"\)", active.text())
    if (
        active.tag != "a"
        or active.attrs.get("href") != "javascript:goListSearch('c');"
        or tab is None
    ):
        raise UigweError("search_layout")
    total = int(tab[1])
    heading = _one(
        n for n in root.walk() if n.tag == "h1" and n.has_class("search_title")
    )
    overall = re.fullmatch(
        r"검색어\s*:\s*" + re.escape(term) + r"\s+총\s*" + _COUNT + "건", heading.text()
    )
    if not overall or int(overall[1]) < total:
        raise UigweError("search_layout")
    section = _one(n for n in root.walk() if n.has_class("search_list"))
    label = _one(
        n for n in section.walk() if n.tag == "h2" and n.has_class("search_title")
    )
    count = re.match(r"의궤\s*텍스트\s*\(총\s*" + _COUNT + r"건\)", label.text())
    if not count or int(count[1]) != total:
        raise UigweError("search_layout")
    for name, value in (("pageUnit", str(PAGE_ITEMS)), ("sortField", "")):
        control = _one(
            n
            for n in section.walk()
            if n.tag == "select" and n.attrs.get("name") == name
        )
        selected = _one(
            n for n in control.walk() if n.tag == "option" and "selected" in n.attrs
        )
        if selected.attrs.get("value") != value:
            raise UigweError("search_layout")
    table = _one(
        n for n in section.walk() if n.tag == "table" and n.has_class("wtable")
    )
    return table, total


def _item(row: Node, ordinal: int, term: str) -> Item:
    cells = _children(row)
    if (
        len(cells) != 4
        or any(n.tag != "td" for n in cells)
        or cells[0].text() != str(ordinal)
        or any(not n.has_class("ltxt") for n in cells[1:])
    ):
        raise UigweError("search_layout")
    title = _one(_children(cells[1]))
    action = _ACTION.fullmatch(title.attrs.get("href", ""))
    if (
        title.tag != "a"
        or title.attrs.get("onclick")
        or not title.text()
        or title.text() != cells[1].text()
        or not action
        or action[2] != term
        or not action[3].startswith(action[1] + "_")
        or any(n.tag not in ("a", "span") for n in title.walk())
        or _children(cells[2])
    ):
        raise UigweError("search_layout")
    # Never execute a result action or accept a destination from the page.
    book_id, _, content_id = action.groups()
    fields = {"serviceType": "c", "contentid": content_id, "id": book_id, "hl": term}
    url = BASE + "/content/contentView2?" + urllib.parse.urlencode(fields)
    # A glyph image or new container can separate unrelated fragments.
    # Retain only metadata if removing the markup could join those fragments.
    body = cells[3]
    original = all(
        not n.explicitly_hidden()
        and (
            n is body
            or n.tag == "br"
            or (n.tag == "span" and n.has_class("font_color1"))
        )
        for n in body.walk()
    )
    excerpt = body.text() if original else ""
    return Item(
        book_id,
        content_id,
        title.text(),
        cells[2].text(),
        excerpt[:MAX_SNIPPET],
        len(excerpt) > MAX_SNIPPET,
        url,
    )


def parse(raw: bytes, term: str) -> Fetched:
    page = HtmlTree(UigweError)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise UigweError("search_layout") from error
    if not page.closed:
        raise UigweError("search_layout")
    table, total = _state(page.root, term)
    rows = [node for node in table.walk() if node.tag == "tr"]
    if not rows:
        raise UigweError("search_layout")
    header = _children(rows[0])
    if any(n.tag != "th" for n in header) or [n.text() for n in header] != _HEADINGS:
        raise UigweError("search_layout")
    if total == 0:
        empty = _one(_children(_one(rows[1:])))
        if (
            empty.tag != "td"
            or empty.attrs.get("colspan") != "5"
            or _children(empty)
            or empty.text() != "검색된 자료가 존재하지 않습니다."
        ):
            raise UigweError("search_layout")
        return Fetched((), 0)
    if len(rows) - 1 != min(PAGE_ITEMS, total):
        raise UigweError("search_layout")
    items = tuple(_item(row, i, term) for i, row in enumerate(rows[1:], 1))
    return Fetched(items, total)


class UigweClient(RateLimitedSearchClient):
    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = UigweCapReached
    _transport_error = UigweError
    _allowed_hosts = ("www.museum.go.kr",)
    _require_https = True
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        min_interval: float = 1.0,
        max_calls: int = 30,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._init_session(
            transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
        )

    def search(
        self, term: str, checkpoint: Callable[[], None] | None = None
    ) -> Fetched:
        if (
            not term
            or len(term) > MAX_CHARS
            or has_unsafe_query_chars(term)
            or any(ch.isspace() or ch in FORBIDDEN for ch in term)
        ):
            raise UigweError("search_query")
        fields = {
            "searchCondition": "c",
            "searchType": "",
            "searchKeyword": term,
            "prevKeyword": "",
            "lang": "ko",
        }
        request = urllib.request.Request(
            SEARCH_URL + "?" + urllib.parse.urlencode(fields),
            headers={"User-Agent": self._user_agent},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
