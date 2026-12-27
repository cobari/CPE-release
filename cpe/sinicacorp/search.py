"""Search Academia Sinica Old and Middle Chinese tagged corpora.

Queries akiwi (Old Chinese, 58 works) and dkiwi (Middle Chinese, 69 works)
through the public Big5 CGI interface. Early Mandarin (pkiwi) is excluded
to preserve strict Literary Sinitic scope. Returned rows link to stable
subcorpus landing pages instead of ephemeral ukey CGI URLs.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe._archive_page import FORBIDDEN as FORM_SYNTAX
from cpe.cancellation import Checkpoint
from cpe.html_tree import FieldMarkup
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

HOST = "lingcorpus.iis.sinica.edu.tw"
BASE = f"https://{HOST}/"
COLLECTIONS = ("akiwi", "dkiwi")
DEFAULT_COLLECTION = "akiwi"
PROVIDER = "中央研究院語言學研究所"
ENDPOINTS = {
    "akiwi": BASE + "cgi-bin/kiwi/akiwi/kiwi.sh",
    "dkiwi": BASE + "cgi-bin/kiwi/dkiwi/kiwi.sh",
}
LANDING_URLS = {
    "akiwi": BASE + "ancient/",
    "dkiwi": BASE + "middle/",
}
MAX_CHARS = 50
PAGE_ITEMS = 20
MAX_SNIPPET = 600
MAX_BYTES = 2 * 1024 * 1024
PROVIDER_LINE_CAP = 2000
FORBIDDEN = FORM_SYNTAX

_COUNT_RE = re.compile(r"第\s*1\s*層計\s*([0-9]{1,9})\s*行\s*\(\s*共\s*1\s*層\s*\)")
_ROW_NUM_RE = re.compile(r"^([1-9][0-9]{0,8})\.$")
_SHOW_P_RE = re.compile(r"^javascript:showP\(([1-9][0-9]{0,18})\)$", re.IGNORECASE)


class SinicacorpError(RuntimeError):
    """The tagged corpus query or response could not be verified."""


class SinicacorpCapReached(RuntimeError):
    """The session reached its request cap."""


@dataclass(frozen=True)
class Item:
    row_number: int
    passage_id: str
    work: str
    chapter: str
    before: str
    keyword: str
    after: str
    collection: str
    has_replacement: bool

    @property
    def title(self) -> str:
        return f"{self.work} / {self.chapter}" if self.chapter else self.work

    @property
    def url(self) -> str:
        return LANDING_URLS[self.collection]

    @property
    def snippet(self) -> str:
        return f"{self.before}{self.keyword}{self.after}"


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int
    collection: str


def _collapse(text: str) -> str:
    return " ".join(text.split())


class _PageComplete(Exception):
    """Stop parsing once total > PAGE_ITEMS and 20 rows are validated."""


class _KwicParser(HTMLParser):
    """Flat streaming parser handling unclosed th/td/tr tags in legacy Big5 HTML."""

    def __init__(self, collection: str) -> None:
        super().__init__(convert_charrefs=True)
        self.collection = collection
        self._skip_depth = 0
        self._in_tr = False
        self._in_cell = False
        self._markup = FieldMarkup()
        self._cell_tag = ""
        self._cell_parts: list[str] = []
        self._cell_hrefs: list[str] = []
        self._row_cells: list[tuple[str, str, list[str]]] = []
        self.total: int | None = None
        self.zero_hit = False
        self.parsed_count = 0
        self.items: list[Item] = []
        self.text_chunks: list[str] = []

    def _close_cell(self) -> None:
        if not self._in_cell:
            return
        text = _collapse("".join(self._cell_parts))
        self._row_cells.append((self._cell_tag, text, self._cell_hrefs))
        if self.total is None:
            match = _COUNT_RE.search(text)
            if match is not None:
                self.total = int(match.group(1))
                self.text_chunks.clear()
                if self.total > PAGE_ITEMS and len(self.items) == PAGE_ITEMS:
                    raise _PageComplete()
        self._in_cell = False
        self._markup.reset()
        self._cell_tag = ""
        self._cell_parts = []
        self._cell_hrefs = []

    def _close_row(self) -> None:
        self._close_cell()
        if not self._in_tr:
            return
        cells = self._row_cells
        self._row_cells = []
        self._in_tr = False
        if len(cells) != 5 or [tag for tag, _, _ in cells] != [
            "th",
            "th",
            "td",
            "td",
            "td",
        ]:
            return
        row_match = _ROW_NUM_RE.fullmatch(cells[0][1])
        if row_match is None:
            return
        hrefs = cells[3][2]
        if len(hrefs) != 1:
            raise SinicacorpError("search_layout")
        pid_match = _SHOW_P_RE.fullmatch(hrefs[0].strip())
        if pid_match is None:
            raise SinicacorpError("search_layout")
        work_chapter = cells[1][1]
        keyword = cells[3][1]
        if not work_chapter or not keyword:
            raise SinicacorpError("search_layout")
        work, sep, chapter = work_chapter.partition("/")
        work = work.strip()
        chapter = chapter.strip() if sep else ""
        before = cells[2][1]
        after = cells[4][1]
        if (
            not work
            or len(work) > 2048
            or len(chapter) > 2048
            or has_unsafe_query_chars(work)
            or has_unsafe_query_chars(chapter)
            or has_unsafe_query_chars(before)
            or has_unsafe_query_chars(keyword)
            or has_unsafe_query_chars(after)
        ):
            raise SinicacorpError("search_layout")
        self.parsed_count += 1
        # Rows of another shape are passed over above, because the page also has
        # layout rows. The numbering shows when one of them was a result.
        if int(row_match.group(1)) != self.parsed_count:
            raise SinicacorpError("search_layout")
        if len(self.items) < PAGE_ITEMS:
            has_replacement = "\ufffd" in (work + chapter + before + keyword + after)
            self.items.append(
                Item(
                    row_number=int(row_match.group(1)),
                    passage_id=pid_match.group(1),
                    work=work,
                    chapter=chapter,
                    before=before,
                    keyword=keyword,
                    after=after,
                    collection=self.collection,
                    has_replacement=has_replacement,
                )
            )
            if (
                len(self.items) == PAGE_ITEMS
                and self.total is not None
                and self.total > PAGE_ITEMS
            ):
                raise _PageComplete()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._markup.start(tag, attrs, in_field=self._in_cell):
            self._cell_parts.append("\n")
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "tr":
            self._close_row()
            self._in_tr = True
            self._row_cells = []
        elif tag in ("th", "td"):
            self._close_cell()
            if not self._in_tr:
                self._in_tr = True
                self._row_cells = []
            self._in_cell = True
            self._cell_tag = tag
            self._cell_parts = []
            self._cell_hrefs = []
        elif tag == "a" and self._in_cell:
            for name, value in attrs:
                if name == "href" and value is not None:
                    self._cell_hrefs.append(value)

    def handle_endtag(self, tag: str) -> None:
        if self._markup.end(tag):
            self._cell_parts.append("\n")
        if tag in ("script", "style"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in ("th", "td"):
            self._close_cell()
        elif tag in ("tr", "table"):
            self._close_row()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_cell and not self._markup.hidden:
            self._cell_parts.append(data)
        if self.total is None:
            self.text_chunks.append(data)

    def close(self) -> None:
        super().close()
        self._close_row()
        if self.total is not None:
            return
        joined = "".join(self.text_chunks)
        if "找不到!" in joined:
            self.zero_hit = True
        match = _COUNT_RE.search(_collapse(joined))
        if match is not None:
            self.total = int(match.group(1))


def parse(raw: bytes, *, collection: str = DEFAULT_COLLECTION) -> Fetched:
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        raise SinicacorpError("search_collection")
    text = raw.decode("cp950", errors="replace")
    parser = _KwicParser(collection)
    try:
        parser.feed(text)
        parser.close()
    except _PageComplete:
        pass
    if parser.total is None:
        if parser.zero_hit and parser.parsed_count == 0:
            return Fetched((), 0, collection)
        raise SinicacorpError("search_layout")
    if parser.total == 0:
        if parser.parsed_count != 0:
            raise SinicacorpError("search_layout")
        return Fetched((), 0, collection)
    if parser.parsed_count > parser.total or len(parser.items) != min(
        PAGE_ITEMS, parser.total
    ):
        raise SinicacorpError("search_layout")
    return Fetched(tuple(parser.items), parser.total, collection)


def _encode_query(term: str) -> str:
    if (
        not term
        or len(term) > MAX_CHARS
        or has_unsafe_query_chars(term)
        or any(char.isspace() or char in FORBIDDEN for char in term)
    ):
        raise SinicacorpError("search_query")
    try:
        encoded = term.encode("cp950")
    except UnicodeEncodeError:
        raise SinicacorpError("search_encoding") from None
    if encoded.decode("cp950") != term:
        raise SinicacorpError("search_encoding")
    return urllib.parse.quote(encoded)


class SinicacorpClient(RateLimitedSearchClient):
    """One-query Big5 search-window client for akiwi and dkiwi."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = SinicacorpCapReached
    _transport_error = SinicacorpError
    _allowed_hosts = (HOST,)
    _require_https = True
    _redirect_handler = NoRedirectHandler

    def search(
        self,
        term: str,
        checkpoint: Checkpoint = None,
        *,
        collection: str = DEFAULT_COLLECTION,
    ) -> Fetched:
        if not isinstance(collection, str) or collection not in COLLECTIONS:
            raise SinicacorpError("search_collection")
        encoded = _encode_query(term)
        url = (
            f"{ENDPOINTS[collection]}"
            f"?ukey=0&qtype=2&ssl=&kw0={encoded}&kwd0=0&kwa0=&kwb0="
        )
        request = urllib.request.Request(
            url, headers={"Referer": LANDING_URLS[collection]}
        )
        return parse(self._send(request, checkpoint), collection=collection)
