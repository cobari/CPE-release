"""Read local TXT inputs and their manifests (spec 1.3 and 7.1)."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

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


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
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


@dataclass(frozen=True)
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
    sha256: str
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
            digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()
            texts.append(_local_text(path, reference, digest, False, entry, where))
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
        digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()
        texts.append(_local_text(path, reference, digest, False, entry, where))
        entries.append(entry)
    return texts, entries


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
            parsed = _decode_and_parse_bundle_line(path, number, raw, decoder)
            if parsed is None:
                continue
            entry, _, where = parsed
            yield _validate_manifest_id(entry, where)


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


def _validate_manifest_id(manifest: Mapping[str, object], label: Path | str) -> str:
    """Validate a bundle record and return text_id without building a LocalText."""
    get = manifest.get
    range_ = get("range", "excerpt")
    if not isinstance(range_, str) or range_ not in _RANGES_SET:
        raise InputError(
            f"{label}: manifest range must be one of {_RANGES}: {range_!r}"
        )
    start = get("boundary_start", "truncated")
    if not isinstance(start, str) or start not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_start must be one of {_TEXT_EDGES}: {start!r}"
        )
    end = get("boundary_end", "truncated")
    if not isinstance(end, str) or end not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_end must be one of {_TEXT_EDGES}: {end!r}"
        )
    punctuation = get("punctuation", "modern")
    if not isinstance(punctuation, str) or punctuation not in _PUNCTUATIONS_SET:
        raise InputError(
            f"{label}: manifest punctuation must be one of "
            f"{_PUNCTUATIONS}: {punctuation!r}"
        )
    full_stop = get("full_stop", "sentence")
    if not isinstance(full_stop, str) or full_stop not in _FULL_STOPS_SET:
        raise InputError(
            f"{label}: manifest full_stop must be one of {_FULL_STOPS}: {full_stop!r}"
        )
    text_id = get("text_id", "")
    if not isinstance(text_id, str):
        raise InputError(f"{label}: manifest text_id must be a string: {text_id!r}")
    if not text_id:
        raise InputError(f"{label}: manifest text_id must not be empty")
    text_type = get("text_type", "original")
    if not isinstance(text_type, str):
        raise InputError(f"{label}: manifest text_type must be a string: {text_type!r}")
    title = get("title", "")
    if not isinstance(title, str):
        raise InputError(f"{label}: manifest title must be a string: {title!r}")
    source = get("source", "")
    if not isinstance(source, str):
        raise InputError(f"{label}: manifest source must be a string: {source!r}")
    edition = get("edition", "")
    if not isinstance(edition, str):
        raise InputError(f"{label}: manifest edition must be a string: {edition!r}")
    era = get("era", "")
    if not isinstance(era, str):
        raise InputError(f"{label}: manifest era must be a string: {era!r}")
    _manifest_year(get("year"), "year", label)
    _manifest_year(get("year_end"), "year_end", label)
    note_open = get("note_open")
    if note_open is not None and (not isinstance(note_open, str) or not note_open):
        raise InputError(
            f"{label}: manifest note_open must be a non-empty string: {note_open!r}"
        )
    note_close = get("note_close")
    if note_close is not None and (not isinstance(note_close, str) or not note_close):
        raise InputError(
            f"{label}: manifest note_close must be a non-empty string: {note_close!r}"
        )
    halfwidth = get("halfwidth_punctuation", False)
    if not isinstance(halfwidth, bool):
        raise InputError(
            f"{label}: manifest halfwidth_punctuation must be true or false: "
            f"{halfwidth!r}"
        )
    return text_id


def validate_bundle_record(record: Mapping[str, object], label: str) -> None:
    """Apply reader checks before encoding a flat, string-keyed release record."""
    if not isinstance(record.get("text"), str):
        raise InputError(f"{label}: text must be a string")
    _validate_manifest_id(record, label)


def _local_text(
    path: Path,
    reference: str,
    sha256: str,
    bom: bool,
    manifest: dict[str, object],
    where: str | None = None,
) -> LocalText:
    """A text with its manifest keys checked; `where` (a bundle line) names it in
    errors instead of the file."""
    label = where or path
    get = manifest.get
    range_ = get("range", "excerpt")
    if not isinstance(range_, str) or range_ not in _RANGES_SET:
        raise InputError(
            f"{label}: manifest range must be one of {_RANGES}: {range_!r}"
        )
    start = get("boundary_start", "truncated")
    if not isinstance(start, str) or start not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_start must be one of {_TEXT_EDGES}: {start!r}"
        )
    end = get("boundary_end", "truncated")
    if not isinstance(end, str) or end not in _TEXT_EDGES_SET:
        raise InputError(
            f"{label}: manifest boundary_end must be one of {_TEXT_EDGES}: {end!r}"
        )
    punctuation = get("punctuation", "modern")
    if not isinstance(punctuation, str) or punctuation not in _PUNCTUATIONS_SET:
        raise InputError(
            f"{label}: manifest punctuation must be one of "
            f"{_PUNCTUATIONS}: {punctuation!r}"
        )
    full_stop = get("full_stop", "sentence")
    if not isinstance(full_stop, str) or full_stop not in _FULL_STOPS_SET:
        raise InputError(
            f"{label}: manifest full_stop must be one of {_FULL_STOPS}: {full_stop!r}"
        )
    default_id = path.stem if where is None else ""
    text_id = get("text_id", default_id)
    if not isinstance(text_id, str):
        raise InputError(f"{label}: manifest text_id must be a string: {text_id!r}")
    if not text_id:
        raise InputError(f"{label}: manifest text_id must not be empty")
    text_type = get("text_type", "original")
    if not isinstance(text_type, str):
        raise InputError(f"{label}: manifest text_type must be a string: {text_type!r}")
    title = get("title", "")
    if not isinstance(title, str):
        raise InputError(f"{label}: manifest title must be a string: {title!r}")
    source = get("source", "")
    if not isinstance(source, str):
        raise InputError(f"{label}: manifest source must be a string: {source!r}")
    edition = get("edition", "")
    if not isinstance(edition, str):
        raise InputError(f"{label}: manifest edition must be a string: {edition!r}")
    era = get("era", "")
    if not isinstance(era, str):
        raise InputError(f"{label}: manifest era must be a string: {era!r}")
    year = _manifest_year(get("year"), "year", label)
    year_end = _manifest_year(get("year_end"), "year_end", label)
    note_open = get("note_open")
    if note_open is not None and (not isinstance(note_open, str) or not note_open):
        raise InputError(
            f"{label}: manifest note_open must be a non-empty string: {note_open!r}"
        )
    note_close = get("note_close")
    if note_close is not None and (not isinstance(note_close, str) or not note_close):
        raise InputError(
            f"{label}: manifest note_close must be a non-empty string: {note_close!r}"
        )
    halfwidth = get("halfwidth_punctuation", False)
    if not isinstance(halfwidth, bool):
        raise InputError(
            f"{label}: manifest halfwidth_punctuation must be true or false: "
            f"{halfwidth!r}"
        )
    return LocalText(
        path=path,
        text_id=text_id,
        reference=reference,
        range=range_,
        boundary_start=start,
        boundary_end=end,
        punctuation=punctuation,
        full_stop=full_stop,
        text_type=text_type,
        title=title,
        source=source,
        edition=edition,
        sha256=sha256,
        bom=bom,
        era=era,
        year=year,
        year_end=year_end,
        note_open=note_open,
        note_close=note_close,
        halfwidth_punctuation=halfwidth,
        id_from_manifest="text_id" in manifest,
    )


def text_options(text: LocalText, options: Options) -> Options:
    """The run's normalization, with the note markers this text declares, if any."""
    if text.note_open is None and text.note_close is None:
        return options
    if text.note_open is None or text.note_close is None:
        raise InputError(f"{text.path}: manifest needs both note_open and note_close")
    try:
        return replace(options, note_open=text.note_open, note_close=text.note_close)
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
