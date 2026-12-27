"""Search one first-page slice of waks.aks.ac.kr old books and manuscripts.

Uses the public searchAchieve.aspx route restricted to ``고서·고문서`` body
search (``sType=para``). See docs/research/waks-search-window.md for terms,
permalinks, and mixed-script/compatibility-ideograph caveats.
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
import urllib.request
from bisect import bisect_left
from dataclasses import dataclass
from html.parser import HTMLParser

from cpe._archive_page import FORBIDDEN as FORM_SYNTAX
from cpe.cancellation import Checkpoint
from cpe.html_tree import INLINE_TAGS, FieldMarkup
from cpe.http import (
    DEFAULT_USER_AGENT,
    NoRedirectHandler,
    RateLimitedSearchClient,
    has_unsafe_query_chars,
)

HOST = "waks.aks.ac.kr"
BASE = f"https://{HOST}"
SEARCH_URL = BASE + "/dir/searchAchieve.aspx"
VIEW_URL = BASE + "/dir/achieveView.aspx"
TERMS_URL = BASE + "/etc/guide.aspx"
SECTION = "고서·고문서"
PROVIDER = "한국학중앙연구원 한국학진흥사업단"
PAGE_ITEMS = 10
MAX_CHARS = 80
MAX_SNIPPET = 600
MAX_BYTES = 2 * 1024 * 1024
FORBIDDEN = FORM_SYNTAX

_SERVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.@:-]{4,160}$")
_TOTAL_RE = re.compile(
    r"총\s*([0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)\s*건의\s*검색결과가\s*있습니다\."
)
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_ZERO_NOTICE = "해당 검색 자료는 존재하지 않습니다."
_BOOK_LABELS = ("서명", "자료명", "출처전거")


class WaksError(RuntimeError):
    """The waks.aks.ac.kr query or response could not be verified."""


class WaksCapReached(RuntimeError):
    """The session reached its request cap."""


@dataclass(frozen=True)
class Item:
    service_id: str
    title: str
    project: str
    institution: str
    book: str
    author: str
    contact: str
    snippet: str
    truncated: bool
    has_hangul: bool
    exact_match: bool
    compat_only: bool
    omitted_before: bool = False

    @property
    def url(self) -> str:
        query = urllib.parse.urlencode({"secType": SECTION, "dataID": self.service_id})
        return f"{VIEW_URL}?{query}"


@dataclass(frozen=True)
class Fetched:
    items: tuple[Item, ...]
    total: int


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _has_class(attrs: list[tuple[str, str | None]], target: str) -> bool:
    for name, value in attrs:
        if name == "class" and value:
            return target in value.split()
    return False


def _attr(attrs: list[tuple[str, str | None]], target: str) -> str:
    for name, value in attrs:
        if name == target and value is not None:
            return value
    return ""


def _split_project_institution(raw: str) -> tuple[str, str]:
    text = _collapse(raw)
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    project, sep, institution = text.partition("|")
    return (project.strip(), institution.strip()) if sep else (project.strip(), "")


def _excerpt(text: str, term: str) -> tuple[str, bool, bool]:
    """One contiguous window around the hit, and which of its edges are cuts."""
    if len(text) <= MAX_SNIPPET:
        return text, False, False
    size = MAX_SNIPPET - 2  # Leaves room for an ellipsis at each cut edge.
    hit = text.find(term)
    if hit < 0:
        # NFC can change the length, so locate the hit by the shortest source
        # prefix that already contains it, not by its offset in the NFC text.
        normalized = unicodedata.normalize("NFC", term)
        end = bisect_left(
            range(len(text) + 1),
            True,
            key=lambda n: normalized in unicodedata.normalize("NFC", text[:n]),
        )
        hit = max(0, end - len(term)) if end <= len(text) else 0
    start = max(0, min(len(text) - size, hit - (size - len(term)) // 2))
    return text[start : start + size], start > 0, start + size < len(text)


class _WaksParser(HTMLParser):
    """Extract total count and server-rendered list_wrap items safely."""

    def __init__(self, term: str) -> None:
        super().__init__(convert_charrefs=True)
        self.term = term
        self.normalized_term = unicodedata.normalize("NFC", term)
        self._skip_depth = 0
        self._page_chunks: list[str] = []

        self._section_depth = 0
        self._list_ul_depth = 0
        self._in_item = False
        self._item_li_depth = 0
        self.found_list_wrap = False

        self._div_depth = 0
        self._div_kind = ""
        self._span_stack: list[str] = []
        self._markup = FieldMarkup()

        self._title_id = ""
        self._title_parts: list[str] = []
        self._rsh_parts: list[str] = []
        self._txt_id = ""
        self._txt_parts: list[str] = []
        self._ext_label_parts: list[str] = []
        self._ext_current_label = ""
        self._ext_pairs: list[tuple[str, list[str]]] = []

        self.items: list[Item] = []

    def _reset_item(self) -> None:
        self._markup.reset()
        self._title_id = ""
        self._title_parts = []
        self._rsh_parts = []
        self._txt_id = ""
        self._txt_parts = []
        self._ext_label_parts = []
        self._ext_current_label = ""
        self._ext_pairs = []

    def _finish_item(self) -> None:
        service_id = self._title_id or self._txt_id
        if (
            not service_id
            or not _SERVICE_ID_RE.fullmatch(service_id)
            or (self._txt_id and self._title_id and self._txt_id != self._title_id)
        ):
            raise WaksError("search_layout")
        title = _collapse("".join(self._title_parts))
        raw_snippet = _collapse("".join(self._txt_parts))
        project, institution = _split_project_institution("".join(self._rsh_parts))

        ext_map: dict[str, str] = {}
        for label, parts in self._ext_pairs:
            cleaned_label = _collapse(label)
            cleaned_value = _collapse("".join(parts))
            if cleaned_label and cleaned_value and cleaned_label not in ext_map:
                ext_map[cleaned_label] = cleaned_value

        book = ""
        for key in _BOOK_LABELS:
            if key in ext_map:
                book = ext_map[key]
                break
        author = ext_map.get("저자", "")
        contact = ext_map.get("자료문의", "")

        if not title or not raw_snippet:
            raise WaksError("search_layout")
        for field in (title, raw_snippet, project, institution, book, author, contact):
            if has_unsafe_query_chars(field):
                raise WaksError("search_layout")

        snippet, omitted_before, truncated = _excerpt(raw_snippet, self.term)
        # Graded on the shown window only: a claim about text outside it could
        # not be checked by the reader.
        has_hangul = bool(_HANGUL_RE.search(snippet))
        exact_match = self.term in snippet
        compat_only = (not exact_match) and (
            self.normalized_term in unicodedata.normalize("NFC", snippet)
        )

        self.items.append(
            Item(
                service_id=service_id,
                title=title,
                project=project,
                institution=institution,
                book=book,
                author=author,
                contact=contact,
                snippet=snippet,
                truncated=truncated,
                has_hangul=has_hangul,
                exact_match=exact_match,
                compat_only=compat_only,
                omitted_before=omitted_before,
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._markup.start(tag, attrs, in_field=bool(self._span_stack)):
            self._append_field("\n")
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "section":
            if self._section_depth > 0:
                self._section_depth += 1
            elif _has_class(attrs, "list_wrap"):
                self._section_depth = 1
                self.found_list_wrap = True
            return
        if self._section_depth == 0:
            return
        if tag == "ul":
            self._list_ul_depth += 1
            return
        if tag == "li":
            if self._in_item:
                self._item_li_depth += 1
            elif self._list_ul_depth == 1:
                self._in_item = True
                self._item_li_depth = 1
                self._reset_item()
            return
        if not self._in_item:
            return
        if tag == "div":
            if self._div_depth == 0:
                if _has_class(attrs, "type1_title"):
                    self._div_kind = "title"
                elif _has_class(attrs, "type1_txt"):
                    self._div_kind = "txt"
                elif _has_class(attrs, "type1_ext"):
                    self._div_kind = "ext"
                else:
                    self._div_kind = ""
                self._div_depth = 1
            else:
                self._div_depth += 1
            return
        if tag == "span":
            role = "other"
            if self._div_kind == "title":
                if _has_class(attrs, "btn_detailview"):
                    self._title_id = _attr(attrs, "data-service-id").strip()
                    role = "title_text"
                elif _has_class(attrs, "rsh_name"):
                    role = "rsh_name"
                elif self._span_stack and self._span_stack[-1] == "title_text":
                    role = "title_text"
                elif self._span_stack and self._span_stack[-1] == "rsh_name":
                    role = "rsh_name"
            elif self._div_kind == "txt":
                if _has_class(attrs, "btn_detailview"):
                    self._txt_id = _attr(attrs, "data-service-id").strip()
                    # Text between two body spans is not collected.
                    self._txt_parts.append("\n")
                    role = "txt_text"
                elif self._span_stack and self._span_stack[-1] == "txt_text":
                    role = "txt_text"
            elif self._div_kind == "ext":
                if _has_class(attrs, "ext_name"):
                    role = "ext_name"
                    self._ext_label_parts = []
                    self._ext_current_label = ""
                elif _has_class(attrs, "ext_sp"):
                    role = "ext_sp"
                    self._ext_current_label = ""
            self._span_stack.append(role)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth or not self._in_item:
            return
        if tag not in INLINE_TAGS:
            self._append_field("\n")
        if tag == "span" and self._div_kind == "ext" and _has_class(attrs, "ext_sp"):
            self._ext_current_label = ""

    def handle_endtag(self, tag: str) -> None:
        if self._markup.end(tag):
            self._append_field("\n")
        if tag in ("script", "style"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth or self._section_depth == 0:
            return
        if tag == "section":
            self._section_depth -= 1
            return
        if tag == "ul" and self._list_ul_depth > 0:
            self._list_ul_depth -= 1
            return
        if not self._in_item:
            return
        if tag == "li":
            self._item_li_depth -= 1
            if self._item_li_depth == 0:
                self._in_item = False
                self._finish_item()
                self._div_depth = 0
                self._div_kind = ""
                self._span_stack = []
            return
        if tag == "div" and self._div_depth > 0:
            self._div_depth -= 1
            if self._div_depth == 0:
                self._div_kind = ""
                self._span_stack = []
                self._markup.reset()
            return
        if tag == "span" and self._span_stack:
            role = self._span_stack.pop()
            if role == "ext_name":
                label = "".join(self._ext_label_parts)
                self._ext_label_parts = []
                self._ext_current_label = label
                if _collapse(label):
                    self._ext_pairs.append((label, []))

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._page_chunks.append(data)
        if not self._markup.hidden:
            self._append_field(data)

    def _append_field(self, data: str) -> None:
        if not self._in_item:
            return
        role = self._span_stack[-1] if self._span_stack else ""
        if self._div_kind == "title":
            if role == "title_text":
                self._title_parts.append(data)
            elif role == "rsh_name":
                self._rsh_parts.append(data)
        elif self._div_kind == "txt":
            if role == "txt_text":
                self._txt_parts.append(data)
        elif self._div_kind == "ext":
            if role == "ext_name":
                self._ext_label_parts.append(data)
            elif role == "ext_sp":
                return
            elif self._ext_current_label and self._ext_pairs:
                self._ext_pairs[-1][1].append(data)

    @property
    def page_text(self) -> str:
        return _collapse("".join(self._page_chunks))


def parse(raw: bytes, term: str) -> Fetched:
    """Validate one first-page searchAchieve.aspx response; fail closed on drift."""
    if len(raw) > MAX_BYTES:
        raise WaksError("search_layout")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WaksError("search_layout") from None
    parser = _WaksParser(term)
    parser.feed(text)
    parser.close()
    page_text = parser.page_text
    match = _TOTAL_RE.search(page_text)
    if match is None:
        raise WaksError("search_layout")
    total = int(match.group(1).replace(",", ""))
    items = tuple(parser.items)
    if total == 0:
        if items or _ZERO_NOTICE not in page_text:
            raise WaksError("search_layout")
        return Fetched((), 0)
    if not parser.found_list_wrap or len(items) != min(PAGE_ITEMS, total):
        raise WaksError("search_layout")
    if len({item.service_id for item in items}) != len(items):
        raise WaksError("search_layout")
    return Fetched(items, total)


def _validate_term(term: str) -> None:
    if (
        not term
        or len(term) > MAX_CHARS
        or has_unsafe_query_chars(term)
        or any(char.isspace() or char in FORBIDDEN for char in term)
    ):
        raise WaksError("search_query")


class WaksClient(RateLimitedSearchClient):
    """One-query HTTPS search-window client for waks.aks.ac.kr 고서·고문서."""

    _user_agent = DEFAULT_USER_AGENT
    _max_bytes = MAX_BYTES
    _cap_error = WaksCapReached
    _transport_error = WaksError
    _allowed_hosts = (HOST,)
    _require_https = True
    _redirect_handler = NoRedirectHandler

    def search(self, term: str, checkpoint: Checkpoint = None) -> Fetched:
        _validate_term(term)
        query = urllib.parse.urlencode(
            {
                "qType": "0",
                "secType": SECTION,
                "sType": "para",
                "sWord": term,
                "curPage": "1",
                "pageSize": str(PAGE_ITEMS),
            }
        )
        request = urllib.request.Request(f"{SEARCH_URL}?{query}")
        return parse(self._send(request, checkpoint), term)
