"""Read one native Academia Sinica IHP Juyan Han Slips search page.

Only the first page (up to 10 items) from ``result.php?mTranslation=...`` is read.
Transcriptions are preserved verbatim without silent character replacement.
Detail pages (``item.php``), later pages, and images are not fetched, and retrieved
transcriptions are not stored locally. Results remain candidate references, not
grammatical evidence. See docs/research/woodslip-search-window.md.
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cpe.html_tree import HtmlTree
from cpe.html_tree import Node as _Node
from cpe.http import NoRedirectHandler, RateLimitedSession, open_url

BASE = "https://wcd-ihp.ascdc.sinica.edu.tw/woodslip"
SEARCH_URL = BASE + "/result.php"
PAGE_ITEMS = 10
MAX_BYTES = 2 * 1024 * 1024
AGENT = "classic-pattern-explorer (personal non-commercial research)"
Transport = Callable[[urllib.request.Request, float], bytes]

_ITEM_HREF = re.compile(r"item\.php\?id1=([A-Za-z][A-Za-z0-9_-]{1,39})\Z")
_TOTAL_RE = re.compile(r"(?<![\d,.+−-])([0-9,]{1,11})個符合的項目")
_TOTAL_INT_RE = re.compile(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)")
_DETAIL_LABELS = {
    "品名": "title",
    "遺址": "site",
    "朝代": "era",
    "形制": "form",
    "材質": "material",
    "度量": "dimensions",
}
_ALLOWED_TRANSCRIPTION_TAGS = frozenset(
    {"div", "br", "span", "font", "b", "strong", "em", "u", "sup", "sub"}
)


class WoodslipError(RuntimeError):
    """The request failed or the native response was not recognized."""


class WoodslipCapReached(RuntimeError):
    """The session cap was reached; no request was sent."""


@dataclass(frozen=True)
class Item:
    reg_id: str
    slip_number: str
    title: str
    transcription: str
    citation: dict[str, str]
    url: str


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def search_fields(term: str) -> dict[str, str]:
    return {"mTranslation": term}


def _dl_pairs(container: _Node) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for dl in container.walk():
        if dl.tag != "dl":
            continue
        pending_label: str | None = None
        for part in dl.parts:
            if not isinstance(part, _Node):
                continue
            if part.tag == "dt":
                pending_label = part.text()
            elif part.tag == "dd" and pending_label is not None:
                if pending_label in pairs:
                    raise WoodslipError("search_layout")
                pairs[pending_label] = part.text()
                pending_label = None
    return pairs


def _transcription_text(content: _Node) -> str:
    # An image glyph or unknown element inside transcription content cannot be
    # silently removed without splicing unrelated fragments.
    if not all(node.tag in _ALLOWED_TRANSCRIPTION_TAGS for node in content.walk()):
        return ""
    output: list[str] = []
    after_br = False
    pending: list[str | _Node] = list(reversed(content.parts))
    while pending:
        part = pending.pop()
        if isinstance(part, str):
            text = part.replace("\r\n", "\n").replace("\r", "\n")
            if after_br and text.startswith("\n"):
                text = text[1:]
            output.append(text)
            after_br = False
        elif part.tag == "br":
            output.append("\n")
            after_br = True
        else:
            pending.extend(reversed(part.parts))
    # Preserve leading/internal fullwidth spaces (\u3000), lacunae, brackets,
    # CJK Extension B, and PUA code points verbatim; trim only trailing line breaks.
    return "".join(output).rstrip("\n")


def _item(row: _Node) -> Item:
    thumbs = [node for node in row.walk() if node.has_class("thumb")]
    infos = [node for node in row.walk() if node.has_class("info")]
    details = [node for node in row.walk() if node.has_class("detail")]
    if len(thumbs) != 1 or len(infos) != 1 or len(details) != 1:
        raise WoodslipError("search_layout")

    links = [
        node
        for node in thumbs[0].walk()
        if node.tag == "a" and node.attrs.get("href", "")
    ]
    if len(links) != 1:
        raise WoodslipError("search_layout")
    match = _ITEM_HREF.fullmatch(links[0].attrs["href"].strip())
    if match is None:
        raise WoodslipError("search_layout")
    reg_id = match[1]

    info_pairs = _dl_pairs(infos[0])
    if "簡號" not in info_pairs:
        raise WoodslipError("search_layout")
    slip_number = info_pairs["簡號"]

    detail_pairs = _dl_pairs(details[0])
    if not detail_pairs or not set(detail_pairs).issubset(_DETAIL_LABELS):
        raise WoodslipError("search_layout")

    mapped = {_DETAIL_LABELS[label]: value for label, value in detail_pairs.items()}
    raw_title = mapped.get("title", "")
    display_title = raw_title or slip_number or reg_id

    descriptions = [node for node in details[0].walk() if node.has_class("description")]
    if len(descriptions) != 1:
        raise WoodslipError("search_layout")
    labels = [
        node for node in descriptions[0].walk() if node.has_class("description-label")
    ]
    contents = [
        node for node in descriptions[0].walk() if node.has_class("description-content")
    ]
    if len(labels) != 1 or len(contents) != 1 or labels[0].text() != "釋文":
        raise WoodslipError("search_layout")

    transcription = _transcription_text(contents[0])

    citation: dict[str, str] = {"reg_id": reg_id}
    if slip_number:
        citation["slip_number"] = slip_number
    for key in ("site", "era", "form", "material", "dimensions"):
        value = mapped.get(key, "")
        if value:
            citation[key] = value

    return Item(
        reg_id=reg_id,
        slip_number=slip_number,
        title=display_title,
        transcription=transcription,
        citation=citation,
        url=f"{BASE}/item.php?id1={reg_id}",
    )


def parse(raw: bytes) -> Fetched:
    page = HtmlTree(WoodslipError)
    try:
        page.feed(raw.decode("utf-8"))
        page.close()
    except UnicodeError as error:
        raise WoodslipError("search_layout") from error
    nodes = list(page.root.walk())
    bodies = [
        node
        for node in nodes
        if node.tag == "body" and node.attrs.get("id") == "result"
    ]
    statuses = [
        node
        for node in nodes
        if node.tag == "div" and node.attrs.get("id") == "result-status"
    ]
    lists = [
        node
        for node in nodes
        if node.tag == "ul" and node.attrs.get("id") == "result-item-list"
    ]
    if not page.closed or len(bodies) != 1 or len(statuses) != 1 or len(lists) != 1:
        raise WoodslipError("search_layout")

    matches = _TOTAL_RE.findall(statuses[0].text())
    if len(matches) != 1 or not _TOTAL_INT_RE.fullmatch(matches[0]):
        raise WoodslipError("search_layout")
    total = int(matches[0].replace(",", ""))

    rows = [
        part for part in lists[0].parts if isinstance(part, _Node) and part.tag == "li"
    ]
    if len(rows) != min(total, PAGE_ITEMS):
        raise WoodslipError("search_layout")
    return Fetched(tuple(_item(row) for row in rows), total)


_NoRedirect = NoRedirectHandler


class WoodslipClient:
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
        self._lock = threading.Lock()
        self._session = RateLimitedSession(
            user_agent=AGENT,
            max_bytes=MAX_BYTES,
            cap_error=WoodslipCapReached,
            transport_error=WoodslipError,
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
        self._opener: urllib.request.OpenerDirector | None = None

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
            if self._opener is not None:
                return self._opener.open(req, timeout=timeout)
            return open_url(
                req,
                timeout=timeout,
                allowed_hosts=("wcd-ihp.ascdc.sinica.edu.tw",),
                require_https=True,
                max_redirects=0,
                redirect_handler=_NoRedirect,
            )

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
            or any(char in term for char in '+-|{}()@"?*/\\[]<>=!~^:$&%_\x7f')
        ):
            raise WoodslipError("search_query")
        request = urllib.request.Request(
            SEARCH_URL + "?" + urllib.parse.urlencode(search_fields(term)),
            headers={"User-Agent": AGENT},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw)
