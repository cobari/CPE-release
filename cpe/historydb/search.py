"""The NIKH Korean History Database integrated search as candidate references.

The integrated search at db.history.go.kr counts hits per database item; the rows
of one item are served by the era subsites at
``/<site>/search/searchResultList.do``. Five of the six eras answer that page with
"no material" unless a database item is named, so the window asks the researcher
for era and item and this module reads that one page. The goryeo page answers with
its own default item when none is sent. Only that era can have an empty catalog.

One user query reads the first result page of one era item: the returned title,
excerpt and the level ID that the provider's ``/id/`` citation address resolves.
It does not paginate, fetch article pages or store text (AGENTS.md "Research
data"; docs/decisions.md "Research use through the tool: which terms matter").
Requests are serialized, at least one second apart, capped per session and by
response size, and never retried. Layout changes raise instead of guessing.

The original-text tab is asked for explicitly: with an empty ``searchTypes`` the
page answers from its translation tab, which is not the source text.
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe.html_tree import strip_html_tags
from cpe.http import RateLimitedSearchClient, has_unsafe_query_chars
from cpe.http import open_url as open_url

SITES = ("diachronic", "ancient", "goryeo", "joseon", "modern", "contemp")
LIST_URL = "https://db.history.go.kr/{site}/search/searchResultList.do"
ARTICLE_LINK = "https://db.history.go.kr/id/"
PAGE_SIZE = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TYPES = frozenset({"o", "r"})
AGENT = "classic-pattern-explorer (research tool; personal non-commercial use)"

Transport = Callable[[urllib.request.Request, float], bytes]

_CATALOG_LI_ID = re.compile(r"detail_search_item_li_([A-Za-z0-9_$]+)")
_ONCLICK = re.compile(r"fnGoItemLevel\('[^']*', '([A-Za-z0-9_$]+)', '\d+'\)")
_TOTAL_INT = re.compile(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)")
_EMPTY_NOTICE = "에 해당하는 자료를 찾을 수 없습니다."
_LEVEL_ID = re.compile(r"[A-Za-z0-9_$]{2,80}")


class HistoryDbError(RuntimeError):
    """The page could not be read, or the request was refused before it was sent."""


class HistoryDbCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


@dataclass(frozen=True)
class CatalogItem:
    item_id: str
    label: str


@dataclass(frozen=True)
class Item:
    level_id: str
    title: str
    snippet: str


@dataclass(frozen=True)
class Fetched:
    total: int
    items: tuple[Item, ...]


def article_url(level_id: str) -> str:
    """The provider's own citation address for one article level.

    The ID is appended as returned: the provider's front matter and series levels
    contain ``$`` (cpe/nikh/importer.py), and the project's release links are built
    the same way.
    """
    if not _LEVEL_ID.fullmatch(level_id):
        raise HistoryDbError("search_level")
    return ARTICLE_LINK + level_id


def clean(fragment: str) -> str:
    """Result markup to readable text with entities decoded and spaces collapsed."""
    return " ".join(html.unescape(strip_html_tags(fragment)).split())


class _CatalogParser(HTMLParser):
    """Single-pass HTMLParser extracting era catalog items in linear time."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.form_found = False
        self.form_closed = False
        self.items: list[CatalogItem] = []
        self._form_depth = 0
        self._seen: set[str] = set()
        self._li_depth = 0
        self._current_id = ""
        self._label_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: v or "" for k, v in attrs}
        if tag == "form":
            if (
                not self.form_closed
                and self._form_depth == 0
                and attr_map.get("id") == "itemSearchForm"
            ):
                self.form_found = True
                self._form_depth = 1
            elif self._form_depth > 0:
                self._form_depth += 1
            return
        if tag == "li":
            if self._li_depth > 0:
                self._li_depth += 1
                return
            match = _CATALOG_LI_ID.fullmatch(attr_map.get("id", ""))
            if match is not None:
                self._li_depth = 1
                self._current_id = match.group(1)
                self._label_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._form_depth > 0:
            self._form_depth -= 1
            if self._form_depth == 0:
                self.form_closed = True
        elif tag == "li" and self._li_depth > 0:
            self._li_depth -= 1
            if self._li_depth == 0:
                if self._current_id not in self._seen:
                    self._seen.add(self._current_id)
                    label = " ".join("".join(self._label_parts).split())
                    self.items.append(CatalogItem(self._current_id, label))
                self._current_id = ""
                self._label_parts.clear()

    def handle_data(self, data: str) -> None:
        if self._li_depth > 0:
            self._label_parts.append(data)


