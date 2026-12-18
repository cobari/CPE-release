"""Run review alignments in a worker process that a cancelled comparison ends."""

from __future__ import annotations

import atexit
import difflib
import multiprocessing
import pickle
import threading
from bisect import bisect_left
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.process import BaseProcess
from typing import Any

Opcodes = tuple[tuple[str, int, int, int, int], ...]

# How often a waiting comparison looks at its cancel event. Closing the dialog
# therefore ends the worker within about this long.
POLL_SECONDS = 0.05

# Inputs at or above this length on both sides use unique k-gram anchors to
# split long alignments into independent SequenceMatcher sub-intervals.
ANCHOR_MIN_LEN = 512
_ANCHOR_K_SIZES = (8, 6)
_MAX_ANCHOR_DEPTH = 3
# Half-edit-distance cap for linear-space Myers divide-and-conquer (up to
# 2,048 single-element edits get exact LCS; more diverged anchorless intervals
# fall back to bounded proportional SequenceMatcher windows so runtime stays
# linear in input length).
_MYERS_MAX_HALF_D = 1024

# Maximum concurrent worker processes for multi-witness collation (up to 3
# witnesses against one base text).
MAX_WORKERS = 3

# Primary worker state. One primary worker serves opcodes() calls and slot 0 of
# opcodes_many(). A comparison waiting for _LOCK is behind one whose cancel
# event the Api has already set when it started (see Api._begin_comparison), so
# the wait ends within about POLL_SECONDS.
_LOCK = threading.Lock()
_PROCESS: BaseProcess | None = None
_CONNECTION: Any = None


class ComparisonCancelled(Exception):
    """The comparison's cancel event was set before its alignment finished."""


class AlignmentWorkerError(Exception):
    """The worker process could not be started or stopped answering."""


class _BatchAborted(Exception):
    """Another alignment in the same parallel batch already failed."""


