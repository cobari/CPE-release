"""AKS Korean Historical Manuscript Archive search-window adapter.

The source is the Academy of Korean Studies manuscript archive at
https://archive.aks.ac.kr. Its public search form posts one query string to
search/list.do and returns the first page of original-text hits as
server-rendered HTML. Each row carries a title, a highlighted transcription
excerpt, a date and a JavaScript record route keyed by the record's UCI.

This module reads one page of the ``anciTXT`` original-text group. It does not
paginate, fetch record bodies or image viewers, or store source text.
"""

from __future__ import annotations

import html
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe.http import RateLimitedSession, open_url

BASE = "https://archive.aks.ac.kr"
SEARCH_URL = BASE + "/search/list.do"
PAGE_ITEMS = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
MAX_QUERY = 100
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]
_TOTAL = re.compile(r"총<span[^>]*>([\d,]+)</span>건")
_TITLE_BLOCK = re.compile(r'<div class="list__title">(.*?)</div>', re.S)
_JS = re.compile(r"goDataViewGisa\('([^']+)','([^']+)','([^']*)'")
_VIEW = re.compile(r"goDataView\('([^']+)'\)")
_TITLE = re.compile(r"<b>(.*?)</b>", re.S)
_SNIPPET = re.compile(r'<div class="list__txt1">(.*?)</div>', re.S)
_DATE = re.compile(r"</a>\s*([^<]*?)\s*(?:<a\b|$)", re.S)
_UCI = re.compile(r"[A-Za-z0-9+._-]{8,160}\Z")
_TAG = re.compile(r"<[^>]+>")


class AksArchiveError(RuntimeError):
    """The search page could not be read or the request failed."""


class AksArchiveCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


@dataclass(frozen=True)
class Item:
    title: str
    uci: str
    service: str
    date: str
    snippet: str
    url: str
    # True when CPE cut the snippet at MAX_SNIPPET; the window labels the cut.
    truncated: bool = False


@dataclass(frozen=True)
class Fetched:
    total: int
    items: tuple[Item, ...]


def _clean(raw: str) -> str:
    return html.unescape(_TAG.sub("", raw)).strip()


