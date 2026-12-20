"""SAT Daizōkyō search-window adapter.

The source is the University of Tokyo SAT Daizōkyō Text Database. Its public
form posts one key to ddb-sat2.php and returns the first group of thirty
line-level hits, each with a Taishō page/line range, a keyword-in-context
snippet and a detail link. This module reads that one page; it does not
paginate, fetch detail pages or store source text.

The Taishō text overlaps the CBETA canon already connected in the window. This
route adds SAT's line references and its own rendering; it is not a claim of new
holdings.
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from cpe.html_tree import replace_html_tag, strip_html_tags
from cpe.http import RateLimitedSearchClient, has_unsafe_query_chars
from cpe.http import open_url as open_url

BASE = "https://21dzk.l.u-tokyo.ac.jp/SAT/"
SEARCH_URL = BASE + "ddb-sat2.php"
PAGE_ITEMS = 30
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
MAX_QUERY = 100
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]
_TOTAL_MARKER = 'name="totalHits"'
_TOTAL_VALUE = re.compile(r"\s*([0-9]+)\s+hits?")
_COUNT_INT = re.compile(r"(?:0|[1-9][0-9]*)")
_NUMBER = re.compile(r"[0-9A-Za-z]{1,10}\Z")
_USEID = re.compile(r"[0-9A-Za-z_,]{1,64}\Z")
_NUMBER_MARKER = re.compile(r"\(No\.\s*([0-9A-Za-z]+)\)")
_SHOW_LINK = re.compile(
    r'<a href="(?P<href>[^"]+)">\[show\]</a>\s*'
    r"\((?P<hits>[0-9]+)\s+hits?\)\s*\Z"
)


class SatError(RuntimeError):
    """The search page could not be read or the request failed."""


class SatCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


def _count(value: str) -> int:
    if len(value) > 1000 or not _COUNT_INT.fullmatch(value):
        raise SatError("search_layout")
    return int(value)


@dataclass(frozen=True)
class Item:
    work: str
    number: str
    pages: str
    snippet: str
    url: str
    hits: int
    glyphs: int
    # True when CPE cut the snippet at MAX_SNIPPET; the window labels the cut.
    truncated: bool = False
    # Only image placeholders visible after clipping interrupt the source text.
    glyph_offsets: tuple[int, ...] = ()


@dataclass(frozen=True)
class Fetched:
    # The provider counts keyword occurrences, not result lines.
    total: int | None
    items: tuple[Item, ...]


def _clean(raw: str) -> str:
    return html.unescape(strip_html_tags(raw)).strip()


def _snippet(raw: str) -> tuple[str, int, bool, tuple[int, ...]]:
    """Keep image positions distinct from literal squares in the excerpt."""
    # Strict UTF-8 decoding and HTML entity expansion cannot produce a lone
    # surrogate. Replace it with the display square before returning the text.
    marker = "\ud800"
    replaced, glyphs = replace_html_tag(
        raw, "img", marker, allow_closing=False, ignore_case=True
    )
    value = _clean(replaced)
    truncated = len(value) > MAX_SNIPPET
    if truncated:
        value = value[: MAX_SNIPPET - 1] + "…"
    offsets = tuple(i for i, char in enumerate(value) if char == marker)
    return value.replace(marker, "□"), glyphs, truncated, offsets


def _detail_url(raw: str) -> str | None:
    """The provider's own detail-page URL for one result line."""
    href = html.unescape(raw).strip()
    try:
        parts = urllib.parse.urlsplit(urllib.parse.urljoin(BASE, href))
        port = parts.port
    except ValueError:
        return None
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() != "21dzk.l.u-tokyo.ac.jp"
        or parts.path != "/SAT/ddb-sat2.php"
        or parts.username
        or parts.password
        or port not in (None, 443)
        or parts.fragment
        or query.get("mode") != ["detail"]
        or query.get("mode2") != ["2"]
        or len(query.get("useid", [])) != 1
        or not _USEID.fullmatch(query["useid"][0])
    ):
        return None
    return urllib.parse.urlunsplit(
        ("https", "21dzk.l.u-tokyo.ac.jp", parts.path, parts.query, "")
    )


def _parse_total(text: str) -> int:
    pos = 0
    while (marker := text.find(_TOTAL_MARKER, pos)) >= 0:
        gt = text.find(">", marker + len(_TOTAL_MARKER))
        if gt < 0:
            break
        match = _TOTAL_VALUE.match(text, gt + 1)
        if match is not None:
            return _count(match.group(1))
        pos = gt + 1
    raise SatError("search_layout")


def parse(raw: bytes) -> Fetched:
    """The first result group, validated field by field; drift fails closed."""
    if len(raw) > MAX_RESPONSE_BYTES:
        raise SatError("search_layout")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SatError("search_layout") from None
    total = _parse_total(text)
    marker = text.find("mode=detail")
    if marker < 0:
        if total == 0:
            return Fetched(0, ())
        raise SatError("search_layout")
    start = text.rfind('<td valign="top"', 0, marker)
    end = text.find("</td>", marker)
    if start < 0 or end < 0:
        raise SatError("search_layout")
    cell = text[start:end]
    items: list[Item] = []
    seen: set[str] = set()
    for chunk in re.split(r"<br\s*/?>", cell, flags=re.I):
        if "mode=detail" not in chunk:
            continue
        chunk = re.sub(r"^\s*<td\b[^>]*>", "", chunk)
        # Locate the terminal link once. Retrying every title/page split on
        # malformed entries makes repeated markers disproportionately expensive.
        match = _SHOW_LINK.search(chunk)
        if match is None or "mode2=2" not in match.group("href"):
            raise SatError("search_layout")
        number_match = _NUMBER_MARKER.search(chunk, 0, match.start())
        if number_match is None:
            raise SatError("search_layout")
        work = _clean(chunk[: number_match.start()])
        number = number_match.group(1)
        page_text, _, excerpt = chunk[number_match.end() : match.start()].partition(":")
        pages = _clean(page_text)
        if not work or not _NUMBER.fullmatch(number) or not pages:
            raise SatError("search_layout")
        url = _detail_url(match.group("href"))
        if url is None:
            raise SatError("search_layout")
        if url in seen:
            raise SatError("search_layout")
        seen.add(url)
        snippet, glyphs, truncated, glyph_offsets = _snippet(excerpt)
        if not snippet:
            raise SatError("search_layout")
        items.append(
            Item(
                work,
                number,
                pages,
                snippet,
                url,
                _count(match.group("hits")),
                glyphs,
                truncated,
                glyph_offsets,
            )
        )
    if len(items) > PAGE_ITEMS or not items or len(items) > total:
        raise SatError("search_layout")
    return Fetched(total, tuple(items))


class SatClient(RateLimitedSearchClient):
    """One-query client with request spacing and a session cap."""

    _user_agent = AGENT
    _max_bytes = MAX_RESPONSE_BYTES
    _cap_error = SatCapReached
    _transport_error = SatError
    _allowed_hosts = ("21dzk.l.u-tokyo.ac.jp",)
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
        """One user query; only the first result group is read."""
        if not term or len(term) > MAX_QUERY or has_unsafe_query_chars(term):
            raise SatError("search_query")
        url = (
            SEARCH_URL
            + "?"
            + urllib.parse.urlencode({"mode": "search", "key": term, "uop": "1"})
        )
        request = urllib.request.Request(url, headers={"Accept": "text/html"})
        return parse(self._send(request, checkpoint))
