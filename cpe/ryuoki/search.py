"""Search the Rekidai Hoan critical edition through the public archive form.

The first page supplies bibliographic references. The indexed text includes
annotations, so a result cannot establish a match in the original text.
See docs/research/ryuoki-search-window.md for the field and rights checks.
"""

from __future__ import annotations

import html
import http.cookiejar
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cpe.html_tree import strip_html_tags
from cpe.http import (
    DEFAULT_USER_AGENT,
    RateLimitedSearchClient,
    build_safe_opener,
    has_unsafe_query_chars,
    load_json_response,
)
from cpe.http import Transport as Transport

BASE = "https://ryuoki-archive.jp/"
FORM_URL = BASE + "wp-json/api/post_ryu_data"
LIST_URL = BASE + "wp-json/api/ryu_get_page"
ALLOWED_HOSTS = ("ryuoki-archive.jp",)
PROVIDER = "沖縄県教育委員会"
COLLECTIONS = ("01", "05")
DEFAULT_COLLECTION = "01"
EDITION = DEFAULT_COLLECTION
MAX_CHARS = 50
FORBIDDEN = '|{}()@?*"'
MAX_BYTES = 2 * 1024 * 1024
PAGE_ITEMS = 10


class RyuokiError(RuntimeError):
    """The search form, session or first page could not be verified."""


class RyuokiCapReached(RuntimeError):
    """The session has insufficient calls left for a complete search."""


@dataclass(frozen=True)
class RyuokiItem:
    record_id: str
    title: str
    year: str
    citation: dict[str, str]

    @property
    def url(self) -> str:
        return f"{BASE}ryu-detail/?id={self.record_id}"


@dataclass(frozen=True)
class RyuokiResult:
    items: tuple[RyuokiItem, ...]
    total: int
    collection: str = DEFAULT_COLLECTION


def _field(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or len(value) > 4096:
        raise RyuokiError("search_layout")
    if key == "title":
        value = html.unescape(strip_html_tags(value))
    value = value.strip()
    if has_unsafe_query_chars(value):
        raise RyuokiError("search_layout")
    return value


def _item(row: Any, *, collection: str = DEFAULT_COLLECTION) -> RyuokiItem:
    if not isinstance(row, dict) or row.get("f4") != collection:
        raise RyuokiError("search_layout")
    record_id = row.get("f1")
    if not isinstance(record_id, str) or not re.fullmatch(
        r"[1-9][0-9]{0,18}", record_id
    ):
        raise RyuokiError("search_layout")
    archive_id = _field(row, "f32")
    if not archive_id:
        raise RyuokiError("search_layout")
    # Keep the supplied Chinese calendar components separate from the
    # Western year. Only the latter is eligible for chronological sorting.
    date = [_field(row, key) for key in ("f17", "f18", "f19")]
    citation = {
        "archive_id": archive_id,
        "series": _field(row, "f10"),
        "volume": _field(row, "f11"),
        "number": _field(row, "f12"),
        "calendar": " · ".join(part for part in date if part),
        "sender": _field(row, "f21"),
        "recipient": _field(row, "f22"),
        "form": _field(row, "f26"),
        "editor": _field(row, "f30"),
        "provider": PROVIDER,
    }
    return RyuokiItem(
        record_id,
        _field(row, "title") or archive_id,
        _field(row, "f13"),
        {key: value for key, value in citation.items() if value},
    )


def _first_page(
    page: dict[str, Any], *, collection: str = DEFAULT_COLLECTION
) -> RyuokiResult:
    count, rows = page.get("cnt"), page.get("list")
    if not isinstance(count, str) or not re.fullmatch(r"[0-9]{1,9}", count):
        raise RyuokiError("search_layout")
    total = int(count)
    if not isinstance(rows, list) or len(rows) != min(total, PAGE_ITEMS):
        raise RyuokiError("search_layout")
    items = tuple(_item(row, collection=collection) for row in rows)
    if len({item.record_id for item in items}) != len(items):
        raise RyuokiError("search_layout")
    return RyuokiResult(items, total, collection=collection)


class _ArchiveCookies(urllib.request.HTTPCookieProcessor):
    def https_request(self, request: urllib.request.Request) -> urllib.request.Request:
        request = super().https_request(request)
        if request.full_url == LIST_URL:
            # Cookie scope and expiry apply to the list URL at dispatch. A
            # session saved for the form alone cannot identify the query.
            header = request.get_header("Cookie", "")
            sessions = [
                field.strip().partition("=")[2]
                for field in header.split(";")
                if field.strip().startswith("PHPSESSID=")
            ]
            if len(sessions) != 1 or not sessions[0].strip('" '):
                raise RyuokiError("search_layout")
        return request


class RyuokiClient(RateLimitedSearchClient):
    """Serialize the two public form requests under one shared call budget."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = RyuokiCapReached
    _transport_error = RyuokiError
    _reentrant_lock = True
    _supports_opener = True

    def _build_opener(self) -> urllib.request.OpenerDirector:
        return build_safe_opener(
            allowed_hosts=ALLOWED_HOSTS,
            require_https=True,
            max_redirects=0,
            extra_handlers=(_ArchiveCookies(self._cookies),),
            isolated_pool=True,
        )

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = 1.0,
        max_calls: int = 30,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._cookies = http.cookiejar.CookieJar()
        super().__init__(
            transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
        )

    def _post(
        self,
        url: str,
        referer: str,
        fields: dict[str, str],
        checkpoint: Callable[[], None] | None,
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": BASE + referer,
            },
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        try:
            payload = load_json_response(raw)
        except ValueError:
            raise RyuokiError("search_layout") from None
        if not isinstance(payload, dict) or payload.get("result") != "0":
            raise RyuokiError("search_layout")
        return payload

    def search(
        self,
        term: str,
        checkpoint: Callable[[], None] | None = None,
        *,
        collection: str = DEFAULT_COLLECTION,
    ) -> RyuokiResult:
        if not isinstance(collection, str) or collection not in COLLECTIONS:
            raise RyuokiError("search_collection")
        if (
            not term
            or len(term) > MAX_CHARS
            or has_unsafe_query_chars(term)
            or any(char.isspace() or char in FORBIDDEN for char in term)
        ):
            raise RyuokiError("search_query")
        fields = {
            "shiryoShubetsu": collection,
            "shiryoText": term,
            "shiryoTextMatchPattern": "bubun",
            "shiryoTextAndOr": "or",
            "search_post": "1",
        }
        # The list request carries no search term. Another form submission
        # in this session would silently replace the intended query.
        with self._lock:
            self._session.ensure_capacity(2)
            try:
                ack = self._post(FORM_URL, "ryu-search/", fields, checkpoint)
                if ack.get("SESSION_DATA") != fields:
                    raise RyuokiError("search_layout")
                page = self._post(
                    LIST_URL,
                    "ryu-list/",
                    {
                        "selShiryoShubetsu": "",
                        "cur_page": "1",
                        "per_page": str(PAGE_ITEMS),
                        "order_by": "id",
                        "sort": "asc",
                        "sel_pic": "0",
                    },
                    checkpoint,
                )
            finally:
                self._cookies.clear()
        return _first_page(page, collection=collection)