def _list_items(document: str) -> list[str]:
    """Extract top-level ``<li>...</li>`` bodies with nesting-aware depth tracking."""
    starts = [0]
    pos = 0
    while (newline := document.find("\n", pos)) != -1:
        pos = newline + 1
        starts.append(pos)

    class _Items(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.blocks: list[str] = []
            self._depth = 0
            self._open_end = 0

        def _offset(self) -> int:
            line, col = self.getpos()
            return starts[line - 1] + col

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            if tag == "li":
                if self._depth == 0:
                    tag_text = self.get_starttag_text() or ""
                    self._open_end = self._offset() + len(tag_text)
                self._depth += 1

        def handle_endtag(self, tag: str) -> None:
            if tag == "li" and self._depth > 0:
                self._depth -= 1
                if self._depth == 0:
                    self.blocks.append(document[self._open_end : self._offset()])

    parser = _Items()
    parser.feed(document)
    parser.close()
    if parser._depth:
        raise AksArchiveError("search_layout")
    return parser.blocks


def _record_url(service: str, uci: str, ref_id: str, term: str) -> str | None:
    """The archive's own record route for the row's document or diary service.

    The search page links through goDataViewGisa; this reproduces that route
    from the same arguments. The fragment is handled by the archive's client.
    """
    if service == "문헌자료":
        path, item, depth = "/docmat/item.do", "docmat", 6
    elif service == "일기자료":
        path, item, depth = "/dy/item.do", "dy", 5
    else:
        return None
    start = 2 if service == "일기자료" else 1
    parts = ref_id.split("_")
    levels = ["_".join(parts[:index]) for index in range(start, len(parts) + 1)]
    up_path = uci
    for level in levels:
        up_path += "^" + level
    query = urllib.parse.urlencode(
        {
            "itemId": item,
            "gubun": "book",
            "depth": str(depth),
            "dg": "1",
            "upPath": up_path,
            "dataId": ref_id,
            "wordHL": term,
            "itemType": "최종정보",
        }
    )
    return BASE + path + "#/node.do?" + query


def _view_url(uci: str) -> str | None:
    """The archive's UCI resolver route used by goDataView."""
    if not _UCI.fullmatch(uci):
        return None
    return BASE + "/link.do?dataUCI=" + urllib.parse.quote(uci, safe="+.-_")


def parse(raw: bytes, term: str) -> Fetched:
    """One result page, validated field by field; layout drift fails closed."""
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AksArchiveError("search_layout")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise AksArchiveError("search_layout") from None
    total_match = _TOTAL.search(text)
    if total_match is None:
        raise AksArchiveError("search_layout")
    count = total_match.group(1).replace(",", "")
    if len(count) > 1000:
        raise AksArchiveError("search_layout")
    try:
        total = int(count)
    except ValueError:
        raise AksArchiveError("search_layout") from None
    items: list[Item] = []
    for block in _list_items(text):
        if 'class="list__title"' not in block:
            continue
        js = _JS.search(block)
        view = _VIEW.search(block)
        title_block = _TITLE_BLOCK.search(block)
        snippet_match = _SNIPPET.search(block)
        if (
            (js is None and view is None)
            or title_block is None
            or snippet_match is None
        ):
            raise AksArchiveError("search_layout")
        title_match = _TITLE.search(title_block.group(1))
        if title_match is None:
            raise AksArchiveError("search_layout")
        if js is not None:
            service, uci, ref_id = js.groups()
            url = _record_url(service, uci, ref_id, term)
        else:
            assert view is not None
            service, uci = "link", view.group(1)
            url = _view_url(uci)
        title = _clean(title_match.group(1))
        snippet = _clean(snippet_match.group(1))
        if not title or not snippet or not _UCI.fullmatch(uci) or url is None:
            raise AksArchiveError("search_layout")
        date_match = _DATE.search(title_block.group(1))
        date = (
            html.unescape(date_match.group(1)).strip().lstrip("/").strip()
            if date_match
            else ""
        )
        truncated = len(snippet) > MAX_SNIPPET
        if truncated:
            snippet = snippet[: MAX_SNIPPET - 1] + "…"
        items.append(Item(title, uci, service, date, snippet, url, truncated))
    if total == 0 and not items:
        return Fetched(0, ())
    if not items or len(items) > PAGE_ITEMS or len(items) > total:
        raise AksArchiveError("search_layout")
    return Fetched(total, tuple(items))


class AksArchiveClient:
    """One-page search client with request spacing and a session cap."""

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = 1.0,
        max_calls: int = 30,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self._lock = threading.Lock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_RESPONSE_BYTES,
            cap_error=AksArchiveCapReached,
            transport_error=AksArchiveError,
            transport=transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
            lock=self._lock,
        )
        self.min_interval = self._session.min_interval
        self.max_calls = max_calls
        self.timeout = timeout
        self.clock = clock
        self.sleep = sleep

    @property
    def calls(self) -> int:
        return self._session.calls

    @calls.setter
    def calls(self, value: int) -> None:
        self._session.calls = value

    def _send(
        self, request: urllib.request.Request, checkpoint: Callable[[], None] | None
    ) -> bytes:
        return self._session.send(
            request,
            open_response=lambda req, timeout: open_url(
                req,
                timeout=timeout,
                allowed_hosts=("archive.aks.ac.kr",),
                require_https=True,
            ),
            checkpoint=checkpoint,
            lock=self._lock,
            transport=self.transport,
        )

    def search(
        self, term: str, checkpoint: Callable[[], None] | None = None
    ) -> Fetched:
        """One user query; only the first page of the original-text group."""
        if (
            not term
            or len(term) > MAX_QUERY
            or any(
                ord(char) < 32
                or 0xD800 <= ord(char) <= 0xDFFF
                or ord(char) == 0x7F
                or char in "†$"
                for char in term
            )
        ):
            raise AksArchiveError("search_query")
        url = (
            SEARCH_URL
            + "?"
            + urllib.parse.urlencode(
                {
                    "q": "query†" + term,
                    "secId": "anciTXT",
                    "pageUnit": str(PAGE_ITEMS),
                }
            )
        )
        request = urllib.request.Request(url, headers={"Accept": "text/html"})
        return parse(self._send(request, checkpoint), term)
