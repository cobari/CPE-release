"""Read one NRICH epigraphy results table without following record links.

The portal searches across fields and only signals which text layers exist.
See docs/research/nrich-epigraphy-search.md for the verified public form.
"""

from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from cpe.cancellation import Checkpoint
from cpe.html_tree import HtmlTree, Node
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)
from cpe.nrich import portal

HOST = "portal.nrich.go.kr"
BASE = f"https://{HOST}"
FORM_PATH = "/kor/ksmUsrList.do?menuIdx=584"
SEARCH_URL = BASE + FORM_PATH
MAX_BYTES = 2 * 1024 * 1024
MAX_CHARS = 50
PAGE_ITEMS = 10
FORBIDDEN = '|{}()@?*"'
_DETAIL = re.compile(r"/kor/ksmUsrView\.do\?menuIdx=584&ksm_idx=([1-9][0-9]{0,9})")
_HEADINGS = ("글번호", "명칭", "시대", "판독/해석문", "이미지")
_LAYERS = re.compile(r"(?:\[판독\])?(?:\[해석\])?")
Transport = Callable[[urllib.request.Request, float], bytes]


class NrichEpigraphyError(RuntimeError):
    """The archive search failed or returned an unrecognized results page."""


class NrichEpigraphyCapReached(RuntimeError):
    """No more epigraphy searches fit within this session's call budget."""


@dataclass(frozen=True)
class EpigraphyItem:
    record_id: str
    title: str
    period: str
    has_transcription: bool
    has_interpretation: bool

    @property
    def url(self) -> str:
        return f"{BASE}/kor/ksmUsrView.do?menuIdx=584&ksm_idx={self.record_id}"


@dataclass(frozen=True)
class EpigraphyResult:
    items: tuple[EpigraphyItem, ...]
    total: int


def _one(nodes: list[Node]) -> Node:
    if len(nodes) != 1:
        raise NrichEpigraphyError("search_layout")
    return nodes[0]


def _validate_form(root: Node, term: str) -> None:
    # A portal fallback to its unfiltered landing page also has a valid table.
    # Check the submitted term and scope before treating its count as a result.
    form = _one(
        [
            node
            for node in root.walk()
            if node.tag == "form" and node.attrs.get("id") == "searchForm"
        ]
    )
    if form.attrs.get("action") != FORM_PATH:
        raise NrichEpigraphyError("search_layout")
    fields: dict[str, str] = {}
    for node in form.walk():
        name = node.attrs.get("name", "")
        if node.tag != "input" or name not in ("sk", "st") or "disabled" in node.attrs:
            continue
        kind = node.attrs.get("type", "").lower()
        if kind in ("radio", "checkbox") and "checked" not in node.attrs:
            continue
        # A second active field can mask a conflicting echo even when the
        # last value happens to match the requested query or scope.
        if name in fields:
            raise NrichEpigraphyError("search_layout")
        fields[name] = node.attrs.get("value", "")
    if fields != {"sk": term, "st": "0"}:
        raise NrichEpigraphyError("search_layout")


def _record(row: Node, ordinal: int) -> EpigraphyItem:
    cells = [node for node in row.walk() if node.tag == "td"]
    if len(cells) != 5 or cells[0].text() != str(ordinal):
        raise NrichEpigraphyError("search_layout")
    anchor = _one([node for node in cells[1].walk() if node.tag == "a"])
    match = _DETAIL.fullmatch(anchor.attrs.get("href", ""))
    title = anchor.text()
    if not match or not title:
        raise NrichEpigraphyError("search_layout")
    # Hidden labels do not establish availability. Keep independent visible
    # labels, but never assemble one across an omitted portion of the cell.
    text = cells[3].raw_text(hidden_boundary="\0")
    runs = "".join(text.split()).split("\0")
    flags = "".join(runs)
    if len(runs) > 1 and not all(_LAYERS.fullmatch(run) for run in runs):
        flags = ""
    if not _LAYERS.fullmatch(flags):
        raise NrichEpigraphyError("search_layout")
    return EpigraphyItem(
        match[1], title, cells[2].text(), "[판독]" in flags, "[해석]" in flags
    )


def parse(raw: bytes, term: str) -> EpigraphyResult:
    tree = HtmlTree(NrichEpigraphyError)
    try:
        tree.feed(raw.decode("utf-8-sig"))
        tree.close()
    except ValueError:
        raise NrichEpigraphyError("search_layout") from None
    if not tree.closed:
        raise NrichEpigraphyError("search_layout")
    _validate_form(tree.root, term)
    count = _one(
        [
            node
            for node in tree.root.walk()
            if node.tag == "em" and node.has_class("num_comma")
        ]
    ).text()
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", count):
        raise NrichEpigraphyError("search_layout")
    total = int(count)
    table = _one(
        [
            node
            for node in tree.root.walk()
            if node.tag == "table"
            and node.has_class("tbl02")
            and tuple(n.text() for n in node.walk() if n.tag == "th") == _HEADINGS
        ]
    )
    rows = [node for node in table.walk() if node.tag == "tr"]
    if total == 0:
        if len(rows) != 2 or rows[1].text() != "등록된 게시물이 없습니다.":
            raise NrichEpigraphyError("search_layout")
        return EpigraphyResult((), 0)
    if len(rows) != min(PAGE_ITEMS, total) + 1:
        raise NrichEpigraphyError("search_layout")
    items = tuple(_record(row, total - i) for i, row in enumerate(rows[1:]))
    if len({item.record_id for item in items}) != len(items):
        raise NrichEpigraphyError("search_layout")
    return EpigraphyResult(items, total)


class NrichEpigraphyClient(RateLimitedSearchClient):
    """Submit one keyword to the portal's default all-fields search."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = NrichEpigraphyCapReached
    _transport_error = NrichEpigraphyError
    _allowed_hosts = (HOST,)
    _redirect_handler = NoRedirectHandler
    _reentrant_lock = True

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

    def search(self, term: str, checkpoint: Checkpoint = None) -> EpigraphyResult:
        if (
            not term
            or len(term) > MAX_CHARS
            or has_unsafe_query_chars(term)
            or any(char.isspace() or char in FORBIDDEN for char in term)
        ):
            raise NrichEpigraphyError("search_query")
        fields = {"st": "0", "sk": term, "pageindex": "1", "pageunit": str(PAGE_ITEMS)}
        request = urllib.request.Request(
            SEARCH_URL,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={
                "Accept": "text/html",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": SEARCH_URL,
            },
        )
        with (
            self._lock,
            portal.requests.slot(
                self._session, checkpoint, network=self.transport is None
            ),
        ):
            raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
