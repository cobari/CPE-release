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
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from cpe.http import RateLimitedSession, open_url

SEARCH_URL = "https://sillok.history.go.kr/search/searchResultList.do"
VIEW_URL = "https://sillok.history.go.kr/record/recordView.do?id="
PAGE_SIZE = 50
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]
_TAG = re.compile(r"<[^>]+>")
_COUNT_W = re.compile(r'name=["\']countW["\']\s+value=["\']([0-9]+)["\']')
_RESULT = re.compile(
    r'<div class="result-box">\s*'
    r'<a href="javascript:goView\(\'([A-Za-z0-9_]+)\',\s*\d+\);" '
    r'class="subject">(.*?)</a>\s*'
    r'<p class="text">(.*?)</p>',
    re.S,
)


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
    return " ".join(html.unescape(_TAG.sub("", fragment)).split())


def parse(raw: bytes) -> Fetched:
    """First-page results from one search response, preserving the excerpt."""
    text = raw.decode("utf-8", errors="replace")
    match = _COUNT_W.search(text)
    if not match:
        raise SillokError("search_result_layout")
    digits = match.group(1)
    if len(digits) > 12:
        raise SillokError("search_result_layout")
    try:
        total = int(digits)
    except ValueError:
        raise SillokError("search_result_layout") from None
    items: list[Item] = []
    for found in _RESULT.finditer(text):
        article_id, title, snippet = found.groups()
        snippet = clean(snippet)
        if not snippet:
            continue
        items.append(Item(article_id, clean(title), snippet))
        if len(items) >= PAGE_SIZE:
            break
    if (total > 0 and not items) or total < len(items):
        raise SillokError("search_result_layout")
    return Fetched(total, tuple(items))


class SillokClient:
    """One-query search client with the project's request safeguards."""

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = 1.0,
        max_calls: int = 60,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self._lock = threading.Lock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_RESPONSE_BYTES,
            cap_error=SillokCapReached,
            transport_error=SillokError,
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
                allowed_hosts=("sillok.history.go.kr",),
                require_https=True,
            ),
            checkpoint=checkpoint,
            lock=self._lock,
            transport=self.transport,
        )

    def search(
        self, term: str, checkpoint: Callable[[], None] | None = None
    ) -> Fetched:
        """One original-text query; at most the first page of results."""
        if (
            not term
            or len(term) > 100
            or any(
                ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or ord(char) == 0x7F
                for char in term
            )
        ):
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
