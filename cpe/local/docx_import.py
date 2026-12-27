"""Word documents (.docx) of original text with hanto, converted into the text folder.

The researcher types books into Word as original text with hanto (懸吐), followed by
Korean translation and commentary paragraphs. The conversion rules are the
researcher's decisions recorded in docs/decisions.md "Word documents are converted
to original text"; this module keeps them:

- Only paragraphs whose script is original text are kept; translation, reading and
  note paragraphs are left out and counted in the report. A paragraph that runs
  from original text into its translation keeps its original part.
- A dictionary-style entry (a headword, a colon, and a definition citing the
  headword in quotation marks) is reference material, not original text: it is
  kept apart in the report with the passages of the book that it quotes.
- An unknown private-use glyph stays as typed and is reported as a variant-table
  candidate (spec 2.7); its standard character is the researcher's to decide.
- Bracketed content is a reading or a collation note, not the original: it is
  removed with its brackets.
- A hanto run marks a pause in reading: it becomes `、`, which this text declares as
  a clause delimiter (spec 3.7 `pause`). The end of a paragraph ends a sentence.

The Word file itself is never changed.
"""

from __future__ import annotations

import bisect
import difflib
import hashlib
import json
import re
import tempfile
import zipfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpe.cancellation import Checkpoint
from cpe.local.releases import (
    _READ_CHUNK,
    MAX_MEMBER_BYTES,
    MAX_STANDALONE_BYTES,
    ZIP_READ_ERRORS,
    ReleaseError,
    _check_duplicate_members,
    parse,
    read_zip_member,
    save_bundles,
)

PREFIX = "word:"
FOLDER = "word"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_DOCUMENT = "word/document.xml"
# A Word file packs the document with images; only the document member is read,
# so the file itself may be larger than one release member.
MAX_DOCX_BYTES = 8 * MAX_STANDALONE_BYTES
_SNAPSHOT_MEMORY = 8 * 1024 * 1024

# Hanyang private-use old Hangul (the code points Hangul word processors and the
# Hanyang fonts use for archaic syllables and jamo). Any other private-use code
# point is an unknown glyph: it stays in the text as typed and the report lists it
# as a variant-table candidate; no standard character is guessed for it.

# Bracket pairs stripped together with their content in left-to-right order.
# Crossing brackets discard unmatched openers enclosed inside a closed span.
# Braces are different: in these files they mark original characters, so only
# the marks are removed.
_BRACKET_OPEN = {"[": "]", "(": ")", "（": "）", "【": "】", "〔": "〕"}
_BRACKET_CLOSE = {close: open_ for open_, close in _BRACKET_OPEN.items()}
_STRAY_BRACKETS = re.compile(r"[\[\]()（）【】〔〕]")
_BRACES = re.compile(r"[{}]")
_HAN_CHARS = r"\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af\U0002f800-\U0002fa1f"
# Leading numbering such as "1.", "20-1." or "3 " is the typist's, never text.
_NUMBERING = re.compile(r"^\s*\d+(?:\s*[-.~]\s*\d+)*\s*\.?\s*")
# A commentary label such as "公;" or "左附;" (公羊傳, 左傳 appendix) before a space.
_LABEL = re.compile(rf"^\s*[{_HAN_CHARS}]{{1,2}};\s+")

# No pause mark is added next to punctuation that already marks the place, after
# an opening mark, or before a closing mark.
_NO_PAUSE_AFTER = frozenset("。、，；：？！.,;:?!｡·‧「『“‘《〈")
_NO_PAUSE_BEFORE = frozenset("。、，；：？！.,;:?!｡·‧」』”’》〉")
_SENTENCE_END = frozenset("。！？")
_HALFWIDTH_SENTENCE_END = frozenset(".?!｡")
_HALFWIDTH = frozenset(".,;:?!｡")
_CLOSING = "」』”’》〉"

