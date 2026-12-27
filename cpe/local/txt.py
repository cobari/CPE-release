"""Read local TXT inputs and their manifests (spec 1.3 and 7.1)."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple, cast

from cpe.match.segment import FullStop, Punctuation, Range, TextEdge
from cpe.normalize.options import NormalizationError, Options

MANIFEST_SUFFIX = ".manifest.toml"
# A file holding many texts, one JSON object per line (spec 7.1 "Text bundles").
BUNDLE_SUFFIX = ".texts.jsonl"
_RANGES: tuple[Range, ...] = ("whole_work", "volume", "excerpt")
_TEXT_EDGES: tuple[TextEdge, ...] = ("verified", "truncated")
_PUNCTUATIONS: tuple[Punctuation, ...] = ("modern", "pause")
_FULL_STOPS: tuple[FullStop, ...] = ("sentence", "reading")
_RANGES_SET = frozenset(_RANGES)
_TEXT_EDGES_SET = frozenset(_TEXT_EDGES)
_PUNCTUATIONS_SET = frozenset(_PUNCTUATIONS)
_FULL_STOPS_SET = frozenset(_FULL_STOPS)
_BOM = "\ufeff"
# JavaScript receives these years as numbers. Rounding a year silently changes
# its displayed value and can collapse distinct dates into the same sort key.
_MAX_SAFE_YEAR = 2**53 - 1
_MISSING = object()


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                raise ValueError(f"duplicate JSON key: {key!r}")
            seen.add(key)
    return result


# Strict UTF-8 decoding refuses encoded surrogates, so a decoded JSON line can
# carry one only through a \uD800-\uDFFF escape. A line without such an escape
# (the usual case: bundles are written with ensure_ascii=False) needs no
# re-encoding. If lines ever reach json.loads by another route than a strict
# UTF-8 decode, this pre-check would let an unpaired surrogate through.
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")


def _has_unpaired_surrogate(line: str, entry: object) -> bool:
    if _SURROGATE_ESCAPE.search(line) is None:
        return False
    try:
        json.dumps(entry, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


class InputError(ValueError):
    """An input file or manifest that cannot be used as evidence."""


@dataclass(frozen=True, slots=True, init=False)
class LocalText:
    path: Path
    text_id: str
    reference: str
    range: Range
    boundary_start: TextEdge
    boundary_end: TextEdge
    punctuation: Punctuation
    full_stop: FullStop
    text_type: str
    title: str
    source: str
    edition: str
    _sha256: str | None = field(repr=False, compare=False)
    bom: bool
    # When the text dates from, as the researcher records it in the manifest:
    # an era name and the first and last years (negative before the common era).
    era: str = ""
    year: int | None = None
    year_end: int | None = None
    # Interlinear-note markers this text itself uses (spec 7.1); they replace the
    # run's markers for this text only, so a converted release keeps its notes
    # as barriers whatever the run sets.
    note_open: str | None = None
    note_close: str | None = None
    # Halfwidth . ? ! , ; : are punctuation in this text (spec 3.9).
    halfwidth_punctuation: bool = False
    # Whether the manifest sets text_id itself; comparing the id with the file stem
    # would misjudge a manifest that sets the id to exactly the stem.
    id_from_manifest: bool = False

    def __init__(
        self,
        path: Path,
        text_id: str,
        reference: str,
        range: Range,
        boundary_start: TextEdge,
        boundary_end: TextEdge,
        punctuation: Punctuation,
        full_stop: FullStop,
        text_type: str,
        title: str,
        source: str,
        edition: str,
        sha256: str | None = None,
        bom: bool = False,
        era: str = "",
        year: int | None = None,
        year_end: int | None = None,
        note_open: str | None = None,
        note_close: str | None = None,
        halfwidth_punctuation: bool = False,
        id_from_manifest: bool = False,
        # dataclasses.replace passes every field by its own name; without this
        # parameter it raises TypeError. It also carries a hash not computed yet.
        _sha256: str | None = None,
    ) -> None:
        _SET_PATH(self, path)
        _SET_TEXT_ID(self, text_id)
        _SET_REFERENCE(self, reference)
        _SET_RANGE(self, range)
        _SET_BOUNDARY_START(self, boundary_start)
        _SET_BOUNDARY_END(self, boundary_end)
        _SET_PUNCTUATION(self, punctuation)
        _SET_FULL_STOP(self, full_stop)
        _SET_TEXT_TYPE(self, text_type)
        _SET_TITLE(self, title)
        _SET_SOURCE(self, source)
        _SET_EDITION(self, edition)
        _SET_SHA256(self, _sha256 if sha256 is None else sha256)
        _SET_BOM(self, bom)
        _SET_ERA(self, era)
        _SET_YEAR(self, year)
        _SET_YEAR_END(self, year_end)
        _SET_NOTE_OPEN(self, note_open)
        _SET_NOTE_CLOSE(self, note_close)
        _SET_HALFWIDTH_PUNCTUATION(self, halfwidth_punctuation)
        _SET_ID_FROM_MANIFEST(self, id_from_manifest)

    @property
    def sha256(self) -> str:
        cached = self._sha256
        if cached is not None:
            return cached
        digest = hashlib.sha256(self.reference.encode("utf-8")).hexdigest()
        _SET_SHA256(self, digest)
        return digest

    def __replace__(self, /, **changes: Any) -> LocalText:
        return replace(self, **changes)


def _slot_setter(name: str) -> Callable[[LocalText, Any], None]:
    return cast(Callable[[LocalText, Any], None], getattr(LocalText, name).__set__)


_SET_PATH = _slot_setter("path")
_SET_TEXT_ID = _slot_setter("text_id")
_SET_REFERENCE = _slot_setter("reference")
_SET_RANGE = _slot_setter("range")
_SET_BOUNDARY_START = _slot_setter("boundary_start")
_SET_BOUNDARY_END = _slot_setter("boundary_end")
_SET_PUNCTUATION = _slot_setter("punctuation")
_SET_FULL_STOP = _slot_setter("full_stop")
_SET_TEXT_TYPE = _slot_setter("text_type")
_SET_TITLE = _slot_setter("title")
_SET_SOURCE = _slot_setter("source")
_SET_EDITION = _slot_setter("edition")
_SET_SHA256 = _slot_setter("_sha256")
_SET_BOM = _slot_setter("bom")
_SET_ERA = _slot_setter("era")
_SET_YEAR = _slot_setter("year")
_SET_YEAR_END = _slot_setter("year_end")
_SET_NOTE_OPEN = _slot_setter("note_open")
_SET_NOTE_CLOSE = _slot_setter("note_close")
_SET_HALFWIDTH_PUNCTUATION = _slot_setter("halfwidth_punctuation")
_SET_ID_FROM_MANIFEST = _slot_setter("id_from_manifest")


def parse_text_bytes(path: Path, data: bytes, manifest: dict[str, object]) -> LocalText:
    """Decode raw UTF-8 text bytes strictly and pair them with `manifest`."""
    try:
        # newline="" semantics: bytes.decode keeps CR and CRLF as they are.
        reference = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise InputError(f"{path}: not valid UTF-8 ({error})") from None
    bom = reference.startswith(_BOM)
    if bom:
        reference = reference[1:]
    return _local_text(path, reference, hashlib.sha256(data).hexdigest(), bom, manifest)


def read(path: Path) -> LocalText:
    """Decode strictly with line endings kept; never replace undecodable bytes.

    A leading byte-order mark is dropped from the reference text and reported, so
    offsets count from the first character of the text itself.
    """
    return parse_text_bytes(path, path.read_bytes(), _manifest(path))


def read_inputs(paths: Iterable[Path]) -> list[LocalText]:
    """CLI inputs: each bundle expands to its texts; anything else reads as one.

    A directory is rejected instead of read: folder input stays a GUI feature,
    where one unreadable file is skipped instead of aborting the run, while the
    CLI reads its inputs strictly.
    """
    texts = []
    for path in paths:
        if path.is_dir():
            raise InputError(f"{path}: inputs must be files, not folders")
        if path.name.lower().endswith(BUNDLE_SUFFIX):
            texts.extend(read_bundle(path))
        else:
            texts.append(read(path))
    return texts


def _decode_and_parse_bundle_line(
    path: Path, number: int, raw: bytes, decoder: json.JSONDecoder
) -> tuple[dict[str, Any], str, str] | None:
    try:
        line = raw.decode("utf-8-sig" if number == 1 else "utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise InputError(f"{path}: not valid UTF-8 ({error})") from None
    if not line.strip():
        return None
    where = f"{path}:{number}"
    try:
        entry = decoder.decode(line)
    except (ValueError, RecursionError) as error:
        raise InputError(f"{where}: not a JSON object ({error})") from None
    if not isinstance(entry, dict):
        raise InputError(f"{where}: not a JSON object")
    if _has_unpaired_surrogate(line, entry):
        raise InputError(f"{where}: unpaired Unicode surrogate")
    reference = entry.get("text")
    if not isinstance(reference, str):
        raise InputError(f"{where}: text must be a string")
    if "text_id" not in entry:
        raise InputError(f"{where}: a bundle entry needs a text_id")
    return entry, reference, where


def read_bundle(
    path: Path, *, on_bytes: Callable[[bytes], None] | None = None
) -> list[LocalText]:
    """The texts of a bundle: each line is one text's manifest keys plus `text`.

    Every line needs its own text_id; one bad line rejects the whole file, so a
    bundle is never half read. The callback sees the original bytes, including
    blank lines and line endings, for the incremental file fingerprint.
    """
    texts: list[LocalText] = []
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, start=1):
            if on_bytes is not None:
                on_bytes(raw)
            parsed = _decode_and_parse_bundle_line(path, number, raw, decoder)
            if parsed is None:
                continue
            entry, reference, where = parsed
            # Defer per-entry UTF-8 hashing until .sha256 is requested.
            texts.append(_local_text(path, reference, None, False, entry, where))
    return texts


def parse_bundle(path: Path, content: bytes) -> list[LocalText]:
    """Validate a captured bundle snapshot, using its path for diagnostics."""
    return parse_bundle_entries(path, content)[0]


def parse_bundle_entries(
    path: Path, content: bytes
) -> tuple[list[LocalText], list[dict[str, Any]]]:
    """parse_bundle, plus each line's JSON object as read (`text` included).

    A caller that needs the raw records reads them from this one validated
    parse instead of decoding the bundle a second time.
    """
    texts = []
    entries: list[dict[str, Any]] = []
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    for number, raw in enumerate(content.split(b"\n"), start=1):
        parsed = _decode_and_parse_bundle_line(path, number, raw, decoder)
        if parsed is None:
            continue
        entry, reference, where = parsed
        texts.append(_local_text(path, reference, None, False, entry, where))
        entries.append(entry)
    return texts, entries


def parse_bundle_id_line(
    path: Path, number: int, raw: bytes, decoder: json.JSONDecoder
) -> str | None:
    """Validate one raw JSONL bundle line and return its text_id, or None if blank."""
    parsed = _decode_and_parse_bundle_line(path, number, raw, decoder)
    if parsed is None:
        return None
    entry, _, where = parsed
    return _validate_manifest_id(entry, where)


def iter_bundle_ids(
    path: Path, *, on_bytes: Callable[[bytes], None] | None = None
) -> Iterator[str]:
    """Validate JSONL one line at a time without constructing source-text objects.

    Consumers must exhaust this iterator before publication: a later invalid
    line rejects the whole bundle, just as it does in ``parse_bundle``.
    """
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            if on_bytes is not None:
                on_bytes(raw)
            text_id = parse_bundle_id_line(path, number, raw, decoder)
            if text_id is not None:
                yield text_id


def _manifest_year(value: object, key: str, label: Path | str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f"{label}: manifest {key} must be an integer year: {value!r}")
    if not -_MAX_SAFE_YEAR <= value <= _MAX_SAFE_YEAR:
        raise InputError(
            f"{label}: manifest {key} must be between "
            f"{-_MAX_SAFE_YEAR} and {_MAX_SAFE_YEAR}"
        )
    return value


class _ValidatedManifest(NamedTuple):
    range: Range
    boundary_start: TextEdge
    boundary_end: TextEdge
    punctuation: Punctuation
    full_stop: FullStop
    text_id: str
    text_type: str
    title: str
    source: str
    edition: str
    era: str
    year: int | None
    year_end: int | None
    note_open: str | None
    note_close: str | None
    halfwidth_punctuation: bool


def _validate_manifest(
    manifest: Mapping[str, object],
    label: Path | str,
    *,
    default_id: str = "",
) -> _ValidatedManifest:
    get = manifest.get
    missing = _MISSING
    raw = get("range", missing)
    if raw is missing:
        range_: object = "excerpt"
    elif not isinstance(raw, str) or raw not in _RANGES_SET:
        raise InputError(f"{label}: manifest range must be one of {_RANGES}: {raw!r}")
    else:
        range_ = raw
    raw = get("boundary_start", missing)
    if raw is missing:
        start: object = "truncated"
    elif not isinstance(raw, str) or raw not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_start must be one of {_TEXT_EDGES}: {raw!r}"
        )
    else:
        start = raw
    raw = get("boundary_end", missing)
    if raw is missing:
        end: object = "truncated"
    elif not isinstance(raw, str) or raw not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_end must be one of {_TEXT_EDGES}: {raw!r}"
        )
    else:
        end = raw
    raw = get("punctuation", missing)
    if raw is missing:
        punctuation: object = "modern"
    elif not isinstance(raw, str) or raw not in _PUNCTUATIONS_SET:
        raise InputError(
            f"{label}: manifest punctuation must be one of {_PUNCTUATIONS}: {raw!r}"
        )
    else:
        punctuation = raw
    raw = get("full_stop", missing)
    if raw is missing:
        full_stop: object = "sentence"
    elif not isinstance(raw, str) or raw not in _FULL_STOPS_SET:
        raise InputError(
            f"{label}: manifest full_stop must be one of {_FULL_STOPS}: {raw!r}"
        )
    else:
        full_stop = raw
    text_id = get("text_id", default_id)
    if not isinstance(text_id, str):
        raise InputError(f"{label}: manifest text_id must be a string: {text_id!r}")
    if not text_id:
        raise InputError(f"{label}: manifest text_id must not be empty")
    raw = get("text_type", missing)
    if raw is missing:
        text_type: object = "original"
    elif not isinstance(raw, str):
        raise InputError(f"{label}: manifest text_type must be a string: {raw!r}")
    else:
        text_type = raw
    raw = get("title", missing)
    if raw is missing:
        title: object = ""
    elif not isinstance(raw, str):
        raise InputError(f"{label}: manifest title must be a string: {raw!r}")
    else:
        title = raw
    raw = get("source", missing)
    if raw is missing:
        source: object = ""
    elif not isinstance(raw, str):
        raise InputError(f"{label}: manifest source must be a string: {raw!r}")
    else:
        source = raw
    raw = get("edition", missing)
    if raw is missing:
        edition: object = ""
    elif not isinstance(raw, str):
        raise InputError(f"{label}: manifest edition must be a string: {raw!r}")
    else:
        edition = raw
    raw = get("era", missing)
    if raw is missing:
        era: object = ""
    elif not isinstance(raw, str):
        raise InputError(f"{label}: manifest era must be a string: {raw!r}")
    else:
        era = raw
    raw = get("year", missing)
    year = None if raw is missing else _manifest_year(raw, "year", label)
    raw = get("year_end", missing)
    year_end = None if raw is missing else _manifest_year(raw, "year_end", label)
    raw = get("note_open", missing)
    if raw is missing or raw is None:
        note_open: str | None = None
    elif not isinstance(raw, str) or not raw:
        raise InputError(
            f"{label}: manifest note_open must be a non-empty string: {raw!r}"
        )
    else:
        note_open = raw
    raw = get("note_close", missing)
    if raw is missing or raw is None:
        note_close: str | None = None
    elif not isinstance(raw, str) or not raw:
        raise InputError(
            f"{label}: manifest note_close must be a non-empty string: {raw!r}"
        )
    else:
        note_close = raw
    raw = get("halfwidth_punctuation", missing)
    if raw is missing:
        halfwidth: object = False
    elif not isinstance(raw, bool):
        raise InputError(
            f"{label}: manifest halfwidth_punctuation must be true or false: {raw!r}"
        )
    else:
        halfwidth = raw
    return _ValidatedManifest(
        range=cast(Range, range_),
        boundary_start=cast(TextEdge, start),
        boundary_end=cast(TextEdge, end),
        punctuation=cast(Punctuation, punctuation),
        full_stop=cast(FullStop, full_stop),
        text_id=text_id,
        text_type=cast(str, text_type),
        title=cast(str, title),
        source=cast(str, source),
        edition=cast(str, edition),
        era=cast(str, era),
        year=year,
        year_end=year_end,
        note_open=note_open,
        note_close=note_close,
        halfwidth_punctuation=cast(bool, halfwidth),
    )


def _validate_manifest_id(manifest: Mapping[str, object], label: Path | str) -> str:
    """Validate all manifest fields and return text_id without building a tuple."""
    get = manifest.get
    missing = _MISSING
    raw = get("range", missing)
    if raw is not missing and (not isinstance(raw, str) or raw not in _RANGES_SET):
        return _validate_manifest(manifest, label).text_id
    raw = get("boundary_start", missing)
    if raw is not missing and (not isinstance(raw, str) or raw not in _TEXT_EDGES_SET):
        return _validate_manifest(manifest, label).text_id
    raw = get("boundary_end", missing)
    if raw is not missing and (not isinstance(raw, str) or raw not in _TEXT_EDGES_SET):
        return _validate_manifest(manifest, label).text_id
    raw = get("punctuation", missing)
    if raw is not missing and (
        not isinstance(raw, str) or raw not in _PUNCTUATIONS_SET
    ):
        return _validate_manifest(manifest, label).text_id
    raw = get("full_stop", missing)
    if raw is not missing and (not isinstance(raw, str) or raw not in _FULL_STOPS_SET):
        return _validate_manifest(manifest, label).text_id
    text_id = get("text_id", "")
    if not isinstance(text_id, str) or not text_id:
        return _validate_manifest(manifest, label).text_id
    raw = get("text_type", missing)
    if raw is not missing and not isinstance(raw, str):
        return _validate_manifest(manifest, label).text_id
    raw = get("title", missing)
    if raw is not missing and not isinstance(raw, str):
        return _validate_manifest(manifest, label).text_id
    raw = get("source", missing)
    if raw is not missing and not isinstance(raw, str):
        return _validate_manifest(manifest, label).text_id
    raw = get("edition", missing)
    if raw is not missing and not isinstance(raw, str):
        return _validate_manifest(manifest, label).text_id
    raw = get("era", missing)
    if raw is not missing and not isinstance(raw, str):
        return _validate_manifest(manifest, label).text_id
    raw = get("year", missing)
    if raw is not missing and raw is not None:
        if (
            isinstance(raw, bool)
            or not isinstance(raw, int)
            or not -_MAX_SAFE_YEAR <= raw <= _MAX_SAFE_YEAR
        ):
            return _validate_manifest(manifest, label).text_id
    raw = get("year_end", missing)
    if raw is not missing and raw is not None:
        if (
            isinstance(raw, bool)
            or not isinstance(raw, int)
            or not -_MAX_SAFE_YEAR <= raw <= _MAX_SAFE_YEAR
        ):
            return _validate_manifest(manifest, label).text_id
    raw = get("note_open", missing)
    if raw is not missing and raw is not None and (not isinstance(raw, str) or not raw):
        return _validate_manifest(manifest, label).text_id
    raw = get("note_close", missing)
    if raw is not missing and raw is not None and (not isinstance(raw, str) or not raw):
        return _validate_manifest(manifest, label).text_id
    raw = get("halfwidth_punctuation", missing)
    if raw is not missing and not isinstance(raw, bool):
        return _validate_manifest(manifest, label).text_id
    return text_id


def validate_bundle_record(record: Mapping[str, object], label: str) -> None:
    """Apply reader checks before encoding a flat, string-keyed release record."""
    if not isinstance(record.get("text"), str):
        raise InputError(f"{label}: text must be a string")
    _validate_manifest_id(record, label)


def _local_text(
    path: Path,
    reference: str,
    sha256: str | None,
    bom: bool,
    manifest: dict[str, object],
    where: str | None = None,
) -> LocalText:
    """A text with its manifest keys checked; `where` (a bundle line) names it in
    errors instead of the file."""
    label = where or path
    default_id = path.stem if where is None else ""
    get = manifest.get
    missing = _MISSING
    raw = get("range", missing)
    if raw is missing:
        range_: object = "excerpt"
    elif isinstance(raw, str) and raw in _RANGES_SET:
        range_ = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("boundary_start", missing)
    if raw is missing:
        start: object = "truncated"
    elif isinstance(raw, str) and raw in _TEXT_EDGES_SET:
        start = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("boundary_end", missing)
    if raw is missing:
        end: object = "truncated"
    elif isinstance(raw, str) and raw in _TEXT_EDGES_SET:
        end = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("punctuation", missing)
    if raw is missing:
        punctuation: object = "modern"
    elif isinstance(raw, str) and raw in _PUNCTUATIONS_SET:
        punctuation = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("full_stop", missing)
    if raw is missing:
        full_stop: object = "sentence"
    elif isinstance(raw, str) and raw in _FULL_STOPS_SET:
        full_stop = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw_id = get("text_id", missing)
    id_from_manifest = raw_id is not missing
    text_id = raw_id if id_from_manifest else default_id
    if not isinstance(text_id, str) or not text_id:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("text_type", missing)
    if raw is missing:
        text_type: object = "original"
    elif isinstance(raw, str):
        text_type = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("title", missing)
    if raw is missing:
        title: object = ""
    elif isinstance(raw, str):
        title = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("source", missing)
    if raw is missing:
        source: object = ""
    elif isinstance(raw, str):
        source = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("edition", missing)
    if raw is missing:
        edition: object = ""
    elif isinstance(raw, str):
        edition = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("era", missing)
    if raw is missing:
        era: object = ""
    elif isinstance(raw, str):
        era = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("year", missing)
    if raw is missing or raw is None:
        year: int | None = None
    elif (
        not isinstance(raw, bool)
        and isinstance(raw, int)
        and -_MAX_SAFE_YEAR <= raw <= _MAX_SAFE_YEAR
    ):
        year = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("year_end", missing)
    if raw is missing or raw is None:
        year_end: int | None = None
    elif (
        not isinstance(raw, bool)
        and isinstance(raw, int)
        and -_MAX_SAFE_YEAR <= raw <= _MAX_SAFE_YEAR
    ):
        year_end = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("note_open", missing)
    if raw is missing or raw is None:
        note_open: str | None = None
    elif isinstance(raw, str) and raw:
        note_open = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("note_close", missing)
    if raw is missing or raw is None:
        note_close: str | None = None
    elif isinstance(raw, str) and raw:
        note_close = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    raw = get("halfwidth_punctuation", missing)
    if raw is missing:
        halfwidth: object = False
    elif isinstance(raw, bool):
        halfwidth = raw
    else:
        _validate_manifest(manifest, label, default_id=default_id)
        raise AssertionError("unreachable")
    item = object.__new__(LocalText)
    _SET_PATH(item, path)
    _SET_TEXT_ID(item, text_id)
    _SET_REFERENCE(item, reference)
    _SET_RANGE(item, range_)
    _SET_BOUNDARY_START(item, start)
    _SET_BOUNDARY_END(item, end)
    _SET_PUNCTUATION(item, punctuation)
    _SET_FULL_STOP(item, full_stop)
    _SET_TEXT_TYPE(item, text_type)
    _SET_TITLE(item, title)
    _SET_SOURCE(item, source)
    _SET_EDITION(item, edition)
    _SET_SHA256(item, sha256)
    _SET_BOM(item, bom)
    _SET_ERA(item, era)
    _SET_YEAR(item, year)
    _SET_YEAR_END(item, year_end)
    _SET_NOTE_OPEN(item, note_open)
    _SET_NOTE_CLOSE(item, note_close)
    _SET_HALFWIDTH_PUNCTUATION(item, halfwidth)
    _SET_ID_FROM_MANIFEST(item, id_from_manifest)
    return item


@lru_cache(maxsize=64)
def _text_options_with_markers(
    options: Options, note_open: str, note_close: str
) -> Options:
    return replace(options, note_open=note_open, note_close=note_close)


def text_options(text: LocalText, options: Options) -> Options:
    """The run's normalization, with the note markers this text declares, if any."""
    if text.note_open is None and text.note_close is None:
        return options
    if text.note_open is None or text.note_close is None:
        raise InputError(f"{text.path}: manifest needs both note_open and note_close")
    if options.note_open == text.note_open and options.note_close == text.note_close:
        return options
    try:
        return _text_options_with_markers(options, text.note_open, text.note_close)
    except NormalizationError as error:
        raise InputError(f"{text.path}: {error}") from None


def manifest_path(path: Path) -> Path:
    return path.with_name(path.name + MANIFEST_SUFFIX)


def read_manifest_bytes(path: Path) -> bytes | None:
    sidecar = manifest_path(path)
    if not sidecar.exists():
        return None
    return sidecar.read_bytes()


def parse_manifest_bytes(sidecar: Path, data: bytes | None) -> dict[str, object]:
    if data is None:
        return {}
    try:
        # utf-8-sig accepts a manifest saved as "UTF-8 with BOM", like .txt inputs.
        return tomllib.loads(data.decode("utf-8-sig"))
    # Integer conversion can raise a plain ValueError before TOML parsing ends.
    except (ValueError, RecursionError) as error:
        raise InputError(f"{sidecar}: not a valid TOML manifest ({error})") from None


def _manifest(path: Path) -> dict[str, object]:
    sidecar = manifest_path(path)
    return parse_manifest_bytes(sidecar, read_manifest_bytes(path))
