"""Read page and line references from the Hongwanji original-edition form.

See docs/research/shinshu-search-window.md for the two editions, selected
works, repeated locations and the limits of the returned context.
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass

from cpe.cancellation import Checkpoint
from cpe.html_tree import HtmlTree, Node
from cpe.http import DEFAULT_USER_AGENT, NoRedirectHandler, RateLimitedSearchClient

FORM_URL = "https://j-soken.jp/cgi-bin/kensaku2.html"
SEARCH_URL = "https://j-soken.jp/cgi-bin/kensaku.cgi"
MAX_CHARS = 30
MAX_BYTES = 2 * 1024 * 1024
LOCATION_LIMIT = 20

# The visible option text is also the submitted value. On this form 45–47
# belong to gen7 even though the download catalogue files them in volume one.
_GEN = (
    "01 佛説無量壽經",
    "02 佛説觀無量壽經",
    "03 佛説阿彌陀經",
    "04 顯淨土眞實教行證文類",
    "05 淨土文類聚鈔",
    "06 愚禿鈔",
    "07 入出二門偈",
)
_GEN7 = (
    "48 十住毘婆沙論(易行品)",
    "49 淨土論",
    "50 往生論註",
    "51 讃阿彌陀佛偈",
    "52 安樂集",
    "53 觀經疏",
    "54 法事讃",
    "55 觀念法門",
    "56 往生禮讃",
    "57 般舟讃",
    "58 往生要集",
    "59 選擇集",
)
WORKS = _GEN + _GEN7
_EDITION = "浄土真宗聖典（原典版）"
_SEVEN = "浄土真宗聖典七祖篇（原典版）"
_LOCATION = re.compile(r"[1-9][0-9]{0,3}-[ab]?[1-9][0-9]{0,2}")


class ShinshuError(RuntimeError):
    """The query or the returned references could not be verified."""


class ShinshuCapReached(RuntimeError):
    """The session limit prevented another request."""


@dataclass(frozen=True)
class Location:
    title: str
    edition: str
    locator: str


@dataclass(frozen=True)
class Fetched:
    items: tuple[Location, ...]
    total: int


def _groups(raw: bytes, term: str) -> list[list[Node]]:
    parser = HtmlTree(ShinshuError, parents=True)
    try:
        parser.feed(raw.decode("utf-8"))
        parser.close()
    except (AssertionError, ValueError) as exc:
        raise ShinshuError("search_layout") from exc
    panels = [n for n in parser.root.walk() if n.attrs.get("id") == "ks_body"]
    if not parser.closed or len(panels) != 1 or panels[0].tag != "div":
        raise ShinshuError("search_layout")
    parent: Node | None = panels[0]
    in_body = False
    while parent:
        if parent.explicitly_hidden():
            raise ShinshuError("search_layout")
        if parent.tag == "body":
            in_body = True
        parent = parent.parent
    if not in_body:
        raise ShinshuError("search_layout")

    # Each horizontal rule starts a header, one selected work, or the total.
    # Context lines are untagged. They must never become titles or citations.
    headers: list[str] = []
    groups: list[list[Node]] = []
    for part in panels[0].parts:
        if isinstance(part, str):
            if len(groups) == 1 and part.strip():
                headers.append(part.strip())
            continue
        if part.explicitly_hidden():
            raise ShinshuError("search_layout")
        if part.tag == "hr" and part.has_class("ks_hr"):
            if len(groups) >= len(WORKS) + 2:
                raise ShinshuError("search_layout")
            groups.append([])
        elif part.tag == "font" and len(groups) > 1:
            if any(
                n.tag != "br" or n.explicitly_hidden()
                for n in part.parts
                if isinstance(n, Node)
            ):
                raise ShinshuError("search_layout")
            groups[-1].append(part)
        elif part.tag != "br" and not (part.tag == "a" and not groups):
            raise ShinshuError("search_layout")
    expected = [f'検索文字列："{term}"', f"対象聖典名：{_EDITION}・七祖篇（原典版）"]
    if headers != expected or len(groups) != len(WORKS) + 2:
        raise ShinshuError("search_layout")
    return groups[1:]


def _label(node: Node) -> str:
    if node.attrs.get("color", "").upper() != "#FF0000":
        raise ShinshuError("search_layout")
    return node.text()


def parse(raw: bytes, term: str) -> Fetched:
    groups = _groups(raw, term)
    footer = groups.pop()
    items: list[Location] = []
    total = 0
    for title, group in zip(WORKS, groups, strict=True):
        count = len(group) - 2
        if (
            count < 0
            or _label(group[0]) != title
            or _label(group[-1]) != f"件数：{count}件"
        ):
            raise ShinshuError("search_layout")
        total += count
        edition = _EDITION if title in _GEN else _SEVEN
        seen: set[str] = set()
        for node in group[1:-1]:
            locator = node.text()
            color = node.attrs.get("color", "").upper()
            if color != "#0000FF" or not _LOCATION.fullmatch(locator):
                raise ShinshuError("search_layout")
            # The provider counts repeated hits on the same line separately.
            # Deduplicate within each work without altering the provider count.
            if len(items) < LOCATION_LIMIT and locator not in seen:
                items.append(Location(title, edition, locator))
                seen.add(locator)
    if len(footer) != 1 or not re.fullmatch(
        rf"件数合計：{total}件\s+所要時間：[0-9]+秒", _label(footer[0])
    ):
        raise ShinshuError("search_layout")
    return Fetched(tuple(items), total)


class ShinshuClient(RateLimitedSearchClient):
    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = ShinshuCapReached
    _transport_error = ShinshuError
    _allowed_hosts = ("j-soken.jp",)
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        if (
            not isinstance(term, str)
            or not 1 <= len(term) <= MAX_CHARS
            or not all(
                unicodedata.name(c, "").startswith(
                    ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
                )
                for c in term
            )
        ):
            raise ShinshuError("search_query")
        fields = [("object", term), ("target_genten", " 検索開始 ")]
        fields.extend(("gen", title) for title in _GEN)
        fields.extend(("gen7", title) for title in _GEN7)
        request = urllib.request.Request(
            SEARCH_URL,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return parse(raw, term)