# Original text keeps hanto attached to Han words, so a word that starts with
# Hangul is rare there; translations start most words with Hangul. A translation
# written with many Han words still uses modern past-tense syllables or Arabic
# numerals, which hanto never contains (measured in docs/decisions.md "Word
# documents are converted to original text"). A share of Hangul letters is no
# test: long hanto such as 이라더시다 outweigh the Han characters of a short line.
_MAX_HANGUL_WORDS = 0.2
_MODERN = re.compile(r"[였었았했]|[0-9]")
_MIN_HAN = 2
# The translation part of a paragraph that runs on from its original text has at
# most one Han character outside brackets and reads as Korean prose.
_MIN_TAIL_HANGUL = 6
_MIN_HEAD_HAN = 12
# A translation sentence typed before the original in one paragraph: the
# original starts with a Han character after the sentence's closing mark and an
# optional short label such as 【本義】. The minimums keep a sentence that ends
# on a short Han phrase, such as a title with a particle, out (measured in
# docs/decisions.md "Word documents are converted to original text").
_SENTENCE_CLOSE = frozenset(".。?？!！”」』】")
_LEAD_LABEL = re.compile(r"【[^】]{1,6}】\s*")
_MIN_LEAD_HAN = 5
_MIN_LEAD_HANGUL = 6
# A short note typed after an original paragraph, set off by a wide gap.
_NOTE_GAP = re.compile(r"\s{3,}")
_MAX_NOTE_WORDS = 12
# Character glosses typed after an original paragraph follow:
# `\s+ <HAN> \s+ <HANGUL>+ (?:\s+ <HANGUL>+)* \s+ <HANGUL> \s*$`.
# `_gloss_tail_start` scans these from the right end in linear time.

# A headword of up to eight Han characters before a colon, then a definition
# that cites the headword in quotation marks: the shape of a dictionary entry.
_ENTRY = re.compile(rf"^\s*([{_HAN_CHARS}]{{1,8}})\s*[:：]")
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ("‘", "’"))
_QUOTED = re.compile(r"「([^「」]*)」|『([^『』]*)』|“([^“”]*)”")
# A quotation is looked up in the book only when it is long enough to place.
_MIN_QUOTE_HAN = 6
_GRAM = 3


def _old_hangul_pua(code: int) -> bool:
    return 0xE0BC <= code <= 0xEFFF or 0xF100 <= code <= 0xF66E


def is_han(char: str) -> bool:
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x323AF
    )


def is_hangul(char: str) -> bool:
    code = ord(char)
    return (
        0xAC00 <= code <= 0xD7A3
        or 0x1100 <= code <= 0x11FF
        or 0x3130 <= code <= 0x318F
        or 0xA960 <= code <= 0xA97F
        or 0xD7B0 <= code <= 0xD7FF
        or _old_hangul_pua(code)
    )


def _unknown_private_use(char: str) -> bool:
    code = ord(char)
    return (
        (0xE000 <= code <= 0xF8FF and not _old_hangul_pua(code))
        or 0xF0000 <= code <= 0xFFFFD
        or 0x100000 <= code <= 0x10FFFD
    )


@dataclass
class Book:
    """One converted Word document: kept paragraphs and what was left out."""

    title: str
    file_name: str
    sha256: str
    paragraphs: list[str] = field(default_factory=list)
    halfwidth: bool = False
    counts: Counter[str] = field(default_factory=Counter)
    left_out: list[dict[str, Any]] = field(default_factory=list)
    sources: list[int] = field(default_factory=list)
    glyphs: list[dict[str, Any]] = field(default_factory=list)
    splits: list[dict[str, Any]] = field(default_factory=list)
    glosses: list[dict[str, Any]] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    references: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.paragraphs)


def _paragraph_text(paragraph: Any, counts: Counter[str]) -> str:
    """Visible text of one body paragraph; tabs and breaks are spaces.

    Text boxes, footnotes and drawings are not body text: they are counted and
    left out, so a text box inside a paragraph never duplicates its text. A
    phonetic guide (ruby) annotates its base text: read as body text, its Hangul
    would pass for hanto and add a pause that the document does not have.
    """
    parts: list[str] = []

    def walk(element: Any) -> None:
        for child in element:
            tag = child.tag
            if tag == _W + "t":
                parts.append(child.text or "")
            elif tag in (_W + "tab", _W + "br", _W + "cr"):
                parts.append(" ")
            elif tag == _W + "txbxContent":
                counts["text_boxes"] += 1
            elif tag in (_W + "drawing", _W + "pict"):
                counts["images"] += 1
            elif tag in (_W + "footnoteReference", _W + "endnoteReference"):
                counts["note_references"] += 1
            elif tag == _W + "sym":
                counts["symbols"] += 1
            elif tag == _W + "rt":
                counts["phonetic_guides"] += 1
            elif tag == _MC + "AlternateContent":
                # Every branch holds the same content for a different reader.
                walk(child[:1])
            elif tag == _W + "p":
                continue
            else:
                walk(child)

    walk(paragraph)
    return "".join(parts)


