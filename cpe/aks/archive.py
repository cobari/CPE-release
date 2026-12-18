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
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe.html_tree import strip_html_tags
from cpe.http import (
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)
from cpe.http import open_url as open_url

BASE = "https://archive.aks.ac.kr"
SEARCH_URL = BASE + "/search/list.do"
PAGE_ITEMS = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
MAX_QUERY = 100
MAX_REF_ID_LEN = 160
MAX_REF_ID_PARTS = 16
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]
_TOTAL_INT = re.compile(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)")
_JS = re.compile(r"goDataViewGisa\('([^']+)','([^']+)','([^']*)'")
_VIEW = re.compile(r"goDataView\('([^']+)'\)")
_DATE = re.compile(r"</a>([^<]*+)(?:<a\b|$)", re.S)
_UCI = re.compile(r"[A-Za-z0-9+._-]{8,160}\Z")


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
    return html.unescape(strip_html_tags(raw)).strip()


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
    if not _UCI.fullmatch(uci) or len(ref_id) > MAX_REF_ID_LEN:
        return None
    parts = ref_id.split("_")
    if len(parts) > MAX_REF_ID_PARTS:
        return None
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


def _extract_total(text: str) -> str | None:
    cursor = 0
    while True:
        close = text.find("</span>건", cursor)
        if close < 0:
            return None
        digits_start = close
        while digits_start > 0 and (
            "0" <= text[digits_start - 1] <= "9" or text[digits_start - 1] == ","
        ):
            digits_start -= 1
        if digits_start < close and digits_start > 0 and text[digits_start - 1] == ">":
            tag_start = digits_start - 1
            while tag_start > 0 and text[tag_start - 1] != ">":
                if text.startswith("총<span", tag_start):
                    return text[digits_start:close]
                tag_start -= 1
            if text.startswith("총<span", tag_start):
                return text[digits_start:close]
        cursor = close + len("</span>건")


def _extract_between(text: str, start_marker: str, end_marker: str) -> str | None:
    start = text.find(start_marker)
    if start < 0:
        return None
    content_start = start + len(start_marker)
    end = text.find(end_marker, content_start)
    if end < 0:
        return None
    return text[content_start:end]


def parse(raw: bytes, term: str) -> Fetched:
    """One result page, validated field by field; layout drift fails closed."""
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AksArchiveError("search_layout")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise AksArchiveError("search_layout") from None
    raw_count = _extract_total(text)
    if raw_count is None:
        raise AksArchiveError("search_layout")
    if len(raw_count) > 1000 or not _TOTAL_INT.fullmatch(raw_count):
        raise AksArchiveError("search_layout")
    total = int(raw_count.replace(",", ""))
    items: list[Item] = []
    for block in _list_items(text):
        if 'class="list__title"' not in block:
            continue
        js = _JS.search(block)
        view = _VIEW.search(block)
        title_block = _extract_between(block, '<div class="list__title">', "</div>")
        snippet_raw = _extract_between(block, '<div class="list__txt1">', "</div>")
        if (js is None and view is None) or title_block is None or snippet_raw is None:
            raise AksArchiveError("search_layout")
        title_raw = _extract_between(title_block, "<b>", "</b>")
        if title_raw is None:
            raise AksArchiveError("search_layout")
        if js is not None:
            service, uci, ref_id = js.groups()
            url = _record_url(service, uci, ref_id, term)
        else:
            assert view is not None
            service, uci = "link", view.group(1)
            url = _view_url(uci)
        title = _clean(title_raw)
        snippet = _clean(snippet_raw)
        if not title or not snippet or not _UCI.fullmatch(uci) or url is None:
            raise AksArchiveError("search_layout")
        date_match = _DATE.search(title_block)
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


class AksArchiveClient(RateLimitedSearchClient):
    """One-page search client with request spacing and a session cap."""

    _user_agent = AGENT
    _max_bytes = MAX_RESPONSE_BYTES
    _cap_error = AksArchiveCapReached
    _transport_error = AksArchiveError
    _allowed_hosts = ("archive.aks.ac.kr",)
    _require_https = True

    def __init__(
        self,
        transport: Transport | None = None,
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
        """One user query; only the first page of the original-text group."""
        if (
            not term
            or len(term) > MAX_QUERY
            or has_unsafe_query_chars(term)
            or any(char in "†$" for char in term)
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
