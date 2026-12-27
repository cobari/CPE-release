"""ITKC Open API client with the probe safeguards of plan 7.1.

Real calls happen only when a caller passes a real transport; tests pass a fake
transport that replays recorded or synthetic XML (AGENTS.md "Research data").
"""

from __future__ import annotations

import http.client
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from cpe.cancellation import Checkpoint, pause
from cpe.http import (
    SourceError,
    UnsafeRedirectError,
    fetch_bounded_get,
    has_unsafe_query_chars,
    has_xml_dtd_or_entity,
)

API_URL = "http://db.itkc.or.kr/openapi/search"

# Field names are the API's own identifiers and must stay as the API spells them.
FIELD_TOTAL = "totalCount"
FIELD_DATA_ID = "자료ID"
FIELD_SEARCH = "검색필드"
FIELD_ARTICLE = "기사명"
FIELD_BOOK = "서명"
FIELD_VOLUME = "권차명"
FIELD_AUTHOR = "저자"
FIELD_DCI = "DCI_s"

Transport = Callable[[str, dict[str, Any], float], bytes]


class CallCapReached(RuntimeError):
    """The run reached its call cap; no further request is sent (plan 7.1)."""


class ApiError(SourceError):
    pass


class LocalStorageError(RuntimeError):
    """Writing the probe log or a raw response failed; never retried."""


MAX_PAGES = 5
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_XML_DEPTH = 16
# A longer wait than this is not spent inside a search: the search ends with
# source_busy, and no request leaves before the time the server named.
MAX_SERVER_WAIT = 30.0


@dataclass(frozen=True)
class Safeguards:
    """Plan 7.1 defaults: 1 s between calls, 200 calls per run, 5 pages per sample."""

    min_interval: float = 1.0
    max_calls: int = 200
    max_pages: int = 5
    retries: int = 2


def urllib_transport(url: str, params: dict[str, Any], timeout: float) -> bytes:
    return fetch_bounded_get(
        url,
        params,
        timeout,
        allowed_hosts=("db.itkc.or.kr",),
        max_bytes=MAX_RESPONSE_BYTES,
        require_https=False,
        on_overflow=lambda _: ApiError(
            "ITKC response exceeds the size limit", code="source_large"
        ),
        on_value_error=lambda _: ApiError("invalid Content-Length in ITKC response"),
    )


def _server_wait(error: urllib.error.HTTPError) -> float:
    """Seconds asked for by Retry-After (a number or an HTTP date), or 0."""
    value = (error.headers.get("Retry-After") or "").strip() if error.headers else ""
    if value.isascii() and value.isdecimal():
        # Longer digit strings would overflow the clock arithmetic.
        return float(value[:9])
    try:
        until = parsedate_to_datetime(value)
    except ValueError:
        return 0.0
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return max(0.0, (until - datetime.now(UTC)).total_seconds())


def _parse_xml(content: bytes) -> ET.Element:
    """Parse XML with a strict depth limit and non-nested doc/field tags."""
    root: ET.Element | None = None
    depth = 0
    doc_depth = 0
    field_depth = 0
    for event, elem in ET.iterparse(io.BytesIO(content), events=("start", "end")):
        if event == "start":
            depth += 1
            if depth > MAX_XML_DEPTH:
                raise ET.ParseError("XML nesting exceeds limit")
            if root is None:
                root = elem
            if elem.tag == "doc":
                if doc_depth > 0:
                    raise ET.ParseError("nested doc element")
                doc_depth += 1
            elif elem.tag == "field":
                if field_depth > 0:
                    raise ET.ParseError("nested field element")
                field_depth += 1
        else:
            depth -= 1
            if elem.tag == "doc":
                doc_depth -= 1
            elif elem.tag == "field":
                field_depth -= 1
    if root is None:
        raise ET.ParseError("empty XML document")
    return root


def parse_response(content: bytes) -> tuple[int, list[dict[str, str]]]:
    if b"\x00" in content or has_xml_dtd_or_entity(content):
        raise ApiError(
            "disallowed XML declaration in ITKC response", code="source_layout"
        )
    root = _parse_xml(content)
    headers = root.findall("header")
    if len(headers) != 1:
        raise ET.ParseError("expected one result header")
    totals = [
        _field_text(field)
        for field in headers[0].findall("field")
        if field.get("name") == FIELD_TOTAL
    ]
    # An absent or ambiguous count is an unknown response, not evidence of zero.
    if len(totals) != 1 or not totals[0].isascii() or not totals[0].isdecimal():
        raise ET.ParseError("invalid totalCount")
    try:
        total = int(totals[0])
    except ValueError:
        raise ET.ParseError("invalid totalCount") from None
    doc_elements: list[ET.Element] = []
    for child in root:
        if child.tag == "doc":
            doc_elements.append(child)
        elif child.tag == "result":
            doc_elements.extend(child.findall("doc"))
    docs = [
        {f.get("name", ""): _field_text(f) for f in doc.findall("field")}
        for doc in doc_elements
    ]
    if len(docs) > total:
        raise ET.ParseError("document count exceeds totalCount")
    return total, docs