def _body_paragraphs(root: Any) -> Iterable[Any]:
    """Body paragraphs in document order, table cells included."""
    body = root.find(_W + "body")
    if body is None:
        raise ReleaseError("word_unreadable")
    stack = list(reversed(list(body)))
    while stack:
        element = stack.pop()
        if element.tag == _W + "p":
            yield element
        elif element.tag in (
            _W + "tbl",
            _W + "tr",
            _W + "tc",
            _W + "sdt",
            _W + "sdtContent",
        ):
            stack.extend(reversed(list(element)))


def _script_counts(text: str) -> tuple[int, int, int]:
    """Count Han characters, script words and words starting with Hangul."""
    han = words = hangul_words = 0
    for word in text.split():
        has_script = False
        for char in word:
            if is_han(char):
                han += 1
                if not has_script:
                    words += 1
                    has_script = True
            elif not has_script and is_hangul(char):
                words += 1
                hangul_words += 1
                has_script = True
    return han, words, hangul_words


def _original_reason(
    han: int, words: int, hangul_words: int, modern: bool
) -> str | None:
    if han < _MIN_HAN:
        return "no_original"
    if hangul_words > _MAX_HANGUL_WORDS * words or modern:
        return "translation_or_note"
    return None


def is_original(text: str) -> str | None:
    """None when the paragraph is original text, otherwise why it is left out."""
    cleaned = _NUMBERING.sub("", _remove_brackets(text)[0], count=1)
    return _original_reason(
        *_script_counts(cleaned), _MODERN.search(cleaned) is not None
    )


def _is_gloss_han(char: str) -> bool:
    code = ord(char)
    return (
        0x3400 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x323AF
    )


def _is_hangul_syllable(char: str) -> bool:
    return "\uac00" <= char <= "\ud7a3"


def _gloss_tail_start(text: str) -> int | None:
    """Start index of trailing character glosses, scanned right-to-left in O(N)."""
    pos = len(text)
    while pos > 0 and text[pos - 1].isspace():
        pos -= 1
    if pos == 0:
        return None
    matched: int | None = None
    cur = pos
    while cur > 0:
        if not _is_hangul_syllable(text[cur - 1]):
            break
        r_start = cur - 1
        if r_start == 0 or not text[r_start - 1].isspace():
            break
        j = r_start - 1
        while j > 0 and text[j - 1].isspace():
            j -= 1
        if j == 0:
            break
        words = 0
        while j > 0:
            w_end = j
            while j > 0 and _is_hangul_syllable(text[j - 1]):
                j -= 1
            if j == w_end:
                break
            if j == 0 or not text[j - 1].isspace():
                j = w_end
                break
            words += 1
            while j > 0 and text[j - 1].isspace():
                j -= 1
            if j >= 2 and _is_gloss_han(text[j - 1]) and text[j - 2].isspace():
                break
            if j == 0:
                break
        if words == 0:
            break
        if j < 2 or not _is_gloss_han(text[j - 1]) or not text[j - 2].isspace():
            break
        ws_start = j - 1
        while ws_start > 0 and text[ws_start - 1].isspace():
            ws_start -= 1
        matched = ws_start
        cur = ws_start
    return matched


def split_glosses(text: str) -> tuple[str, str] | None:
    """The original part and the character glosses typed after it, if any."""
    start = _gloss_tail_start(text)
    if start is None or is_original(text[:start]) is not None:
        return None
    return text[:start], text[start:].strip()


