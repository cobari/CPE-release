"""Read NTU's paired columns as separate Huidian and Zeli references."""

from __future__ import annotations

import re
from dataclasses import dataclass

from cpe._archive_page import ArchivePage, children
from cpe._ntu import PAGE_ITEMS, Excerpt, NtuClient, excerpt
from cpe.cancellation import Checkpoint
from cpe.html_tree import Node
from cpe.http import has_unsafe_query_chars

HOST = "cspis.digital.ntu.edu.tw"
BASE = f"http://{HOST}/"
SEARCH_URL = BASE + "system.php"
_COUNTS = re.compile(r"會典共\s*([0-9]{1,7})\s*筆\s*/\s*則例共\s*([0-9]{1,7})\s*筆")
_HUIDIAN = re.compile(r"DQHD-[A-Za-z0-9_-]{1,160}")
_ZELI = re.compile(r"DQHDZL-[A-Za-z0-9_-]{1,160}")


class HuidianError(RuntimeError):
    """The public comparison page could not be verified."""


class HuidianCapReached(RuntimeError):
    """The request budget for this client has been spent."""


@dataclass(frozen=True)
class Item:
    record_id: str
    heading: str
    date: str
    snippet: Excerpt


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    huidian_total: int
    zeli_total: int

    @property
    def total(self) -> int:
        return self.huidian_total + self.zeli_total


def _label(cell: Node) -> str:
    for node in cell.walk():
        if node.explicitly_hidden() or (
            node is not cell and node.tag not in {"font", "b"}
        ):
            raise HuidianError("search_layout")
    value = cell.text()
    if len(value) > 2048 or has_unsafe_query_chars(value):
        raise HuidianError("search_layout")
    return value


def _snippet(cell: Node, term: str) -> Excerpt:
    # A note can interrupt a line or contain the only match. Never join
    # across it, expose its text or use it to verify the main text.
    if any(n.tag != "span" or not n.has_class("note") for n in children(cell)):
        return Excerpt()
    for index, piece in enumerate(cell.parts):
        if isinstance(piece, str) and term in piece:
            return excerpt(
                piece, term, before=index > 0, after=index + 1 < len(cell.parts)
            )
    return Excerpt()


def _cells(table: Node) -> list[list[Node]]:
    bodies = children(table)
    if len(bodies) != 1 or bodies[0].tag != "tbody" or bodies[0].explicitly_hidden():
        raise HuidianError("search_layout")
    rows = children(bodies[0])
    if len(rows) not in (2, 3) or any(
        row.tag != "tr" or row.explicitly_hidden() for row in rows
    ):
        raise HuidianError("search_layout")
    cells = [children(row) for row in rows]
    if (
        len(cells[-2]) not in (2, 3)
        or len(cells[-1]) != len(cells[-2])
        or (len(rows) == 3 and len(cells[0]) != 2)
        or any(c.tag != "td" or c.explicitly_hidden() for row in cells for c in row)
    ):
        raise HuidianError("search_layout")
    return cells


def _layer(
    detail: Node, term: str, *, zeli: bool, total: int, limit: int
) -> list[Item]:
    # The primary column changes places between the two result blocks.
    # In the Zeli block a separate date occupies the leftmost cell.
    column = 1 if zeli else 0
    primary, parallel = (_ZELI, _HUIDIAN) if zeli else (_HUIDIAN, _ZELI)
    heading = ""
    items: list[Item] = []
    for node in children(detail):
        if len(items) == limit and total > limit:
            break
        if node.tag == "hr":
            heading = ""
            continue
        if node.tag != "table" or node.explicitly_hidden():
            raise HuidianError("search_layout")
        cells = _cells(node)
        if len(cells) == 3:
            heading = _label(cells[0][0])
        ids, texts = cells[-2:]
        if zeli and len(ids) != 3:
            raise HuidianError("search_layout")
        record_id = _label(ids[column])
        if (
            not record_id
            and not texts[column].text()
            and parallel.fullmatch(_label(ids[-1]))
        ):
            # A second parallel provision can continue without a new hit.
            continue
        if not primary.fullmatch(record_id) or len(items) >= total:
            raise HuidianError("search_layout")
        date = _label(texts[0]) if zeli else ""
        items.append(Item(record_id, heading, date, _snippet(texts[column], term)))
    if len(items) != min(total, limit):
        raise HuidianError("search_layout")
    return items


def parse(raw: bytes, term: str) -> Fetched:
    if b"\x00" in raw:
        raise HuidianError("search_layout")
    page = ArchivePage(raw, HuidianError, highlight="")
    body = page.one(n for n in page.root.walk() if n.tag == "body")
    outer = page.one(body.walk_outermost(lambda n: n.tag == "td"))
    labels = [_label(n) for n in children(outer) if n.tag == "font"]
    # Legacy PHP notices appear among the controls. Read the plain summary
    # at this level only, never a number from a warning or a provision.
    counts = [
        match.groups()
        for part in outer.parts
        if isinstance(part, str)
        for match in _COUNTS.finditer(part)
    ]
    if labels != ["所有條目中的", term] or len(counts) != 1:
        raise HuidianError("search_layout")
    huidian, zeli = map(int, counts[0])
    items: list[Item] = []
    for name, total in (("table", huidian), ("table2", zeli)):
        groups = [n for n in children(outer) if n.attrs.get("id") == name]
        if not total:
            if groups:
                raise HuidianError("search_layout")
            continue
        group = page.one(groups)
        detail = page.one(
            n for n in children(group) if n.attrs.get("id") == name + "_detail"
        )
        if group.tag != "div" or detail.tag != "div":
            raise HuidianError("search_layout")
        items.extend(
            _layer(
                detail,
                term,
                zeli=name == "table2",
                total=total,
                limit=PAGE_ITEMS - len(items),
            )
        )
    if len({item.record_id for item in items}) != len(items):
        raise HuidianError("search_layout")
    return Fetched(tuple(items), huidian, zeli)


class HuidianClient(NtuClient):
    _url = BASE + "search_content.php"
    _allowed_hosts = (HOST,)
    _cap_error = HuidianCapReached
    _transport_error = HuidianError

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        fields = {"query": term, "class": "00"}
        return parse(self._post(term, fields, checkpoint), term)
