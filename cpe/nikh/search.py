"""The NIKH Sillok public search window as candidate references.

The search window at sillok.history.go.kr accepts one user query and returns a
server-rendered result page. This module sends that one query, reads the first
page of the original-text result tab, and keeps the returned title, original-text
excerpt and article link. It does not paginate, fetch article pages, or crawl.

The researcher's 2026-10-25 decision allows the public search window for every
source and still prohibits crawling (docs/decisions.md "Research use through the
tool: which terms matter"). The request is serialized with at least one second
between starts, has a session cap and a response-size cap, and stores nothing.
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

from cpe.html_tree import FieldMarkup, strip_html_tags
from cpe.http import RateLimitedSearchClient, has_unsafe_query_chars
from cpe.http import Transport as Transport
from cpe.http import open_url as open_url

SEARCH_URL = "https://sillok.history.go.kr/search/searchResultList.do"
VIEW_URL = "https://sillok.history.go.kr/record/recordView.do?id="
PAGE_SIZE = 50
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

_COUNT_W = re.compile(r'name=["\']countW["\']\s+value=["\']([0-9]+)["\']')
_GO_VIEW = re.compile(r"javascript:goView\('([A-Za-z0-9_]+)',\s*\d+\);")


class SillokError(RuntimeError):
    """The search page could not be read or the request failed."""


class SillokCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


@dataclass(frozen=True)
class Item:
    article_id: str
    title: str
    snippet: str


@dataclass(frozen=True)
class Fetched:
    total: int
    items: tuple[Item, ...]


def article_url(article_id: str) -> str:
    """The provider's own article page for a search result ID."""
    return VIEW_URL + urllib.parse.quote(article_id, safe="")


def clean(fragment: str) -> str:
    """Result markup to readable text with entities decoded and spaces collapsed."""
    return " ".join(html.unescape(strip_html_tags(fragment)).split())


class _SillokResults(HTMLParser):
    """Single-pass parser extracting Sillok result boxes in linear time."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[Item] = []
        self._done = False
        self._in_box = False
        self._box_depth = 0
        self._article_id = ""
        self._in_subject = False
        self._subject_done = False
        self._in_text = False
        self._markup = FieldMarkup()
        self._title_parts: list[str] = []
        self._snippet_parts: list[str] = []

    def _reset_candidate(self) -> None:
        self._article_id = ""
        self._in_subject = False
        self._subject_done = False
        self._in_text = False
        self._markup.reset()
        self._title_parts.clear()
        self._snippet_parts.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done:
            return
        in_field = self._in_subject or self._in_text
        if self._markup.start(tag, attrs, in_field=in_field):
            self._append_field("\n")
        attr_map = {k: v or "" for k, v in attrs}
        if tag == "div":
            classes = attr_map.get("class", "").split()
            if "result-box" in classes:
                self._in_box = True
                self._box_depth = 1
                self._reset_candidate()
            elif self._in_box:
                self._box_depth += 1
            return
        if not self._in_box:
            return
        if tag == "a" and not self._article_id and not self._subject_done:
            classes = attr_map.get("class", "").split()
            if "subject" in classes:
                match = _GO_VIEW.fullmatch(attr_map.get("href", ""))
                if match is not None:
                    self._article_id = match.group(1)
                    self._in_subject = True
                    self._title_parts.clear()
        elif tag == "p" and self._subject_done and not self._in_text:
            classes = attr_map.get("class", "").split()
            if "text" in classes:
                self._in_text = True
                self._snippet_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if self._done or not self._in_box:
            return
        if self._markup.end(tag):
            self._append_field("\n")
        if tag == "a" and self._in_subject:
            self._markup.reset()
            self._in_subject = False
            self._subject_done = True
        elif tag == "p" and self._in_text:
            self._in_text = False
            snippet = " ".join("".join(self._snippet_parts).split())
            if snippet:
                title = " ".join("".join(self._title_parts).split())
                self.items.append(Item(self._article_id, title, snippet))
                if len(self.items) >= PAGE_SIZE:
                    self._done = True
            self._reset_candidate()
        elif tag == "div":
            self._box_depth -= 1
            if self._box_depth <= 0:
                self._in_box = False
                self._box_depth = 0
                self._reset_candidate()

    def handle_data(self, data: str) -> None:
        if not self._markup.hidden:
            self._append_field(data)

    def _append_field(self, data: str) -> None:
        if self._done or not self._in_box:
            return
        if self._in_subject:
            self._title_parts.append(data)
        elif self._in_text:
            self._snippet_parts.append(data)


def parse(raw: bytes) -> Fetched:
    """First-page results from one search response, preserving the excerpt."""
    text = raw.decode("utf-8", errors="replace")
    match = _COUNT_W.search(text)
    if not match:
        raise SillokError("search_result_layout")
    digits = match.group(1)
    if len(digits) > 12:
        raise SillokError("search_result_layout")
    total = int(digits)
    parser = _SillokResults()
    parser.feed(text)
    parser.close()
    items = parser.items
    if (total > 0 and not items) or total < len(items):
        raise SillokError("search_result_layout")
    return Fetched(total, tuple(items))


class SillokClient(RateLimitedSearchClient):
    """One-query search client with the project's request safeguards."""

    _user_agent = AGENT
    _max_bytes = MAX_RESPONSE_BYTES
    _cap_error = SillokCapReached
    _transport_error = SillokError
    _allowed_hosts = ("sillok.history.go.kr",)
    _require_https = True

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = 1.0,
        max_calls: int = 60,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(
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
        """One original-text query; at most the first page of results."""
        if not term or len(term) > 100 or has_unsafe_query_chars(term):
            raise SillokError("search_query")
        fields = {
            "topSearchWord": term,
            "topSearchWord_ime": term,
            "reSearchWord": "",
            "reSearchWords": term,
            "reSearchWords_ime": term,
            "pageIndex": "1",
            "pageUnit": str(PAGE_SIZE),
            "sillokType": "S",
            "type": "w",
            "searchType": "kwType",
            "sort": "period",
            "initPageUnit": "0",
        }
        request = urllib.request.Request(
            SEARCH_URL,
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            method="POST",
            headers={
                "Referer": "https://sillok.history.go.kr/",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        raw = self._send(request, checkpoint)
        if checkpoint is not None:
            checkpoint()
        return parse(raw)
