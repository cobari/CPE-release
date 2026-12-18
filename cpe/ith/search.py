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
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Node
from cpe.http import (
    RateLimitedSearchClient,
    build_safe_opener,
    has_unsafe_query_chars,
    relaxed_tls_context,
)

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
    try:
        absolute = urllib.parse.urljoin(BASE, href)
        parts = urllib.parse.urlsplit(absolute)
    except ValueError:
        return ""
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


def _next_content_sibling(parts: list[str | _Node], index: int) -> _Node | None:
    """The immediately following content span, ignoring whitespace text only."""
    for next_index in range(index + 1, len(parts)):
        part = parts[next_index]
        if isinstance(part, str):
            if part.strip():
                return None
            continue
        if part.tag == "span" and part.has_class("content"):
            return part
        return None
    return None


def _result_blocks(root: _Node) -> Iterator[tuple[_Node, bool]]:
    """Yield outermost ``div.resultcontent`` blocks and inherited fulltext state."""
    pending: list[tuple[_Node, bool]] = [(root, False)]
    while pending:
        node, ancestor_fulltext = pending.pop()
        in_fulltext = ancestor_fulltext or node.has_class("fulltext")
        if node.tag == "div" and node.has_class("resultcontent"):
            yield node, ancestor_fulltext
            continue
        pending.extend(
            (part, in_fulltext)
            for part in reversed(node.parts)
            if isinstance(part, _Node)
        )


def _walk_with_fulltext(
    node: _Node, ancestor_fulltext: bool
) -> tuple[list[tuple[_Node, bool]], set[int]]:
    """Collect pre-order nodes and fulltext ancestor/descendant state."""
    nodes: list[tuple[_Node, bool]] = []
    pending: list[tuple[_Node, bool]] = [(node, ancestor_fulltext)]
    while pending:
        current, in_fulltext = pending.pop()
        has_self_or_ancestor = in_fulltext or current.has_class("fulltext")
        nodes.append((current, has_self_or_ancestor))
        pending.extend(
            (part, has_self_or_ancestor)
            for part in reversed(current.parts)
            if isinstance(part, _Node)
        )
    desc_fulltext: set[int] = set()
    for current, _ in reversed(nodes):
        if current.has_class("fulltext") or any(
            isinstance(part, _Node) and id(part) in desc_fulltext
            for part in current.parts
        ):
            desc_fulltext.add(id(current))
    return nodes, desc_fulltext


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
    builder = HtmlTree(IthError, max_depth=MAX_DEPTH, parents=False)
    builder.feed(text)
    builder.close()
    items: list[Item] = []
    for node, ancestor_fulltext in _result_blocks(builder.root):
        titles: list[str] = []
        seen_titles: set[str] = set()
        link = ""
        snippets: list[str] = []
        fulltext_snippets: list[str] = []
        nodes, desc_fulltext = _walk_with_fulltext(node, ancestor_fulltext)

        # Only the observed bibliographic field labels are used. Pair each one
        # with the immediately following content sibling in the same bounded
        # container; an unknown label is left empty rather than promoted.
        for container, container_fulltext in nodes:
            parts = container.parts
            for index, title_node in enumerate(parts):
                if not (
                    isinstance(title_node, _Node)
                    and title_node.tag == "span"
                    and title_node.has_class("title")
                ):
                    continue
                if container_fulltext or id(title_node) in desc_fulltext:
                    continue
                label = _clean(title_node.raw_text(skip=(), line_break=""))
                if not label:
                    continue
                label_name = _label_name(label)
                if label_name not in _BIBLIOGRAPHIC_LABELS:
                    if label.endswith(("：", ":")):
                        continue
                    if label not in seen_titles:
                        seen_titles.add(label)
                        titles.append(label)
                        if len(titles) >= 3:
                            break
                    continue
                content_node = _next_content_sibling(parts, index)
                if (
                    content_node is None
                    or container_fulltext
                    or id(content_node) in desc_fulltext
                ):
                    continue
                value = _clean(content_node.raw_text(skip=(), line_break=""))
                if value and value not in seen_titles:
                    seen_titles.add(value)
                    titles.append(value)
                    if len(titles) >= 3:
                        break
            if len(titles) >= 3:
                break

        for child, _ in nodes:
            if child.tag == "a":
                href = child.attrs.get("href", "")
                if not link:
                    link = _article_url(href)
            if child.tag == "span" and child.has_class("content"):
                value = _clean(child.raw_text(skip=(), line_break=""))
                if value:
                    snippets.append(value)
                    if child.has_class("fulltext"):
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


class IthClient(RateLimitedSearchClient):
    """One-query client with the project's request spacing and caps."""

    _user_agent = AGENT
    _max_bytes = MAX_RESPONSE_BYTES
    _cap_error = IthCapReached
    _transport_error = IthError
    _reentrant_lock = True
    _supports_opener = True

    def _build_opener(self) -> urllib.request.OpenerDirector:
        return _opener()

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
        """One user query; only the first result page is read."""
        if not term or len(term) > 100 or has_unsafe_query_chars(term):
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
                try:
                    target = urllib.parse.urljoin(BASE, redirect.group(1))
                    parts = urllib.parse.urlsplit(target)
                    port = parts.port
                except ValueError:
                    raise IthError("search_layout") from None
                if (
                    parts.scheme != "https"
                    or parts.hostname != _BASE_PARTS.hostname
                    or port not in (None, 443)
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
