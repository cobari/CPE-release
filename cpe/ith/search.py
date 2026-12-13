"""Academia Sinica ITH Taiwan Full-text Database as a one-page search window.

The provider has no documented JSON API. Its public form is HTML/ASP.NET: one
query page, one POST, then the first result page. This module sends that one
query, reads only the first result page, and returns titles, short excerpts and
provider links. It does not paginate, fetch article pages, or store source text.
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
from html.parser import HTMLParser
from typing import Any

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Node
from cpe.http import RateLimitedSession, build_safe_opener, relaxed_tls_context

BASE = "https://taicool.ith.sinica.edu.tw/"
QUERY_URL = BASE + "query-1.html"
RESULT_POST_URL = BASE + "search-result.html"
MAX_ITEMS = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]
_REDIRECT = re.compile(r"window\.location\.href='([^']+)'")
# The provider's no-hit result page has no resultcontent block; it states the
# count instead ("查詢結果共 0 筆資料，請重新查詢", observed live, see
# docs/research/ith-search-window.md). Without this a query with no hits would be
# reported as a changed page layout.
_NO_RESULTS = re.compile(r"查詢結果共\s*0\s*筆資料")
_BASE_PARTS = urllib.parse.urlsplit(BASE)
# HTML void elements have no closing tag. Pushing them onto the stack makes a
# following </span> close the <br> and moves later result text into the wrong
# result. Keep them as leaf nodes instead.


def _article_url(href: str) -> str:
    """Only the provider's own /search-art- article links."""
    if not href:
        return ""
    absolute = urllib.parse.urljoin(BASE, href)
    parts = urllib.parse.urlsplit(absolute)
    if (
        parts.scheme != "https"
        or parts.netloc != _BASE_PARTS.netloc
        or not parts.path.startswith("/search-art-")
    ):
        return ""
    return absolute


class IthError(RuntimeError):
    """The search page could not be read or the request failed."""


class IthCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


@dataclass(frozen=True)
class Item:
    title: str
    snippet: str
    url: str
    # True when CPE cut the snippet at MAX_SNIPPET; the window labels the cut.
    truncated: bool = False


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]


def _clean(value: str) -> str:
    return " ".join(value.split())


_BIBLIOGRAPHIC_LABELS = frozenset({"書刊名／作者", "章節名稱"})


def _label_name(value: str) -> str:
    return value.rstrip("：: \t")


def _has_fulltext(node: _Node) -> bool:
    current: _Node | None = node
    while current is not None:
        if "fulltext" in current.classes():
            return True
        current = current.parent
    return any("fulltext" in part.classes() for part in node.walk())


def _next_content_sibling(parts: list[str | _Node], index: int) -> _Node | None:
    """The immediately following content span, ignoring whitespace text only."""
    for part in parts[index + 1 :]:
        if isinstance(part, str):
            if part.strip():
                return None
            continue
        if part.tag == "span" and "content" in part.classes():
            return part
        return None
    return None


MAX_DEPTH = 256


def _hidden_inputs(page: str) -> dict[str, str]:
    parser = _HiddenInputs()
    parser.feed(page)
    parser.close()
    return parser.values


class _HiddenInputs(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "input":
            return
        attr_map = dict(attrs)
        name = attr_map.get("name")
        if name:
            self.values[name] = attr_map.get("value") or ""

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)


