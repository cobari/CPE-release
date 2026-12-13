"""Bounded, iterative HTML traversal for provider search results."""

from __future__ import annotations

from collections.abc import Iterator
from html.parser import HTMLParser

_VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)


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

    def walk(self) -> Iterator[Node]:
        pending = [self]
        while pending:
            node = pending.pop()
            yield node
            pending.extend(
                part for part in reversed(node.parts) if isinstance(part, Node)
            )

    def raw_text(
        self,
        *,
        skip: tuple[str, ...] = ("script", "style"),
        line_break: str = "\n",
        image: str = "",
    ) -> str:
        pending: list[str | Node] = [self]
        output: list[str] = []
        while pending:
            part = pending.pop()
            if isinstance(part, str):
                output.append(part)
            elif part.tag == "br":
                output.append(line_break)
            elif part.tag == "img":
                output.append(image)
            elif part.tag not in skip:
                pending.extend(reversed(part.parts))
        return "".join(output)

    def text(self) -> str:
        return self.raw_text().strip()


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