def split_run_on(text: str) -> tuple[str, str] | None:
    """The original and translation parts of a paragraph typed as one, if it is.

    The cut follows the last Han character outside brackets, so the hanto
    attached to it opens the translation part; hanto is dropped from the
    original anyway, and no reading of the Korean is needed to place the cut.
    """
    depth = 0
    last = -1
    opening, closing = "[(（【〔", "])）】〕"
    for position, char in enumerate(text):
        if char in opening:
            depth += 1
        elif char in closing:
            depth = max(0, depth - 1)
        elif depth == 0 and is_han(char):
            last = position
    if last < 0:
        return None
    head, tail = text[: last + 1], text[last + 1 :]
    if is_original(head) is not None:
        return None
    # A translation written with Han words also ends its Han part somewhere;
    # there the Han words carry Korean particles, so Hangul letters are many,
    # and a cut inside a quotation is not the end of an original passage.
    bare = _remove_brackets(head)[0]
    han = sum(is_han(char) for char in bare)
    if han < _MIN_HEAD_HAN or sum(is_hangul(char) for char in bare) > 0.4 * han:
        return None
    # A translation of the original part is at least as long as its Han text; a
    # mixed-script sentence only continues for a few words after its last Han.
    if sum(is_hangul(char) for char in tail) < han:
        return None
    if any(bare.count(left) > bare.count(right) for left, right in _QUOTE_PAIRS):
        return None
    if sum(is_han(char) for char in _remove_brackets(tail)[0]) > 1:
        return None
    if sum(is_hangul(char) for char in tail) < _MIN_TAIL_HANGUL or not any(
        char.isspace() for char in tail.strip()
    ):
        return None
    return head, tail.strip()


def _strip_brackets(
    text: str,
) -> tuple[str, int, list[int] | None, list[tuple[int, int]]]:
    """Strip matched bracket pairs in a single O(N) stack pass."""
    if _STRAY_BRACKETS.search(text) is None:
        return text, 0, None, []
    kept: list[tuple[int, str]] = []
    openers: dict[str, list[tuple[int, int]]] = {ch: [] for ch in _BRACKET_OPEN}
    top_spans: list[tuple[int, int]] = []
    removed = 0
    for idx, ch in enumerate(text):
        if ch in _BRACKET_OPEN:
            openers[ch].append((len(kept), idx))
            kept.append((idx, ch))
        elif ch in _BRACKET_CLOSE:
            stack = openers[_BRACKET_CLOSE[ch]]
            if stack:
                kidx, oidx = stack.pop()
                for _ in range(len(kept) - kidx):
                    _, popped_ch = kept.pop()
                    if popped_ch in _BRACKET_OPEN:
                        inner_stack = openers[popped_ch]
                        if inner_stack and inner_stack[-1][0] >= kidx:
                            inner_stack.pop()
                while top_spans and top_spans[-1][0] >= oidx:
                    top_spans.pop()
                top_spans.append((oidx, idx + 1))
                removed += 1
            else:
                kept.append((idx, ch))
        else:
            kept.append((idx, ch))
    if not removed:
        return text, 0, None, []
    return "".join(ch for _, ch in kept), removed, [i for i, _ in kept], top_spans


def _strip_brackets_with_positions(
    text: str,
) -> tuple[str, list[int] | None, list[tuple[int, int]]]:
    """Strip matched brackets like `_remove_brackets`, recording original indices.

    Returns `(cleaned, orig_positions, top_spans)` where `orig_positions[j]` is
    the index in `text` of `cleaned[j]` (`None` when nothing was removed), and
    `top_spans` are sorted non-overlapping original `[start, end)` spans of
    removed bracket pairs (touching pairs stay separate).
    """
    cleaned, _, orig_positions, top_spans = _strip_brackets(text)
    return cleaned, orig_positions, top_spans


def _inside_removed(spans: list[tuple[int, int]], index: int) -> bool:
    pos = bisect.bisect_left(spans, (index, 0))
    return pos > 0 and spans[pos - 1][0] < index < spans[pos - 1][1]


def split_reversed(text: str) -> tuple[str, str] | None:
    """The translation and original parts of a paragraph typed translation first."""
    if _STRAY_BRACKETS.search(text) is None:
        return _split_unbracketed_reversed(text)
    return _split_bracketed_reversed(text)


