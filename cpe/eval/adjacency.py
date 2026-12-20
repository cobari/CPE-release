"""Classify G1 usages from their source spans and normalized fixed literals."""

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence


def adjacent_usage(
    text: str,
    source_at: Callable[[int], int] | None,
    fixed: Sequence[Sequence[int]],
    literals: Sequence[Sequence[str]],
    slots: Sequence[bool],
) -> bool:
    """Whether the offsets force contact across a required slot (spec 5.4, CE42).

    One source character may supply part or all of several literals. Map each
    literal back by its first and last normalized characters (spec 1.6). If
    ordered occurrences also fit without contact, source offsets alone cannot
    justify excluding the usage from ordinary recall.
    """
    if len(fixed) != len(literals) or not any(slots):
        return False
    positions = range(len(text))
    source = source_at or positions.__getitem__
    ordered = sorted(fixed, key=lambda span: (span[0], span[1]))

    def fits(separate: bool) -> bool:
        # This tests contact alone, independently of any matcher result. An
        # earlier end leaves every later start available, so one end suffices
        # even when an expansion repeats a literal many times.
        end = 0
        for index, ((left, right), choices) in enumerate(
            zip(ordered, literals, strict=True)
        ):
            if separate and index and slots[index - 1]:
                end += 1
            first = bisect_left(positions, left, lo=end, key=source)
            stop = bisect_right(positions, left, lo=first, key=source)
            earliest = len(text) + 1
            for start in range(first, stop):
                if start >= earliest:
                    break
                for literal in choices:
                    after = start + len(literal)
                    if (
                        after < earliest
                        and source(after - 1) + 1 == right
                        and text.startswith(literal, start)
                    ):
                        earliest = after
            if earliest > len(text):
                return False
            end = earliest
        return True

    return not fits(separate=True) and fits(separate=False)
