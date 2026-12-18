"""Character-level collation comparison for saved review candidates."""

from __future__ import annotations

import threading
import unicodedata
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from cpe.gui import compare_worker
from cpe.gui.compare_worker import ComparisonCancelled
from cpe.normalize.options import LINE_BREAKS, WHITESPACE, VariantTable, is_selector

# The longest text on either side of a comparison. A first comparison of long,
# different, low-variety texts grows roughly with the square of this limit per
# witness (up to a minute each at this value). The bridge methods
# (Api.compare_review_candidates, Api.compare_pasted_texts) pass a cancel event,
# and _alignment then runs every alignment of at least WORKER_MIN_CELLS in
# compare_worker, which Api.cancel_comparison ends by terminating the worker;
# review.js calls it when the dialog showing the comparison closes. Until then
# review.js run() keeps this one review call in flight, so raising the limit
# lengthens the wait during which other Review notebook actions are disabled.
MAX_COMPARE_CHARS = 20_000
# The size (base keys x witness keys) from which a cancellable alignment runs in
# the worker. Below it difflib finishes in about a tenth of a second even on
# two-character text, so passing the keys to another process would cost more
# than the wait it could cut short; at and above it, the alignment is what a
# closed dialog has to stop.
WORKER_MIN_CELLS = 1_000_000
MIN_COMPARE_CANDIDATES = 2
MAX_COMPARE_CANDIDATES = 4
MAX_DIVERGENCE_SITES = 500
_HIGHLIGHT_MARKERS = frozenset("【】〖〗")
_COMPARED_MARKS = frozenset("〃")
_ELLIPSIS = "…"
_SUBSTANTIVE_STATUSES = frozenset({"diff", "omit", "insert"})


def plain_source_text(marked_text: str) -> str:
    """Strip spec 11 display highlight markers while preserving escaped characters."""
    out: list[str] = []
    index = 0
    length = len(marked_text)
    while index < length:
        char = marked_text[index]
        if char == "\\" and index + 1 < length:
            index += 1
            out.append(marked_text[index])
        elif char not in _HIGHLIGHT_MARKERS:
            out.append(char)
        index += 1
    return "".join(out)


def is_ignored_for_diff(char: str) -> bool:
    """Whether a code point is punctuation, whitespace, or a variation selector."""
    # The ditto mark stands for a repeated character of the witness, so it is
    # compared as text (docs/decisions.md "The review comparison keeps the ditto
    # mark"). Ignoring it turns a 〃 / character correspondence into a false
    # insertion in the other witness.
    if char in _COMPARED_MARKS:
        return False
    return (
        unicodedata.category(char).startswith("P")
        or char.isspace()
        or char in WHITESPACE
        or char in LINE_BREAKS
        or is_selector(char)
    )


def _coalesce_spans(text: str, kinds: list[str]) -> list[dict[str, str]]:
    """Group consecutive characters sharing a diff kind without altering text."""
    if not text:
        return []
    spans: list[dict[str, str]] = []
    current_kind = kinds[0]
    start = 0
    for index in range(1, len(text)):
        if kinds[index] != current_kind:
            spans.append({"kind": current_kind, "text": text[start:index]})
            current_kind = kinds[index]
            start = index
    spans.append({"kind": current_kind, "text": text[start:]})
    return spans


def _tokenize_and_keys(
    text: str,
    *,
    ignore_punctuation: bool,
    variants: VariantTable | None,
    use_variants: bool,
) -> tuple[list[tuple[int, str]], list[str]]:
    if ignore_punctuation:
        tokens = [
            (idx, ch) for idx, ch in enumerate(text) if not is_ignored_for_diff(ch)
        ]
    else:
        tokens = list(enumerate(text))
    if use_variants:
        assert variants is not None
        keys = [variants.map.get(ch, ch) for _, ch in tokens]
    else:
        keys = [ch for _, ch in tokens]
    return tokens, keys


