"""Read bounded Korean archive search pages without joining uncertain text."""

from __future__ import annotations

import unicodedata
import urllib.parse
import urllib.request
from collections.abc import Iterable

from cpe.cancellation import Checkpoint
from cpe.html_tree import HtmlTree, Node
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

MAX_CHARS = 80
MAX_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
FORBIDDEN = """+-|{}()@"'?*/\\[]<>=!~^:$&%_#†"""


def children(node: Node) -> list[Node]:
    return [part for part in node.parts if isinstance(part, Node)]


def _hidden(node: Node | None) -> bool:
    while node is not None:
        if node.explicitly_hidden():
            return True
        node = node.parent
    return False


class ArchivePage:
    def __init__(
        self, raw: bytes, error: type[RuntimeError], *, highlight: str
    ) -> None:
        parser = HtmlTree(error, parents=True)
        try:
            parser.feed(raw.decode("utf-8"))
            parser.close()
        except (ValueError, AssertionError) as exc:
            raise error("search_layout") from exc
        if not parser.closed:
            raise error("search_layout")
        self.root = parser.root
        self.error = error
        self.highlight = highlight

    def one(self, nodes: Iterable[Node]) -> Node:
        iterator = iter(nodes)
        item = next(iterator, None)
        if item is None or next(iterator, None) is not None or _hidden(item):
            raise self.error("search_layout")
        return item

    def _inline(self, node: Node) -> str:
        if _hidden(node):
            return ""
        for part in node.walk():
            if part is node:
                continue
            if (
                part.explicitly_hidden()
                or part.tag != "em"
                or not part.has_class(self.highlight)
            ):
                return ""
        return node.text()

    def title(self, node: Node) -> str:
        title = self._inline(node)
        if not title or len(title) > 2048 or has_unsafe_query_chars(title):
            raise self.error("search_layout")
        return title

    def excerpt(self, node: Node) -> tuple[str, bool]:
        # Some results mix Korean summaries with Han. Keep the whole field
        # or omit it, since deleting a gloss would join unrelated fragments.
        text = self._inline(node)
        has_han = False
        for char in text:
            if unicodedata.name(char, "").startswith(
                ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
            ):
                has_han = True
            elif char.isalpha() and char not in "々〻":
                return "", False
            elif not char.isspace() and unicodedata.category(char).startswith("C"):
                return "", False
        if not has_han:
            return "", False
        return text[:MAX_SNIPPET], len(text) > MAX_SNIPPET


class ArchiveClient(RateLimitedSearchClient):
    """Send one direct HTTPS request for a single plain keyword."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler

    def _first_page(
        self,
        term: str,
        url: str,
        fields: dict[str, str],
        checkpoint: Checkpoint,
    ) -> bytes:
        if (
            not isinstance(term, str)
            or not 1 <= len(term) <= MAX_CHARS
            or has_unsafe_query_chars(term)
            or term.casefold() in {"and", "or", "not"}
            or any(char.isspace() or char in FORBIDDEN for char in term)
        ):
            raise self._transport_error("search_query")
        request = urllib.request.Request(
            url + "?" + urllib.parse.urlencode(fields),
            headers={"User-Agent": self._user_agent},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return raw