def parse(raw: bytes | str) -> Fetched:
    """First-page result items, with title, short excerpt and provider link."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    builder = HtmlTree(IthError, max_depth=MAX_DEPTH, parents=True)
    builder.feed(text)
    builder.close()
    items: list[Item] = []
    for node in builder.root.walk():
        if node.tag != "div" or "resultcontent" not in node.classes():
            continue
        titles: list[str] = []
        link = ""
        snippets: list[str] = []
        fulltext_snippets: list[str] = []

        # Only the observed bibliographic field labels are used. Pair each one
        # with the immediately following content sibling in the same bounded
        # container; an unknown label is left empty rather than promoted.
        for container in node.walk():
            parts = container.parts
            for index, title_node in enumerate(parts):
                if not (
                    isinstance(title_node, _Node)
                    and title_node.tag == "span"
                    and "title" in title_node.classes()
                ):
                    continue
                if _has_fulltext(title_node):
                    continue
                label = _clean(title_node.raw_text(skip=(), line_break=""))
                if not label:
                    continue
                label_name = _label_name(label)
                if label_name not in _BIBLIOGRAPHIC_LABELS:
                    if label.endswith(("：", ":")):
                        continue
                    if label not in titles:
                        titles.append(label)
                    continue
                content_node = _next_content_sibling(parts, index)
                if content_node is None or _has_fulltext(content_node):
                    continue
                value = _clean(content_node.raw_text(skip=(), line_break=""))
                if value and value not in titles:
                    titles.append(value)

        for child in node.walk():
            if child.tag == "a":
                href = child.attrs.get("href", "")
                if not link:
                    link = _article_url(href)
            if child.tag == "span" and "content" in child.classes():
                value = _clean(child.raw_text(skip=(), line_break=""))
                if value:
                    snippets.append(value)
                    if "fulltext" in child.classes():
                        fulltext_snippets.append(value)
        if not link:
            continue
        snippet = max(fulltext_snippets or snippets, key=len, default="")
        truncated = len(snippet) > MAX_SNIPPET
        if truncated:
            snippet = snippet[: MAX_SNIPPET - 1] + "…"
        items.append(Item(" · ".join(titles[:3]), snippet, link, truncated))
        if len(items) >= MAX_ITEMS:
            break
    return Fetched(tuple(items))


def _context() -> ssl.SSLContext:
    """Verify the provider chain but not OpenSSL's optional X.509 strictness.

    The ITH certificate omits Subject Key Identifier. OpenSSL's strict mode
    rejects it, while browsers accept the same chain. CA and hostname checks
    remain enabled; only VERIFY_X509_STRICT is cleared.
    """
    return relaxed_tls_context(strict_flag=getattr(ssl, "VERIFY_X509_STRICT", 0))


def _opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return build_safe_opener(
        allowed_hosts=("taicool.ith.sinica.edu.tw",),
        require_https=True,
        context=_context(),
        extra_handlers=(urllib.request.HTTPCookieProcessor(jar),),
        isolated_pool=True,
    )


class IthClient:
    """One-query client with the project's request spacing and caps."""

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
        self._lock = threading.RLock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_RESPONSE_BYTES,
            cap_error=IthCapReached,
            transport_error=IthError,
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
        """One user query; only the first result page is read."""
        if (
            not term
            or len(term) > 100
            or any(
                ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or ord(char) == 0x7F
                for char in term
            )
        ):
            raise IthError("search_query")
        with self._lock:
            if checkpoint is not None:
                checkpoint()
            # One query sends the form GET and the result POST, and a third GET
            # when the POST answers with a script redirect, which is known only
            # after the POST. Refuse early unless all three calls fit; otherwise
            # the first two are spent and the cap stops the query before its
            # result page.
            self._session.ensure_capacity(3)
            query = self._send(
                urllib.request.Request(QUERY_URL, headers={"Accept": "text/html"}),
                checkpoint,
            )
            hidden = _hidden_inputs(query.decode("utf-8", errors="replace"))
            fields = {
                "IsQuery": "1",
                "HIDMode": "adv",
                "HIDKey": term,
                "HIDField": "CFullContent",
                "HIDLogic": "",
                "HIDSearchType": "",
                "HIDSearchRange": "",
                "HIDPSDate": "",
                "HIDPEDate": "",
                "TXTKeyword1": term,
                "DDLField1": "CFullContent",
                "TXTKeyword2": "",
                "DDLField2": "All",
                "DDLLogic2": "AND",
            }
            for key in ("__VIEWSTATE", "__VIEWSTATEGENERATOR", "__EVENTVALIDATION"):
                if key in hidden:
                    fields[key] = hidden[key]
            answer = self._send(
                urllib.request.Request(
                    RESULT_POST_URL,
                    data=urllib.parse.urlencode(fields).encode("utf-8"),
                    headers={
                        "Referer": QUERY_URL,
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "text/html",
                    },
                    method="POST",
                ),
                checkpoint,
            )
            page = answer.decode("utf-8", errors="replace")
            redirect = _REDIRECT.search(page)
            if redirect:
                target = urllib.parse.urljoin(BASE, redirect.group(1))
                parts = urllib.parse.urlsplit(target)
                if (
                    parts.scheme != "https"
                    or parts.hostname != _BASE_PARTS.hostname
                    or parts.port not in (None, 443)
                    or parts.username is not None
                    or parts.password is not None
                    or not parts.path.startswith("/search-result-")
                ):
                    raise IthError("search_layout")
                page = self._send(
                    urllib.request.Request(target, headers={"Accept": "text/html"}),
                    checkpoint,
                ).decode("utf-8", errors="replace")
            fetched = parse(page)
            if not fetched.items:
                if _NO_RESULTS.search(page):
                    return fetched
                raise IthError("search_layout")
            return fetched