def _split_bracketed_reversed(text: str) -> tuple[str, str] | None:
    cleaned, orig_positions, top_spans = _strip_brackets_with_positions(text)
    m = len(cleaned)
    numbering = _NUMBERING.match(cleaned)
    num_end = numbering.end() if numbering else 0
    first_modern = m
    last_modern = -1
    for modern in _MODERN.finditer(cleaned, num_end):
        idx = modern.start()
        if first_modern == m:
            first_modern = idx
        last_modern = idx

    pref_han = [0] * (m + 1)
    pref_words = [0] * (m + 1)
    pref_hangul_words = [0] * (m + 1)
    han = words = hangul_words = 0
    has_script = False
    for j, char in enumerate(cleaned):
        if char.isspace():
            has_script = False
        elif is_han(char):
            han += 1
            if not has_script:
                words += 1
                has_script = True
        elif is_hangul(char):
            if not has_script:
                words += 1
                hangul_words += 1
                has_script = True
        pref_han[j + 1] = han
        pref_words[j + 1] = words
        pref_hangul_words[j + 1] = hangul_words

    suff_words = [0] * (m + 1)
    suff_hangul_words = [0] * (m + 1)
    words_after = hangul_words_after = 0
    # 0 = no script in current token, 1 = leftmost script is Han, 2 = Hangul.
    first_script = 0
    for j in range(m - 1, -1, -1):
        char = cleaned[j]
        if char.isspace():
            if first_script == 1:
                words_after += 1
            elif first_script == 2:
                words_after += 1
                hangul_words_after += 1
            first_script = 0
        elif is_han(char):
            first_script = 1
        elif is_hangul(char):
            first_script = 2
        suff_words[j] = words_after + (1 if first_script else 0)
        suff_hangul_words[j] = hangul_words_after + (1 if first_script == 2 else 0)

    n = len(text)
    total_clean_han = pref_han[m]
    raw_hangul = 0
    clean_cursor = 0
    for position, char in enumerate(text):
        if is_hangul(char):
            raw_hangul += 1
        if char not in _SENTENCE_CLOSE or raw_hangul < _MIN_LEAD_HANGUL:
            continue
        cut_end = position + 1
        tail_start = cut_end
        while tail_start < n and text[tail_start].isspace():
            tail_start += 1
        if tail_start < n and text[tail_start] == "【":
            label = _LEAD_LABEL.match(text, tail_start)
            if label:
                tail_start = label.end()
        if tail_start >= n or not is_han(text[tail_start]):
            continue
        # A cut strictly inside a removed bracket pair can leave unmatched
        # brackets on either side, changing what `_remove_brackets` strips.
        if top_spans and (
            _inside_removed(top_spans, cut_end)
            or _inside_removed(top_spans, tail_start)
        ):
            head = text[:cut_end]
            tail = text[tail_start:]
            if (
                is_original(tail) is None
                and sum(is_han(c) for c in _remove_brackets(tail)[0]) >= _MIN_LEAD_HAN
                and is_original(head) is not None
            ):
                return head.strip(), tail
            continue
        if orig_positions is None:
            h = cut_end
            t = tail_start
        else:
            clean_cursor = bisect.bisect_left(orig_positions, cut_end, clean_cursor)
            h = clean_cursor
            t = bisect.bisect_left(orig_positions, tail_start, h)
        tail_han = total_clean_han - pref_han[t]
        if (
            tail_han >= _MIN_LEAD_HAN
            and last_modern < t
            and _original_reason(tail_han, suff_words[t], suff_hangul_words[t], False)
            is None
            and _original_reason(
                pref_han[h],
                pref_words[h],
                pref_hangul_words[h],
                first_modern < h,
            )
            is not None
        ):
            return text[:cut_end].strip(), text[tail_start:]
    return None


def _split_unbracketed_reversed(text: str) -> tuple[str, str] | None:
    total_han, total_words, total_hangul_words = _script_counts(text)
    numbering = _NUMBERING.match(text)
    first_modern = len(text)
    last_modern = -1
    for modern in _MODERN.finditer(text, numbering.end() if numbering else 0):
        first_modern = min(first_modern, modern.start())
        last_modern = modern.start()

    han = hangul = words = hangul_words = 0
    has_script = False
    for position, char in enumerate(text):
        if char.isspace():
            has_script = False
        elif is_han(char):
            han += 1
            if not has_script:
                words += 1
                has_script = True
        elif is_hangul(char):
            hangul += 1
            if not has_script:
                words += 1
                hangul_words += 1
                has_script = True
        elif (
            char in _SENTENCE_CLOSE
            and hangul >= _MIN_LEAD_HANGUL
            and total_han - han >= _MIN_LEAD_HAN
            and last_modern <= position
        ):
            start = position + 1
            while start < len(text) and text[start].isspace():
                start += 1
            if start == len(text) or not is_han(text[start]):
                continue
            # A cut without whitespace can give the same word to both sides.
            # The tail's first script character is Han even if the head's was Hangul.
            shared = start == position + 1 and has_script
            if (
                _original_reason(
                    total_han - han,
                    total_words - words + shared,
                    total_hangul_words - hangul_words,
                    False,
                )
                is None
                and _original_reason(han, words, hangul_words, first_modern <= position)
                is not None
            ):
                return text[: position + 1].strip(), text[start:]
    return None