_Opcodes = tuple[tuple[str, int, int, int, int], ...]
_OPCODE_CACHE_SIZE = 32
_opcode_cache: OrderedDict[tuple[object, object], _Opcodes] = OrderedDict()
_opcode_cache_lock = threading.Lock()


def _keys_identity(keys: list[str]) -> object:
    """A compact value equal for two key lists exactly when the lists are equal.

    Keys are non-empty: one source code point, or a variant table value that
    may be longer. When every key is one code point the joined string alone
    decides the list; otherwise the key lengths are kept to split it back.
    """
    joined = "".join(keys)
    if len(joined) == len(keys):
        return joined
    return joined, tuple(len(key) for key in keys)


class _LocalBatchAborted(Exception):
    """Another in-process alignment in the same parallel batch already failed."""


def _cache_store(items: Sequence[tuple[tuple[object, object], _Opcodes]]) -> None:
    if not items:
        return
    with _opcode_cache_lock:
        for cache_key, opcodes in items:
            _opcode_cache[cache_key] = opcodes
            _opcode_cache.move_to_end(cache_key)
        while len(_opcode_cache) > _OPCODE_CACHE_SIZE:
            _opcode_cache.popitem(last=False)


def _alignment(
    base_keys: list[str],
    witness_keys: list[str],
    cancel: threading.Event | None = None,
) -> _Opcodes:
    """difflib opcodes for two key lists, shared across in-process and worker paths.

    SequenceMatcher(autojunk=False) is quadratic in the worst case, when a few
    characters dominate both texts. Long inputs (both lengths >=
    compare_worker.ANCHOR_MIN_LEN) use unique k-gram anchor segmentation inside
    compare_worker.sequence_opcodes before running SequenceMatcher on each gap;
    short or anchorless inputs run SequenceMatcher directly. Equal key lists
    align as one equal block (or nothing when empty), and results are kept per
    key-list pair so toggling a review option back or comparing the same pair
    again reuses the alignment. With a cancel event an alignment of
    WORKER_MIN_CELLS or more runs in compare_worker so setting the event stops
    it (ComparisonCancelled). The worker runs the same
    compare_worker.sequence_opcodes, so where it runs never changes the opcodes.
    """
    if cancel is not None and cancel.is_set():
        raise ComparisonCancelled
    if base_keys == witness_keys:
        size = len(base_keys)
        return (("equal", 0, size, 0, size),) if size else ()
    cache_key = (_keys_identity(base_keys), _keys_identity(witness_keys))
    with _opcode_cache_lock:
        cached = _opcode_cache.get(cache_key)
        if cached is not None:
            _opcode_cache.move_to_end(cache_key)
            return cached
    if cancel is not None and len(base_keys) * len(witness_keys) >= WORKER_MIN_CELLS:
        opcodes = compare_worker.opcodes(base_keys, witness_keys, cancel)
    else:
        opcodes = compare_worker.sequence_opcodes(base_keys, witness_keys)
    _cache_store(((cache_key, opcodes),))
    return opcodes