def _field_text(element: ET.Element) -> str:
    # Drops <em> markup and collapses whitespace, as the original CLI did.
    return " ".join("".join(element.itertext()).split())


def _validate_params(params: dict[str, Any]) -> None:
    """Reject control characters and lone surrogates before logging or encoding."""
    for key, value in params.items():
        if not isinstance(key, str) or has_unsafe_query_chars(key):
            raise ApiError("invalid query")
        if isinstance(value, str) and has_unsafe_query_chars(value):
            raise ApiError("invalid query")


@dataclass
class ITKCClient:
    """API client; every request passes the interval, the cap and the log.

    `log_path` is required because plan 7.1 asks for a record of every request.
    `iter_docs` is the paging used by the original search CLI and is bounded only
    by its `limit`; probe experiments use `count` and `sample`, whose page count
    never exceeds `MAX_PAGES` (5).
    """

    sec_id: str
    log_path: Path
    op_dir: str | None = None
    rows: int = 100
    timeout: float = 30.0
    safeguards: Safeguards = field(default_factory=Safeguards)
    transport: Transport = urllib_transport
    raw_dir: Path | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    calls: int = 0
    stopped: bool = False
    _last_start: float | None = None
    _resume_at: float | None = None
    _counts: dict[str, int] = field(default_factory=dict)
    _lock: Any = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        guard = self.safeguards
        if self.rows < 1:
            raise ValueError("rows must be positive")
        if not 1 <= guard.max_pages <= MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {MAX_PAGES}")
        if guard.max_calls < 1 or guard.min_interval < 0 or guard.retries < 0:
            raise ValueError("invalid safeguards")

    def params(self, keyword: str, start: int, rows: int) -> dict[str, Any]:
        if not isinstance(keyword, str) or has_unsafe_query_chars(keyword):
            raise ApiError("invalid query")
        params: dict[str, Any] = {"secId": self.sec_id, "start": start, "rows": rows}
        if self.op_dir:
            params["q"] = f"query†{keyword}$opDir†{self.op_dir}"
        else:
            params["keyword"] = keyword
        return params

    def fetch(
        self, keyword: str, start: int, rows: int
    ) -> tuple[int, list[dict[str, str]]]:
        return self.fetch_params(self.params(keyword, start, rows))

    def fetch_params(
        self, params: dict[str, Any], checkpoint: Checkpoint = None
    ) -> tuple[int, list[dict[str, str]]]:
        """One request with explicit query parameters (probe experiments).

        Goes through the same retries, interval, cap and log as `fetch`.
        """
        with self._lock:
            return self._fetch_params(dict(params), checkpoint)

    def _fetch_params(
        self, params: dict[str, Any], checkpoint: Checkpoint = None
    ) -> tuple[int, list[dict[str, str]]]:
        _validate_params(params)
        if checkpoint:
            checkpoint()
        last_error: Exception | None = None
        for attempt in range(self.safeguards.retries + 1):
            if attempt:
                with self._lock:
                    if self.stopped or self.calls >= self.safeguards.max_calls:
                        raise CallCapReached(
                            f"call cap {self.safeguards.max_calls} reached"
                        )
                pause(2.0 * attempt, self.sleep, checkpoint)
            try:
                content = self._call(params, checkpoint)
                if checkpoint:
                    checkpoint()
                total, docs = parse_response(content)
            except InterruptedError:
                raise
            except ApiError as error:
                self._log({"event": "error", "params": params, "error": str(error)})
                raise
            except (ET.ParseError, UnsafeRedirectError) as error:
                self._log({"event": "error", "params": params, "error": str(error)})
                raise ApiError(
                    f"API call failed ({params!r}): {error}",
                    code="source_layout"
                    if isinstance(error, ET.ParseError)
                    else "source_failed",
                ) from None
            except urllib.error.HTTPError as error:
                wait = _server_wait(error)
                entry: dict[str, Any] = {
                    "event": "error",
                    "params": params,
                    "error": str(error),
                }
                if wait:
                    self._resume_at = self.clock() + wait
                    entry["retry_after"] = wait
                self._log(entry)
                if wait > MAX_SERVER_WAIT:
                    raise ApiError(
                        f"ITKC asked for a wait of {wait:.0f} s", code="source_busy"
                    ) from None
                if 400 <= error.code < 500 and error.code not in (408, 429):
                    raise ApiError(f"API call failed ({params!r}): {error}") from None
                last_error = error
                continue
            except (OSError, http.client.HTTPException) as error:
                # Only transient transport failures are retried. Malformed XML
                # and local write errors raise immediately without burning calls.
                last_error = error
                self._log({"event": "error", "params": params, "error": str(error)})
                continue
            self._log(
                {
                    "event": "response",
                    "params": params,
                    "attempt": attempt,
                    "total": total,
                    "docs": len(docs),
                    "bytes": len(content),
                }
            )
            return total, docs
        busy = isinstance(last_error, urllib.error.HTTPError) and last_error.code == 429
        raise ApiError(
            f"API call failed ({params!r}): {last_error}",
            code="source_busy" if busy else "source_failed",
        )

    def count(self, keyword: str) -> int:
        """`rows=1` hit count, cached per keyword (plan 7.1 default action)."""
        with self._lock:
            if keyword not in self._counts:
                self._counts[keyword] = self.fetch(keyword, 0, 1)[0]
            return self._counts[keyword]

    def iter_docs(
        self,
        keyword: str,
        limit: int,
        *,
        on_total: Callable[[int], None] | None = None,
    ) -> Iterator[dict[str, str]]:
        """Documents up to `limit`, as the original search CLI collected them."""
        start = 0
        while start < limit:
            total, docs = self.fetch(keyword, start, min(self.rows, limit - start))
            if start == 0:
                with self._lock:
                    self._counts[keyword] = total
                if on_total is not None:
                    on_total(total)
            if not docs:
                return
            yield from docs[: limit - start]
            start += len(docs)
            if start >= total:
                return

    def sample(self, keyword: str) -> list[dict[str, str]]:
        """At most `max_pages` (<= 5) pages: the explicit sampling action."""
        docs: list[dict[str, str]] = []
        start = 0
        for _ in range(self.safeguards.max_pages):
            total, batch = self.fetch(keyword, start, self.rows)
            docs.extend(batch)
            start += len(batch)
            if not batch or len(docs) >= total:
                break
        return docs

    def _call(self, params: dict[str, Any], checkpoint: Checkpoint = None) -> bytes:
        with self._lock:
            return self._call_locked(params, checkpoint)

    def _call_locked(
        self, params: dict[str, Any], checkpoint: Checkpoint = None
    ) -> bytes:
        _validate_params(params)
        if checkpoint:
            checkpoint()
        if self.stopped or self.calls >= self.safeguards.max_calls:
            raise CallCapReached(f"call cap {self.safeguards.max_calls} reached")
        if self._resume_at is not None:
            # Kept on the client, so a new search or the retry button cannot
            # send a request that the server asked CPE to hold back.
            wait = self._resume_at - self.clock()
            if wait > MAX_SERVER_WAIT:
                raise ApiError(
                    f"ITKC asked for a wait of {wait:.0f} s", code="source_busy"
                )
            if wait > 0:
                pause(wait, self.sleep, checkpoint)
            self._resume_at = None
        if self._last_start is not None:
            wait = self.safeguards.min_interval - (self.clock() - self._last_start)
            if wait > 0:
                pause(wait, self.sleep, checkpoint)
        if checkpoint:
            checkpoint()
        self.calls += 1
        self._log({"event": "request", "call": self.calls, "params": params})
        # The start time is taken after logging, right before the request, so the
        # interval holds between request starts even when logging is slow.
        self._last_start = self.clock()
        try:
            content = self.transport(API_URL, params, self.timeout)
        finally:
            # The run stops the moment the last allowed call is made, whether it
            # succeeds or fails; a later call is refused without being sent.
            if self.calls >= self.safeguards.max_calls and not self.stopped:
                self.stopped = True
                self._log({"event": "call_cap", "calls": self.calls})
        if self.raw_dir is not None:
            # Raw responses are third-party text: kept locally under the
            # gitignored experiments/itkc/raw/, never committed.
            try:
                self.raw_dir.mkdir(parents=True, exist_ok=True)
                (self.raw_dir / f"call-{self.calls:04d}.xml").write_bytes(content)
            except OSError as error:
                raise LocalStorageError(f"cannot store raw response: {error}") from None
        return content

    def _log(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            with self.log_path.open("a", encoding="utf-8", newline="") as stream:
                stream.write(line)
        except OSError as error:
            raise LocalStorageError(f"cannot write probe log: {error}") from None
