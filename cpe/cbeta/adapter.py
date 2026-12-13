"""CBETA through its CBData API: keyword-in-context excerpts matched locally.

`search/all_in_one` answers a phrase with juan-level results, each with KWIC excerpts
of `around` characters on both sides of every hit, the hit wrapped in <mark>
(https://cbdata.dila.edu.tw/stable/static_pages/search_all_in_one). Checked by hand on
2026-10-10: a single character answers in about 2 s, but NEAR between two single
characters did not answer within 120 s. So a search sends one phrase (the longer
element) and the matcher decides on each excerpt. `note=0` leaves interlinear notes
out, as the window never shows them. Excerpts have truncated edges.

CBETA texts are CC BY-NC-SA 4.0 (accepted by the researcher; docs/decisions.md
"Source databases are connected one at a time"); results show the work and a link to
CBETA Online, and nothing is cached. The server's certificate lacks a Subject Key
Identifier, which Python 3.13+ rejects in strict mode; the context keeps chain and
host-name verification and relaxes only that strict check.
"""

from __future__ import annotations

import html
import http.client
import json
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.cancellation import Checkpoint, pause
from cpe.http import (
    has_unsafe_query_chars,
    open_url,
    read_bounded_response,
    relaxed_tls_context,
)
from cpe.local.txt import LocalText

API_URL = "https://cbdata.dila.edu.tw/stable/search/all_in_one"
READER_URL = "https://cbetaonline.dila.edu.tw/zh/"
PROJECT_URL = "https://github.com/cobari/CPE"
AGENT = f"classic-pattern-explorer (research tool; {PROJECT_URL})"
ROWS = 50
SORT_ORDERS: dict[str, str | None] = {
    "source": None,
    "era": "time_from+",
    "era-desc": "time_from-",
}
# Characters on each side of a hit: room for A (up to 20), the other element and B.
AROUND = 40
# A KWIC page of ROWS short excerpts is far smaller; a larger reply is refused
# instead of being read into memory whole.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MARK = re.compile(r"</?mark\b[^>]*>")

Transport = Callable[[str, dict[str, Any], float], bytes]


class CbetaCapReached(RuntimeError):
    """The session reached its request cap; nothing more is sent."""


class CbetaError(RuntimeError):
    pass


def _context() -> ssl.SSLContext:
    return relaxed_tls_context(strict_flag=getattr(ssl, "VERIFY_X509_STRICT", 0))


def urllib_transport(url: str, params: dict[str, Any], timeout: float) -> bytes:
    request = urllib.request.Request(
        f"{url}?{urllib.parse.urlencode(params)}",
        # CBData asks callers to send a Referer so it can see who uses the API.
        headers={"User-Agent": AGENT, "Referer": PROJECT_URL},
    )
    with open_url(
        request,
        timeout=timeout,
        allowed_hosts=("cbdata.dila.edu.tw",),
        require_https=True,
        context=_context(),
    ) as reply:
        try:
            return read_bounded_response(reply, MAX_RESPONSE_BYTES)
        except OverflowError:
            raise ValueError("response too large") from None


@dataclass
class CbetaClient:
    """Project safeguards, not published CBETA limits: 1 s between requests, 200 a
    session, no retry loop (a failure is reported to the researcher)."""

    transport: Transport = urllib_transport
    min_interval: float = 1.0
    max_calls: int = 200
    timeout: float = 60.0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    calls: int = 0
    _last: float | None = field(default=None, repr=False)
    _lock: Any = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        # The 1 s spacing is a project safeguard, not a tuning knob: a smaller
        # value would send requests to the provider faster than that spacing.
        self.min_interval = max(1.0, self.min_interval)

    def search(
        self,
        phrase: str,
        start: int = 0,
        checkpoint: Checkpoint = None,
        *,
        sort: str = "source",
    ) -> dict[str, Any]:
        with self._lock:
            return self._search(phrase, start, checkpoint, sort=sort)

    def _search(
        self,
        phrase: str,
        start: int,
        checkpoint: Checkpoint = None,
        *,
        sort: str = "source",
    ) -> dict[str, Any]:
        if sort not in SORT_ORDERS:
            raise CbetaError("invalid sort")
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise CbetaError("invalid start")
        if (
            not isinstance(phrase, str)
            or not phrase.strip()
            or has_unsafe_query_chars(phrase)
        ):
            raise CbetaError("invalid query")
        if checkpoint:
            checkpoint()
        if self.calls >= self.max_calls:
            raise CbetaCapReached(f"request cap {self.max_calls} reached")
        if self._last is not None:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                pause(wait, self.sleep, checkpoint)
        if checkpoint:
            checkpoint()
        self._last = self.clock()
        self.calls += 1
        params: dict[str, Any] = {
            "q": phrase,
            "rows": ROWS,
            "start": start,
            "around": AROUND,
            "note": 0,
        }
        order = SORT_ORDERS[sort]
        if order is not None:
            params["order"] = order
        try:
            raw = self.transport(API_URL, params, self.timeout)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
            data = json.loads(raw)
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            OverflowError,
        ) as error:
            raise CbetaError(str(error)) from None
        if checkpoint:
            checkpoint()
        if not isinstance(data, dict):
            raise CbetaError("unexpected response")
        return data


def excerpt_text(kwic: str) -> str:
    return html.unescape(_MARK.sub("", kwic)).strip()