def _align_many(
    base_keys: list[str],
    witness_key_lists: Sequence[list[str] | None],
    cancel: threading.Event | None = None,
) -> list[_Opcodes | None]:
    """Align witness key lists against base_keys with caching and parallelism.

    Up to compare_worker.MAX_WORKERS distinct uncached witness alignments run
    concurrently (in worker processes when cancellable and >= WORKER_MIN_CELLS,
    or in a bounded thread pool otherwise) while preserving deterministic
    witness order and exact _opcode_cache reuse.
    """
    if cancel is not None and cancel.is_set():
        raise ComparisonCancelled

    results: list[_Opcodes | None] = [None] * len(witness_key_lists)
    base_id: object | None = None
    pending_keys: list[tuple[object, object]] = []
    pending_w_keys: dict[tuple[object, object], list[str]] = {}
    pending_slots: dict[tuple[object, object], list[int]] = {}

    for idx, w_keys in enumerate(witness_key_lists):
        if w_keys is None:
            continue
        if base_keys == w_keys:
            size = len(base_keys)
            results[idx] = (("equal", 0, size, 0, size),) if size else ()
            continue
        if base_id is None:
            base_id = _keys_identity(base_keys)
        cache_key = (base_id, _keys_identity(w_keys))
        if cache_key in pending_slots:
            pending_slots[cache_key].append(idx)
            continue
        with _opcode_cache_lock:
            cached = _opcode_cache.get(cache_key)
            if cached is not None:
                _opcode_cache.move_to_end(cache_key)
                results[idx] = cached
                continue
        pending_keys.append(cache_key)
        pending_w_keys[cache_key] = w_keys
        pending_slots[cache_key] = [idx]

    if not pending_keys:
        return results

    computed: dict[tuple[object, object], _Opcodes] = {}
    if len(pending_keys) == 1:
        cache_key = pending_keys[0]
        w_keys = pending_w_keys[cache_key]
        if cancel is not None and len(base_keys) * len(w_keys) >= WORKER_MIN_CELLS:
            computed[cache_key] = compare_worker.opcodes(base_keys, w_keys, cancel)
        else:
            computed[cache_key] = compare_worker.sequence_opcodes(base_keys, w_keys)
    else:
        local_keys: list[tuple[object, object]] = []
        worker_keys: list[tuple[object, object]] = []
        for cache_key in pending_keys:
            w_keys = pending_w_keys[cache_key]
            if len(base_keys) * len(w_keys) >= WORKER_MIN_CELLS:
                worker_keys.append(cache_key)
            else:
                local_keys.append(cache_key)

        if len(local_keys) == 1:
            if cancel is not None and cancel.is_set():
                raise ComparisonCancelled
            ck = local_keys[0]
            computed[ck] = compare_worker.sequence_opcodes(
                base_keys, pending_w_keys[ck]
            )
        elif len(local_keys) >= 2:
            abort = threading.Event()

            def _run_local(w_keys_item: list[str]) -> _Opcodes:
                if cancel is not None and cancel.is_set():
                    raise ComparisonCancelled
                if abort.is_set():
                    raise _LocalBatchAborted
                return compare_worker.sequence_opcodes(base_keys, w_keys_item)

            max_workers = min(compare_worker.MAX_WORKERS, len(local_keys))
            local_results: dict[tuple[object, object], _Opcodes] = {}
            first_error: BaseException | None = None
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_map = [
                    (ck, executor.submit(_run_local, pending_w_keys[ck]))
                    for ck in local_keys
                ]
                for ck, future in future_map:
                    try:
                        local_results[ck] = future.result()
                    except _LocalBatchAborted:
                        continue
                    except BaseException as exc:
                        abort.set()
                        if first_error is None or isinstance(exc, ComparisonCancelled):
                            first_error = exc
            if cancel is not None and cancel.is_set():
                raise ComparisonCancelled
            if first_error is not None:
                raise first_error
            computed.update(local_results)

        if worker_keys:
            worker_cancel = cancel if cancel is not None else threading.Event()
            worker_pairs = [(base_keys, pending_w_keys[ck]) for ck in worker_keys]
            worker_opcodes = compare_worker.opcodes_many(worker_pairs, worker_cancel)
            for ck, ops in zip(worker_keys, worker_opcodes, strict=True):
                computed[ck] = ops

    _cache_store([(ck, computed[ck]) for ck in pending_keys])
    for ck in pending_keys:
        ops = computed[ck]
        for slot_idx in pending_slots[ck]:
            results[slot_idx] = ops
    return results


def _advance_opcode_cursor(
    opcodes: Sequence[tuple[str, int, int, int, int]],
    cursor: int,
    start: int,
    end: int,
) -> int:
    """Advance an opcode index to the first entry relevant to [start, end)."""
    n_opcodes = len(opcodes)
    while cursor < n_opcodes:
        tag, i1, i2, _, _ = opcodes[cursor]
        if tag == "insert":
            if i1 < start or (start < end and i1 == start):
                cursor += 1
                continue
        elif i2 <= start:
            cursor += 1
            continue
        break
    return cursor


