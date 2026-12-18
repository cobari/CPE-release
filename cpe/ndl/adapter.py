"""NDL Next Digital Library (lab.ndl.go.jp) as a search source over OCR excerpts.

The Lab API's `book/search` answers a keyword with books and, per book, OCR excerpts
("highlights") around the hits, with the hit marked by escaped <em> text. Checked by
hand on 2026-10-10 (five requests): a single character finds nothing; space-separated
words are not combined with AND (they find nothing either); a two-character phrase
works; the excerpts are unpunctuated OCR with recognition errors. So a search sends one
phrase of two or more characters and the matcher decides on each excerpt. Every
excerpt is OCR text with truncated edges: it is never presented as the printed text or
as a whole sentence (docs/decisions.md "Source databases are connected one at a time").
Nothing is cached; each book keeps its NDL link.
"""

from __future__ import annotations

import html
import http.client
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.cancellation import Checkpoint
from cpe.html_tree import strip_html_tag
from cpe.http import (
    DEFAULT_USER_AGENT,
    RequestBudget,
    RequestBudgetMixin,
    has_unsafe_query_chars,
    load_json_response,
    open_url,
    read_bounded_response,
)
from cpe.local.txt import LocalText

API_URL = "https://lab.ndl.go.jp/dl/api/book/search"
PAGE_SIZE = 50
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
AGENT = DEFAULT_USER_AGENT

Transport = Callable[[str, dict[str, Any], float], bytes]


class NdlCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


class NdlError(RuntimeError):
    pass


def urllib_transport(url: str, params: dict[str, Any], timeout: float) -> bytes:
    request = urllib.request.Request(
        f"{url}?{urllib.parse.urlencode(params)}", headers={"User-Agent": AGENT}
    )
    with open_url(
        request,
        timeout=timeout,
        allowed_hosts=("lab.ndl.go.jp",),
        require_https=True,
    ) as response:
        try:
            return read_bounded_response(response, MAX_RESPONSE_BYTES)
        except OverflowError:
            raise NdlError("response exceeds 32 MB") from None
        except (http.client.HTTPException, ValueError) as error:
            raise NdlError(str(error)) from None


@dataclass
class NdlClient(RequestBudgetMixin):
    """Project safeguards, not published NDL limits: 1 s between requests, 200 a
    session, no retry loop (a failure is reported to the researcher)."""

    transport: Transport = urllib_transport
    min_interval: float = 1.0
    max_calls: int = 200
    timeout: float = 30.0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _budget: RequestBudget = field(init=False, repr=False)

    def request(
        self,
        url: str,
        params: dict[str, Any],
        transport_override: Transport | None = None,
        *,
        checkpoint: Callable[[], None] | None = None,
        wait: Callable[[float], None] | None = None,
    ) -> bytes:
        """Search and selected OCR imports share one serialized session budget."""
        with self._lock:
            return self._request(url, params, transport_override, checkpoint, wait)

    def _request(
        self,
        url: str,
        params: dict[str, Any],
        transport_override: Transport | None = None,
        checkpoint: Callable[[], None] | None = None,
        wait: Callable[[float], None] | None = None,
    ) -> bytes:
        for key, value in params.items():
            if not isinstance(key, str) or has_unsafe_query_chars(key):
                raise NdlError("invalid query")
            if isinstance(value, str) and has_unsafe_query_chars(value):
                raise NdlError("invalid query")
        self._budget.acquire_locked(
            lambda: NdlCapReached(f"request cap {self.max_calls} reached"),
            checkpoint=checkpoint,
            sleep=wait,
        )
        try:
            data = (transport_override or self.transport)(url, params, self.timeout)
        except InterruptedError:
            raise
        except (OSError, http.client.HTTPException) as error:
            raise NdlError(str(error)) from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise NdlError("response exceeds 32 MB")
        return data

    def search(
        self, phrase: str, start: int = 0, checkpoint: Checkpoint = None
    ) -> dict[str, Any]:
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise NdlError("invalid start")
        if (
            not isinstance(phrase, str)
            or not phrase.strip()
            or has_unsafe_query_chars(phrase)
        ):
            raise NdlError("invalid query")
        params = {
            "keyword": phrase,
            "fc-isClassic": "true",
            "size": PAGE_SIZE,
            "from": start,
        }
        try:
            data = load_json_response(
                self.request(API_URL, params, checkpoint=checkpoint)
            )
        except InterruptedError:
            raise
        except (OSError, ValueError) as error:
            raise NdlError(str(error)) from None
        if not isinstance(data, dict):
            raise NdlError("unexpected response")
        return data


