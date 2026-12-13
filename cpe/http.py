"""Shared HTTP safety helpers: Content-Length bounds and restricted redirects."""

from __future__ import annotations

import http.client
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from cpe._http_pool import PooledHttpHandler, _IdleConnections
from cpe.cancellation import pause

_OPENER_TRUST_REFRESH_SECONDS = 30
_DEFAULT_BUILD_OPENER = urllib.request.build_opener


class UnsafeRedirectError(urllib.error.URLError):
    """Raised when a URL or HTTP redirect violates host, scheme or syntax rules."""


@lru_cache(maxsize=2)
def _cached_relaxed_tls_context(strict_flag: int) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if strict_flag:
        context.verify_flags &= ~strict_flag
    return context


def relaxed_tls_context(*, strict_flag: int | None = None) -> ssl.SSLContext:
    """Shared SSL context clearing X.509 strictness while keeping CA/hostname checks."""
    flag = getattr(ssl, "VERIFY_X509_STRICT", 0) if strict_flag is None else strict_flag
    return _cached_relaxed_tls_context(flag)


def has_unsafe_query_chars(text: str) -> bool:
    """Return True if text contains ASCII control characters or unpaired surrogates."""
    return any(
        ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or ord(char) == 0x7F
        for char in text
    )


def content_length(value: object, maximum: int) -> int | None:
    """Return a bounded byte count, or None when no length was supplied."""
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value.strip(" \t")):
        raise ValueError("invalid Content-Length")
    digits = value.strip(" \t").lstrip("0") or "0"
    limit = str(maximum)
    if len(digits) > len(limit) or (len(digits) == len(limit) and digits > limit):
        raise OverflowError("declared response exceeds size limit")
    return int(digits)