def _has_substantive_reading(
    opcodes: Sequence[tuple[str, int, int, int, int]],
    cursor: int,
    start: int,
    end: int,
) -> bool:
    """Return whether [start, end) contains any diff, omit, or insert reading."""
    n_opcodes = len(opcodes)
    if start == end:
        for k in range(cursor, n_opcodes):
            tag, i1, i2, _, _ = opcodes[k]
            if i1 > start:
                break
            if tag == "insert" and i1 == i2 == start:
                return True
        return False

    for k in range(cursor, n_opcodes):
        tag, i1, i2, _, _ = opcodes[k]
        if i1 >= end:
            break
        if tag == "insert":
            if start < i1 < end:
                return True
            continue
        if i2 <= start:
            continue
        if tag in ("delete", "replace"):
            return True
    return False


def _extract_witness_reading_from(
    opcodes: Sequence[tuple[str, int, int, int, int]],
    base_tokens: list[tuple[int, str]],
    witness_tokens: list[tuple[int, str]],
    use_variants: bool,
    start: int,
    end: int,
    cursor: int,
) -> dict[str, str]:
    """Reconstruct a witness's verbatim reading for [start, end) starting at cursor."""
    n_opcodes = len(opcodes)
    if start == end:
        for k in range(cursor, n_opcodes):
            tag, i1, i2, j1, j2 = opcodes[k]
            if i1 > start:
                break
            if tag == "insert" and i1 == i2 == start:
                return {
                    "status": "insert",
                    "text": "".join(ch for _, ch in witness_tokens[j1:j2]),
                }
        return {"status": "equal", "text": ""}

    pieces: list[str] = []
    has_variant = False
    has_diff = False

    for k in range(cursor, n_opcodes):
        tag, i1, i2, j1, j2 = opcodes[k]
        if i1 >= end:
            break
        if tag == "insert":
            if start < i1 < end:
                has_diff = True
                pieces.extend(ch for _, ch in witness_tokens[j1:j2])
            continue
        if i2 <= start:
            continue
        if tag == "equal":
            cs = max(i1, start)
            ce = min(i2, end)
            ws = j1 + (cs - i1)
            we = j1 + (ce - i1)
            for (_, bch), (_, wch) in zip(
                base_tokens[cs:ce], witness_tokens[ws:we], strict=True
            ):
                pieces.append(wch)
                if use_variants and bch != wch:
                    has_variant = True
        elif tag == "delete":
            has_diff = True
        elif tag == "replace":
            has_diff = True
            pieces.extend(ch for _, ch in witness_tokens[j1:j2])

    text = "".join(pieces)
    if has_diff:
        return {"status": "diff" if text else "omit", "text": text}
    if has_variant:
        return {"status": "variant", "text": text}
    return {"status": "equal", "text": text}