class _SearchParser(HTMLParser):
    """Single-pass HTMLParser extracting total hits and result rows in linear time."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_found = False
        self.table_closed = False
        self.total_raw: str | None = None
        self.items: list[Item] = []
        self._table_depth = 0
        self._total_num_depth = 0
        self._in_total_b = False
        self._total_parts: list[str] = []
        self._row_depth = 0
        self.empty_notice = False
        self._subject_depth = 0
        self._subject_parts: list[str] = []
        self._row_has_link = False
        self._level_id = ""
        self._in_title = False
        self._title_parts: list[str] = []
        self._snippet_depth = 0
        self._snippet_found = False
        self._snippet_parts: list[str] = []

    def _reset_row(self) -> None:
        self._subject_depth = 0
        self._subject_parts.clear()
        self._row_has_link = False
        self._level_id = ""
        self._in_title = False
        self._title_parts.clear()
        self._snippet_depth = 0
        self._snippet_found = False
        self._snippet_parts.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: v or "" for k, v in attrs}
        if tag == "div":
            classes = attr_map.get("class", "").split()
            if self._total_num_depth > 0:
                self._total_num_depth += 1
            elif self.total_raw is None and "total-num" in classes:
                self._total_num_depth = 1

            if self._table_depth > 0:
                self._table_depth += 1
                if self._row_depth == 0 and "list-item" in classes:
                    if self.empty_notice:
                        raise HistoryDbError("search_result_layout")
                    self._row_depth = 1
                elif self._row_depth > 0:
                    self._row_depth += 1
                    if self._subject_depth > 0:
                        self._subject_depth += 1
                    elif "subject" in classes:
                        self._subject_depth = 1
                    if self._snippet_depth > 0:
                        self._snippet_depth += 1
                    elif not self._snippet_found and "simple" in classes:
                        self._snippet_depth = 1
                        self._snippet_found = True
                        self._snippet_parts.clear()
            elif not self.table_closed and "list-table" in classes:
                self.table_found = True
                self._table_depth = 1
            return

        if tag == "b" and self._total_num_depth > 0 and self.total_raw is None:
            if not self._in_total_b:
                self._in_total_b = True
                self._total_parts.clear()
            return

        if (
            tag == "a"
            and self._table_depth > 0
            and self._row_depth > 0
            and not self._level_id
        ):
            self._row_has_link = True
            match = _ONCLICK.match(attr_map.get("onclick", ""))
            if match is not None:
                level_id = match.group(1)
                # article_url accepts only this ID shape; an ID outside it is an
                # unexpected page layout, reported before any row is built.
                if not _LEVEL_ID.fullmatch(level_id):
                    raise HistoryDbError("search_result_layout")
                self._level_id = level_id
                self._in_title = True
                self._title_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if tag == "b" and self._in_total_b:
            self._in_total_b = False
            self.total_raw = "".join(self._total_parts)
            self._total_parts.clear()
            return

        if tag == "a" and self._in_title:
            self._in_title = False
            return

        if tag == "div":
            if self._total_num_depth > 0:
                self._total_num_depth -= 1
                if self._total_num_depth == 0:
                    self._in_total_b = False
            if self._table_depth > 0:
                if self._subject_depth > 0:
                    self._subject_depth -= 1
                if self._snippet_depth > 0:
                    self._snippet_depth -= 1
                if self._row_depth > 0:
                    self._row_depth -= 1
                    if self._row_depth == 0:
                        self._finish_row()
                        self._reset_row()
                self._table_depth -= 1
                if self._table_depth == 0:
                    self.table_closed = True

    def _finish_row(self) -> None:
        if self._level_id:
            if len(self.items) < PAGE_SIZE:
                title = " ".join("".join(self._title_parts).split()) or self._level_id
                snippet = " ".join("".join(self._snippet_parts).split())
                self.items.append(Item(self._level_id, title, snippet))
            return
        # The provider can omit the counter on a single, unlinked notice row.
        # Broken result links and unfamiliar notices cannot establish zero hits.
        subject = " ".join("".join(self._subject_parts).split())
        if (
            self.items
            or self._row_has_link
            or self._snippet_found
            or not subject.endswith(_EMPTY_NOTICE)
        ):
            raise HistoryDbError("search_result_layout")
        self.empty_notice = True

    def handle_data(self, data: str) -> None:
        if self._subject_depth > 0 and not self._row_has_link:
            self._subject_parts.append(data)
        if self._in_total_b:
            self._total_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._snippet_depth > 0:
            self._snippet_parts.append(data)


def parse_catalog(raw: bytes) -> tuple[CatalogItem, ...]:
    """Era page to its database-item list; an era without such a list yields none.

    An empty tuple is the goryeo case: that page searches its default item, so the
    window sends no item at all. Any other page shape raises, because a change here
    would otherwise look like "no items" and silently disable the era.
    """
    text = raw.decode("utf-8", errors="replace")
    parser = _CatalogParser()
    parser.feed(text)
    parser.close()
    if not parser.form_found or not parser.form_closed:
        raise HistoryDbError("catalog_layout")
    return tuple(parser.items)


def parse(raw: bytes) -> Fetched:
    """First-page total and rows of one era item, preserving the excerpt."""
    text = raw.decode("utf-8", errors="replace")
    parser = _SearchParser()
    parser.feed(text)
    parser.close()
    if not parser.table_found or not parser.table_closed:
        raise HistoryDbError("search_result_layout")
    total: int | None = None
    if parser.total_raw is not None:
        raw_count = parser.total_raw.strip()
        if not _TOTAL_INT.fullmatch(raw_count):
            raise HistoryDbError("search_result_layout")
        digits = raw_count.replace(",", "")
        if len(digits) > 12:
            raise HistoryDbError("search_result_layout")
        total = int(digits)
    items = tuple(parser.items)
    # A page with rows but no total, a positive total with no linkable row, or
    # more rows than the reported total is a layout this module does not know;
    # reporting those would hide the change.
    if total is None:
        if not parser.empty_notice:
            raise HistoryDbError("search_result_layout")
        total = 0
    if (total and not items) or len(items) > total:
        raise HistoryDbError("search_result_layout")
    return Fetched(total, items)


def _site(site: str) -> str:
    if site not in SITES:
        raise HistoryDbError("search_site")
    return site


def _term(term: str) -> str:
    if (
        not isinstance(term, str)
        or not term
        or len(term) > 100
        or has_unsafe_query_chars(term)
    ):
        raise HistoryDbError("search_query")
    return term


def _item(item: str) -> str:
    if item and not _LEVEL_ID.fullmatch(item):
        raise HistoryDbError("search_item")
    return item


def _types(types: str) -> str:
    if types not in TYPES:
        raise HistoryDbError("search_types")
    return types


class HistoryDbClient(RateLimitedSearchClient):
    """One-era, one-item search client with the project's request safeguards."""

    _user_agent = AGENT
    _max_bytes = MAX_RESPONSE_BYTES
    _cap_error = HistoryDbCapReached
    _transport_error = HistoryDbError
    _allowed_hosts = ("db.history.go.kr",)
    _require_https = True
    # Reentrant: catalog() holds the lock across the cache check and its own
    # _send, which acquires it again.
    _reentrant_lock = True

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = 1.0,
        max_calls: int = 60,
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
        self._catalogs: dict[str, tuple[CatalogItem, ...]] = {}

    @staticmethod
    def _request(site: str, term: str, item: str, types: str) -> urllib.request.Request:
        fields = {
            "totalWord": term,
            "wordImages": "",
            "searchTypes": types,
            "searchItemId": item,
            "pageIndex": "1",
            "pageUnit": str(PAGE_SIZE),
            "pageSize": "1",
            "orderColumn": "levelId",
            "orderDir": "ASC",
            "synonym": "off",
            "chinessChar": "on",
        }
        return urllib.request.Request(
            LIST_URL.format(site=site),
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            method="POST",
            headers={
                "Referer": f"https://db.history.go.kr/{site}/",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )

    def catalog(
        self, site: str, checkpoint: Callable[[], None] | None = None
    ) -> tuple[CatalogItem, ...]:
        """The era's database-item list, read once per session and site.

        The request carries no query term, so the page renders its item panel
        without running a search.
        """
        site = _site(site)
        # The cache check, fetch and store form one critical section. Checked
        # outside the lock, a concurrent historydb_catalog bridge call and a
        # search's catalog read both miss and both spend a call against the cap.
        with self._lock:
            cached = self._catalogs.get(site)
            if cached is not None:
                return cached
            raw = self._send(self._request(site, "", "", "o"), checkpoint)
            if checkpoint is not None:
                checkpoint()
            found = parse_catalog(raw)
            if not found and site != "goryeo":
                raise HistoryDbError("catalog_layout")
            self._catalogs[site] = found
            return found

    def search(
        self,
        term: str,
        site: str,
        item: str,
        types: str = "o",
        checkpoint: Callable[[], None] | None = None,
    ) -> Fetched:
        """One query in one era item; at most the first page of results.

        ``types`` selects the page tab: ``o`` is the original text and the default,
        ``r`` the translation. ``item`` may be empty only for an era whose catalog
        is empty (goryeo), where the page supplies its own default item.
        """
        term = _term(term)
        site = _site(site)
        item = _item(item)
        if not item and site != "goryeo":
            raise HistoryDbError("search_item")
        types = _types(types)
        raw = self._send(self._request(site, term, item, types), checkpoint)
        if checkpoint is not None:
            checkpoint()
        return parse(raw)