def read_bounded_response(response: Any, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` from a response after checking Content-Length."""
    headers = getattr(response, "headers", None)
    total = (
        content_length(headers.get("Content-Length"), max_bytes)
        if headers is not None
        else None
    )
    data: bytes = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise OverflowError("response exceeds size limit")
    if total is not None and len(data) != total:
        expected = total - len(data) if len(data) < total else None
        raise http.client.IncompleteRead(data, expected)
    return data


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Restrict redirects by host, scheme, userinfo, port, and redirect count."""

    max_redirections = 5
    max_repeats = 4

    def __init__(
        self,
        *,
        allowed_hosts: Iterable[str],
        require_https: bool = True,
        max_redirects: int = 5,
    ) -> None:
        self._allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self._require_https = require_https
        self._max_redirects = max_redirects
        # Override HTTPRedirectHandler's class-level cap on this instance.
        self.max_redirections = max_redirects  # type: ignore[misc]
        self._hops: weakref.WeakKeyDictionary[urllib.request.Request, int] = (
            weakref.WeakKeyDictionary()
        )

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        visited = getattr(req, "redirect_dict", None)
        dict_count = sum(visited.values()) if isinstance(visited, dict) else 0
        hops = max(self._hops.get(req, 0), dict_count)
        if hops >= self._max_redirects:
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        try:
            current_scheme = urllib.parse.urlsplit(req.full_url).scheme.lower()
            parts = urllib.parse.urlsplit(newurl)
            port = parts.port
        except ValueError:
            raise UnsafeRedirectError(f"malformed redirect URL: {newurl}") from None
        scheme = parts.scheme.lower()
        allowed_schemes = (
            ("https",)
            if self._require_https or current_scheme == "https"
            else ("http", "https")
        )
        host = (parts.hostname or "").lower()
        allowed_port = (None, 443) if scheme == "https" else (None, 80)
        if (
            scheme not in allowed_schemes
            or host not in self._allowed_hosts
            or parts.username is not None
            or parts.password is not None
            or port not in allowed_port
        ):
            raise UnsafeRedirectError(f"disallowed redirect: {newurl}")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            self._hops[req] = hops + 1
            self._hops[redirected] = hops + 1
        return redirected


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects by returning None from redirect_request."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def has_xml_dtd_or_entity(data: bytes | str) -> bool:
    """Return whether raw XML input declares a DOCTYPE or ENTITY."""
    if isinstance(data, bytes):
        lowered_bytes = data.lower()
        return b"<!doctype" in lowered_bytes or b"<!entity" in lowered_bytes
    lowered_text = data.lower()
    return "<!doctype" in lowered_text or "<!entity" in lowered_text


def _has_custom_tls_env() -> bool:
    return any(
        name in os.environ
        for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE")
    )


def build_safe_opener(
    *,
    allowed_hosts: Iterable[str],
    require_https: bool = True,
    max_redirects: int = 5,
    context: ssl.SSLContext | None = None,
    extra_handlers: Iterable[urllib.request.BaseHandler] = (),
    redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None,
    isolated_pool: bool = False,
) -> urllib.request.OpenerDirector:
    """Build an opener with SafeRedirectHandler and optional TLS/cookie handlers."""
    redirect: urllib.request.HTTPRedirectHandler = (
        SafeRedirectHandler(
            allowed_hosts=allowed_hosts,
            require_https=require_https,
            max_redirects=max_redirects,
        )
        if redirect_handler is None
        else redirect_handler()
    )
    return _build_opener(redirect, context, extra_handlers, isolated_pool=isolated_pool)


def _build_opener(
    redirect: urllib.request.HTTPRedirectHandler,
    context: ssl.SSLContext | None,
    extra_handlers: Iterable[urllib.request.BaseHandler],
    *,
    isolated_pool: bool = False,
) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = list(extra_handlers)
    if (
        isolated_pool
        and urllib.request.build_opener is _DEFAULT_BUILD_OPENER
        and not _has_custom_tls_env()
    ):
        handlers.append(
            PooledHttpHandler(
                context,
                0,
                pool=_IdleConnections(),
                allow_cookies=True,
            )
        )
    elif context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers, redirect)


def _new_stateless_opener(
    hosts: frozenset[str],
    require_https: bool,
    max_redirects: int,
    context: ssl.SSLContext | None,
    proxies: tuple[tuple[str, str], ...],
    trust_generation: int,
    redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None,
) -> tuple[urllib.request.OpenerDirector, urllib.request.HTTPRedirectHandler]:
    redirect: urllib.request.HTTPRedirectHandler = (
        SafeRedirectHandler(
            allowed_hosts=hosts,
            require_https=require_https,
            max_redirects=max_redirects,
        )
        if redirect_handler is None
        else redirect_handler()
    )
    proxy = urllib.request.ProxyHandler(dict(proxies))
    transport = PooledHttpHandler(context, trust_generation)
    return urllib.request.build_opener(proxy, transport, redirect), redirect


class _StatelessOpeners(threading.local):
    def __init__(self) -> None:
        # Opener handlers own mutable request state. Only reuse on one thread.
        self._cache: Any = lru_cache(maxsize=16)(_new_stateless_opener)

    def get(
        self,
        hosts: frozenset[str],
        require_https: bool,
        max_redirects: int,
        context: ssl.SSLContext | None,
        proxies: tuple[tuple[str, str], ...],
        trust_generation: int,
        redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None,
    ) -> tuple[urllib.request.OpenerDirector, urllib.request.HTTPRedirectHandler]:
        result: tuple[
            urllib.request.OpenerDirector, urllib.request.HTTPRedirectHandler
        ] = self._cache(
            hosts,
            require_https,
            max_redirects,
            context,
            proxies,
            trust_generation,
            redirect_handler,
        )
        return result


_stateless_openers = _StatelessOpeners()


def open_url(
    request: urllib.request.Request | str,
    *,
    timeout: float,
    allowed_hosts: Iterable[str],
    require_https: bool = True,
    max_redirects: int = 5,
    context: ssl.SSLContext | None = None,
    extra_handlers: Iterable[urllib.request.BaseHandler] = (),
    redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None,
) -> Any:
    """Open an HTTP(S) request enforcing redirect restrictions on host/scheme."""
    hosts = frozenset(item.lower() for item in allowed_hosts)
    target = (
        request.full_url if isinstance(request, urllib.request.Request) else request
    )
    try:
        parts = urllib.parse.urlsplit(target)
        port = parts.port
    except ValueError:
        raise UnsafeRedirectError(f"malformed URL: {target}") from None
    scheme = parts.scheme.lower()
    allowed_schemes = ("https",) if require_https else ("http", "https")
    host = (parts.hostname or "").lower()
    allowed_port = (None, 443) if scheme == "https" else (None, 80)
    if (
        scheme not in allowed_schemes
        or host not in hosts
        or parts.username is not None
        or parts.password is not None
        or port not in allowed_port
    ):
        raise UnsafeRedirectError(f"disallowed URL: {target}")
    # Every dispatch goes through the restricted opener, whatever has replaced
    # urllib.request.urlopen. Tests and the manual recorder fake or measure
    # OpenerDirector.open instead; a fallback to plain urlopen here would follow
    # redirects to any host, scheme or port without a hop cap.
    handlers = tuple(extra_handlers)
    # Custom handlers may own cookies or auth, explicit CA overrides can change
    # in place, and tests may replace build_opener. Leave those on fresh openers.
    if (
        handlers
        or _has_custom_tls_env()
        or urllib.request.build_opener is not _DEFAULT_BUILD_OPENER
    ):
        opener = build_safe_opener(
            allowed_hosts=hosts,
            require_https=require_https,
            max_redirects=max_redirects,
            context=context,
            extra_handlers=handlers,
            redirect_handler=redirect_handler,
        )
    else:
        proxies = tuple(sorted(urllib.request.getproxies().items()))
        # Recreate default HTTPS handlers periodically to pick up system trust edits.
        generation = (
            int(time.monotonic() // _OPENER_TRUST_REFRESH_SECONDS)
            if context is None
            else 0
        )
        opener, redirect = _stateless_openers.get(
            hosts,
            require_https,
            max_redirects,
            context,
            proxies,
            generation,
            redirect_handler,
        )
        if isinstance(redirect, SafeRedirectHandler) and isinstance(
            request, urllib.request.Request
        ):
            redirect._hops.pop(request, None)
    return opener.open(request, timeout=timeout)


class RateLimitedSession:
    """Shared request spacing, session call cap, and bounded HTTP response reader."""

    def __init__(
        self,
        *,
        user_agent: str,
        max_bytes: int,
        cap_error: type[BaseException],
        transport_error: Callable[[str], BaseException],
        transport: Callable[[urllib.request.Request, float], bytes] | None = None,
        min_interval: float = 1.0,
        max_calls: int = 30,
        timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        lock: Any = None,
    ) -> None:
        self.transport = transport
        self.min_interval = max(1.0, min_interval)
        self.max_calls = max_calls
        self.timeout = timeout
        self.clock = clock
        self.sleep = sleep
        self.calls = 0
        self._last: float | None = None
        self._lock: Any = threading.RLock() if lock is None else lock
        self._user_agent = user_agent
        self._max_bytes = max_bytes
        self._cap_error = cap_error
        self._transport_error = transport_error

    def ensure_capacity(self, needed: int = 1) -> None:
        """Raise cap_error unless at least ``needed`` calls remain in the budget."""
        if self.max_calls - self.calls < needed:
            raise self._cap_error()

    def send(
        self,
        request: urllib.request.Request,
        *,
        open_response: Callable[[urllib.request.Request, float], Any],
        checkpoint: Callable[[], None] | None = None,
        lock: Any = None,
        transport: Callable[[urllib.request.Request, float], bytes] | None = None,
    ) -> bytes:
        """Send one request under the session lock with interval and size bounds."""
        active_lock = self._lock if lock is None else lock
        with active_lock:
            if self.calls >= self.max_calls:
                raise self._cap_error()
            if checkpoint is not None:
                checkpoint()
            if self._last is not None:
                wait = self.min_interval - (self.clock() - self._last)
                if wait > 0:
                    pause(wait, self.sleep, checkpoint)
            self._last = self.clock()
            self.calls += 1
            if not request.has_header("User-agent"):
                request.add_header("User-Agent", self._user_agent)
            active_transport = self.transport if transport is None else transport
            try:
                if active_transport is not None:
                    data = active_transport(request, self.timeout)
                else:
                    with open_response(request, self.timeout) as response:
                        data = read_bounded_response(response, self._max_bytes)
            except OverflowError:
                raise self._transport_error("search_large") from None
            except (OSError, http.client.HTTPException, ValueError) as error:
                raise self._transport_error("search_failed") from error
            if len(data) > self._max_bytes:
                raise self._transport_error("search_large")
            return data