def split_note(text: str) -> tuple[str, str] | None:
    """The original part and a short Korean note typed after a wide gap, if any."""
    gaps = list(_NOTE_GAP.finditer(text))
    if not gaps:
        return None
    head, tail = text[: gaps[-1].start()], text[gaps[-1].end() :].strip()
    if (
        is_original(head) is not None
        or sum(is_han(c) for c in _remove_brackets(head)[0]) < _MIN_HEAD_HAN
        or sum(is_han(c) for c in _remove_brackets(tail)[0]) > 1
        or not any(is_hangul(c) for c in tail)
        or len(tail.split()) > _MAX_NOTE_WORDS
    ):
        return None
    return head, tail


def reference_headword(text: str) -> str | None:
    """The headword when the paragraph is a dictionary-style entry."""
    match = _ENTRY.match(text)
    if match is None:
        return None
    headword = match.group(1)
    rest = text[match.end() :]
    if any(f"{left}{headword}{right}" in rest for left, right in _QUOTE_PAIRS):
        return headword
    return None


def _quotations(text: str, headword: str) -> list[str]:
    found = []
    for match in _QUOTED.finditer(text):
        quote = next(group for group in match.groups() if group is not None)
        han = sum(is_han(char) for char in quote)
        if quote != headword and han >= _MIN_QUOTE_HAN:
            found.append(quote)
    return found


def _locate(
    quote: str, stream: str, owners: list[int], grams: dict[str, list[int]]
) -> dict[str, Any] | None:
    """The book passage a quotation comes from, with the characters that differ.

    Han characters only are compared, so punctuation and hanto never decide the
    place; a passage is accepted when at least half of the quotation's
    three-character groups agree on one start.
    """
    han = "".join(char for char in quote if is_han(char))
    votes: Counter[int] = Counter()
    for offset in range(len(han) - _GRAM + 1):
        for position in grams.get(han[offset : offset + _GRAM], ()):
            votes[position - offset] += 1
    if not votes:
        return None
    start, count = votes.most_common(1)[0]
    if count < max(2, (len(han) - _GRAM + 1) / 2):
        return None
    start = max(0, start)
    passage = stream[start : start + len(han)]
    matcher = difflib.SequenceMatcher(None, han, passage, autojunk=False)
    differences = [
        {"quotation": han[i1:i2], "book": passage[j1:j2]}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    ]
    return {
        "quotation": quote,
        "book": passage,
        "paragraph": owners[start],
        "differences": differences,
    }


def _locate_references(book: Book) -> None:
    if not book.references:
        return
    chars: list[str] = []
    owners: list[int] = []
    for text, source in zip(book.paragraphs, book.sources, strict=True):
        for char in text:
            if is_han(char):
                chars.append(char)
                owners.append(source)
    stream = "".join(chars)
    grams: dict[str, list[int]] = {}
    for position in range(len(stream) - _GRAM + 1):
        grams.setdefault(stream[position : position + _GRAM], []).append(position)
    for entry in book.references:
        entry["located"] = [
            found
            for quote in _quotations(entry["text"], entry["headword"])
            if (found := _locate(quote, stream, owners, grams)) is not None
        ]


def _remove_brackets(text: str) -> tuple[str, int]:
    cleaned, removed, _, _ = _strip_brackets(text)
    return cleaned, removed


def _clean(text: str, counts: Counter[str]) -> str:
    """Original text of a kept paragraph, without hanto, brackets or spaces.

    A hanto run or a verse-line slash becomes `、` unless punctuation already
    marks that place; a run at the start or end of the paragraph adds nothing.
    """
    # Brackets go first: a heading such as "[隱公元年 傳]" may precede the
    # numbering or the label.
    text, removed = _remove_brackets(text)
    counts["brackets_removed"] += removed
    text, numbered = _NUMBERING.subn("", text, count=1)
    counts["numbering_removed"] += numbered
    text, labelled = _LABEL.subn("", text, count=1)
    counts["labels_removed"] += labelled
    text, stray = _STRAY_BRACKETS.subn("", text)
    counts["stray_brackets_removed"] += stray
    text, braces = _BRACES.subn("", text)
    counts["brace_marks_removed"] += braces
    out: list[str] = []
    pause = False
    for char in text:
        if char.isspace():
            continue
        if is_hangul(char) or char == "/":
            if char != "/" and not pause:
                counts["hanto_runs"] += 1
            pause = True
            continue
        if (
            pause
            and out
            and out[-1] not in _NO_PAUSE_AFTER
            and char not in _NO_PAUSE_BEFORE
        ):
            out.append("、")
        pause = False
        out.append(char)
    return "".join(out)


