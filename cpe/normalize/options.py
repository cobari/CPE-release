"""Normalization options and the normalization pass (spec 2.3 to 2.8)."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from array import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from cpe.backend import native
from cpe.normalize.text import (
    NormalizedText,
    _IdentitySpans,
    _RunSpans,
    _UnitSpans,
    identity,
)

KeepOrDelete = Literal["keep", "delete"]
NoteMode = Literal["barrier", "join"]

LINE_BREAKS = frozenset("\r\n")
WHITESPACE = frozenset(" \t" + chr(0x3000))
_SELECTOR_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))


class NormalizationError(ValueError):
    """Invalid normalization settings, variant table, or note markup."""


def is_selector(char: str) -> bool:
    code = ord(char)
    return 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


def deletable(char: str) -> bool:
    """Whether any deletion option could remove the code point (spec 2.7)."""
    return char in LINE_BREAKS or char in WHITESPACE or is_selector(char)


@dataclass(frozen=True)
class VariantTable:
    id: str
    version: str
    map: Mapping[str, str] = field(default_factory=dict, hash=False)
    _items: tuple[tuple[str, str], ...] = field(
        init=False, repr=False, compare=False, hash=True
    )
    _sha256: str | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        frozen: dict[str, str] = {}
        for key, value in self.map.items():
            if not isinstance(key, str) or len(key) != 1:
                raise NormalizationError(f"variant key must be one code point: {key!r}")
            if not isinstance(value, str) or not value:
                raise NormalizationError(f"variant value must be non-empty: {key!r}")
            if value == key:
                raise NormalizationError(f"variant maps {key!r} to itself")
            if any(deletable(char) for char in value):
                raise NormalizationError(
                    f"variant value for {key!r} contains a deletable code point"
                )
            frozen[key] = value
        object.__setattr__(self, "map", MappingProxyType(frozen))
        object.__setattr__(self, "_items", tuple(sorted(frozen.items())))

    @property
    def sha256(self) -> str:
        cached = self._sha256
        if cached is not None:
            return cached
        mapping = json.dumps(
            dict(self.map),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = hashlib.sha256(mapping).hexdigest()
        object.__setattr__(self, "_sha256", digest)
        return digest

    def to_mapping(self) -> dict[str, Any]:
        """Serialize without internal fields or read-only MappingProxyType."""
        return {"id": self.id, "version": self.version, "map": dict(self.map)}

    def __getstate__(self) -> dict[str, Any]:
        return {"id": self.id, "version": self.version, "map": dict(self.map)}

    def __setstate__(self, state: dict[str, Any]) -> None:
        frozen = dict(state["map"])
        object.__setattr__(self, "id", state["id"])
        object.__setattr__(self, "version", state["version"])
        object.__setattr__(self, "map", MappingProxyType(frozen))
        object.__setattr__(self, "_items", tuple(sorted(frozen.items())))
        object.__setattr__(self, "_sha256", None)


def variant_table(
    id_: object, version: object, mapping: Mapping[str, Any]
) -> VariantTable:
    if (
        not isinstance(id_, str)
        or not isinstance(version, str)
        or not id_
        or not version
    ):
        raise NormalizationError(
            "variant table id and version must be non-empty strings"
        )
    return VariantTable(id_, version, mapping)


def load_variant_table(path: Path) -> VariantTable:
    try:
        data = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as error:
        raise NormalizationError(f"{path}: not a UTF-8 TOML file ({error})") from None
    if type(data.get("schema")) is not int or data["schema"] != 1:
        raise NormalizationError(f"{path}: expected 'schema = 1'")
    mapping = data.get("map")
    if not isinstance(mapping, dict):
        raise NormalizationError(f"{path}: [map] must be a table")
    return variant_table(data.get("id"), data.get("version"), dict(mapping))


@dataclass(frozen=True)
class Options:
    variation_selectors: KeepOrDelete = "keep"
    whitespace: KeepOrDelete = "keep"
    # Line breaks in TXT files are layout, not text (researcher decision):
    # deleted by default so they neither count toward lengths nor split terms.
    line_breaks: KeepOrDelete = "delete"
    notes: NoteMode = "barrier"
    note_open: str | None = None
    note_close: str | None = None
    variants: VariantTable | None = None
    # Attached annotations (spec 2.9): removed, never a barrier.
    annotation_open: str | None = None
    annotation_close: str | None = None

    def __post_init__(self) -> None:
        for name in ("variation_selectors", "whitespace", "line_breaks"):
            if getattr(self, name) not in ("keep", "delete"):
                raise NormalizationError(f"{name} must be 'keep' or 'delete'")
        if self.notes not in ("barrier", "join"):
            raise NormalizationError("notes must be 'barrier' or 'join'")
        pairs = {
            "note": (self.note_open, self.note_close),
            "annotation": (self.annotation_open, self.annotation_close),
        }
        for kind, markers in pairs.items():
            if (markers[0] is None) != (markers[1] is None):
                raise NormalizationError(
                    f"{kind} opening and closing markers go together"
                )
            if markers[0] is not None:
                if not all(isinstance(m, str) and m for m in markers):
                    raise NormalizationError(
                        f"{kind} markers must be non-empty strings"
                    )
                if markers[0] == markers[1]:
                    raise NormalizationError(f"{kind} markers must differ")
        given = [m for markers in pairs.values() for m in markers if m is not None]
        if len(set(given)) != len(given):
            raise NormalizationError("note and annotation markers must all differ")

    @property
    def name(self) -> str:
        """Short label for CSV `normalization` (plan 9)."""
        parts = []
        if self.variants is not None:
            parts.append(f"{self.variants.id}-{self.variants.version}")
        for label, value in (
            ("vs", self.variation_selectors),
            ("ws", self.whitespace),
            ("lb", self.line_breaks),
        ):
            if value == "delete":
                parts.append(f"{label}-delete")
        if self.note_open is not None:
            parts.append(f"notes-{self.notes}")
        if self.annotation_open is not None:
            parts.append("annotations")
        return "+".join(parts) or "identity"

    def code_point(self, char: str) -> str:
        """The per-code-point steps of spec 2.6, in order; "" means deleted."""
        if self.line_breaks == "delete" and char in LINE_BREAKS:
            return ""
        if self.whitespace == "delete" and char in WHITESPACE:
            return ""
        if self.variation_selectors == "delete" and is_selector(char):
            return ""
        if self.variants is not None:
            return self.variants.map.get(char, char)
        return char

    def literal(self, literal: str) -> str:
        return "".join(self.code_point(char) for char in literal)

    def to_mapping(self) -> dict[str, Any]:
        """Serialize options to the mapping schema accepted by options_from_mapping."""
        return {
            "variation_selectors": self.variation_selectors,
            "whitespace": self.whitespace,
            "line_breaks": self.line_breaks,
            "notes": self.notes,
            "note_open": self.note_open,
            "note_close": self.note_close,
            "variants": (
                self.variants.to_mapping() if self.variants is not None else None
            ),
            "annotation_open": self.annotation_open,
            "annotation_close": self.annotation_close,
        }


def options_from_mapping(raw: dict[str, Any]) -> Options:
    """The `settings.normalization` wire object (spec 12.5)."""
    if not isinstance(raw, dict):
        raise NormalizationError("normalization must be an object")
    unknown = set(raw) - {
        "variation_selectors",
        "whitespace",
        "line_breaks",
        "notes",
        "note_open",
        "note_close",
        "annotation_open",
        "annotation_close",
        "variants",
    }
    if unknown:
        raise NormalizationError(f"unknown normalization keys: {sorted(unknown)}")
    variants = raw.get("variants")
    table = None
    if variants is not None:
        if (
            not isinstance(variants, dict)
            or set(variants) != {"id", "version", "map"}
            or not isinstance(variants["map"], dict)
        ):
            raise NormalizationError("variants must be exactly {id, version, map}")
        table = variant_table(
            variants.get("id"), variants.get("version"), variants["map"]
        )
    return Options(
        variation_selectors=raw.get("variation_selectors", "keep"),
        whitespace=raw.get("whitespace", "keep"),
        line_breaks=raw.get("line_breaks", "delete"),
        notes=raw.get("notes", "barrier"),
        note_open=raw.get("note_open"),
        note_close=raw.get("note_close"),
        annotation_open=raw.get("annotation_open"),
        annotation_close=raw.get("annotation_close"),
        variants=table,
    )


@lru_cache(maxsize=64)
def _native_normalizer(options: Options) -> Any:
    # Keep native plans out of the immutable, pickleable settings themselves.
    assert native is not None
    return native.Normalizer(
        (
            options.line_breaks == "delete",
            options.whitespace == "delete",
            options.variation_selectors == "delete",
        ),
        options.variants._items if options.variants is not None else (),
        (options.note_open, options.note_close) if options.note_open else None,
        (options.annotation_open, options.annotation_close)
        if options.annotation_open
        else None,
    )


def _has_markup(reference: str, options: Options) -> bool:
    if options.note_open is None and options.annotation_open is None:
        return False
    # Closing markers alone still require validation (spec 2.8).
    return any(
        marker in reference
        for marker in (
            options.note_open,
            options.annotation_open,
            options.note_close,
            options.annotation_close,
        )
        if marker is not None
    )


def _dense_edits(
    reference: str, options: Options, *, markup_only: bool = False
) -> bool:
    """Estimate whether the edits justify transcoding the whole input."""
    size = min(len(reference), 8192)
    if size < 256:
        return True
    # A sparse edit lets Python copy large unchanged slices directly. A
    # bounded prefix keeps this decision cheap even for book-length inputs.
    markers = sum(
        reference.count(opener, 0, size)
        for opener in (options.note_open, options.annotation_open)
        if opener is not None
    )
    if markup_only or markers * 128 >= size:
        return markers * 128 >= size
    deletions = 0
    if options.line_breaks == "delete":
        deletions += reference.count("\n", 0, size) + reference.count("\r", 0, size)
    if options.whitespace == "delete":
        deletions += sum(reference.count(c, 0, size) for c in WHITESPACE)
    return markers * 128 + deletions * 32 >= size


def note_spans(reference: str, options: Options) -> list[tuple[int, int, str]]:
    """Validate and return note and annotation ranges in source code points."""
    if not _has_markup(reference, options):
        return []
    if native is not None and _dense_edits(reference, options, markup_only=True):
        try:
            spans: list[tuple[int, int, str]] = _native_normalizer(options).note_spans(
                reference.encode("utf-8")
            )
            return spans
        except UnicodeEncodeError:
            # Python strings may contain isolated surrogates outside UTF-8.
            pass
        except ValueError as error:
            raise NormalizationError(str(error)) from None
    return _python_note_spans(reference, options)


def _python_note_spans(reference: str, options: Options) -> list[tuple[int, int, str]]:
    """Source spans of notes and annotations, markers included (spec 2.8, 2.9).

    One left-to-right scan for both kinds: outside both, the note opening
    marker is tested first, then the annotation opening marker, then the two
    closing markers (an error there). Inside one kind, the other kind's markers
    are content; the first complete closing marker of the open kind ends it.
    """
    kinds = [
        (kind, opener, closer)
        for kind, opener, closer in (
            ("note", options.note_open, options.note_close),
            ("annotation", options.annotation_open, options.annotation_close),
        )
        if opener is not None and closer is not None
    ]
    if not kinds:
        return []
    spans: list[tuple[int, int, str]] = []
    markers = tuple(m for _, o, c in kinds for m in (o, c))
    # Each marker's first occurrence at or after an earlier `index` (-1: none).
    # `index` never decreases, so a cached position not behind it is still the
    # first at or after it, and only stale entries are searched again. Searching
    # every marker at every step instead rescans the rest of the text for a
    # marker that never occurs, which is quadratic in the number of notes.
    upcoming = [reference.find(marker) for marker in markers]
    index = 0
    while index < len(reference):
        nearest = -1
        for slot, marker in enumerate(markers):
            pos = upcoming[slot]
            if 0 <= pos < index:
                pos = upcoming[slot] = reference.find(marker, index)
            if pos != -1 and (nearest == -1 or pos < nearest):
                nearest = pos
                if nearest == index:
                    break
        if nearest < 0:
            break
        index = nearest
        opened = next(
            ((k, o, c) for k, o, c in kinds if reference.startswith(o, index)), None
        )
        if opened is not None:
            kind, opener, closer = opened
            end = reference.find(closer, index + len(opener))
            if end < 0:
                raise NormalizationError(f"{kind} opened at {index} is never closed")
            spans.append((index, end + len(closer), kind))
            index = end + len(closer)
            continue
        for kind, _, closer in kinds:
            if reference.startswith(closer, index):
                raise NormalizationError(
                    f"closing {kind} marker outside a {kind} at {index}"
                )
        index += 1
    return spans


_SELECTOR_DELETE: dict[int, None] = {
    code: None for low, high in _SELECTOR_RANGES for code in range(low, high + 1)
}
_KEPT_CHUNK_RES: dict[tuple[bool, bool, bool], re.Pattern[str]] = {}


def _kept_chunk_regex(
    delete_lb: bool, delete_ws: bool, delete_vs: bool
) -> re.Pattern[str]:
    key = (delete_lb, delete_ws, delete_vs)
    cached = _KEPT_CHUNK_RES.get(key)
    if cached is not None:
        return cached
    excluded = []
    if delete_lb:
        excluded.append("\r\n")
    if delete_ws:
        excluded.append(" \t\u3000")
    if delete_vs:
        excluded.append("\ufe00-\ufe0f\U000e0100-\U000e01ef")
    compiled = re.compile(f"[^{''.join(excluded)}]+")
    _KEPT_CHUNK_RES[key] = compiled
    return compiled


def _append_run(
    norm_starts: array[int],
    src_starts: array[int],
    norm_len: int,
    src_start: int,
    chunk_len: int,
) -> int:
    if chunk_len <= 0:
        return norm_len
    if norm_starts and src_start == src_starts[-1] + (norm_len - norm_starts[-1]):
        return norm_len + chunk_len
    norm_starts.append(norm_len)
    src_starts.append(src_start)
    return norm_len + chunk_len


def _append_kept_runs(
    norm_starts: array[int],
    src_starts: array[int],
    norm_len: int,
    segment: str,
    base_offset: int,
    pattern: re.Pattern[str],
) -> int:
    if norm_starts:
        last_offset = src_starts[-1] - norm_starts[-1]
        has_run = True
    else:
        last_offset = 0
        has_run = False
    append_norm = norm_starts.append
    append_src = src_starts.append
    for match in pattern.finditer(segment):
        s, e = match.span()
        src_start = base_offset + s
        if not has_run or src_start != norm_len + last_offset:
            append_norm(norm_len)
            append_src(src_start)
            last_offset = src_start - norm_len
            has_run = True
        norm_len += e - s
    return norm_len


@dataclass(frozen=True, slots=True)
class _FastTranslation:
    """Cached 1-to-1 translation table paired with any unshadowed expanding keys."""

    trans: dict[int, int | None]
    kept_re: re.Pattern[str] | None
    expanding_keys: tuple[str, ...]
    expanding_re: re.Pattern[str] | None

    def has_expanding(self, reference: str) -> bool:
        if not self.expanding_keys:
            return False
        if self.expanding_re is not None:
            return self.expanding_re.search(reference) is not None
        return any(key in reference for key in self.expanding_keys)


@lru_cache(maxsize=64)
def _cached_fast_translation(
    table: VariantTable | None,
    delete_lb: bool,
    delete_ws: bool,
    delete_vs: bool,
) -> _FastTranslation:
    trans: dict[int, int | None] = {}
    expanding: list[str] = []
    if table is not None:
        for key, value in table.map.items():
            if (
                (delete_lb and key in LINE_BREAKS)
                or (delete_ws and key in WHITESPACE)
                or (delete_vs and is_selector(key))
            ):
                continue
            if len(value) != 1:
                expanding.append(key)
                continue
            trans[ord(key)] = ord(value)
    if delete_lb:
        for char in LINE_BREAKS:
            trans[ord(char)] = None
    if delete_ws:
        for char in WHITESPACE:
            trans[ord(char)] = None
    if delete_vs:
        trans.update(_SELECTOR_DELETE)
    kept_re = (
        _kept_chunk_regex(delete_lb, delete_ws, delete_vs)
        if (delete_lb or delete_ws or delete_vs)
        else None
    )
    expanding_keys = tuple(expanding)
    expanding_re = (
        re.compile("[" + "".join(re.escape(key) for key in expanding_keys) + "]")
        if len(expanding_keys) > 4
        else None
    )
    return _FastTranslation(trans, kept_re, expanding_keys, expanding_re)


def _fast_translation(options: Options) -> _FastTranslation:
    return _cached_fast_translation(
        options.variants,
        options.line_breaks == "delete",
        options.whitespace == "delete",
        options.variation_selectors == "delete",
    )


def _translate(text: str, trans: dict[int, int | None], options: Options) -> str:
    if not trans:
        return text
    if options.variants is None and options.variation_selectors == "keep":
        # Only a handful of deletions remain. Avoid a dict lookup per CJK character.
        for code in trans:
            text = text.replace(chr(code), "")
        return text
    return text.translate(trans)


def _fast_normalize_no_notes(reference: str, options: Options) -> NormalizedText | None:
    fast = _fast_translation(options)
    if fast.has_expanding(reference):
        return None
    text = _translate(reference, fast.trans, options)
    if len(text) == len(reference):
        return NormalizedText(
            reference=reference,
            text=text,
            spans=_IdentitySpans(len(reference)),
            _contiguous=True,
        )
    assert fast.kept_re is not None
    norm_starts = array("I")
    src_starts = array("I")
    _append_kept_runs(norm_starts, src_starts, 0, reference, 0, fast.kept_re)
    return NormalizedText(
        reference=reference,
        text=text,
        spans=_RunSpans(norm_starts, src_starts, len(text)),
        _contiguous=False,
    )


@lru_cache(maxsize=64)
def _without_markup(options: Options) -> Options:
    if options.note_open is None and options.annotation_open is None:
        return options
    return replace(
        options,
        note_open=None,
        note_close=None,
        annotation_open=None,
        annotation_close=None,
    )


def normalize(
    reference: str,
    options: Options,
    *,
    _notes: Sequence[tuple[int, int, str]] | None = None,
) -> NormalizedText:
    if _notes is not None and not _notes:
        options = _without_markup(options)
    if (
        options.variants is None
        and options.variation_selectors == "keep"
        and (
            options.line_breaks == "keep"
            or ("\n" not in reference and "\r" not in reference)
        )
        and (
            options.whitespace == "keep" or not any(c in reference for c in WHITESPACE)
        )
        and not _has_markup(reference, options)
    ):
        return identity(reference)
    if (
        _notes
        and len(_notes) < 64
        and options.variants is None
        and options.variation_selectors == "keep"
    ):
        return _normalize_python(reference, options, _notes=_notes)
    if native is not None and (
        options.variants is not None
        or options.variation_selectors == "delete"
        or _dense_edits(reference, options)
    ):
        try:
            return _normalize_native(reference, options)
        except UnicodeEncodeError:
            # Preserve Python-only strings which cannot be UTF-8 source files.
            pass
        except ValueError as error:
            raise NormalizationError(str(error)) from None
    return _normalize_python(reference, options, _notes=_notes)


def _normalize_native(reference: str, options: Options) -> NormalizedText:
    # Pass transient bytes. Borrowing a Rust str through the stable ABI caches
    # a second UTF-8 copy on every long-lived library string.
    plan = _native_normalizer(options)
    text, runs, sources, notes, annotations = plan.normalize(reference.encode("utf-8"))
    spans: _IdentitySpans | _RunSpans | _UnitSpans
    if runs is None:
        spans = _UnitSpans(array("I", sources), strict=False)
    elif len(text) == len(reference):
        spans = _IdentitySpans(len(text))
    else:
        spans = _RunSpans(array("I", runs), array("I", sources), len(text))
    return NormalizedText(
        reference=reference,
        text=text,
        spans=spans,
        barriers=frozenset(q for q, _, _ in notes)
        if options.notes == "barrier"
        else frozenset(),
        notes=tuple(notes),
        annotations=tuple(annotations),
        _contiguous=isinstance(spans, _IdentitySpans),
    )


def _normalize_python(
    reference: str,
    options: Options,
    *,
    _notes: Sequence[tuple[int, int, str]] | None = None,
) -> NormalizedText:
    notes = _python_note_spans(reference, options) if _notes is None else _notes
    if not notes:
        fast = _fast_normalize_no_notes(reference, options)
        if fast is not None:
            return fast
    spec_trans = _fast_translation(options)
    removed: list[tuple[int, int, int]] = []
    attached: list[tuple[int, int, int]] = []
    spans: _RunSpans | _UnitSpans
    if not spec_trans.has_expanding(reference):
        trans = spec_trans.trans
        kept_re = spec_trans.kept_re
        chunks: list[str] = []
        norm_starts = array("I")
        src_starts = array("I")
        text_len = 0
        position = 0
        for start, end, kind in notes:
            if position < start:
                segment = reference[position:start]
                translated = _translate(segment, trans, options)
                chunks.append(translated)
                if len(translated) == len(segment):
                    text_len = _append_run(
                        norm_starts, src_starts, text_len, position, len(translated)
                    )
                else:
                    assert kept_re is not None
                    text_len = _append_kept_runs(
                        norm_starts, src_starts, text_len, segment, position, kept_re
                    )
            (removed if kind == "note" else attached).append((text_len, start, end))
            position = end
        if position < len(reference):
            segment = reference[position:]
            translated = _translate(segment, trans, options)
            chunks.append(translated)
            if len(translated) == len(segment):
                text_len = _append_run(
                    norm_starts, src_starts, text_len, position, len(translated)
                )
            else:
                assert kept_re is not None
                text_len = _append_kept_runs(
                    norm_starts, src_starts, text_len, segment, position, kept_re
                )
        joined = "".join(chunks)
        spans = _RunSpans(norm_starts, src_starts, text_len)
    else:
        starts = array("I")
        text: list[str] = []
        note_index = 0
        position = 0
        while position < len(reference):
            if note_index < len(notes) and notes[note_index][0] == position:
                start, end, kind = notes[note_index]
                (removed if kind == "note" else attached).append(
                    (len(text), start, end)
                )
                note_index += 1
                position = end
                continue
            output = options.code_point(reference[position])
            for char in output:
                text.append(char)
                starts.append(position)
            position += 1
        joined = "".join(text)
        spans = _UnitSpans(starts, strict=False)
    barriers = (
        frozenset(q for q, _, _ in removed)
        if options.notes == "barrier"
        else frozenset()
    )
    return NormalizedText(
        reference=reference,
        text=joined,
        spans=spans,
        barriers=barriers,
        notes=tuple(removed),
        annotations=tuple(attached),
    )
