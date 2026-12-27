"""Evaluate standard-library regular expressions in a terminable worker."""

from __future__ import annotations

import atexit
import multiprocessing
import re
import threading
import time
from collections.abc import Sequence
from multiprocessing.process import BaseProcess
from typing import Any

from cpe.cancellation import Checkpoint

_LOCK = threading.Lock()
_PROCESS: BaseProcess | None = None
_CONNECTION: Any = None
TIMEOUT = 2.0
# Booting Python and importing this module takes seconds on a loaded machine and
# says nothing about the pattern, so TIMEOUT counts only after the worker's _READY.
START_TIMEOUT = 30.0
_READY = "ready"
_BATCH_MAX_ITEMS = 256
_BATCH_MAX_CHARS = 65_536


class WorkerStartError(OSError):
    """The worker process never became ready; no pattern has been evaluated.

    Callers that turn a regex failure into a query error must let this through:
    simplifying the regular expression cannot help.
    """


def _match_spans(pattern: re.Pattern[str], text: str) -> list[tuple[int, int]]:
    return [
        match.span() for match in pattern.finditer(text) if match.end() > match.start()
    ]


def _serve(connection: Any) -> None:
    try:
        try:
            connection.send(_READY)
        except OSError:
            return
        while True:
            try:
                request = connection.recv()
                if len(request) in (3, 4) and request[0] == "batch":
                    _, pattern, texts = request[:3]
                    flush_interval = request[3] if len(request) == 4 else 0.02
                    pending: list[list[tuple[int, int]]] = []
                    last_flush = time.monotonic()
                    failed = False
                    for item in texts:
                        try:
                            item_result = _match_spans(pattern, item)
                        except (re.error, RecursionError) as error:
                            pending.clear()
                            failed = True
                            connection.send((False, str(error)))
                            break
                        pending.append(item_result)
                        if time.monotonic() - last_flush >= flush_interval:
                            connection.send((True, pending))
                            pending = []
                            last_flush = time.monotonic()
                    if not failed and pending:
                        connection.send((True, pending))
                    continue
                try:
                    pattern, text = request
                    result: Any = _match_spans(pattern, text)
                except (re.error, RecursionError) as error:
                    connection.send((False, str(error)))
                else:
                    connection.send((True, result))
            except (EOFError, BrokenPipeError, OSError):
                return
    finally:
        connection.close()


def _stop() -> None:
    global _PROCESS, _CONNECTION
    if _CONNECTION is not None:
        try:
            _CONNECTION.close()
        finally:
            _CONNECTION = None
    if _PROCESS is not None:
        try:
            if _PROCESS.pid is not None:
                if _PROCESS.is_alive():
                    _PROCESS.terminate()
                _PROCESS.join(timeout=1)
                if _PROCESS.is_alive():
                    _PROCESS.kill()
                    _PROCESS.join(timeout=1)
            if not _PROCESS.is_alive():
                try:
                    _PROCESS.close()
                except ValueError:
                    pass
        finally:
            _PROCESS = None


def _is_ready(connection: Any, wait: float) -> bool:
    try:
        if not connection.poll(wait):
            return False
        message = connection.recv()
    except (EOFError, OSError) as error:
        raise WorkerStartError(
            "the regular expression worker exited at startup"
        ) from error
    if message != _READY:
        raise WorkerStartError("the regular expression worker sent no ready message")
    return True


def _wait_until_ready(
    process: BaseProcess, connection: Any, checkpoint: Checkpoint
) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while not _is_ready(connection, 0.05):
        if checkpoint:
            checkpoint()
        # On Windows a child that dies before unpickling its end of the pipe
        # never closes it, so the pipe alone would look like a slow start.
        if not process.is_alive():
            raise WorkerStartError("the regular expression worker exited at startup")
        if time.monotonic() >= deadline:
            raise WorkerStartError(
                "the regular expression worker did not start in time"
            )


def _ensure_worker(checkpoint: Checkpoint = None) -> Any:
    global _PROCESS, _CONNECTION
    if _PROCESS is not None and not _PROCESS.is_alive():
        _stop()
    if _PROCESS is None:
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=_serve, args=(child,), daemon=True)
        try:
            process.start()
        except BaseException as error:
            parent.close()
            if isinstance(error, OSError):
                raise WorkerStartError(
                    f"the regular expression worker did not start: {error}"
                ) from error
            raise
        finally:
            child.close()
        _CONNECTION = parent
        _PROCESS = process
        try:
            _wait_until_ready(process, parent, checkpoint)
        except BaseException:
            _stop()
            raise
    return _CONNECTION


def spans(
    pattern: re.Pattern[str],
    text: str,
    timeout: float = TIMEOUT,
    *,
    checkpoint: Checkpoint = None,
) -> list[tuple[int, int]]:
    """Preserve Python re semantics while bounding time spent on a source string."""
    if checkpoint:
        checkpoint()
    with _LOCK:
        try:
            connection = _ensure_worker(checkpoint)
            connection.send((pattern, text))
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("regular expression exceeded its time limit")
                if connection.poll(min(0.05, remaining)):
                    break
                if checkpoint:
                    checkpoint()
            ok, result = connection.recv()
            if not ok:
                raise ValueError(str(result))
            return list(result)
        except BaseException:
            _stop()
            raise


_ORIG_SPANS = spans


def spans_batch(
    pattern: re.Pattern[str],
    texts: Sequence[str],
    timeout: float = TIMEOUT,
    checkpoint: Checkpoint = None,
) -> list[list[tuple[int, int]]]:
    """Evaluate one regex across many segments with bounded chunk IPC overhead."""
    if not texts:
        return []
    chunks: list[list[str]] = []
    current: list[str] = []
    chars = 0
    for text in texts:
        if current and (
            len(current) >= _BATCH_MAX_ITEMS or chars + len(text) > _BATCH_MAX_CHARS
        ):
            chunks.append(current)
            current = []
            chars = 0
        current.append(text)
        chars += len(text)
    if current:
        chunks.append(current)

    results: list[list[tuple[int, int]]] = []
    for chunk in chunks:
        if checkpoint:
            checkpoint()
        with _LOCK:
            try:
                connection = _ensure_worker(checkpoint)
                flush_interval = min(0.02, timeout / 10)
                connection.send(("batch", pattern, chunk, flush_interval))
                received = 0
                while received < len(chunk):
                    if checkpoint:
                        checkpoint()
                    deadline = time.monotonic() + timeout
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                "regular expression exceeded its time limit"
                            )
                        if connection.poll(min(0.05, remaining)):
                            break
                        if checkpoint:
                            checkpoint()
                    ok, payload = connection.recv()
                    if not ok:
                        raise ValueError(str(payload))
                    if (
                        not isinstance(payload, list)
                        or not payload
                        or received + len(payload) > len(chunk)
                    ):
                        raise RuntimeError("regex worker protocol error")
                    for item_result in payload:
                        results.append(list(item_result))
                    received += len(payload)
            except BaseException:
                _stop()
                raise
    return results


def _shutdown() -> None:
    with _LOCK:
        _stop()


atexit.register(_shutdown)
