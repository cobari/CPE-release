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

_IDLE_SECONDS = 10.0
_MAX_IDLE = 8
_PoolKey = tuple[type[http.client.HTTPConnection], str, ssl.SSLContext | None, int]


def _close_items(
    items: dict[_PoolKey, tuple[float, http.client.HTTPConnection]],
) -> None:
    connections = list(items.values())
    items.clear()
    for _, connection in connections:
        try:
            connection.close()
        except OSError:
            pass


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
            try:
                connection.close()
            except OSError:
                pass

    def take(self, key: _PoolKey) -> http.client.HTTPConnection | None:
        with self._lock:
            now = time.monotonic()
            for old_key, (expiry, connection) in tuple(self._items.items()):
                if expiry <= now:
                    del self._items[old_key]
                    connection.close()
            item = self._items.pop(key, None)
        if item is None:
            return None
        connection = item[1]
        sock = connection.sock
        if sock is not None:
            try:
                # Readable idle sockets can contain EOF, a TLS alert, or data
                # outside the previous response's declared body.
                if (
                    not (isinstance(sock, ssl.SSLSocket) and sock.pending())
                    and not (select.select([sock], [], [], 0)[0])
                ):
                    return connection
            except (OSError, ValueError):
                pass
        connection.close()
        return None

    def put(self, key: _PoolKey, connection: http.client.HTTPConnection) -> None:
        with self._lock:
            previous = self._items.pop(key, None)
            if previous is None and len(self._items) >= _MAX_IDLE:
                previous = self._items.pop(next(iter(self._items)))
            self._items[key] = (time.monotonic() + _IDLE_SECONDS, connection)
        if previous is not None:
            previous[1].close()


_idle = _IdleConnections()


class _PooledResponse(http.client.HTTPResponse):
    release: Callable[[bool], None] | None = None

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
        lengths = self.headers.get_all("Content-Length", [])
        length = lengths[0].strip(" \t") if len(lengths) == 1 else ""
        return (
            self.status == 200
            and self.version == 11
            and not self.will_close
            and "Transfer-Encoding" not in self.headers
            and length.isascii()
            and length.isdigit()
            and self.length == 0
            and self.isclosed()
        )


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
        connection = pool.take(key)
        if connection is None:
            connection_type = cast(type[http.client.HTTPConnection], http_class)
            connection = connection_type(host, timeout=timeout, **connection_options)
            connection.response_class = _PooledResponse
        try:
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            try:
                connection.request(method, req.selector, body=body, headers=headers)
            except OSError as error:
                raise urllib.error.URLError(error) from error
            response = cast(_PooledResponse, connection.getresponse())
        except BaseException:
            connection.close()
            raise

        def release(reusable: bool) -> None:
            if reusable and connection.sock is not None:
                pool.put(key, connection)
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