def reader_link(result: dict[str, Any]) -> str:
    work, juan = str(result.get("work", "")), result.get("juan")
    if (
        not re.fullmatch(r"[A-Z]{1,2}[0-9]+[a-zA-Z]?", work)
        or isinstance(juan, bool)
        or not isinstance(juan, int)
    ):
        return ""
    return f"{READER_URL}{work}_{juan:03d}"


def _result_key(result: dict[str, Any], valid_juan: bool) -> tuple[str, str]:
    if "file" in result:
        raw = result.get("file")
        if not isinstance(raw, str) or not raw.strip():
            raise CbetaError("result file is required")
        file_id = raw.strip()
        return file_id, file_id
    work = result.get("work")
    if isinstance(work, str) and work.strip() and valid_juan:
        return work.strip(), ""
    raise CbetaError("result identifier is required")


def result_texts(result: dict[str, Any]) -> list[LocalText]:
    title = " ".join(
        str(part) for part in (result.get("title"), result.get("byline")) if part
    )
    juan = result.get("juan")
    valid_juan = isinstance(juan, int) and not isinstance(juan, bool)
    if valid_juan:
        title = f"{title} {juan}" if title else str(juan)
    container = result.get("kwics")
    if container is None:
        return []
    if not isinstance(container, dict):
        raise CbetaError("kwics must be an object")
    kwics = container.get("results")
    if kwics is None:
        return []
    if not isinstance(kwics, list):
        raise CbetaError("kwic results must be a list")
    excerpts: list[tuple[int, str, Any]] = []
    for index, item in enumerate(kwics, start=1):
        if not isinstance(item, dict) or not isinstance(item.get("kwic", ""), str):
            raise CbetaError("kwic must contain source text")
        text = excerpt_text(item.get("kwic", ""))
        if text:
            excerpts.append((index, text, item.get("lb", "")))
    if not excerpts:
        return []
    key_id, file_id = _result_key(result, valid_juan)
    juan_id = str(juan) if valid_juan else ""
    link = reader_link(result)
    work = str(result.get("work", ""))
    return [
        LocalText(
            path=Path(),
            text_id=f"cbeta:{key_id}:{juan_id}#{index}",
            reference=text,
            range="excerpt",
            boundary_start="truncated",
            boundary_end="truncated",
            punctuation="modern",
            full_stop="sentence",
            text_type="original",
            title=title or work or key_id,
            source=link,
            edition=f"CBETA {file_id} {lb}".strip(),
            sha256="",
            bom=False,
        )
        for index, text, lb in excerpts
    ]


@dataclass(frozen=True)
class Fetched:
    total: int
    juans: int
    texts: list[LocalText]
    # When a text dates from, as the source records it: a dict with `kind` and its
    # fields, worded by the page from its catalog. Kept beside the texts, keyed by
    # text_id, so the texts stay plain LocalText values.
    eras: dict[str, dict[str, Any]] = field(default_factory=dict)


def result_era(result: dict[str, Any]) -> dict[str, Any] | None:
    """The dynasty and the years CBETA records for the work's creator."""
    dynasty = result.get("time_dynasty")
    dynasty_str = dynasty if isinstance(dynasty, str) else ""
    start, end = result.get("time_from"), result.get("time_to")
    start = start if isinstance(start, int) and not isinstance(start, bool) else None
    end = end if isinstance(end, int) and not isinstance(end, bool) else None
    if not dynasty_str and start is None and end is None:
        return None
    return {
        "kind": "dynasty",
        "dynasty": dynasty_str,
        "from": start,
        "to": end,
        "year": start,
    }


def fetch(
    phrase: str,
    client: CbetaClient,
    start: int = 0,
    checkpoint: Checkpoint = None,
    *,
    sort: str = "source",
) -> Fetched:
    if sort not in SORT_ORDERS:
        raise CbetaError("invalid sort")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise CbetaError("invalid start")
    if sort == "source":
        data = (
            client.search(phrase, start, checkpoint=checkpoint)
            if checkpoint
            else client.search(phrase, start)
        )
    elif checkpoint:
        data = client.search(phrase, start, checkpoint=checkpoint, sort=sort)
    else:
        data = client.search(phrase, start, sort=sort)
    results = data.get("results")
    if not isinstance(results, list) or any(
        not isinstance(item, dict) for item in results
    ):
        raise CbetaError("results must be a list of objects")
    total = data.get("num_found")
    if (
        isinstance(total, bool)
        or not isinstance(total, int)
        or total < len(results)
        or (results and start + len(results) > total)
        or len(results) > ROWS
        or (start < total and not results)
    ):
        raise CbetaError("invalid result counts")
    texts: list[LocalText] = []
    eras: dict[str, dict[str, Any]] = {}
    seen_results: set[str] = set()
    seen_ids: set[str] = set()
    for item in results:
        era = result_era(item)
        found = result_texts(item)
        if not found:
            continue
        result_key = found[0].text_id.rsplit("#", 1)[0]
        ids = {text.text_id for text in found}
        if result_key in seen_results or ids & seen_ids:
            raise CbetaError("duplicate result identity")
        seen_results.add(result_key)
        seen_ids.update(ids)
        for text in found:
            texts.append(text)
            if era is not None:
                eras[text.text_id] = era
    return Fetched(total, len(results), texts, eras)