def excerpt_text(highlight: str) -> str:
    return html.unescape(strip_html_tag(highlight, "em")).strip()


def book_link(book: dict[str, Any]) -> str:
    book_id = str(book.get("id", ""))
    return (
        f"https://dl.ndl.go.jp/pid/{book_id}"
        if book_id.isascii() and book_id.isdecimal()
        else ""
    )


def _book_id(book: dict[str, Any]) -> str:
    raw = book.get("id")
    if isinstance(raw, bool):
        raise NdlError("book id is required")
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    raise NdlError("book id is required")


def book_texts(book: dict[str, Any]) -> list[LocalText]:
    title = " ".join(
        str(part) for part in (book.get("title"), book.get("volume")) if part
    )
    edition = " ".join(
        str(part) for part in (book.get("publisher"), book.get("published")) if part
    )
    highlights = book.get("highlights")
    if highlights is None:
        return []
    if not isinstance(highlights, list) or any(
        not isinstance(item, str) for item in highlights
    ):
        raise NdlError("highlights must be a list of source strings")
    excerpts = [
        (index, text)
        for index, highlight in enumerate(highlights, start=1)
        if (text := excerpt_text(highlight))
    ]
    if not excerpts:
        return []
    book_id = _book_id(book)
    link = book_link(book)
    return [
        LocalText(
            path=Path(),
            text_id=f"ndl:{book_id}#{index}",
            reference=text,
            range="excerpt",
            boundary_start="truncated",
            boundary_end="truncated",
            punctuation="modern",
            full_stop="sentence",
            text_type="original",
            title=title or book_id,
            source=link,
            edition=edition,
            sha256="",
            bom=False,
        )
        for index, text in excerpts
    ]


@dataclass(frozen=True)
class Fetched:
    total: int
    books: int
    texts: list[LocalText]
    # When a text dates from, as the source records it: a dict with `kind` and its
    # fields, worded by the page from its catalog. Kept beside the texts, keyed by
    # text_id, so the texts stay plain LocalText values.
    eras: dict[str, dict[str, Any]] = field(default_factory=dict)


def book_era(book: dict[str, Any]) -> dict[str, Any] | None:
    """The edition's publication year and its own wording (such as 道光16)."""
    year = book.get("publishyear")
    if isinstance(year, bool) or not isinstance(year, int) or year <= 0:
        return None
    published = book.get("published")
    return {
        "kind": "published",
        "year": year,
        "text": published if isinstance(published, str) else "",
    }


def fetch(
    phrase: str, client: NdlClient, start: int = 0, checkpoint: Checkpoint = None
) -> Fetched:
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise NdlError("invalid start")
    data = (
        client.search(phrase, start, checkpoint=checkpoint)
        if checkpoint
        else client.search(phrase, start)
    )
    books = data.get("list")
    if not isinstance(books, list) or any(not isinstance(book, dict) for book in books):
        raise NdlError("books must be a list of objects")
    total = data.get("hit")
    if (
        isinstance(total, bool)
        or not isinstance(total, int)
        or total < len(books)
        or (books and start + len(books) > total)
        or len(books) > PAGE_SIZE
        or (start < total and not books)
    ):
        raise NdlError("invalid result counts")
    texts: list[LocalText] = []
    eras: dict[str, dict[str, Any]] = {}
    seen_books: set[str] = set()
    seen_ids: set[str] = set()
    for book in books:
        era = book_era(book)
        found = book_texts(book)
        if not found:
            continue
        book_key = found[0].text_id.rsplit("#", 1)[0]
        ids = {text.text_id for text in found}
        if book_key in seen_books or ids & seen_ids:
            raise NdlError("duplicate book identity")
        seen_books.add(book_key)
        seen_ids.update(ids)
        for text in found:
            texts.append(text)
            if era is not None:
                eras[text.text_id] = era
    return Fetched(total, len(books), texts, eras)
