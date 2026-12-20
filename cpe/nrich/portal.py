"""Share request spacing across search routes on portal.nrich.go.kr."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from cpe.cancellation import Checkpoint, pause
from cpe.http import RequestBudgetMixin


class PortalRequests:
    """Serialize actual network requests while keeping each route's own cap."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._lock = threading.Lock()
        self._last: float | None = None
        self._clock = clock
        self._sleep = sleep

    @contextmanager
    def slot(
        self,
        client: RequestBudgetMixin,
        checkpoint: Checkpoint,
        *,
        network: bool,
    ) -> Iterator[None]:
        # A fixture's simulated time must never delay or advance live traffic.
        if (
            not network
            or client.clock is not self._clock
            or client.sleep is not self._sleep
        ):
            yield
            return
        if checkpoint is None:
            self._lock.acquire()
        else:
            checkpoint()
            while not self._lock.acquire(timeout=0.1):
                checkpoint()
        try:
            if self._last is not None:
                wait = 1.0 - (self._clock() - self._last)
                if wait > 0:
                    pause(wait, self._sleep, checkpoint)
            # Reserve the route's call only after the cancellable host wait.
            # A failed HTTP request still spends its slot and starts the interval.
            before = client.calls
            try:
                yield
            finally:
                if client.calls > before:
                    self._last = client._last
        finally:
            self._lock.release()


requests = PortalRequests()
