"""Search NTU's Sino-Ryukyu full-text index with one public form request."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from cpe._ntu import PAGE_ITEMS, Excerpt, NtuClient, excerpt, valid_term
from cpe.cancellation import Checkpoint
from cpe.http import has_unsafe_query_chars, load_json_response

HOST = "sino-ryukyu.digital.ntu.edu.tw"
BASE = f"http://{HOST}/"
LANGUAGE = "zh-Hant-TW"
COLLECTIONS = ("all", "exclude_rekidai")
_EXCLUSION = "pq_source_source_structure:&!歷代寶案/"


class SinoryukyuError(RuntimeError):
    """The public search form or its first page could not be verified."""


class SinoryukyuCapReached(RuntimeError):
    """The request budget for this client has been spent."""


@dataclass(frozen=True)
class Item:
    file_id: str
    title: str
    source: str
    date: str
    url: str
    snippet: Excerpt
    variant_only: bool


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _record_url(url: str, file_id: str, query: list[str]) -> str:
    expected = {"language": [LANGUAGE], "fileId": [file_id]}
    expected.update({f"query[{i}]": [part] for i, part in enumerate(query)})
    try:
        target = urllib.parse.urlsplit(url)
        fields = urllib.parse.parse_qs(
            target.query,
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
            max_num_fields=len(expected),
        )
    except ValueError as exc:
        raise SinoryukyuError("search_layout") from exc
    if (
        target.scheme != "http"
        or target.netloc != HOST
        or target.path != "/record.php"
        or target.fragment
        or fields != expected
    ):
        raise SinoryukyuError("search_layout")
    # The record shell accepts the file ID alone. Search highlights are
    # optional, and copying them would disclose the term in a saved link.
    return f"{BASE}record.php?language={LANGUAGE}&fileId={file_id}"


def _item(row: Any, query: list[str], spellings: list[str]) -> Item:
    if not isinstance(row, dict):
        raise SinoryukyuError("search_layout")
    for name in ("fileId", "fileTitle", "source", "writtenDate", "url"):
        value = row.get(name)
        if (
            not isinstance(value, str)
            or len(value) > 8192
            or has_unsafe_query_chars(value)
        ):
            raise SinoryukyuError("search_layout")
    file_id = row["fileId"]
    source = row["source"]
    text = row.get("punctuatedText")
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}", file_id)
        or not source.strip()
        or (query[0] == _EXCLUSION and source.split("/", 1)[0].strip() == "歷代寶案")
        or not isinstance(text, str)
        or re.search(r"[\x00\ud800-\udfff]", text)
    ):
        raise SinoryukyuError("search_layout")
    url = _record_url(row["url"], file_id, query)
    # Use a supplied alternative only when the requested spelling is absent
    # from the entire field. Never infer a character mapping outside this reply.
    for spelling in spellings:
        window = excerpt(text, spelling)
        if window.text:
            break
    return Item(
        file_id,
        row["fileTitle"].strip() or file_id,
        source,
        row["writtenDate"],
        url,
        window,
        bool(window.text) and spelling != spellings[0],
    )


def parse(raw: bytes, term: str, collection: str = "all") -> Fetched:
    try:
        result = load_json_response(raw.decode("utf-8-sig"))
    except ValueError as exc:
        raise SinoryukyuError("search_layout") from exc
    if collection not in COLLECTIONS:
        raise SinoryukyuError("search_collection")
    if not isinstance(result, dict) or result.get("status") != "success":
        raise SinoryukyuError("search_layout")
    total = result.get("total_number_of_result")
    pages = result.get("total_number_of_page")
    query = result.get("query")
    rows = result.get("data")
    filters = [_EXCLUSION] if collection == "exclude_rekidai" else []
    if (
        type(result.get("page")) is not int
        or result["page"] != 1
        or type(result.get("num_per_page")) is not int
        or result["num_per_page"] != PAGE_ITEMS
        or result.get("order_field") != "order_default"
        or type(total) is not int
        or total < 0
        or type(pages) is not int
        or pages != (total + PAGE_ITEMS - 1) // PAGE_ITEMS
        or not isinstance(rows, list)
        or len(rows) != min(total, PAGE_ITEMS)
        or not isinstance(query, list)
        or not query
        or query[:-1] != filters
        or not isinstance(query[-1], str)
        or not query[-1].startswith("s_content:")
    ):
        raise SinoryukyuError("search_layout")
    spellings = query[-1].removeprefix("s_content:").split("|", 64)
    if (
        spellings[0] != term
        or len(spellings) > 64
        or not all(valid_term(s) for s in spellings)
    ):
        raise SinoryukyuError("search_layout")
    items = tuple(_item(row, query, spellings) for row in rows)
    if len({item.file_id for item in items}) != len(items):
        raise SinoryukyuError("search_layout")
    return Fetched(items, total)


class SinoryukyuClient(NtuClient):
    _url = BASE + "api.php"
    _allowed_hosts = (HOST,)
    _cap_error = SinoryukyuCapReached
    _transport_error = SinoryukyuError

    def search(
        self, term: str, checkpoint: Checkpoint = None, *, collection: str = "all"
    ) -> Fetched:
        if collection not in COLLECTIONS:
            raise SinoryukyuError("search_collection")
        fields = {
            "action": "query",
            "query_action": "search",
            "language": LANGUAGE,
            "search_field": "s_content",
            "search_target": term,
            "renew": "1",
            "page": "1",
            "num_per_page": str(PAGE_ITEMS),
        }
        if collection == "exclude_rekidai":
            # Applying the source filter first preserves NTU's own spelling
            # expansion in the same request. A raw content filter skips it.
            fields.update({"query[]": _EXCLUSION, "renew": "0"})
        return parse(self._post(term, fields, checkpoint), term, collection)
