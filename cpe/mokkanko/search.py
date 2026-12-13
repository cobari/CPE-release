"""Read one first-page Nabunken Mokkanko KWIC search response.

Only the first page (up to 16 KWIC rows) from a single HTTPS POST is retained.
No pagination, detail-page crawl, download button, or storage is performed.
All 32 diplomatic transcription markers and non-JIS gaiji (〓) are preserved
verbatim. See docs/research/mokkanko-search-window.md.
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Node
from cpe.http import NoRedirectHandler, RateLimitedSession, open_url

BASE = "https://mokkanko.nabunken.go.jp"
SEARCH_URL = BASE + "/ja/"
ALLOWED_HOSTS = ("mokkanko.nabunken.go.jp",)
PAGE_ITEMS = 16
MAX_QUERY_CHARS = 20
MAX_BYTES = 2 * 1024 * 1024
MIN_INTERVAL = 1.0
MAX_CALLS = 30
TIMEOUT = 30.0
AGENT = "classic-pattern-explorer (personal non-commercial research)"
Transport = Callable[[urllib.request.Request, float], bytes]

_ID_RE = re.compile(r"^[A-Za-z0-9]{6,32}\Z")
_COUNT_WRAP_RE = re.compile(r"^\s*([0-9,]{1,11})(?:\s*件)?\s*\Z")
_COUNT_NUM_RE = re.compile(r"^(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)\Z")


class MokkankoError(RuntimeError):
    """The request failed or the native Mokkanko response was not recognized."""


class MokkankoCapReached(RuntimeError):
    """The session request cap was reached; no request was sent."""


@dataclass(frozen=True)
class MokkankoItem:
    tablet_id: str
    before: str
    matched: str
    after: str
    dimensions: str
    type_code: str
    source: str
    site: str
    url: str


@dataclass(frozen=True)
class MokkankoResult:
    items: tuple[MokkankoItem, ...]
    total: int


def search_fields(term: str) -> dict[str, str]:
    return {
        "search_select_mode": "2",
        "d_kensakumoji": term,
        "d_kensakumoji_add": "",
        "kensaku_flag": "1",
    }


def _extract_tablet_id(href: str) -> str:
    candidate = href.strip()
    if candidate.startswith("./"):
        candidate = candidate[2:]
    elif candidate.startswith("/ja/"):
        candidate = candidate[4:]
    if not _ID_RE.fullmatch(candidate):
        raise MokkankoError("search_layout")
    return candidate


def _table_rows(table: _Node) -> list[_Node]:
    rows: list[_Node] = []
    for part in table.parts:
        if not isinstance(part, _Node):
            continue
        if part.tag == "tr":
            rows.append(part)
        elif part.tag in ("thead", "tbody", "tfoot"):
            for child in part.parts:
                if isinstance(child, _Node) and child.tag == "tr":
                    rows.append(child)
    return rows


def _format_dimensions(cells: list[_Node]) -> str:
    values = [cell.text() for cell in cells]
    if not any(values):
        return ""
    return " × ".join(value if value else "-" for value in values)


def _kwic_text(node: _Node) -> str:
    # Remove only HTML indentation. Full-width spaces are diplomatic evidence.
    return node.raw_text().strip(" \t\r\n")


def _parse_row(row: _Node) -> MokkankoItem:
    tds = [part for part in row.parts if isinstance(part, _Node) and part.tag == "td"]
    if len(tds) != 9:
        raise MokkankoError("search_layout")
    ids: set[str] = set()
    for node in row.walk():
        if node.tag == "a" and "href" in node.attrs:
            ids.add(_extract_tablet_id(node.attrs["href"]))
    if len(ids) != 1:
        raise MokkankoError("search_layout")
    tablet_id = next(iter(ids))
    return MokkankoItem(
        tablet_id=tablet_id,
        before=_kwic_text(tds[0]),
        matched=_kwic_text(tds[1]),
        after=_kwic_text(tds[2]),
        dimensions=_format_dimensions(tds[3:6]),
        type_code=tds[6].text(),
        source=tds[7].text(),
        site=tds[8].text(),
        url=f"{BASE}/ja/{tablet_id}",
    )


def parse(raw: bytes) -> MokkankoResult:
    page = HtmlTree(MokkankoError)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise MokkankoError("search_layout") from error
    if not page.closed:
        raise MokkankoError("search_layout")
    nodes = list(page.root.walk())
    count_spans = [
        node
        for node in nodes
        if node.tag == "span" and node.attrs.get("id") == "searched_record_num"
    ]
    tables = [
        node
        for node in nodes
        if node.tag == "table" and node.attrs.get("id") == "text_search_result_tbl"
    ]
    if len(count_spans) != 1 or len(tables) != 1:
        raise MokkankoError("search_layout")
    count_match = _COUNT_WRAP_RE.fullmatch(count_spans[0].text())
    if count_match is None or not _COUNT_NUM_RE.fullmatch(count_match[1]):
        raise MokkankoError("search_layout")
    total = int(count_match[1].replace(",", ""))
    rows = _table_rows(tables[0])
    if len(rows) < 2:
        raise MokkankoError("search_layout")
    data_rows = rows[2:]
    if len(data_rows) != min(total, PAGE_ITEMS):
        raise MokkankoError("search_layout")
    return MokkankoResult(
        items=tuple(_parse_row(row) for row in data_rows),
        total=total,
    )


class MokkankoClient:
    def __init__(
        self,
        transport: Transport | None = None,
        *,
        min_interval: float = MIN_INTERVAL,
        max_calls: int = MAX_CALLS,
        timeout: float = TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self._lock = threading.Lock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_BYTES,
            cap_error=MokkankoCapReached,
            transport_error=MokkankoError,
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
        self._opener: urllib.request.OpenerDirector | None = None

    @property
    def calls(self) -> int:
        return self._session.calls

    @calls.setter
    def calls(self, value: int) -> None:
        self._session.calls = value

    def _send(
        self, request: urllib.request.Request, checkpoint: Callable[[], None] | None
    ) -> bytes:
        def _open(req: urllib.request.Request, timeout: float) -> Any:
            if self._opener is not None:
                return self._opener.open(req, timeout=timeout)
            return open_url(
                req,
                timeout=timeout,
                allowed_hosts=ALLOWED_HOSTS,
                require_https=True,
                max_redirects=0,
                redirect_handler=NoRedirectHandler,
            )

        return self._session.send(
            request,
            open_response=_open,
            checkpoint=checkpoint,
            lock=self._lock,
            transport=self.transport,
        )

    def search(
        self, term: str, checkpoint: Callable[[], None] | None = None
    ) -> MokkankoResult:
        if (
            not term
            or len(term) > MAX_QUERY_CHARS
            or any(
                char.isspace() or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF
                for char in term
            )
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&%_\x7f')
        ):
            raise MokkankoError("search_query")
        body = urllib.parse.urlencode(search_fields(term)).encode("utf-8")
        request = urllib.request.Request(
            SEARCH_URL,
            data=body,
            headers={
                "User-Agent": AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw)