def compare_texts(
    left_text: str,
    right_text: str,
    *,
    ignore_punctuation: bool = False,
    variants: VariantTable | None = None,
    group_variants: bool = False,
) -> dict[str, Any]:
    """Compare two source strings character by character, preserving verbatim text."""
    if len(left_text) > MAX_COMPARE_CHARS or len(right_text) > MAX_COMPARE_CHARS:
        return {
            "available": False,
            "error": "compare_too_long",
            "max_chars": MAX_COMPARE_CHARS,
        }
    use_variants = bool(group_variants and variants is not None)
    left_tokens, left_keys = _tokenize_and_keys(
        left_text,
        ignore_punctuation=ignore_punctuation,
        variants=variants,
        use_variants=use_variants,
    )
    right_tokens, right_keys = _tokenize_and_keys(
        right_text,
        ignore_punctuation=ignore_punctuation,
        variants=variants,
        use_variants=use_variants,
    )

    left_kinds = [
        "ignored" if (ignore_punctuation and is_ignored_for_diff(ch)) else "equal"
        for ch in left_text
    ]
    right_kinds = [
        "ignored" if (ignore_punctuation and is_ignored_for_diff(ch)) else "equal"
        for ch in right_text
    ]

    equal_count = 0
    variant_count = 0
    left_only = 0
    right_only = 0

    for tag, i1, i2, j1, j2 in _alignment(left_keys, right_keys):
        if tag == "equal":
            for (li, lch), (ri, rch) in zip(
                left_tokens[i1:i2], right_tokens[j1:j2], strict=True
            ):
                if use_variants and lch != rch:
                    left_kinds[li] = "variant"
                    right_kinds[ri] = "variant"
                    variant_count += 1
                else:
                    left_kinds[li] = "equal"
                    right_kinds[ri] = "equal"
                    equal_count += 1
        elif tag == "delete":
            for li, _ in left_tokens[i1:i2]:
                left_kinds[li] = "delete"
                left_only += 1
        elif tag == "insert":
            for ri, _ in right_tokens[j1:j2]:
                right_kinds[ri] = "insert"
                right_only += 1
        elif tag == "replace":
            for li, _ in left_tokens[i1:i2]:
                left_kinds[li] = "delete"
                left_only += 1
            for ri, _ in right_tokens[j1:j2]:
                right_kinds[ri] = "insert"
                right_only += 1

    return {
        "available": True,
        "left_spans": _coalesce_spans(left_text, left_kinds),
        "right_spans": _coalesce_spans(right_text, right_kinds),
        "counts": {
            "equal": equal_count,
            "variant": variant_count,
            "left_only": left_only,
            "right_only": right_only,
            "ignored_left": len(left_text) - len(left_tokens),
            "ignored_right": len(right_text) - len(right_tokens),
        },
        "identical": left_only == 0 and right_only == 0 and variant_count == 0,
        "substantively_identical": left_only == 0 and right_only == 0,
        "ignore_punctuation": bool(ignore_punctuation),
        "group_variants": use_variants,
        "variant_table": (
            {"id": variants.id, "version": variants.version}
            if variants is not None
            else None
        ),
    }


