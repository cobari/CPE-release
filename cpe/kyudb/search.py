"""Read the first native search page of one Kyujanggak collection.

Only inline original-text excerpts are retained. Lazy viewer content, images,
translations and other database groups are not fetched. The results remain
references, not grammatical evidence. See docs/research/kyudb-search-window.md.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Node
from cpe.http import (
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)
from cpe.http import Transport as Transport
from cpe.http import open_url as open_url

BASE = "https://kyudb.snu.ac.kr"
SEARCH_URL = BASE + "/search/search.do"
SERIES_URL = BASE + "/series/srch/search.do"
PAGE_ITEMS = 20
MAX_BYTES = 2 * 1024 * 1024
MAX_SNIPPET = 600
AGENT = "classic-pattern-explorer (personal non-commercial research)"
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
_DOCUMENT_LABELS = {
    "문서번호": "number",
    "발급자/수취자": "parties",
    "권수": "volume",
    "간행년": "date",
    "문서종류": "type",
    "문서분류": "classification",
}
_BOOK_LABELS = {
    "청구기호": "call_number",
    "편저자": "editor",
    "간행년대": "date",
    "사부분류": "classification",
}


@dataclass(frozen=True)
class Collection:
    # Chronological series use their own form and have no integrated search area.
    area: str | None
    heading: str


COLLECTIONS = {
    "GMS": Collection("40", "고문서검색"),
    "GDS": Collection("30", "고도서검색"),
    "GAE": Collection("70", "의궤검색"),
    "MGO": Collection("80", "근대자료검색"),
    "ILS": Collection(None, "일성록"),
    "NGK": Collection(None, "내각일력"),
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
    # The window labels both length limits and cuts at series markers.
    truncated: bool = False
    item_cd: str = ""
    vol_no: str = ""
    day_id: str = ""
    omitted_before: bool = False


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def search_fields(term: str, collection: str = "GMS") -> dict[str, str]:
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        raise KyudbError("search_collection")
    area = COLLECTIONS[collection].area
    if area is None:
        return {
            "item_cd": collection,
            "seriesSearchString": term,
            "pageIndex": "1",
            "pageUnit": str(PAGE_ITEMS),
        }
    return {
        "searchArea": area,
        "totalSearchString": term,
        "pageIndex": "1",
        "pageUnit": str(PAGE_ITEMS),
        "rebrowsing": "N",
        "dbBookCdRebrowsing": "N",
        "selSortInfo": "sortAlphabetical",
    }


@dataclass(frozen=True)
class _Action:
    index: int
    book_id: str
    item_cd: str
    vol_no: str


def _action(node: _Node, collection: str) -> _Action:
    if node.has_class("search-text-anchor"):
        attrs = node.attrs
        index = attrs.get("data-record_index", "")
        book_id = attrs.get("data-book_cd", "")
        item_cd = attrs.get("data-item_cd")
        vol_no = attrs.get("data-vol_no")
        if (
            attrs.get("onclick")
            or node.has_class("search-view-anchor")
            or attrs.get("data-search_area") != COLLECTIONS[collection].area
            or attrs.get("data-mid") != collection
            or item_cd is None
            or vol_no is None
            or attrs.get("data-target") != "index"
            or attrs.get("data-is_kor") not in ("", "Y")
            or not re.fullmatch("[1-9][0-9]?", index)
            or not re.fullmatch("[A-Za-z0-9_-]{1,80}", book_id)
        ):
            raise KyudbError("search_layout")
        if collection == "GMS":
            if item_cd or vol_no:
                raise KyudbError("search_layout")
        elif (
            not re.fullmatch("[A-Z]{3}", item_cd)
            or not re.fullmatch("[0-9]{4}", vol_no)
            or (collection == "GAE" and item_cd != "GAE")
            or (collection == "MGO" and item_cd not in ("DIP", "MGO"))
        ):
            raise KyudbError("search_layout")
        return _Action(int(index), book_id, item_cd, vol_no)
    # Only GMS has a verified legacy JavaScript action format.
    match = _ACTION.fullmatch(node.attrs.get("onclick", ""))
    if collection != "GMS" or not match:
        raise KyudbError("search_layout")
    return _Action(int(match[1]), match[2], "", "")


def _original_excerpt(anchor: _Node) -> bool:
    # Validate the whole passage. Dropping a hidden span, glyph image or
    # nested translation action can join unrelated characters into a hit.
    allowed = {"a", "font", "b", "span", "br", "strong", "em", "u", "sup", "sub"}
    for node in anchor.walk():
        if node.explicitly_hidden():
            return False
        if node is anchor:
            continue
        if (
            node.tag not in allowed
            or node.attrs.get("data-is_kor")
            or node.attrs.get("onclick")
            or node.has_class("search-view-anchor")
            or node.has_class("search-text-anchor")
        ):
            return False
    return True


def _item(row: _Node, index: int, term: str, collection: str) -> Item:
    heads = [node for node in row.walk() if node.has_class("schli")]
    details = [node for node in row.walk() if node.has_class("schli02")]
    if len(heads) != 1 or len(details) != 1:
        raise KyudbError("search_layout")
    head, detail = heads[0], details[0]
    if any(node.tag == "img" for node in head.walk()):
        raise KyudbError("search_layout")
    action = _action(head, collection)
    if head.attrs.get("data-is_kor"):
        raise KyudbError("search_layout")
    heading = re.fullmatch(r"([1-9][0-9]?)\.\s*(.+)", head.text(), re.S)
    if action.index != index or heading is None or int(heading[1]) != index:
        raise KyudbError("search_layout")
    labels = _DOCUMENT_LABELS if collection == "GMS" else _BOOK_LABELS
    citation = {}
    snippets = []
    for part in detail.parts:
        if not isinstance(part, _Node):
            continue
        if part.tag == "span":
            label, separator, value = part.text().partition(":")
            key = labels.get(label.strip())
            if not separator or key is None or key in citation:
                raise KyudbError("search_layout")
            citation[key] = value.strip()
        elif part.tag == "a" or (
            part.tag == "div" and part.has_class("search-text-anchor")
        ):
            if part.has_class("search-view-anchor") and not part.has_class(
                "search-text-anchor"
            ):
                continue
            catalogue = _CATALOGUE_ACTION.fullmatch(part.attrs.get("onclick", ""))
            if catalogue is not None:
                if collection != "GMS" or (int(catalogue[1]), catalogue[2]) != (
                    index,
                    action.book_id,
                ):
                    raise KyudbError("search_layout")
                # Catalogue descriptions can appear alongside original-text
                # excerpts. Their distinct native action cannot prove body text.
                continue
            if _action(part, collection) != action:
                raise KyudbError("search_layout")
            if part.attrs.get("data-is_kor"):
                # Translation links navigate to kortext.do, not the text viewer.
                continue
            snippets.append(part)
    if len(snippets) > 1 or set(citation) != set(labels.values()):
        raise KyudbError("search_layout")
    snippet = ""
    truncated = False
    if snippets and _original_excerpt(snippets[0]):
        full = snippets[0].text()
        # The field label is interface text. Older GMS actions can also
        # carry a bare passage, without the label used by book results.
        label, sep, value = full.partition(":")
        if sep and label.strip() == "본문":
            full = value.lstrip()
        elif collection != "GMS":
            full = ""
        truncated = len(full) > MAX_SNIPPET
        snippet = full[:MAX_SNIPPET]
    fields = search_fields(term, collection)
    fields.update(
        recordIndex=str(index),
        mid=collection,
        item_cd=action.item_cd,
        book_cd=action.book_id,
        vol_no=action.vol_no,
        target="index",
    )
    return Item(
        action.book_id,
        heading[2].strip(),
        snippet,
        citation,
        BASE + "/book/text.do?" + urllib.parse.urlencode(fields),
        truncated,
        action.item_cd,
        action.vol_no,
    )


def _series_excerpt(node: _Node, term: str) -> tuple[str, bool, bool]:
    parent = node.parent
    while parent is not None:
        if parent.explicitly_hidden():
            return "", False, False
        parent = parent.parent
    if not _original_excerpt(node) or any(
        child is not node and child.tag not in {"font", "b"} for child in node.walk()
    ):
        return "", False, False
    # The window can cut through a KYIL/KYNE folio ID or a section marker.
    # Keep one contiguous passage. Removing an ID between two fragments
    # would manufacture adjacency that the search response did not supply.
    full = node.text()
    for match in re.finditer(r"[^A-Za-z0-9_\[\]가-힣]+", full):
        passage = match[0].strip()
        hit = passage.find(term)
        if hit < 0:
            continue
        start = max(
            0, min(len(passage) - MAX_SNIPPET, hit - (MAX_SNIPPET - len(term)) // 2)
        )
        end = start + MAX_SNIPPET
        return (
            passage[start:end],
            match.start() > 0 or start > 0,
            match.end() < len(full) or end < len(passage),
        )
    return "", False, False


def _series_item(head: _Node, detail: _Node, term: str, code: str) -> Item:
    labels = [n for n in detail.walk() if n.has_class("ils-article")]
    entries = [n for n in detail.walk() if n.has_class("ddcon")]
    if (
        len(labels) != 1
        or labels[0].text() != "기사"
        or len(entries) != 1
        or entries[0].parent is not labels[0].parent
    ):
        raise KyudbError("search_layout")
    entry = entries[0]
    fields = {
        "itemcd": code,
        "bookcd": head.attrs.get("data-book_cd", ""),
        "pyear": head.attrs.get("data-py_year", ""),
        "pmonth": head.attrs.get("data-py_month", ""),
        "pyun": head.attrs.get("data-py_yun", ""),
        "pday": head.attrs.get("data-py_day", ""),
        "kwd": term,
    }
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", fields["bookcd"])
        or not re.fullmatch(r"[1-9][0-9]{3}", fields["pyear"])
        or not re.fullmatch(r"0[1-9]|1[0-2]", fields["pmonth"])
        or fields["pyun"] not in ("0", "1")
        or not re.fullmatch(r"0[1-9]|[12][0-9]|3[01]", fields["pday"])
        or not head.text().startswith(fields["pyear"] + "년")
        or any(n.explicitly_hidden() for n in head.walk())
    ):
        raise KyudbError("search_layout")
    for action in (head, entry):
        if (
            not action.has_class("series-srch-rlt-view")
            or action.attrs.get("data-item_cd") != code
            or action.attrs.get("data-sw") != term
            or action.attrs.get("onclick")
            or action.attrs.get("data-is_kor")
            or action.explicitly_hidden()
        ):
            raise KyudbError("search_layout")
    for key in ("book_cd", "py_year", "py_month", "py_yun", "py_day"):
        if head.attrs["data-" + key] != entry.attrs.get("data-" + key):
            raise KyudbError("search_layout")
    snippet, before, after = _series_excerpt(entry, term)
    return Item(
        fields["bookcd"],
        f"{COLLECTIONS[code].heading} {head.text()}",
        snippet,
        {"date": fields["pyear"], "number": fields["bookcd"]},
        BASE + "/series/directView.do?" + urllib.parse.urlencode(fields),
        truncated=after,
        item_cd=code,
        day_id="-".join(fields[k] for k in ("pyear", "pmonth", "pyun", "pday")),
        omitted_before=before,
    )


def _series_results(nodes: list[_Node], term: str, code: str) -> Fetched:
    boxes = [n for n in nodes if n.has_class("sillok_schbox")]
    if len(boxes) != 1 or boxes[0].parent is None:
        raise KyudbError("search_layout")
    container = boxes[0].parent
    heading = re.escape(COLLECTIONS[code].heading)
    count = re.fullmatch(
        heading
        + r"\s*:\s*총\s*(0|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,2}|[1-9][0-9]{0,8})건",
        boxes[0].text(),
    )
    if (
        not count
        or not container.has_class("searchCon")
        or container.explicitly_hidden()
        or boxes[0].explicitly_hidden()
    ):
        raise KyudbError("search_layout")
    total = int(count[1].replace(",", ""))
    # A zero-result notice also uses the date heading's CSS class.
    if not total:
        if any(
            n.has_class("series-srch-rlt-view") or n.has_class("schbox02")
            for n in container.walk()
        ):
            raise KyudbError("search_layout")
        return Fetched((), 0)
    blocks = [
        n
        for n in container.parts
        if isinstance(n, _Node) and (n.has_class("schtit") or n.has_class("schbox02"))
    ]
    if len(blocks) != 2 * min(total, PAGE_ITEMS):
        raise KyudbError("search_layout")
    items = []
    for head, detail in zip(blocks[::2], blocks[1::2], strict=True):
        if not head.has_class("schtit") or not detail.has_class("schbox02"):
            raise KyudbError("search_layout")
        items.append(_series_item(head, detail, term, code))
    if len({(item.book_id, item.day_id) for item in items}) != len(items):
        raise KyudbError("search_layout")
    return Fetched(tuple(items), total)


def parse(raw: bytes, term: str, collection: str = "GMS") -> Fetched:
    expected = search_fields(term, collection)
    series = COLLECTIONS[collection].area is None
    page = HtmlTree(KyudbError, parents=series)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise KyudbError("search_layout") from error
    nodes = list(page.root.walk())
    form_id = "frmSeriesSearchInf" if series else "frmTotalSearchInf"
    forms = [
        node for node in nodes if node.tag == "form" and node.attrs.get("id") == form_id
    ]
    if not page.closed or len(forms) != 1:
        raise KyudbError("search_layout")
    state: dict[str, str] = {}
    for node in forms[0].walk():
        name = node.attrs.get("name", "")
        if node.tag == "input" and name in expected:
            if name in state:
                raise KyudbError("search_layout")
            state[name] = node.attrs.get("value", "")
        elif not series and node.tag == "select" and name == "searchArea":
            selected = [
                item.attrs.get("value", "")
                for item in node.walk()
                if item.tag == "option" and "selected" in item.attrs
            ]
            if name in state or len(selected) != 1:
                raise KyudbError("search_layout")
            state[name] = selected[0]
            # The select form echoes a fresh search with an empty hidden flag.
            expected["rebrowsing"] = ""
    if state != expected:
        raise KyudbError("search_layout")
    if series:
        return _series_results(nodes, term, collection)
    title = re.escape(COLLECTIONS[collection].heading)
    separator = r"(?:-\s*)?" if collection == "GDS" else ""
    count_pattern = re.compile(title + r"\s*" + separator + r"\(([0-9,]{1,11})건\)")
    counts = [
        count_pattern.search(node.text())
        for node in page.root.walk_outermost(lambda node: node.has_class("schtit"))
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
        tuple(_item(row, index, term, collection) for index, row in enumerate(rows, 1)),
        total,
    )


_NoRedirect = NoRedirectHandler


class KyudbClient(RateLimitedSearchClient):
    _user_agent = AGENT
    _max_bytes = MAX_BYTES
    _cap_error = KyudbCapReached
    _transport_error = KyudbError
    _allowed_hosts = ("kyudb.snu.ac.kr",)
    _require_https = True
    _max_redirects = 0
    _redirect_handler = _NoRedirect
    _supports_opener = True

    def search(
        self,
        term: str,
        checkpoint: Callable[[], None] | None = None,
        *,
        collection: str = "GMS",
    ) -> Fetched:
        if (
            not term
            or len(term) > 80
            or has_unsafe_query_chars(term)
            or any(char.isspace() for char in term)
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&%_')
        ):
            raise KyudbError("search_query")
        fields = search_fields(term, collection)
        url = SERIES_URL if COLLECTIONS[collection].area is None else SEARCH_URL
        request = urllib.request.Request(
            url + "?" + urllib.parse.urlencode(fields),
            headers={"User-Agent": AGENT},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term, collection)
