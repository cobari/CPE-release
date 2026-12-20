"""One user-initiated search of DILA's Buddhist temple gazetteers.

DILA groups its page references by book. One response can contain hundreds
of references and individual books can have more pages. Never follow those
controls. See docs/research/fosizhi-search-window.md.
"""

from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from cpe.html_tree import HtmlTree, Node
from cpe.http import (
    NoRedirectHandler,
    RateLimitedSearchClient,
    build_safe_opener,
    relaxed_tls_context,
)

HOST = "buddhistinformatics.dila.edu.tw"
PROJECT_URL = f"https://{HOST}/fosizhi/"
SEARCH_URL = PROJECT_URL + "search/"
LICENSE_URL = "https://creativecommons.org/licenses/by-sa/3.0/"
MAX_QUERY_CHARS = 20
MAX_ITEMS = 20
MAX_BYTES = 2 * 1024 * 1024
MIN_INTERVAL = 1.0
MAX_CALLS = 30
TIMEOUT = 30.0
Transport = Callable[[urllib.request.Request, float], bytes]
Checkpoint = Callable[[], None]
_BOOK = re.compile(r"[gy][0-9]{3}")
_PAGE = re.compile(r"p\.[0-9]{4}[a-z]?")
_FACS = re.compile(r"[0-9]B[0-9]{3}P[0-9]{3}\.jpg")
_COUNT = re.compile(r"([1-9](?:[0-9]{0,8}|[0-9]{0,2}(?:,[0-9]{3}){1,2}))\s*次")


class FosizhiError(RuntimeError):
    """The public form could not be queried or its response was unrecognized."""


class FosizhiCapReached(RuntimeError):
    """The session request cap was reached before sending a request."""


@dataclass(frozen=True)
class Item:
    book: str
    title: str
    page: str
    url: str
    excerpt: str


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    response_items: int
    books: int
    occurrences: int


class _SearchTree(HtmlTree):
    # A short HTML element can otherwise turn a 2 MiB response into hundreds
    # of thousands of nodes before the first reference is examined.
    elements = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements += 1
        if self.elements > 40000:
            raise FosizhiError("search_large")
        super().handle_starttag(tag, attrs)


def _check_form(root: Node, term: str) -> Node:
    results, forms = [], []
    for node in root.walk():
        if node.tag == "div" and node.has_class("result"):
            results.append(node)
        elif (
            node.tag == "form"
            and node.attrs.get("method", "").lower() == "post"
            and node.attrs.get("action") == "."
        ):
            forms.append(node)
    if len(forms) != 1 or len(results) != 1:
        raise FosizhiError("search_layout")
    # A different form's query echo cannot establish which index was searched.
    projects, queries = [], []
    areas: list[str | None] = []
    for node in forms[0].walk():
        if node.tag == "input":
            name = node.attrs.get("name")
            if name == "project":
                projects.append(node.attrs.get("value"))
            elif name == "q":
                queries.append(node.attrs.get("value"))
        elif node.tag == "select" and node.attrs.get("name") == "areaSelect":
            areas.extend(
                option.attrs.get("value")
                for option in node.walk()
                if option.tag == "option" and "selected" in option.attrs
            )
    if projects != ["fosizhi"] or queries != [term] or areas != ["fosizhi"]:
        raise FosizhiError("search_layout")
    return results[0]


def _viewer(href: str, book: str, page: str, term: str) -> str:
    # Only the provider's root-relative viewer path and five witnessed fields
    # can become an external link. Never follow a supplied host or image path.
    prefix = "/fosizhi/ui.html?"
    if not href.startswith(prefix) or len(href) > 1024 or "#" in href:
        raise FosizhiError("search_layout")
    try:
        pairs = urllib.parse.parse_qsl(
            href[len(prefix) :],
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=5,
            errors="strict",
        )
    except ValueError:
        raise FosizhiError("search_layout") from None
    facs = dict(pairs).get("facs", "")
    expected = {
        "book": book,
        "facs": facs,
        "pageNumber": page,
        "keyword": term,
        "viewMode": "search",
    }
    if dict(pairs) != expected or not _FACS.fullmatch(facs):
        raise FosizhiError("search_layout")
    return PROJECT_URL + "ui.html?" + urllib.parse.urlencode(expected)


def _excerpt(desc: Node, term: str) -> str:
    # The adjacent showKeyword span repeats the request even if the excerpt
    # contains no literal hit. Keep the link alone for ambiguous markup.
    emphasis = [part for part in desc.parts if isinstance(part, Node)]
    if desc.explicitly_hidden() or not emphasis:
        return ""
    if any(
        part.tag != "em"
        or part.explicitly_hidden()
        or any(isinstance(x, Node) for x in part.parts)
        or part.raw_text() != term
        for part in emphasis
    ):
        return ""
    text = desc.raw_text()
    return text if len(text) <= 512 else ""