def compare_texts_against_base(
    base_text: str,
    witness_texts: Sequence[str | None],
    *,
    ignore_punctuation: bool = False,
    variants: VariantTable | None = None,
    group_variants: bool = False,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Compare 1..3 witness strings against base_text, preserving verbatim text.

    Setting cancel stops the comparison with ComparisonCancelled (_alignment).
    """
    use_variants = bool(group_variants and variants is not None)
    variant_meta = (
        {"id": variants.id, "version": variants.version}
        if variants is not None
        else None
    )
    if len(base_text) > MAX_COMPARE_CHARS or any(
        isinstance(text, str) and len(text) > MAX_COMPARE_CHARS
        for text in witness_texts
    ):
        return {
            "available": False,
            "error": "compare_too_long",
            "max_chars": MAX_COMPARE_CHARS,
        }
    if not any(isinstance(text, str) and text for text in witness_texts):
        return {
            "available": False,
            "reason": "missing_source_text",
            "ignore_punctuation": bool(ignore_punctuation),
            "group_variants": use_variants,
            "variant_table": variant_meta,
        }

    base_tokens, base_keys = _tokenize_and_keys(
        base_text,
        ignore_punctuation=ignore_punctuation,
        variants=variants,
        use_variants=use_variants,
    )
    base_token_states = ["equal"] * len(base_tokens)

    raw_intervals: list[tuple[int, int]] = []
    insert_points: set[int] = set()
    witness_records: list[dict[str, Any]] = []
    witness_alignments: list[
        tuple[list[tuple[int, str]], Sequence[tuple[str, int, int, int, int]]] | None
    ] = []

    tokenized_witnesses: list[tuple[str, list[tuple[int, str]], list[str]] | None] = []
    for w_text in witness_texts:
        if not isinstance(w_text, str) or not w_text:
            tokenized_witnesses.append(None)
            continue
        w_tokens, w_keys = _tokenize_and_keys(
            w_text,
            ignore_punctuation=ignore_punctuation,
            variants=variants,
            use_variants=use_variants,
        )
        tokenized_witnesses.append((w_text, w_tokens, w_keys))

    aligned_opcodes_list = _align_many(
        base_keys,
        [item[2] if item is not None else None for item in tokenized_witnesses],
        cancel,
    )

    for w_pos, (tokenized, opcodes) in enumerate(
        zip(tokenized_witnesses, aligned_opcodes_list, strict=True)
    ):
        slot_index = w_pos + 1
        if tokenized is None or opcodes is None:
            witness_records.append(
                {
                    "index": slot_index,
                    "available": False,
                    "reason": "missing_source_text",
                }
            )
            witness_alignments.append(None)
            continue

        w_text, w_tokens, _w_keys = tokenized
        w_kinds = [
            "ignored" if (ignore_punctuation and is_ignored_for_diff(ch)) else "equal"
            for ch in w_text
        ]
        equal_count = 0
        variant_count = 0
        base_only = 0
        witness_only = 0

        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                for bi, ((_, bch), (ri, wch)) in enumerate(
                    zip(base_tokens[i1:i2], w_tokens[j1:j2], strict=True), start=i1
                ):
                    if use_variants and bch != wch:
                        w_kinds[ri] = "variant"
                        variant_count += 1
                        if base_token_states[bi] == "equal":
                            base_token_states[bi] = "variant"
                        raw_intervals.append((bi, bi + 1))
                    else:
                        w_kinds[ri] = "equal"
                        equal_count += 1
            elif tag == "delete":
                if i1 < i2:
                    raw_intervals.append((i1, i2))
                for bi in range(i1, i2):
                    base_token_states[bi] = "diff"
                    base_only += 1
            elif tag == "insert":
                insert_points.add(i1)
                for ri, _ in w_tokens[j1:j2]:
                    w_kinds[ri] = "insert"
                    witness_only += 1
            elif tag == "replace":
                if i1 < i2:
                    raw_intervals.append((i1, i2))
                for bi in range(i1, i2):
                    base_token_states[bi] = "diff"
                    base_only += 1
                for ri, _ in w_tokens[j1:j2]:
                    w_kinds[ri] = "insert"
                    witness_only += 1

        witness_alignments.append((w_tokens, opcodes))
        witness_records.append(
            {
                "index": slot_index,
                "available": True,
                "spans": _coalesce_spans(w_text, w_kinds),
                "counts": {
                    "equal": equal_count,
                    "variant": variant_count,
                    "base_only": base_only,
                    "witness_only": witness_only,
                    "ignored_base": len(base_text) - len(base_tokens),
                    "ignored_witness": len(w_text) - len(w_tokens),
                },
                "identical": (
                    base_only == 0 and witness_only == 0 and variant_count == 0
                ),
                "substantively_identical": base_only == 0 and witness_only == 0,
            }
        )

    base_kinds = [
        "ignored" if (ignore_punctuation and is_ignored_for_diff(ch)) else "equal"
        for ch in base_text
    ]
    base_diff_chars = 0
    base_variant_chars = 0
    for (li, _), state in zip(base_tokens, base_token_states, strict=True):
        if state == "diff":
            base_kinds[li] = "delete"
            base_diff_chars += 1
        elif state == "variant":
            base_kinds[li] = "variant"
            base_variant_chars += 1

    merged_spans: list[tuple[int, int]] = []
    for start, end in sorted(raw_intervals):
        if merged_spans and start <= merged_spans[-1][1]:
            prev_start, prev_end = merged_spans[-1]
            merged_spans[-1] = (prev_start, max(prev_end, end))
        else:
            merged_spans.append((start, end))

    standalone_inserts: list[tuple[int, int]] = []
    span_idx = 0
    n_spans = len(merged_spans)
    for point in sorted(insert_points):
        while span_idx < n_spans and merged_spans[span_idx][1] <= point:
            span_idx += 1
        if (
            span_idx < n_spans
            and merged_spans[span_idx][0] < point < merged_spans[span_idx][1]
        ):
            continue
        standalone_inserts.append((point, point))
    all_site_bounds = sorted([*merged_spans, *standalone_inserts])

    total_sites = len(all_site_bounds)
    sites_truncated = total_sites > MAX_DIVERGENCE_SITES
    substantive_sites = 0
    sites: list[dict[str, Any]] = []
    cursors = [0] * len(witness_alignments)

    for idx_site, (s, e) in enumerate(all_site_bounds):
        if cancel is not None and (idx_site & 63) == 0 and cancel.is_set():
            raise ComparisonCancelled

        if idx_site >= MAX_DIVERGENCE_SITES:
            for w_pos, alignment in enumerate(witness_alignments):
                if alignment is None:
                    continue
                _, aligned_opcodes = alignment
                cursor = _advance_opcode_cursor(aligned_opcodes, cursors[w_pos], s, e)
                cursors[w_pos] = cursor
                if _has_substantive_reading(aligned_opcodes, cursor, s, e):
                    substantive_sites += 1
                    break
            continue

        if s < e:
            src_start = base_tokens[s][0]
            src_end = base_tokens[e - 1][0] + 1
            base_slice = base_text[src_start:src_end]
        else:
            pos = base_tokens[s][0] if s < len(base_tokens) else len(base_text)
            src_start = pos
            src_end = pos
            base_slice = ""

        readings: list[dict[str, Any]] = []
        site_has_substantive = False
        for w_pos, alignment in enumerate(witness_alignments):
            slot_index = w_pos + 1
            if alignment is None:
                readings.append(
                    {"index": slot_index, "status": "unavailable", "text": ""}
                )
                continue
            w_tokens, aligned_opcodes = alignment
            cursor = _advance_opcode_cursor(aligned_opcodes, cursors[w_pos], s, e)
            cursors[w_pos] = cursor
            reading = _extract_witness_reading_from(
                aligned_opcodes, base_tokens, w_tokens, use_variants, s, e, cursor
            )
            if reading["status"] in _SUBSTANTIVE_STATUSES:
                site_has_substantive = True
            readings.append({"index": slot_index, **reading})

        if site_has_substantive:
            substantive_sites += 1

        sites.append(
            {
                "base_src": [src_start, src_end],
                "base_text": base_slice,
                "context_before": base_text[max(0, src_start - 2) : src_start],
                "context_after": base_text[src_end : min(len(base_text), src_end + 2)],
                "readings": readings,
            }
        )

    variant_only_sites = total_sites - substantive_sites
    base_spans = _coalesce_spans(base_text, base_kinds)
    compared_witness_count = sum(1 for item in witness_records if item["available"])
    unavailable_witness_count = len(witness_records) - compared_witness_count

    payload: dict[str, Any] = {
        "available": True,
        "base_index": 0,
        "base_spans": base_spans,
        "witnesses": witness_records,
        "sites": sites,
        "total_sites": total_sites,
        "sites_truncated": sites_truncated,
        "compared_witness_count": compared_witness_count,
        "unavailable_witness_count": unavailable_witness_count,
        "summary": {
            "total_sites": total_sites,
            "substantive_sites": substantive_sites,
            "variant_only_sites": variant_only_sites,
            "base_diff_chars": base_diff_chars,
            "base_variant_chars": base_variant_chars,
        },
        "identical": total_sites == 0,
        "substantively_identical": substantive_sites == 0,
        "ignore_punctuation": bool(ignore_punctuation),
        "group_variants": use_variants,
        "variant_table": variant_meta,
    }

    if len(witness_records) == 1 and witness_records[0]["available"]:
        w0 = witness_records[0]
        w0_counts = w0["counts"]
        payload["left_spans"] = base_spans
        payload["right_spans"] = w0["spans"]
        payload["counts"] = {
            "equal": w0_counts["equal"],
            "variant": w0_counts["variant"],
            "left_only": w0_counts["base_only"],
            "right_only": w0_counts["witness_only"],
            "ignored_left": w0_counts["ignored_base"],
            "ignored_right": w0_counts["ignored_witness"],
        }

    return payload


def _comparison_text(candidate: Mapping[str, Any], segment: str) -> str:
    """Return the saved excerpt without display marks added around source text."""
    text = plain_source_text(segment)
    # Local search prefixes and suffixes one display ellipsis at a truncated
    # segment edge (cpe/local/search.py). It is not source text; comparing it
    # would report a false difference against an untruncated witness.
    result = candidate.get("result")
    record = result.get("record") if isinstance(result, Mapping) else None
    edges = record.get("segment") if isinstance(record, Mapping) else None
    if isinstance(edges, Mapping):
        if edges.get("boundary_start") == "truncated" and text.startswith(_ELLIPSIS):
            text = text[1:]
        if edges.get("boundary_end") == "truncated" and text.endswith(_ELLIPSIS):
            text = text[:-1]
    return text


def compare_candidates(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    ignore_punctuation: bool = False,
    variants: VariantTable | None = None,
    group_variants: bool = False,
) -> dict[str, Any]:
    """Compare two saved review candidates when both carry saved local source text."""
    left_result = left.get("result")
    right_result = right.get("result")
    left_segment = (
        left_result.get("segment") if isinstance(left_result, Mapping) else None
    )
    right_segment = (
        right_result.get("segment") if isinstance(right_result, Mapping) else None
    )
    if (
        left.get("reference_only")
        or right.get("reference_only")
        or not isinstance(left_segment, str)
        or not left_segment
        or not isinstance(right_segment, str)
        or not right_segment
    ):
        return {
            "available": False,
            "reason": "missing_source_text",
            "ignore_punctuation": bool(ignore_punctuation),
            "group_variants": bool(group_variants and variants is not None),
            "variant_table": (
                {"id": variants.id, "version": variants.version}
                if variants is not None
                else None
            ),
        }
    return compare_texts(
        _comparison_text(left, left_segment),
        _comparison_text(right, right_segment),
        ignore_punctuation=ignore_punctuation,
        variants=variants,
        group_variants=group_variants,
    )


def _saved_plain_segment(candidate: Mapping[str, Any]) -> str | None:
    if candidate.get("reference_only"):
        return None
    result = candidate.get("result")
    segment = result.get("segment") if isinstance(result, Mapping) else None
    if not isinstance(segment, str) or not segment:
        return None
    return _comparison_text(candidate, segment)


def compare_candidates_many(
    candidates: Sequence[Mapping[str, Any]],
    *,
    ignore_punctuation: bool = False,
    variants: VariantTable | None = None,
    group_variants: bool = False,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Compare 2 to 4 saved candidates anchored on candidates[0] as base."""
    use_variants = bool(group_variants and variants is not None)
    variant_meta = (
        {"id": variants.id, "version": variants.version}
        if variants is not None
        else None
    )
    if len(candidates) < MIN_COMPARE_CANDIDATES:
        return {
            "available": False,
            "reason": "missing_source_text",
            "ignore_punctuation": bool(ignore_punctuation),
            "group_variants": use_variants,
            "variant_table": variant_meta,
        }
    base_plain = _saved_plain_segment(candidates[0])
    if base_plain is None:
        return {
            "available": False,
            "reason": "missing_source_text",
            "ignore_punctuation": bool(ignore_punctuation),
            "group_variants": use_variants,
            "variant_table": variant_meta,
        }
    witness_plains = [_saved_plain_segment(item) for item in candidates[1:]]
    return compare_texts_against_base(
        base_plain,
        witness_plains,
        ignore_punctuation=ignore_punctuation,
        variants=variants,
        group_variants=group_variants,
        cancel=cancel,
    )
