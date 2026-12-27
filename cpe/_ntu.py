"""Bounded input and excerpts shared by NTU's two public HTTP search forms."""

from __future__ import annotations

import urllib.parse
import urllib.request
from dataclasses import dataclass

from cpe._archive_page import FORBIDDEN, MAX_BYTES, MAX_SNIPPET
from cpe.cancellation import Checkpoint
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

PROVIDER = "國立臺灣大學數位人文研究中心"
MAX_CHARS = 50
PAGE_ITEMS = 20


def valid_term(term: str) -> bool:
    return (
        isinstance(term, str)
        and 1 <= len(term) <= MAX_CHARS
        and not has_unsafe_query_chars(term)
        and term.casefold() not in {"and", "or", "not"}
        and not any(char.isspace() or char in FORBIDDEN for char in term)
    )


@dataclass(frozen=True)
class Excerpt:
    text: str = ""
    omitted_before: bool = False
    omitted_after: bool = False


def excerpt(
    text: str, term: str, *, before: bool = False, after: bool = False
) -> Excerpt:
    """Keep a single continuous window and the literal that justified it."""
    hit = text.find(term)
    if hit < 0:
        return Excerpt()
    start = max(0, min(len(text) - MAX_SNIPPET, hit - (MAX_SNIPPET - len(term)) // 2))
    end = start + MAX_SNIPPET
    return Excerpt(text[start:end], before or start > 0, after or end < len(text))


class NtuClient(RateLimitedSearchClient):
    """Submit one public keyword without redirects or session cookies."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _max_redirects = 0
    _redirect_handler = NoRedirectHandler
    _require_https = False
    _url: str

    def _post(self, term: str, fields: dict[str, str], checkpoint: Checkpoint) -> bytes:
        if not valid_term(term):
            raise self._transport_error("search_query")
        request = urllib.request.Request(
            self._url,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        raw = self._send(request, checkpoint)
        if checkpoint:
            checkpoint()
        return raw
