"""Read one CSID transcription-search page as metadata references only.

The native list returns titles and catalogue fields, without transcription
excerpts. It cannot establish a sentence, literal occurrence or grammatical
match. Scope and observed request fields: docs/research/csid-search-window.md.
"""

from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe.http import (
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)
from cpe.http import open_url as open_url

BASE = "http://csid.zju.edu.cn/tomb/"
SEARCH_URL = BASE + "stone/list"
PAGE_ITEMS = 15
MAX_BYTES = 2 * 1024 * 1024
AGENT = "classic-pattern-explorer (personal non-commercial research)"
COLLECTIONS = (
    "歷代墓誌",
    "館藏拓片",
    "中國宗教",
    "名家書法",
    "鴛鴦墓誌",
    "女性墓誌",
    "石刻美術",
)
Transport = Callable[[urllib.request.Request, float], bytes]
_OPEN = re.compile(r"\s*window\.parent\.open\(\s*'([^']+)'\s*\)\s*;?\s*\Z")
_ID = re.compile(r"[a-fA-F0-9]{32}\Z")


class CsidError(RuntimeError):
    """The provider request failed or the native list was not recognized."""


class CsidCapReached(RuntimeError):
    """The session request cap was reached; no request was sent."""


@dataclass(frozen=True)
class Item:
    record_id: str
    rubbing_id: str
    title: str
    dynasty: str
    date: str
    kind: str
    number: str
    url: str


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    pages: int


def _record_link(action: str) -> tuple[str, str, str]:
    match = _OPEN.fullmatch(action)
    if not match:
        raise CsidError("search_layout")
    try:
        parts = urllib.parse.urlsplit(match.group(1))
    except ValueError:
        raise CsidError("search_layout") from None
    if (
        parts.scheme
        or parts.netloc
        or parts.fragment
        or parts.path not in ("detail", "stone/detail")
    ):
        raise CsidError("search_layout")
    fields = urllib.parse.parse_qs(parts.query)
    if set(fields) != {"id", "rubbingId"} or any(
        len(value) != 1 for value in fields.values()
    ):
        raise CsidError("search_layout")
    record_id, rubbing_id = fields["id"][0], fields["rubbingId"][0]
    if not _ID.fullmatch(record_id) or not _ID.fullmatch(rubbing_id):
        raise CsidError("search_layout")
    url = (
        BASE
        + "stone/detail?"
        + urllib.parse.urlencode({"id": record_id, "rubbingId": rubbing_id})
    )
    return record_id, rubbing_id, url


class _List(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.table_seen = False
        self.row_action: str | None = None
        self.cell: list[str] | None = None
        self.cells: list[str] = []
        self.items: list[Item] = []
        self.empty_seen = False
        self.pages: str | None = None
        self.in_form = False
        self.state: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = {name: value or "" for name, value in attrs}
        if tag == "table":
            if self.table_depth:
                raise CsidError("search_layout")
            if "m-table1" in fields.get("class", "").split():
                if self.table_seen:
                    raise CsidError("search_layout")
                self.table_seen = True
                self.table_depth = 1
        if tag == "form" and fields.get("id") == "pageForm":
            self.in_form = True
        if tag == "input":
            if fields.get("id") == "goTotalPage":
                self.pages = fields.get("value", "")
            if self.in_form and fields.get("name"):
                name, value = fields["name"], fields.get("value", "")
                if name in self.state:
                    raise CsidError("search_layout")
                self.state[name] = value
        if self.table_depth and tag == "tr":
            if self.row_action is not None:
                raise CsidError("search_layout")
            self.cells = []
            if "bline" in fields.get("class", "").split():
                self.row_action = fields.get("onclick", "")
        if self.table_depth and tag == "td":
            if self.cell is not None:
                raise CsidError("search_layout")
            self.cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_form = False
        if self.table_depth and tag == "td" and self.cell is not None:
            value = "".join(self.cell).strip()
            self.cells.append(value)
            if value == "未找到任何数据":
                self.empty_seen = True
            self.cell = None
        if self.table_depth and tag == "tr" and self.row_action is not None:
            if self.cell is not None or len(self.cells) != 6 or not self.cells[1]:
                raise CsidError("search_layout")
            record_id, rubbing_id, url = _record_link(self.row_action)
            self.items.append(
                Item(
                    record_id,
                    rubbing_id,
                    self.cells[1],
                    self.cells[2],
                    self.cells[3],
                    self.cells[4],
                    self.cells[5],
                    url,
                )
            )
            self.row_action = None
        if self.table_depth and tag == "table":
            self.table_depth = 0

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)


def parse(raw: bytes, term: str) -> Fetched:
    page = _List()
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise CsidError("search_layout") from error
    expected = {
        "tag": "3",
        "smSearchSelect": "subStoneArticle",
        "smSearType": "0",
        "smInputText": term,
        "pageNumber": "1",
        "pageSize": str(PAGE_ITEMS),
        "subLibType": ",".join(COLLECTIONS),
    }
    if (
        not page.table_seen
        or page.table_depth
        or page.row_action is not None
        or any(page.state.get(key) != value for key, value in expected.items())
    ):
        raise CsidError("search_layout")
    if not page.items:
        if not page.empty_seen or page.pages is not None:
            raise CsidError("search_layout")
        return Fetched((), 0)
    if (
        page.empty_seen
        or not page.pages
        or not re.fullmatch(r"[1-9][0-9]{0,8}", page.pages)
    ):
        raise CsidError("search_layout")
    pages = int(page.pages)
    if len(page.items) > PAGE_ITEMS or (pages > 1 and len(page.items) != PAGE_ITEMS):
        raise CsidError("search_layout")
    # A page count is not a record count. Preserve it separately; multiplying
    # by page size would invent an unknown last-page size and duplicate scope.
    return Fetched(tuple(page.items), pages)


_NoRedirect = NoRedirectHandler


class CsidClient(RateLimitedSearchClient):
    _user_agent = AGENT
    _max_bytes = MAX_BYTES
    _cap_error = CsidCapReached
    _transport_error = CsidError
    _allowed_hosts = ("csid.zju.edu.cn",)
    _require_https = False
    _max_redirects = 0
    _redirect_handler = _NoRedirect
    _supports_opener = True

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
            or len(term) > 80
            or has_unsafe_query_chars(term)
            or any(char.isspace() for char in term)
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&%_')
        ):
            raise CsidError("search_query")
        fields: dict[str, str | tuple[str, ...]] = {
            "tag": "3",
            "smSearchSelect": "subStoneArticle",
            "smSearType": "0",
            "smInputText": term,
            "pageNumber": "1",
            "pageSize": str(PAGE_ITEMS),
            "subLibType": COLLECTIONS,
        }
        request = urllib.request.Request(
            SEARCH_URL + "?" + urllib.parse.urlencode(fields, doseq=True),
            headers={"User-Agent": AGENT},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
