"""Read THDL's Old Deeds collection through its native anonymous search form.

Only the first ten results of one user query are read. Returned excerpts can
contain separated contexts and editorial material, so they remain references,
never sentence-level or grammatical matches. See docs/research/thdl-search-window.md.
"""

from __future__ import annotations

import http.cookiejar
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Element
from cpe.http import (
    NoRedirectHandler,
    RateLimitedSession,
    build_safe_opener,
    relaxed_tls_context,
)

SEARCH_URL = "https://thdl.ntu.edu.tw/THDL/RetrieveDocs.php"
CORPUS = "OldDeeds"
PAGE_ITEMS = 10
MAX_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
AGENT = "classic-pattern-explorer (personal non-commercial research)"
Transport = Callable[[urllib.request.Request, float], bytes]
_FILE = re.compile(r"[A-Za-z0-9_.-]{1,200}\Z")
_TOTAL = re.compile(r"找到筆數\s*:\s*([0-9,]+)")


class ThdlError(RuntimeError):
    """The native search failed or its result layout was not recognized."""


class ThdlCapReached(RuntimeError):
    """No further provider request is allowed in this client session."""


@dataclass(frozen=True)
class Item:
    file_id: str
    title: str
    snippet: str
    reference: str
    url: str
    # True when CPE cut the snippet at MAX_SNIPPET; the window labels the cut.
    truncated: bool = False


@dataclass(frozen=True)
class Fetched:
    total: int
    items: tuple[Item, ...]


MAX_DEPTH = 256


def _cell_text(node: _Element) -> str:
    # An unclosed Content cell may include following metadata rows.
    return node.raw_text(skip=("tr", "script", "style"), image="□")


def _record_url(file_id: str) -> str:
    # The file identifier is returned in UserAssess[], and the native title
    # links select that identifier in braces. Never infer a file from its title.
    return (
        SEARCH_URL
        + "?"
        + urllib.parse.urlencode(
            {
                "username": "*anonymous*",
                "in_corpus": CORPUS,
                "text_query": "{" + file_id + "}",
                "single_doc": "1",
                "viewing_option": "Extract",
                "no_update_query_history": "0",
            }
        )
    )


def parse(raw: bytes, term: str | None = None) -> Fetched:
    try:
        html = raw.decode("utf-8")
    except UnicodeError as error:
        raise ThdlError("search_layout") from error
    page = HtmlTree(ThdlError, max_depth=MAX_DEPTH)
    page.feed(html)
    page.close()
    nodes = list(page.root.walk())
    if term is not None:
        echoed = {
            node.attrs.get("value", "")
            for node in nodes
            if node.tag == "input" and node.attrs.get("id") == "ss_text_query"
        }
        if echoed != {term}:
            raise ThdlError("search_layout")
    if not any(
        node.tag == "input"
        and node.attrs.get("name") == "in_corpus"
        and node.attrs.get("value") == CORPUS
        for node in nodes
    ):
        raise ThdlError("search_layout")
    items: list[Item] = []
    seen_files: set[str] = set()
    for record in nodes:
        if record.tag != "table" or not re.fullmatch(
            r"doc1_x_[0-9]+", record.attrs.get("id", "")
        ):
            continue
        children = list(record.walk())
        file_ids = [
            node.attrs.get("value", "")
            for node in children
            if node.tag == "input" and node.attrs.get("name") == "UserAssess[]"
        ]
        if (
            len(file_ids) != 1
            or not _FILE.fullmatch(file_ids[0])
            or file_ids[0] in seen_files
        ):
            raise ThdlError("search_layout")
        seen_files.add(file_ids[0])
        title = next(
            (
                _cell_text(node).strip()
                for node in children
                if node.tag == "a" and node.attrs.get("class") == "ViewDocExtractFormat"
            ),
            "",
        )
        if not title:
            title = next(
                (
                    _cell_text(node).strip()
                    for node in children
                    if node.tag == "td"
                    and node.attrs.get("class") == "ViewDocSourceFormat"
                    and "style" not in node.attrs
                    and "width" not in node.attrs
                ),
                "",
            )
        snippets = [
            _cell_text(node).strip()
            for node in children
            if node.tag == "td" and node.attrs.get("class") == "Content"
        ]
        references = [
            _cell_text(node).strip()
            for node in children
            if node.tag == "td"
            and node.attrs.get("class") == "Aux"
            and node.attrs.get("align") == "right"
        ]
        if not title or len(snippets) != 1:
            raise ThdlError("search_layout")
        items.append(
            Item(
                file_ids[0],
                title,
                snippets[0][:MAX_SNIPPET],
                " · ".join(filter(None, references)),
                _record_url(file_ids[0]),
                len(snippets[0]) > MAX_SNIPPET,
            )
        )
        if len(items) >= PAGE_ITEMS:
            break
    # Totals are taken only from the provider's paging controls, not from a
    # number embedded in a returned historical document or facet count.
    counts = set()
    for node in nodes:
        if node.attrs.get("class") == "PagingRowHead":
            for match in _TOTAL.finditer(_cell_text(node)):
                number = match.group(1).replace(",", "")
                if (
                    not number
                    or len(number) > 12
                    or not (number.isascii() and number.isdecimal())
                ):
                    raise ThdlError("search_layout")
                try:
                    counts.add(int(number))
                except ValueError:
                    raise ThdlError("search_layout") from None
    if len(counts) != 1:
        raise ThdlError("search_layout")
    total = counts.pop()
    if len(items) != min(total, PAGE_ITEMS):
        raise ThdlError("search_layout")
    return Fetched(total, tuple(items))


# Unexpected redirects must not add uncounted requests or move the
# anonymous session to a login service or another host.
_NoRedirect = NoRedirectHandler


def _opener() -> urllib.request.OpenerDirector:
    # THDL's chain omits Subject Key Identifier, like the existing ITH route.
    # Match Python 3.11's X.509 policy while retaining CA and hostname checks.
    context = relaxed_tls_context(strict_flag=getattr(ssl, "VERIFY_X509_STRICT", 0))
    return build_safe_opener(
        allowed_hosts=("thdl.ntu.edu.tw",),
        require_https=True,
        context=context,
        extra_handlers=(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        ),
        redirect_handler=_NoRedirect,
        isolated_pool=True,
    )


class ThdlClient:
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
        self._lock = threading.RLock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_BYTES,
            cap_error=ThdlCapReached,
            transport_error=ThdlError,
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
        self._opener = _opener() if transport is None else None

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
            assert self._opener is not None
            return self._opener.open(req, timeout=timeout)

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
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&\x7f')
        ):
            raise ThdlError("search_query")
        # Anonymous entry can contain the account's previous results. Only the
        # subsequent POST response, with its query echo checked, is a result.
        with self._lock:
            self._session.ensure_capacity(2)
            self._send(
                urllib.request.Request(SEARCH_URL + "?username=*anonymous*"), checkpoint
            )
            fields = {
                "in_corpus": CORPUS,
                "text_query": term,
                "GeneralSearchQuery": "送出",
                "viewing_option": "Extract",
                "spotlighting_option": "PlainList",
                "cur_page": "1",
                "page_size": str(PAGE_ITEMS),
                "no_update_query_history": "0",
            }
            data = self._send(
                urllib.request.Request(
                    SEARCH_URL,
                    data=urllib.parse.urlencode(fields).encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                ),
                checkpoint,
            )
            if checkpoint:
                checkpoint()
            return parse(data, term)
