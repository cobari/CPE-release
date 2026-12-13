"""Read one native Kyujanggak historical-document search page.

Only inline original-text excerpts are retained. Lazy viewer content, images,
translations and other database groups are not fetched. The results remain
references, not grammatical evidence. See docs/research/kyudb-search-window.md.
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

BASE = "https://kyudb.snu.ac.kr"
SEARCH_URL = BASE + "/search/search.do"
PAGE_ITEMS = 20
MAX_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
AGENT = "classic-pattern-explorer (personal non-commercial research)"
Transport = Callable[[urllib.request.Request, float], bytes]
_ACTION = re.compile(
    r"\s*(?:javascript:\s*)?fn_totalSearchResultText\(\s*'40'\s*,\s*"
    r"'([1-9][0-9]?)'\s*,\s*'GMS'\s*,\s*''\s*,\s*"
    r"'([A-Za-z0-9_-]{1,80})'\s*,\s*''\s*,\s*'index'\s*\)\s*;"
    r"\s*(?:return false;)?\s*\Z"
)
_CATALOGUE_ACTION = re.compile(
    r"\s*(?:javascript:\s*)?fn_totalSearchResultView\(\s*'40'\s*,\s*'GMS'\s*,\s*"
    r"'([1-9][0-9]?)'\s*,\s*'([A-Za-z0-9_-]{1,80})'\s*,\s*'master'\s*"
    r"\)\s*;\s*(?:return false;)?\s*\Z"
)
_LABELS = {
    "문서번호": "number",
    "발급자/수취자": "parties",
    "권수": "volume",
    "간행년": "date",
    "문서종류": "type",
    "문서분류": "classification",
}


class KyudbError(RuntimeError):
    """The request failed or the native response was not recognized."""


class KyudbCapReached(RuntimeError):
    """The session cap was reached; no request was sent."""


@dataclass(frozen=True)
class Item:
    book_id: str
    title: str
    snippet: str
    citation: dict[str, str]
    url: str
    # True when CPE cut the snippet at MAX_SNIPPET; the window labels the cut.
    truncated: bool = False


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def search_fields(term: str) -> dict[str, str]:
    return {
        "searchArea": "40",
        "totalSearchString": term,
        "pageIndex": "1",
        "pageUnit": str(PAGE_ITEMS),
        "rebrowsing": "N",
        "dbBookCdRebrowsing": "N",
        "selSortInfo": "sortAlphabetical",
    }


def _action(value: str) -> tuple[int, str]:
    match = _ACTION.fullmatch(value)
    if not match:
        raise KyudbError("search_layout")
    return int(match[1]), match[2]


def _item(row: _Node, index: int, term: str) -> Item:
    heads = [node for node in row.walk() if node.has_class("schli")]
    details = [node for node in row.walk() if node.has_class("schli02")]
    if len(heads) != 1 or len(details) != 1:
        raise KyudbError("search_layout")
    head, detail = heads[0], details[0]
    if any(node.tag == "img" for node in head.walk()):
        raise KyudbError("search_layout")
    record_index, book_id = _action(head.attrs.get("onclick", ""))
    heading = re.fullmatch(r"([1-9][0-9]?)\.\s*(.+)", head.text(), re.S)
    if record_index != index or heading is None or int(heading[1]) != index:
        raise KyudbError("search_layout")
    citation = {}
    snippets = []
    for part in detail.parts:
        if not isinstance(part, _Node):
            continue
        if part.tag == "span":
            label, separator, value = part.text().partition(":")
            key = _LABELS.get(label.strip())
            if not separator or key is None or key in citation:
                raise KyudbError("search_layout")
            citation[key] = value.strip()
        elif part.tag == "a":
            catalogue = _CATALOGUE_ACTION.fullmatch(part.attrs.get("onclick", ""))
            if catalogue is not None:
                if (int(catalogue[1]), catalogue[2]) != (index, book_id):
                    raise KyudbError("search_layout")
                # Catalogue descriptions can appear alongside original-text
                # excerpts. Their distinct native action cannot prove body text.
                continue
            if _action(part.attrs.get("onclick", "")) != (index, book_id):
                raise KyudbError("search_layout")
            snippets.append(part)
    if len(snippets) > 1 or set(citation) != set(_LABELS.values()):
        raise KyudbError("search_layout")
    snippet = ""
    truncated = False
    if snippets:
        # A glyph image or an unknown container cannot be silently removed and
        # splice unrelated text. Keep the metadata reference without an excerpt.
        allowed = {"a", "font", "b", "span", "br", "strong", "em", "u", "sup", "sub"}
        if all(node.tag in allowed for node in snippets[0].walk()):
            full = snippets[0].text()
            truncated = len(full) > MAX_SNIPPET
            snippet = full[:MAX_SNIPPET]
    fields = search_fields(term)
    fields.update(
        recordIndex=str(index),
        mid="GMS",
        item_cd="",
        book_cd=book_id,
        vol_no="",
        target="index",
    )
    return Item(
        book_id,
        heading[2].strip(),
        snippet,
        citation,
        BASE + "/book/text.do?" + urllib.parse.urlencode(fields),
        truncated,
    )


def parse(raw: bytes, term: str) -> Fetched:
    page = HtmlTree(KyudbError)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise KyudbError("search_layout") from error
    nodes = list(page.root.walk())
    forms = [
        node
        for node in nodes
        if node.tag == "form" and node.attrs.get("id") == "frmTotalSearchInf"
    ]
    if not page.closed or len(forms) != 1:
        raise KyudbError("search_layout")
    state = {}
    for node in forms[0].walk():
        if node.tag == "input" and node.attrs.get("name") in search_fields(term):
            name = node.attrs["name"]
            if name in state:
                raise KyudbError("search_layout")
            state[name] = node.attrs.get("value", "")
    if state != search_fields(term):
        raise KyudbError("search_layout")
    counts = [
        re.search(r"고문서검색\s*\(([0-9,]{1,11})건\)", node.text())
        for node in nodes
        if node.has_class("schtit")
    ]
    matched = [match for match in counts if match is not None]
    if len(matched) != 1 or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)", matched[0][1]
    ):
        raise KyudbError("search_layout")
    total = int(matched[0][1].replace(",", ""))
    rows = [
        node
        for node in nodes
        if node.tag == "li"
        and any(
            isinstance(part, _Node) and part.has_class("schli") for part in node.parts
        )
    ]
    if len(rows) != min(total, PAGE_ITEMS):
        raise KyudbError("search_layout")
    return Fetched(
        tuple(_item(row, index, term) for index, row in enumerate(rows, 1)), total
    )


_NoRedirect = NoRedirectHandler


class KyudbClient:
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
        self.transport = transport
        self._lock = threading.Lock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_BYTES,
            cap_error=KyudbCapReached,
            transport_error=KyudbError,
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
                allowed_hosts=("kyudb.snu.ac.kr",),
                require_https=True,
                max_redirects=0,
                redirect_handler=_NoRedirect,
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
    ) -> Fetched:
        if (
            not term
            or len(term) > 80
            or any(
                char.isspace() or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF
                for char in term
            )
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&%_\x7f')
        ):
            raise KyudbError("search_query")
        request = urllib.request.Request(
            SEARCH_URL + "?" + urllib.parse.urlencode(search_fields(term)),
            headers={"User-Agent": AGENT},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