def _lis_pairs(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return a longest strictly increasing subsequence of (base, witness) indices."""
    if not pairs:
        return []
    tails: list[int] = []
    tail_indices: list[int] = []
    prev = [-1] * len(pairs)
    for idx, (_, wj) in enumerate(pairs):
        pos = bisect_left(tails, wj)
        if pos == len(tails):
            tails.append(wj)
            tail_indices.append(idx)
        else:
            tails[pos] = wj
            tail_indices[pos] = idx
        if pos > 0:
            prev[idx] = tail_indices[pos - 1]
    result: list[tuple[int, int]] = []
    cur = tail_indices[-1]
    while cur != -1:
        result.append(pairs[cur])
        cur = prev[cur]
    result.reverse()
    return result


def _find_anchors(
    base_keys: list[str],
    witness_keys: list[str],
    b_start: int,
    b_end: int,
    w_start: int,
    w_end: int,
    k: int,
) -> list[tuple[int, int, int]]:
    """Find non-overlapping monotonic (base_idx, witness_idx, length) anchors.

    An anchor starts from k-grams occurring exactly once in both sub-slices;
    LIS orders them monotonically, same-diagonal overlaps coalesce, and
    conflicting cross-diagonal overlaps are left to SequenceMatcher so anchor
    spans never overlap in either sequence.
    """
    b_len = b_end - b_start
    w_len = w_end - w_start
    if b_len < k or w_len < k:
        return []

    sub_base = base_keys[b_start:b_end]
    sub_witness = witness_keys[w_start:w_end]
    use_str = all(len(key) == 1 for key in sub_base) and all(
        len(key) == 1 for key in sub_witness
    )

    if use_str:
        b_seq: str | list[str] = "".join(sub_base)
        w_seq: str | list[str] = "".join(sub_witness)
        base_pos_str: dict[str, int] = {}
        assert isinstance(b_seq, str) and isinstance(w_seq, str)
        for i in range(b_len - k + 1):
            gram_s = b_seq[i : i + k]
            if gram_s in base_pos_str:
                base_pos_str[gram_s] = -1
            else:
                base_pos_str[gram_s] = i
        witness_pos_str: dict[str, int] = {}
        for j in range(w_len - k + 1):
            gram_s = w_seq[j : j + k]
            if base_pos_str.get(gram_s, -1) >= 0:
                if gram_s in witness_pos_str:
                    witness_pos_str[gram_s] = -1
                else:
                    witness_pos_str[gram_s] = j
        pairs = [
            (base_pos_str[gram_s], wj)
            for gram_s, wj in witness_pos_str.items()
            if wj >= 0
        ]
    else:
        base_pos_tup: dict[tuple[str, ...], int] = {}
        for i in range(b_len - k + 1):
            gram_t = tuple(sub_base[i : i + k])
            if gram_t in base_pos_tup:
                base_pos_tup[gram_t] = -1
            else:
                base_pos_tup[gram_t] = i
        witness_pos_tup: dict[tuple[str, ...], int] = {}
        for j in range(w_len - k + 1):
            gram_t = tuple(sub_witness[j : j + k])
            if base_pos_tup.get(gram_t, -1) >= 0:
                if gram_t in witness_pos_tup:
                    witness_pos_tup[gram_t] = -1
                else:
                    witness_pos_tup[gram_t] = j
        pairs = [
            (base_pos_tup[gram_t], wj)
            for gram_t, wj in witness_pos_tup.items()
            if wj >= 0
        ]

    if not pairs:
        return []
    pairs.sort()
    ordered = _lis_pairs(pairs)

    anchors: list[tuple[int, int, int]] = []
    for bi, wj in ordered:
        ab = b_start + bi
        aw = w_start + wj
        if not anchors:
            anchors.append((ab, aw, k))
            continue
        pb, pw, plen = anchors[-1]
        if aw - ab == pw - pb and ab <= pb + plen:
            new_len = ab + k - pb
            if new_len > plen:
                anchors[-1] = (pb, pw, new_len)
        elif ab >= pb + plen and aw >= pw + plen:
            anchors.append((ab, aw, k))
        # Overlapping cross-diagonal anchors are dropped so the small overlap
        # region is resolved by SequenceMatcher without double-covering keys.
    return anchors


def _append_opcode(
    out: list[tuple[str, int, int, int, int]],
    tag: str,
    i1: int,
    i2: int,
    j1: int,
    j2: int,
) -> None:
    """Append an opcode while preserving contiguity and coalescing neighbors."""
    if i1 == i2 and j1 == j2:
        return
    if not out:
        out.append((tag, i1, i2, j1, j2))
        return
    prev_tag, pi1, _pi2, pj1, _pj2 = out[-1]
    if tag == "equal":
        if prev_tag == "equal":
            out[-1] = ("equal", pi1, i2, pj1, j2)
        else:
            out.append(("equal", i1, i2, j1, j2))
        return
    if prev_tag != "equal":
        if pi1 == i2:
            merged_tag = "insert"
        elif pj1 == j2:
            merged_tag = "delete"
        else:
            merged_tag = "replace"
        out[-1] = (merged_tag, pi1, i2, pj1, j2)
    else:
        out.append((tag, i1, i2, j1, j2))


def _emit_sequence_matcher(
    base_keys: list[str],
    witness_keys: list[str],
    b_start: int,
    b_end: int,
    w_start: int,
    w_end: int,
    out: list[tuple[str, int, int, int, int]],
) -> None:
    sub_base = base_keys[b_start:b_end]
    sub_witness = witness_keys[w_start:w_end]
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, sub_base, sub_witness, autojunk=False
    ).get_opcodes():
        _append_opcode(out, tag, b_start + i1, b_start + i2, w_start + j1, w_start + j2)


def _align_chunked(
    base_keys: list[str],
    witness_keys: list[str],
    b_start: int,
    b_end: int,
    w_start: int,
    w_end: int,
    out: list[tuple[str, int, int, int, int]],
) -> None:
    """Align a highly diverged anchorless interval in bounded proportional windows."""
    b_len = b_end - b_start
    w_len = w_end - w_start
    chunks = max(
        (b_len + ANCHOR_MIN_LEN - 1) // ANCHOR_MIN_LEN,
        (w_len + ANCHOR_MIN_LEN - 1) // ANCHOR_MIN_LEN,
    )
    if chunks <= 1:
        _emit_sequence_matcher(
            base_keys, witness_keys, b_start, b_end, w_start, w_end, out
        )
        return
    prev_b = b_start
    prev_w = w_start
    for step in range(1, chunks + 1):
        next_b = b_start + (b_len * step) // chunks
        next_w = w_start + (w_len * step) // chunks
        _emit_sequence_matcher(
            base_keys, witness_keys, prev_b, next_b, prev_w, next_w, out
        )
        prev_b = next_b
        prev_w = next_w


def _myers_middle_snake(
    base_keys: list[str],
    witness_keys: list[str],
    b0: int,
    b1: int,
    w0: int,
    w1: int,
    max_d: int,
) -> tuple[int, int, int, int] | None:
    """Find the middle snake (sx, sy, ex, ey) of a shortest edit script, or None."""
    n = b1 - b0
    m = w1 - w0
    delta = n - m
    odd = (delta & 1) != 0
    offset = max_d + 1
    size = 2 * max_d + 3
    vf = [0] * size
    vb = [0] * size
    for d in range(max_d + 1):
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and vf[offset + k - 1] < vf[offset + k + 1]):
                x = vf[offset + k + 1]
            else:
                x = vf[offset + k - 1] + 1
            y = x - k
            x0 = x
            while x < n and y < m and base_keys[b0 + x] == witness_keys[w0 + y]:
                x += 1
                y += 1
            vf[offset + k] = x
            if odd and delta - (d - 1) <= k <= delta + (d - 1):
                if (
                    x + vb[offset + delta - k] >= n
                    and x0 <= n
                    and x <= n
                    and 0 <= x0 - k <= m
                    and 0 <= y <= m
                ):
                    return (b0 + x0, w0 + (x0 - k), b0 + x, w0 + y)
        for c in range(-d, d + 1, 2):
            if c == -d or (c != d and vb[offset + c - 1] < vb[offset + c + 1]):
                u = vb[offset + c + 1]
            else:
                u = vb[offset + c - 1] + 1
            v = u - c
            u0 = u
            while u < n and v < m and base_keys[b1 - 1 - u] == witness_keys[w1 - 1 - v]:
                u += 1
                v += 1
            vb[offset + c] = u
            if not odd and -d <= delta - c <= d:
                if (
                    vf[offset + delta - c] + u >= n
                    and u0 <= n
                    and u <= n
                    and 0 <= u0 - c <= m
                    and 0 <= v <= m
                ):
                    return (b1 - u, w1 - v, b1 - u0, w1 - (u0 - c))
    return None


def _align_myers(
    base_keys: list[str],
    witness_keys: list[str],
    b_start: int,
    b_end: int,
    w_start: int,
    w_end: int,
    out: list[tuple[str, int, int, int, int]],
) -> None:
    """Linear-space Myers O((N+M)D) divide-and-conquer aligner with bounded fallback."""
    prefix = 0
    max_prefix = min(b_end - b_start, w_end - w_start)
    while (
        prefix < max_prefix
        and base_keys[b_start + prefix] == witness_keys[w_start + prefix]
    ):
        prefix += 1
    if prefix:
        _append_opcode(
            out, "equal", b_start, b_start + prefix, w_start, w_start + prefix
        )
        b_start += prefix
        w_start += prefix

    suffix = 0
    max_suffix = min(b_end - b_start, w_end - w_start)
    while (
        suffix < max_suffix
        and base_keys[b_end - 1 - suffix] == witness_keys[w_end - 1 - suffix]
    ):
        suffix += 1
    mid_b_end = b_end - suffix
    mid_w_end = w_end - suffix

    n = mid_b_end - b_start
    m = mid_w_end - w_start
    if n == 0 and m == 0:
        pass
    elif n == 0:
        _append_opcode(out, "insert", b_start, mid_b_end, w_start, mid_w_end)
    elif m == 0:
        _append_opcode(out, "delete", b_start, mid_b_end, w_start, mid_w_end)
    elif n == 1:
        key = base_keys[b_start]
        match_j = -1
        for j in range(w_start, mid_w_end):
            if witness_keys[j] == key:
                match_j = j
                break
        if match_j >= 0:
            _append_opcode(out, "insert", b_start, b_start, w_start, match_j)
            _append_opcode(out, "equal", b_start, mid_b_end, match_j, match_j + 1)
            _append_opcode(out, "insert", mid_b_end, mid_b_end, match_j + 1, mid_w_end)
        else:
            _append_opcode(out, "replace", b_start, mid_b_end, w_start, mid_w_end)
    elif m == 1:
        key = witness_keys[w_start]
        match_i = -1
        for i in range(b_start, mid_b_end):
            if base_keys[i] == key:
                match_i = i
                break
        if match_i >= 0:
            _append_opcode(out, "delete", b_start, match_i, w_start, w_start)
            _append_opcode(out, "equal", match_i, match_i + 1, w_start, mid_w_end)
            _append_opcode(out, "delete", match_i + 1, mid_b_end, mid_w_end, mid_w_end)
        else:
            _append_opcode(out, "replace", b_start, mid_b_end, w_start, mid_w_end)
    else:
        max_d = min((n + m + 1) // 2, _MYERS_MAX_HALF_D)
        snake = _myers_middle_snake(
            base_keys, witness_keys, b_start, mid_b_end, w_start, mid_w_end, max_d
        )
        if snake is None or (
            snake[0] == b_start
            and snake[1] == w_start
            and snake[2] == mid_b_end
            and snake[3] == mid_w_end
        ):
            _align_chunked(
                base_keys, witness_keys, b_start, mid_b_end, w_start, mid_w_end, out
            )
        else:
            sx, sy, ex, ey = snake
            _align_myers(base_keys, witness_keys, b_start, sx, w_start, sy, out)
            if ex > sx:
                _append_opcode(out, "equal", sx, ex, sy, ey)
            _align_myers(base_keys, witness_keys, ex, mid_b_end, ey, mid_w_end, out)

    if suffix:
        _append_opcode(out, "equal", mid_b_end, b_end, mid_w_end, w_end)


def _align_interval(
    base_keys: list[str],
    witness_keys: list[str],
    b_start: int,
    b_end: int,
    w_start: int,
    w_end: int,
    depth: int,
    out: list[tuple[str, int, int, int, int]],
) -> None:
    if b_start == b_end and w_start == w_end:
        return
    if b_start == b_end:
        _append_opcode(out, "insert", b_start, b_end, w_start, w_end)
        return
    if w_start == w_end:
        _append_opcode(out, "delete", b_start, b_end, w_start, w_end)
        return
    b_len = b_end - b_start
    w_len = w_end - w_start
    if b_len == w_len and base_keys[b_start:b_end] == witness_keys[w_start:w_end]:
        _append_opcode(out, "equal", b_start, b_end, w_start, w_end)
        return

    anchors: list[tuple[int, int, int]] = []
    if (
        b_len >= ANCHOR_MIN_LEN
        and w_len >= ANCHOR_MIN_LEN
        and depth < _MAX_ANCHOR_DEPTH
    ):
        for k in _ANCHOR_K_SIZES:
            anchors = _find_anchors(
                base_keys, witness_keys, b_start, b_end, w_start, w_end, k
            )
            if anchors:
                break

    if not anchors:
        if b_len >= ANCHOR_MIN_LEN and w_len >= ANCHOR_MIN_LEN:
            _align_myers(base_keys, witness_keys, b_start, b_end, w_start, w_end, out)
        else:
            _emit_sequence_matcher(
                base_keys, witness_keys, b_start, b_end, w_start, w_end, out
            )
        return

    cur_b = b_start
    cur_w = w_start
    for ab, aw, alen in anchors:
        _align_interval(base_keys, witness_keys, cur_b, ab, cur_w, aw, depth + 1, out)
        _append_opcode(out, "equal", ab, ab + alen, aw, aw + alen)
        cur_b = ab + alen
        cur_w = aw + alen
    _align_interval(base_keys, witness_keys, cur_b, b_end, cur_w, w_end, depth + 1, out)


def sequence_opcodes(base_keys: list[str], witness_keys: list[str]) -> Opcodes:
    """difflib opcodes for two key lists; the in-process and worker paths share it.

    Long inputs (both lengths >= ANCHOR_MIN_LEN) are segmented on unique k-gram
    anchors ordered by LIS before running SequenceMatcher(autojunk=False) on
    each gap; short inputs or anchorless inputs run SequenceMatcher directly.
    """
    # autojunk=False keeps frequent classical function words in alignment.
    if len(base_keys) < ANCHOR_MIN_LEN or len(witness_keys) < ANCHOR_MIN_LEN:
        return tuple(
            difflib.SequenceMatcher(
                None, base_keys, witness_keys, autojunk=False
            ).get_opcodes()
        )
    if base_keys == witness_keys:
        size = len(base_keys)
        return (("equal", 0, size, 0, size),) if size else ()
    out: list[tuple[str, int, int, int, int]] = []
    _align_interval(
        base_keys, witness_keys, 0, len(base_keys), 0, len(witness_keys), 0, out
    )
    return tuple(out)


def _serve(connection: Any) -> None:
    try:
        while True:
            try:
                base_keys, witness_keys = connection.recv()
            except EOFError:
                return
            connection.send(sequence_opcodes(base_keys, witness_keys))
    finally:
        connection.close()


def _stop_process(process: BaseProcess | None) -> None:
    if process is None:
        return
    if process.pid is not None:
        if process.is_alive():
            process.terminate()
        process.join(timeout=1)
        if process.is_alive():
            process.kill()
            process.join(timeout=1)
    if not process.is_alive():
        try:
            process.close()
        except ValueError:
            pass


def _spawn_worker() -> tuple[BaseProcess, Any]:
    # spawn is the only start method on Windows and in the frozen executable,
    # where it relaunches the executable; cpe/gui/__main__.py calls
    # multiprocessing.freeze_support() so that relaunch serves _serve
    # instead of opening a second window.
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_serve, args=(child,), daemon=True)
    try:
        process.start()
    except BaseException:
        parent.close()
        raise
    finally:
        child.close()
    return process, parent


class _WorkerSlot:
    """An isolated worker process serving one parallel witness slot."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.process: BaseProcess | None = None
        self.connection: Any = None

    def stop(self) -> None:
        connection = self.connection
        self.connection = None
        process = self.process
        self.process = None
        try:
            if connection is not None:
                connection.close()
        finally:
            _stop_process(process)

    def _ensure(self) -> Any:
        if self.process is not None and not self.process.is_alive():
            self.stop()
        if self.process is None:
            process, parent = _spawn_worker()
            self.connection = parent
            self.process = process
        return self.connection

    def run(
        self,
        base_keys: list[str],
        witness_keys: list[str],
        cancel: threading.Event,
        abort: threading.Event | None = None,
    ) -> Opcodes:
        with self.lock:
            if cancel.is_set():
                raise ComparisonCancelled
            if abort is not None and abort.is_set():
                raise _BatchAborted
            try:
                connection = self._ensure()
                connection.send((base_keys, witness_keys))
                while not connection.poll(POLL_SECONDS):
                    if cancel.is_set():
                        raise ComparisonCancelled
                    if abort is not None and abort.is_set():
                        raise _BatchAborted
                result: Opcodes = connection.recv()
            except (
                OSError,
                EOFError,
                RuntimeError,
                pickle.PickleError,
                ValueError,
            ) as error:
                self.stop()
                raise AlignmentWorkerError(str(error)) from error
            except BaseException:
                self.stop()
                raise
        return result


_EXTRA_SLOTS: tuple[_WorkerSlot, ...] = tuple(
    _WorkerSlot() for _ in range(MAX_WORKERS - 1)
)


def _stop_primary() -> None:
    global _PROCESS, _CONNECTION
    connection = _CONNECTION
    _CONNECTION = None
    process = _PROCESS
    _PROCESS = None
    try:
        if connection is not None:
            connection.close()
    finally:
        _stop_process(process)


def _stop() -> None:
    _stop_primary()
    for slot in _EXTRA_SLOTS:
        with slot.lock:
            slot.stop()


def _ensure_worker() -> Any:
    global _PROCESS, _CONNECTION
    if _PROCESS is not None and not _PROCESS.is_alive():
        _stop_primary()
    if _PROCESS is None:
        process, parent = _spawn_worker()
        _CONNECTION = parent
        _PROCESS = process
    return _CONNECTION


def _opcodes_primary(
    base_keys: list[str],
    witness_keys: list[str],
    cancel: threading.Event,
    abort: threading.Event | None = None,
) -> Opcodes:
    with _LOCK:
        if cancel.is_set():
            raise ComparisonCancelled
        if abort is not None and abort.is_set():
            raise _BatchAborted
        try:
            connection = _ensure_worker()
            connection.send((base_keys, witness_keys))
            while not connection.poll(POLL_SECONDS):
                if cancel.is_set():
                    raise ComparisonCancelled
                if abort is not None and abort.is_set():
                    raise _BatchAborted
            result: Opcodes = connection.recv()
        except (
            OSError,
            EOFError,
            RuntimeError,
            pickle.PickleError,
            ValueError,
        ) as error:
            _stop_primary()
            raise AlignmentWorkerError(str(error)) from error
        except BaseException:
            _stop_primary()
            raise
    return result


def opcodes(
    base_keys: list[str], witness_keys: list[str], cancel: threading.Event
) -> Opcodes:
    """sequence_opcodes computed in the worker, ended early when cancel is set.

    Cancelling terminates the worker, because difflib has no point inside one
    alignment where it could stop; the next call starts a new worker. Any
    failure also ends the worker, so a later call never reads a stale answer
    left in the pipe.
    """
    return _opcodes_primary(base_keys, witness_keys, cancel)


_DEFAULT_OPCODES = opcodes


def opcodes_many(
    pairs: Sequence[tuple[list[str], list[str]]],
    cancel: threading.Event,
) -> list[Opcodes]:
    """Compute sequence_opcodes for multiple pairs concurrently across workers.

    Uses up to MAX_WORKERS isolated worker processes in parallel (slot 0 shares
    the primary worker; slots 1..MAX_WORKERS-1 use dedicated _WorkerSlot
    instances). Preserves deterministic input order, respects cancellation, and
    stops sibling slots if any slot fails.
    """
    if cancel.is_set():
        raise ComparisonCancelled
    if not pairs:
        return []
    if len(pairs) == 1:
        base_keys, witness_keys = pairs[0]
        return [opcodes(base_keys, witness_keys, cancel)]

    use_patched = opcodes is not _DEFAULT_OPCODES
    abort = threading.Event()
    results: list[Opcodes | None] = [None] * len(pairs)
    first_error: BaseException | None = None
    error_lock = threading.Lock()

    def _run_one(idx: int, base_keys: list[str], witness_keys: list[str]) -> None:
        nonlocal first_error
        try:
            if use_patched:
                if cancel.is_set():
                    raise ComparisonCancelled
                if abort.is_set():
                    raise _BatchAborted
                res = opcodes(base_keys, witness_keys, cancel)
            else:
                slot_idx = idx % MAX_WORKERS
                if slot_idx == 0:
                    res = _opcodes_primary(base_keys, witness_keys, cancel, abort)
                else:
                    res = _EXTRA_SLOTS[slot_idx - 1].run(
                        base_keys, witness_keys, cancel, abort
                    )
            results[idx] = res
        except _BatchAborted:
            return
        except BaseException as exc:
            abort.set()
            with error_lock:
                if first_error is None or isinstance(exc, ComparisonCancelled):
                    first_error = exc

    max_workers = min(MAX_WORKERS, len(pairs))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(_run_one, idx, base_keys, witness_keys)
            for idx, (base_keys, witness_keys) in enumerate(pairs)
        ]
        for future in futures:
            future.result()

    if cancel.is_set():
        raise ComparisonCancelled
    if first_error is not None:
        raise first_error

    final: list[Opcodes] = []
    for res in results:
        assert res is not None
        final.append(res)
    return final


def _shutdown() -> None:
    with _LOCK:
        _stop_primary()
    for slot in _EXTRA_SLOTS:
        with slot.lock:
            slot.stop()


atexit.register(_shutdown)