def _item(node: Node, book: str, term: str) -> Item:
    children = [part for part in node.parts if isinstance(part, Node)]
    if (
        len(children) != 5
        or [part.tag for part in children] != ["a", "span", "br", "span", "span"]
        or not children[0].has_class("title")
        or not children[1].has_class("showKeyword")
        or not children[3].has_class("desc")
        or not children[4].has_class("project")
    ):
        raise FosizhiError("search_layout")
    anchor, _, _, desc, locator = children
    page = locator.text()
    title = anchor.text()
    if (
        not _PAGE.fullmatch(page)
        or len(title) > 512
        or not title.startswith(book + " ")
        or not title[len(book) :].strip()
    ):
        raise FosizhiError("search_layout")
    url = _viewer(anchor.attrs.get("href", ""), book, page, term)
    return Item(book, title, page, url, _excerpt(desc, term))


def parse(raw: bytes, term: str, checkpoint: Checkpoint | None = None) -> Fetched:
    if len(raw) > MAX_BYTES:
        raise FosizhiError("search_large")
    tree = _SearchTree(FosizhiError)
    try:
        text = raw.decode("utf-8-sig")
        for start in range(0, len(text), 32768):
            if checkpoint:
                checkpoint()
            tree.feed(text[start : start + 32768])
        tree.close()
    except (UnicodeError, AssertionError) as exc:
        raise FosizhiError("search_layout") from exc
    if not tree.closed or not text.rstrip().lower().endswith("</html>"):
        raise FosizhiError("search_layout")
    result = _check_form(tree.root, term)
    parts = [p for p in result.parts if isinstance(p, Node)]
    if (
        len(parts) == 1
        and parts[0].tag == "em"
        and parts[0].text() == term
        and "".join(result.text().split()) == "沒有任何資料有關" + term
    ):
        return Fetched((), 0, 0, 0)
    if len(parts) < 4 or parts[0].tag != "span" or parts[1].tag != "br":
        raise FosizhiError("search_layout")
    count = _COUNT.fullmatch(parts[0].text())
    if not count or len(parts) % 2:
        raise FosizhiError("search_layout")
    occurrences = int(count[1].replace(",", ""))
    items: list[Item] = []
    books: set[str] = set()
    received = 0
    for heading, body in zip(parts[2::2], parts[3::2], strict=True):
        if checkpoint:
            checkpoint()
        group_id = body.attrs.get("id", "")
        book = group_id.removesuffix("Area")
        if (
            heading.tag != "h1"
            or not heading.has_class("ziTitle")
            or body.tag != "div"
            or not body.has_class("resultItemBody")
            or not group_id.endswith("Area")
            or not _BOOK.fullmatch(book)
            or book in books
        ):
            raise FosizhiError("search_layout")
        books.add(book)
        group = [n for n in body.walk() if n.tag == "div" and n.has_class("resItem")]
        if not group:
            raise FosizhiError("search_layout")
        received += len(group)
        for row in group[: MAX_ITEMS - len(items)]:
            items.append(_item(row, book, term))
    if occurrences < received:
        raise FosizhiError("search_layout")
    return Fetched(tuple(items), received, len(books), occurrences)


class FosizhiClient(RateLimitedSearchClient):
    _user_agent = "classic-pattern-explorer (personal non-commercial research)"
    _max_bytes = MAX_BYTES
    _cap_error = FosizhiCapReached
    _transport_error = FosizhiError
    _supports_opener = True

    def _build_opener(self) -> urllib.request.OpenerDirector:
        # DILA's chain lacks a Subject Key Identifier. Keep CA and hostname
        # validation using the same TLS policy as CBETA.
        return build_safe_opener(
            allowed_hosts=(HOST,),
            require_https=True,
            max_redirects=0,
            context=relaxed_tls_context(),
            redirect_handler=NoRedirectHandler,
        )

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
        self._init_session(
            transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
        )

    def search(self, term: str, checkpoint: Checkpoint | None = None) -> Fetched:
        if (
            not isinstance(term, str)
            or len(term) > MAX_QUERY_CHARS
            or not term.isalnum()
            or term.upper() in {"AND", "OR", "NOT"}
        ):
            raise FosizhiError("search_query")
        fields = {"project": "fosizhi", "areaSelect": "fosizhi", "q": term}
        request = urllib.request.Request(
            SEARCH_URL,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term, checkpoint)