def _end_sentence(text: str, halfwidth: bool) -> str:
    ends = _SENTENCE_END | (_HALFWIDTH_SENTENCE_END if halfwidth else frozenset())
    core = text.rstrip(_CLOSING)
    if core and core[-1] in ends:
        return text
    return text + "。"


def _document_snapshot(path: Path, checkpoint: Checkpoint) -> tuple[bytes, str]:
    """Extract the XML from the same bounded archive bytes recorded in the report."""
    try:
        if path.stat().st_size > MAX_DOCX_BYTES:
            raise ReleaseError("release_large")
        # A save during conversion can replace the path or change an open file.
        # Spooling keeps large image-heavy packages out of memory.
        with tempfile.SpooledTemporaryFile(max_size=_SNAPSHOT_MEMORY) as snapshot:
            digest = hashlib.sha256()
            remaining = MAX_DOCX_BYTES
            with path.open("rb") as source:
                while True:
                    if checkpoint:
                        checkpoint()
                    chunk = source.read(min(_READ_CHUNK, remaining + 1))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ReleaseError("release_large")
                    digest.update(chunk)
                    snapshot.write(chunk)
            snapshot.seek(0)
            with zipfile.ZipFile(snapshot) as archive:
                members = archive.infolist()
                _check_duplicate_members(members)
                info = next((m for m in members if m.filename == _DOCUMENT), None)
                if info is None:
                    raise ReleaseError("word_unreadable")
                document = read_zip_member(
                    archive,
                    info,
                    max_bytes=MAX_MEMBER_BYTES,
                    total_remaining=MAX_MEMBER_BYTES,
                    checkpoint=checkpoint,
                )
            return document, digest.hexdigest()
    except ZIP_READ_ERRORS:
        # Saving the converted book has its own write error path.
        raise ReleaseError("word_unreadable") from None


def read_document(path: Path, *, checkpoint: Checkpoint = None) -> bytes:
    """The document part of a Word file, read within the release size limits."""
    document, _ = _document_snapshot(path, checkpoint)
    return document


def convert(path: Path, *, checkpoint: Checkpoint = None) -> Book:
    document, sha256 = _document_snapshot(path, checkpoint)
    book = Book(
        title=path.stem,
        file_name=path.name,
        sha256=sha256,
    )
    kept: list[str] = []
    for index, paragraph in enumerate(_body_paragraphs(parse(document)), 1):
        if checkpoint and index % 512 == 0:
            checkpoint()
        raw = _paragraph_text(paragraph, book.counts)
        if not raw.strip():
            book.counts["empty"] += 1
            continue
        book.counts["paragraphs"] += 1
        headword = reference_headword(raw)
        if headword is not None:
            book.counts["reference_entries"] += 1
            book.references.append(
                {"paragraph": index, "headword": headword, "text": raw.strip()}
            )
            continue
        reason = is_original(raw)
        if reason == "translation_or_note" and (glossed := split_glosses(raw)):
            raw = glossed[0]
            reason = None
            book.counts["gloss_paragraphs"] += 1
            book.glosses.append({"paragraph": index, "glosses": glossed[1]})
        if reason == "translation_or_note" and (parts := split_run_on(raw)):
            raw = parts[0]
            reason = None
            book.counts["split_paragraphs"] += 1
            book.splits.append({"paragraph": index, "translation_start": parts[1][:40]})
        if reason == "translation_or_note" and (parts := split_reversed(raw)):
            raw = parts[1]
            reason = None
            book.counts["split_paragraphs"] += 1
            book.splits.append({"paragraph": index, "translation_end": parts[0][-40:]})
        if reason == "translation_or_note" and (noted := split_note(raw)):
            raw = noted[0]
            reason = None
            book.counts["note_paragraphs"] += 1
            book.notes.append({"paragraph": index, "note": noted[1]})
        if reason is not None:
            book.counts[reason] += 1
            if reason != "no_original":
                book.left_out.append(
                    {"paragraph": index, "reason": reason, "start": raw.strip()[:40]}
                )
            continue
        text = _clean(raw, book.counts)
        if not any(is_han(char) for char in text):
            book.counts["no_original"] += 1
            continue
        for position, char in enumerate(text):
            if _unknown_private_use(char):
                book.counts["unknown_glyphs"] += 1
                book.glyphs.append(
                    {
                        "code_point": f"U+{ord(char):04X}",
                        "variant_table_key": f"\\U{ord(char):08X}",
                        "paragraph": index,
                        "context": text[max(0, position - 8) : position + 9],
                    }
                )
        kept.append(text)
        book.sources.append(index)
    if not kept:
        raise ReleaseError("word_empty")
    book.halfwidth = any(char in _HALFWIDTH for text in kept for char in text)
    book.paragraphs = [_end_sentence(text, book.halfwidth) for text in kept]
    book.counts["kept"] = len(kept)
    _locate_references(book)
    return book


