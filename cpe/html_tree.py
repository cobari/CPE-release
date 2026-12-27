"""Bounded, iterative HTML traversal for provider search results."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from html.parser import HTMLParser

_WORD_CHAR = re.compile(r"\w")
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|"
    r"content-visibility\s*:\s*hidden)\s*(?:!\s*important\s*)?(?:;|$)",
    re.IGNORECASE | re.ASCII,
)

_VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)

# Only these leave the characters around them side by side. Text on either side
# of any other element needs a space between: joined, it would let a term match
# characters that are not contiguous in the source.
INLINE_TAGS = frozenset("a b em font i mark small span strong sub sup u wbr".split())
_ANY_TAG = re.compile(r"<[^>]+>")
_TAG_NAME = re.compile(r"</?([A-Za-z][^\s/>]*)")


class Node:
    __slots__ = ("attrs", "parent", "parts", "tag")

    parent: Node | None

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.parent = None
        self.tag = tag
        self.attrs = attrs
        self.parts: list[str | Node] = []

    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def has_class(self, name: str) -> bool:
        return name in self.attrs.get("class", "").split()

    def explicitly_hidden(self) -> bool:
        """Check this element only. A collapsed results group can hold valid rows."""
        return (
            self.tag == "template"
            or "hidden" in self.attrs
            or self.attrs.get("aria-hidden", "").strip().lower() == "true"
            or _HIDDEN_STYLE.search(self.attrs.get("style", "")) is not None
        )

    def walk(self) -> Iterator[Node]:
        pending = [self]
        while pending:
            node = pending.pop()
            yield node
            pending.extend(
                part for part in reversed(node.parts) if isinstance(part, Node)
            )

    def walk_outermost(self, predicate: Callable[[Node], bool]) -> Iterator[Node]:
        pending = [self]
        while pending:
            node = pending.pop()
            if predicate(node):
                yield node
                continue
            pending.extend(
                part for part in reversed(node.parts) if isinstance(part, Node)
            )

    def raw_text(
        self,
        *,
        skip: tuple[str, ...] = ("script", "style"),
        line_break: str = "\n",
        image: str = "",
        hidden_boundary: str | None = None,
        separate: bool = False,
    ) -> str:
        """Concatenated text; ``separate`` leaves a space at breaking elements.

        Without it, text on both sides of a skipped or block element is joined.
        """
        pending: list[str | Node] = [self]
        output: list[str] = []
        while pending:
            part = pending.pop()
            if isinstance(part, str):
                output.append(part)
            elif hidden_boundary is not None and part.explicitly_hidden():
                output.append(hidden_boundary)
            elif part.tag == "br":
                output.append(line_break)
            elif part.tag == "img":
                output.append(image or (" " if separate else ""))
            elif separate and part.tag not in INLINE_TAGS:
                output.append(" ")
                if part.tag not in skip:
                    pending.append(" ")
                    pending.extend(reversed(part.parts))
            elif part.tag not in skip:
                pending.extend(reversed(part.parts))
        return "".join(output)

    def text(self) -> str:
        return self.raw_text().strip()


class FieldMarkup:
    """Tell a streaming parser where the text of a field stops being contiguous.

    Call ``start`` and ``end`` for every tag before any other handling, and put
    whitespace into the open field whenever they return true. Drop data while
    ``hidden`` is set, and ``reset`` when the field closes: a hidden element left
    open would otherwise swallow the next field.
    """

    def __init__(self) -> None:
        self._tag = ""
        self._depth = 0

    @property
    def hidden(self) -> bool:
        return self._depth > 0

    def reset(self) -> None:
        self._depth = 0

    def start(
        self, tag: str, attrs: list[tuple[str, str | None]], *, in_field: bool
    ) -> bool:
        if self._depth:
            self._depth += tag == self._tag
        # Only inside a field: a collapsed results group can hold valid rows.
        elif in_field and tag not in _VOID:
            node = Node(tag, {key: value or "" for key, value in attrs})
            if tag in ("script", "style") or node.explicitly_hidden():
                self._tag = tag
                self._depth = 1
        return self.hidden or tag not in INLINE_TAGS

    def end(self, tag: str) -> bool:
        if self._depth:
            self._depth -= tag == self._tag
        return tag not in INLINE_TAGS


class HtmlTree(HTMLParser):
    def __init__(
        self, error: type[Exception], *, max_depth: int = 127, parents: bool = False
    ) -> None:
        self.error = error
        self.max_depth = max_depth
        self.parents = parents
        super().__init__(convert_charrefs=True)
        self.root = Node("root", {})
        self.stack = [self.root]
        self.closed = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self.stack) > self.max_depth:
            raise self.error("search_layout")
        node = Node(tag, {key: value or "" for key, value in attrs})
        if self.parents:
            node.parent = self.stack[-1]
        self.stack[-1].parts.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        if tag == "body":
            self.closed = True
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].parts.append(data)


def strip_html_tags(text: str) -> str:
    """Remove ``<...>`` tags in linear time, stopping if no closing ``>`` remains."""
    if "<" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    scan = 0
    while (start := text.find("<", scan)) >= 0:
        end = text.find(">", start + 1)
        if end < 0:
            break
        if end == start + 1:
            scan = start + 1
            continue
        if start > cursor:
            parts.append(text[cursor:start])
        cursor = end + 1
        scan = cursor
    if not parts and cursor == 0:
        return text
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def separate_html_tags(text: str) -> str:
    """Remove tags like ``strip_html_tags``, but leave a space for breaking ones."""
    # Past the last ">" no tag can close. Scanning there would restart at every
    # "<" and make a crafted response quadratic.
    end = text.rfind(">") + 1

    def replacement(tag: re.Match[str]) -> str:
        name = _TAG_NAME.match(tag[0])
        return "" if name and name[1].lower() in INLINE_TAGS else " "

    return _ANY_TAG.sub(replacement, text[:end]) + text[end:]


def replace_html_tag(
    text: str,
    tag: str,
    replacement: str = "",
    *,
    allow_closing: bool = True,
    ignore_case: bool = False,
) -> tuple[str, int]:
    """Replace ``<{tag} ...>`` tags in linear time without regex backtracking."""
    if "<" not in text:
        return text, 0
    needle = tag.lower() if ignore_case else tag
    tag_len = len(needle)
    n = len(text)
    parts: list[str] = []
    cursor = 0
    scan = 0
    count = 0
    while (start := text.find("<", scan)) >= 0:
        pos = start + 1
        if allow_closing and pos < n and text[pos] == "/":
            pos += 1
        after = pos + tag_len
        if after > n:
            break
        candidate = text[pos:after]
        if (candidate.lower() if ignore_case else candidate) != needle:
            scan = start + 1
            continue
        if after < n and _WORD_CHAR.match(text, after) is not None:
            scan = start + 1
            continue
        end = text.find(">", after)
        if end < 0:
            break
        if start > cursor:
            parts.append(text[cursor:start])
        if replacement:
            parts.append(replacement)
        count += 1
        cursor = end + 1
        scan = cursor
    if count == 0:
        return text, 0
    if cursor < n:
        parts.append(text[cursor:])
    return "".join(parts), count


def strip_html_tag(
    text: str,
    tag: str,
    *,
    allow_closing: bool = True,
    ignore_case: bool = False,
) -> str:
    """Remove occurrences of ``tag`` in linear time."""
    return replace_html_tag(
        text,
        tag,
        "",
        allow_closing=allow_closing,
        ignore_case=ignore_case,
    )[0]
