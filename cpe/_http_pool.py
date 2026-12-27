"""Bounded idle connections for public, direct requests through urllib."""

from __future__ import annotations

import http.client
import select
import ssl
import threading
import time
import urllib.error
import urllib.request
import weakref
from collections.abc import Callable
from typing import Any, cast

# Keep the local upper bound aligned with cpe/http.py _OPENER_TRUST_REFRESH_SECONDS.
_IDLE_SECONDS = 30.0
_MAX_IDLE = 8
_PoolKey = tuple[type[http.client.HTTPConnection], str, ssl.SSLContext | None, int]


def _idle_seconds(keep_alive: str) -> float:
    """A server hint can shorten the pool lifetime but cannot extend it."""
    seconds = _IDLE_SECONDS
    for field in keep_alive.split(","):
        name, _, value = field.partition("=")
        name = name.strip().lower()
        if name not in {"timeout", "max"}:
            continue
        value = value.strip()
        if len(value) > 9 or not value.isascii() or not value.isdecimal():
            return 0.0
        amount = int(value)
        if amount <= 1:
            return 0.0
        if name == "timeout":
            # Leave a second for transit and scheduling before the peer closes.
            seconds = min(seconds, amount - 1.0)
    return seconds


def _discard(connection: http.client.HTTPConnection) -> None:
    try:
        connection.close()
    except OSError:
        # An already broken idle socket must not fail another caller's request.
        pass


def _close_items(
    items: dict[_PoolKey, tuple[float, http.client.HTTPConnection]],
) -> None:
    connections = list(items.values())
    items.clear()
    for _, connection in connections:
        _discard(connection)


class _IdleConnections:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[_PoolKey, tuple[float, http.client.HTTPConnection]] = {}
        weakref.finalize(self, _close_items, self._items)

    def close(self) -> None:
        with self._lock:
            items = list(self._items.values())
            self._items.clear()
        for _, connection in items:
            _discard(connection)

    def take(
        self, key: _PoolKey, *, timeout: float | None = None
    ) -> http.client.HTTPConnection | None:
        with self._lock:
            now = time.monotonic()
            for old_key, (expiry, connection) in tuple(self._items.items()):
                if expiry <= now:
                    del self._items[old_key]
                    _discard(connection)
            item = self._items.pop(key, None)
        if item is None:
            return None
        connection = item[1]
        sock = connection.sock
        reusable = False
        try:
            if sock is not None:
                sock.settimeout(timeout)
                # Readable idle sockets can contain EOF, a TLS alert, or data
                # outside the previous response's declared body.
                reusable = (
                    not (isinstance(sock, ssl.SSLSocket) and sock.pending())
                    and not select.select([sock], [], [], 0)[0]
                )
        except InterruptedError:
            raise
        except (OSError, ValueError):
            pass
        finally:
            if not reusable:
                _discard(connection)
        return connection if reusable else None

    def put(
        self,
        key: _PoolKey,
        connection: http.client.HTTPConnection,
        *,
        deadline: float | None = None,
    ) -> None:
        with self._lock:
            now = time.monotonic()
            if deadline is not None and deadline <= now:
                _discard(connection)
                return
            previous = self._items.pop(key, None)
            if previous is None and len(self._items) >= _MAX_IDLE:
                previous = self._items.pop(next(iter(self._items)))
            expiry = now + _IDLE_SECONDS
            if deadline is not None:
                expiry = min(expiry, deadline)
            self._items[key] = (expiry, connection)
        if previous is not None:
            _discard(previous[1])


_idle = _IdleConnections()


class _PooledResponse(http.client.HTTPResponse):
    release: Callable[[bool], None] | None = None
    _read_failed: bool = False

    def read(self, amt: int | None = None) -> bytes:
        try:
            return super().read(amt)
        except BaseException:
            self._read_failed = True
            raise

    def read1(self, n: int = -1) -> bytes:
        try:
            return super().read1(n)
        except BaseException:
            self._read_failed = True
            raise

    def readinto(self, b: Any) -> int:
        try:
            return super().readinto(b)
        except BaseException:
            self._read_failed = True
            raise

    def close(self) -> None:
        release = self.release
        self.release = None
        try:
            reusable = release is not None and self._fully_read()
            super().close()
        except BaseException:
            if release is not None:
                release(False)
            raise
        if release is not None:
            release(reusable)

    def _fully_read(self) -> bool:
        if (
            self._read_failed
            or self.status != 200
            or self.version != 11
            or self.will_close
            or not self.isclosed()
        ):
            return False
        lengths = self.headers.get_all("Content-Length", [])
        transfer_encodings = self.headers.get_all("Transfer-Encoding", [])
        if transfer_encodings:
            # Reuse chunked framing only when there is a single unambiguous
            # chunked transfer coding without Content-Length or Trailer headers
            # and http.client drained cleanly through the zero-length chunk;
            # otherwise unread or ambiguous framing could desynchronize the next
            # response on the same socket.
            encoding = (
                transfer_encodings[0].strip(" \t").lower()
                if len(transfer_encodings) == 1
                else ""
            )
            return (
                not lengths
                and "Trailer" not in self.headers
                and encoding == "chunked"
                and self.chunked is True
                and self.chunk_left is None
            )
        length = lengths[0].strip(" \t") if len(lengths) == 1 else ""
        return length.isascii() and length.isdigit() and self.length == 0


class PooledHttpHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Keep urllib's proxy, redirect, HTTP error and request preparation handlers."""

    def __init__(
        self,
        context: ssl.SSLContext | None,
        trust_generation: int,
        *,
        pool: _IdleConnections | None = None,
        allow_cookies: bool = False,
    ) -> None:
        if allow_cookies and pool is None:
            raise ValueError("allow_cookies requires an isolated pool")
        super().__init__(context=context)
        self._trust_context = context
        self._trust_generation = trust_generation
        # Keep None for the shared pool so monkeypatching module-level _idle works.
        self._pool = pool
        self._unpooled_headers = (
            _ISOLATED_UNPOOLED_HEADERS if allow_cookies else _UNPOOLED_HEADERS
        )

    def do_open(
        self,
        http_class: Any,
        req: urllib.request.Request,
        **connection_options: Any,
    ) -> http.client.HTTPResponse:
        host = req.host
        header_items = req.header_items()
        headers = {name.title(): value for name, value in header_items}
        host_headers = [value for name, value in header_items if name.lower() == "host"]
        method = req.get_method()
        data = req.data
        body: bytes | None = None
        if method == "GET":
            if data is not None or "Content-Length" in headers:
                return super().do_open(http_class, req, **connection_options)
        elif method == "POST":
            if not isinstance(data, (bytes, bytearray)):
                return super().do_open(http_class, req, **connection_options)
            body = bytes(data) if isinstance(data, bytearray) else data
            lengths = [
                value
                for name, value in header_items
                if name.lower() == "content-length"
            ]
            if len(lengths) > 1 or (lengths and lengths[0] != str(len(body))):
                return super().do_open(http_class, req, **connection_options)
        else:
            return super().do_open(http_class, req, **connection_options)

        if (
            not host
            or req.has_proxy()
            or getattr(req, "_tunnel_host", None)
            or len(host_headers) != 1
            or host_headers[0].lower() != host.lower()
            or self._unpooled_headers.intersection(headers)
        ):
            return super().do_open(http_class, req, **connection_options)

        pool = _idle if self._pool is None else self._pool
        https = http_class is http.client.HTTPSConnection
        key = (
            http_class,
            host.lower(),
            self._trust_context if https else None,
            self._trust_generation if https else 0,
        )
        timeout = req.timeout
        connection = pool.take(key, timeout=timeout)
        if connection is None:
            connection_type = cast(type[http.client.HTTPConnection], http_class)
            connection = connection_type(host, timeout=timeout, **connection_options)
            connection.response_class = _PooledResponse
        try:
            try:
                # From this point the peer may have received the request.
                # Replaying it here would bypass the caller's budget and pacing.
                connection.request(method, req.selector, body=body, headers=headers)
            except OSError as error:
                raise urllib.error.URLError(error) from error
            response = cast(_PooledResponse, connection.getresponse())
            # A slow consumer may release a body well after the peer went idle.
            deadline = time.monotonic() + _idle_seconds(
                response.getheader("Keep-Alive", "")
            )
        except BaseException:
            _discard(connection)
            raise

        def release(reusable: bool) -> None:
            if reusable and connection.sock is not None:
                pool.put(key, connection, deadline=deadline)
            else:
                connection.close()

        if connection.sock is not None:
            response.release = release
        response.url = req.full_url
        response.msg = response.reason  # type: ignore[assignment]  # urllib API.
        return response


_ISOLATED_UNPOOLED_HEADERS = frozenset(
    {
        "Authorization",
        "Connection",
        "Expect",
        "Proxy-Authorization",
        "Transfer-Encoding",
        "Upgrade",
    }
)
_UNPOOLED_HEADERS = _ISOLATED_UNPOOLED_HEADERS | frozenset({"Cookie", "Cookie2"})