def _digest(title: str) -> str:
    return hashlib.sha256(title.encode("utf-8")).hexdigest()


def record(book: Book) -> dict[str, Any]:
    """The bundle line of a book; a re-import of the same title replaces it."""
    entry: dict[str, Any] = {
        "text_id": PREFIX + _digest(book.title)[:24],
        "title": book.title,
        "source": book.file_name,
        "range": "excerpt",
        "boundary_start": "truncated",
        "boundary_end": "truncated",
        "punctuation": "pause",
        "text": book.text,
    }
    if book.halfwidth:
        entry["halfwidth_punctuation"] = True
    return entry


def report(book: Book) -> str:
    return (
        json.dumps(
            {
                "schema": 1,
                "importer": "word-docx",
                "title": book.title,
                "file": book.file_name,
                "input_sha256": book.sha256,
                "counts": dict(sorted(book.counts.items())),
                "halfwidth_punctuation": book.halfwidth,
                "left_out": book.left_out,
                "split_paragraphs": book.splits,
                "gloss_paragraphs": book.glosses,
                "note_paragraphs": book.notes,
                "glyph_candidates": book.glyphs,
                "reference_entries": book.references,
                "scope": (
                    "Paragraphs whose script is original text are kept. Bracketed "
                    "content is removed, brace marks are removed with their content "
                    "kept, a hanto run or verse slash becomes the pause mark U+3001, "
                    "and each paragraph ends a sentence. Translation, reading and "
                    "note paragraphs, text boxes, notes and images are left out; a "
                    "paragraph that holds both original text and its translation, "
                    "in either order, keeps its original part, and character glosses "
                    "or a short note typed after an original paragraph are removed "
                    "from it. Dictionary-style entries are listed here, not "
                    "searched, "
                    "with the book passages they quote. Unknown private-use glyphs "
                    "stay as typed and are listed as variant-table candidates."
                ),
            },
            ensure_ascii=False,
            indent=1,
        )
        + "\n"
    )


def import_documents(
    paths: Iterable[Path], folder: Path, *, checkpoint: Checkpoint = None
) -> dict[str, Any]:
    """Convert each Word file into its own subfolder of folder/word.

    Every file is converted before anything is saved, so one unreadable file
    saves nothing. A book is saved in a folder named by its title's digest,
    because titles are rarely ASCII and folder names must be.
    """
    books = [convert(path, checkpoint=checkpoint) for path in paths]
    if not books:
        raise ReleaseError("word_empty")
    titles = [book.title for book in books]
    if len(set(titles)) != len(titles):
        raise ReleaseError("word_duplicate_title")
    saved = []
    for book in books:
        target = folder / FOLDER / f"doc-{_digest(book.title)[:12]}"
        save_bundles(target, {"text": [record(book)]}, PREFIX, report=report(book))
        saved.append(
            {
                "title": book.title,
                "folder": str(target),
                "kept": book.counts["kept"],
                "left_out": len(book.left_out),
                "glyphs": len(book.glyphs),
                "references": len(book.references),
                "split": len(book.splits),
                "report": str(target / "import-report.json"),
            }
        )
    return {
        "books": saved,
        "files": len(saved),
        "kept": sum(item["kept"] for item in saved),
        "left_out": sum(item["left_out"] for item in saved),
        "glyphs": sum(item["glyphs"] for item in saved),
        "references": sum(item["references"] for item in saved),
        "split": sum(item["split"] for item in saved),
        "folder": str(folder / FOLDER),
    }
