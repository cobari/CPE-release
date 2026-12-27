"""Shared HTTP safety helpers: Content-Length bounds and restricted redirects."""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from typing import Any

from cpe._http_pool import PooledHttpHandler, _IdleConnections
from cpe.cancellation import pause

_OPENER_TRUST_REFRESH_SECONDS = 30
_DEFAULT_TLS_LOCK = threading.Lock()
_DEFAULT_TLS_CONTEXTS: OrderedDict[int, ssl.SSLContext] = OrderedDict()
MAX_JSON_DEPTH = 128
# Bounds XML element nesting well below Python's recursion limit so malformed
# or hostile XML fails closed before recursive callers walk the tree.
MAX_XML_DEPTH = 128
_DEFAULT_BUILD_OPENER = urllib.request.build_opener
PUBLIC_REPOSITORY_URL = "https://github.com/cobari/CPE-release"
DEFAULT_USER_AGENT = (
    f"classic-pattern-explorer (research tool; {PUBLIC_REPOSITORY_URL})"
)


class UnsafeRedirectError(urllib.error.URLError):
    """Raised when a URL or HTTP redirect violates host, scheme or syntax rules."""


class SourceError(RuntimeError):
    """An online source failure; ``code`` is the message suffix shown for it.

    ``source_failed`` means that no usable answer arrived. A complete answer that
    CPE cannot read is ``source_layout`` or ``source_large``: telling the user to
    check the connection would hide that the source changed. ``source_busy`` means
    that the source asked CPE to wait before the next request.
    """

    def __init__(self, message: str = "", *, code: str = "source_failed") -> None:
        super().__init__(message)
        self.code = code


def received_error_code(error: Exception) -> str:
    """Classify a failure raised while sending a request or parsing its answer."""
    if isinstance(error, OverflowError):
        return "source_large"
    if isinstance(error, ValueError) and not isinstance(error, OSError):
        return "source_layout"
    return "source_failed"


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


def load_json_response(raw: bytes | str, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Parse JSON while capping container nesting before CPython recursion limits."""
    try:
        value = json.loads(raw)
    except RecursionError:
        raise ValueError("JSON nesting depth exceeded") from None
    if isinstance(value, (dict, list)):
        stack: list[tuple[dict[Any, Any] | list[Any], int]] = [(value, 1)]
        while stack:
            current, depth = stack.pop()
            if depth > max_depth:
                raise ValueError("JSON nesting depth exceeded")
            children = current.values() if isinstance(current, dict) else current
            for child in children:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
    return value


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
        reject_as_none: bool = False,
    ) -> None:
        self._allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self._require_https = require_https
        self._max_redirects = max_redirects
        self._reject_as_none = reject_as_none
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
            if self._reject_as_none:
                return None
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
            if self._reject_as_none:
                return None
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


# re.ASCII keeps the str rule identical to the bytes rule. Without it, Unicode
# case folding also reads U+0130 and U+0131 as "i" in "entity".
_XML_DECLARATION_BYTES = re.compile(rb"<!(?:doctype|entity)", re.IGNORECASE)
_XML_DECLARATION_TEXT = re.compile(r"<!(?:doctype|entity)", re.IGNORECASE | re.ASCII)


def has_xml_dtd_or_entity(data: bytes | str) -> bool:
    """Return whether raw XML input declares a DOCTYPE or ENTITY."""
    if isinstance(data, bytes):
        return _XML_DECLARATION_BYTES.search(data) is not None
    return _XML_DECLARATION_TEXT.search(data) is not None


class XmlDepthError(ET.ParseError):
    """Raised when XML nesting exceeds the configured max_depth."""


def _check_xml_depth(root: ET.Element, max_depth: int, *, check_tag: bool) -> None:
    """Validate element nesting depth iteratively without recursion."""
    if max_depth < 1:
        raise XmlDepthError("XML nesting exceeds limit")
    level: list[ET.Element] = [root]
    depth = 1
    while level:
        next_level: list[ET.Element] = []
        if check_tag:
            for elem in level:
                for child in elem:
                    if isinstance(child.tag, str):
                        next_level.append(child)
        else:
            for elem in level:
                next_level.extend(elem)
        if not next_level:
            return
        depth += 1
        if depth > max_depth:
            raise XmlDepthError("XML nesting exceeds limit")
        level = next_level


def parse_xml_bounded(
    document: bytes | str,
    *,
    max_depth: int = MAX_XML_DEPTH,
    insert_comments: bool = False,
    insert_pis: bool = False,
) -> ET.Element:
    """Parse XML through ET.fromstring with a strict element nesting cap.

    A str document is already decoded, so it is fed to the parser as str: expat
    then ignores the XML declaration's encoding. Re-encoding it to bytes would
    make expat honour a declared EUC-KR, Big5 or UTF-16 and reject text that
    ET.fromstring(str) accepts. Bytes keep the declared encoding.
    """
    if insert_comments or insert_pis:
        builder = ET.TreeBuilder(
            insert_comments=insert_comments,
            insert_pis=insert_pis,
        )
        root = ET.fromstring(document, parser=ET.XMLParser(target=builder))
        _check_xml_depth(root, max_depth, check_tag=True)
        return root
    root = ET.fromstring(document)
    _check_xml_depth(root, max_depth, check_tag=False)
    return root


def _default_tls_context(generation: int) -> ssl.SSLContext:
    """Return one shared read-only default SSLContext per trust generation.

    Serializes creation under _DEFAULT_TLS_LOCK so concurrent multi-source
    worker threads do not race on disk reads of the system CA bundle, and keeps
    at most two recent generations so superseded trust stores can be collected.
    """
    with _DEFAULT_TLS_LOCK:
        cached = _DEFAULT_TLS_CONTEXTS.get(generation)
        if cached is not None:
            _DEFAULT_TLS_CONTEXTS.move_to_end(generation)
            return cached
        context = ssl._create_default_https_context()
        _DEFAULT_TLS_CONTEXTS[generation] = context
        while len(_DEFAULT_TLS_CONTEXTS) > 2:
            _DEFAULT_TLS_CONTEXTS.popitem(last=False)
        return context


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
        generation = (
            int(time.monotonic() // _OPENER_TRUST_REFRESH_SECONDS)
            if context is None
            else 0
        )
        effective_context = (
            _default_tls_context(generation) if context is None else context
        )
        handlers.append(
            PooledHttpHandler(
                effective_context,
                generation,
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
        effective_context = (
            _default_tls_context(generation) if context is None else context
        )
        opener, redirect = _stateless_openers.get(
            hosts,
            require_https,
            max_redirects,
            effective_context,
            proxies,
            generation,
            redirect_handler,
        )
        if isinstance(redirect, SafeRedirectHandler) and isinstance(
            request, urllib.request.Request
        ):
            redirect._hops.pop(request, None)
    return opener.open(request, timeout=timeout)


def fetch_bounded_get(
    url: str,
    params: Mapping[str, Any],
    timeout: float,
    *,
    allowed_hosts: Iterable[str],
    max_bytes: int,
    require_https: bool = True,
    headers: Mapping[str, str] | None = None,
    context: ssl.SSLContext | None = None,
    redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None,
    on_overflow: Callable[[OverflowError], Exception] | None = None,
    on_http_error: Callable[[http.client.HTTPException], Exception] | None = None,
    on_value_error: Callable[[ValueError], Exception] | None = None,
    on_os_error: Callable[[OSError], Exception] | None = None,
) -> bytes:
    """Issue one bounded GET request through open_url with optional error mapping."""
    target = f"{url}?{urllib.parse.urlencode(params)}"
    request: str | urllib.request.Request = (
        urllib.request.Request(target, headers=dict(headers))
        if headers is not None
        else target
    )
    try:
        with open_url(
            request,
            timeout=timeout,
            allowed_hosts=allowed_hosts,
            require_https=require_https,
            context=context,
            redirect_handler=redirect_handler,
        ) as response:
            return read_bounded_response(response, max_bytes)
    except InterruptedError:
        raise
    except OverflowError as error:
        if on_overflow is not None:
            raise on_overflow(error) from None
        raise
    except http.client.HTTPException as error:
        if on_http_error is not None:
            raise on_http_error(error) from None
        raise
    except ValueError as error:
        if on_value_error is not None:
            raise on_value_error(error) from None
        raise
    except OSError as error:
        if on_os_error is not None:
            raise on_os_error(error) from None
        raise


Transport = Callable[[urllib.request.Request, float], bytes]
SEARCH_MIN_INTERVAL = 1.0
SEARCH_MAX_CALLS = 30
SEARCH_TIMEOUT = 30.0


class RequestBudget:
    """Thread-safe minimum interval, call cap, and cooperative pause budget."""

    def __init__(
        self,
        *,
        min_interval: float = SEARCH_MIN_INTERVAL,
        max_calls: int = SEARCH_MAX_CALLS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        lock: Any = None,
    ) -> None:
        # The 1 s spacing is a project safeguard, not a tuning knob: a smaller
        # value would send requests to the provider faster than that spacing.
        self.min_interval = max(1.0, min_interval)
        self.max_calls = max_calls
        self.clock = clock
        self.sleep = sleep
        self.calls = 0
        self._last: float | None = None
        self.lock: Any = threading.RLock() if lock is None else lock

    def ensure_capacity(
        self,
        needed: int = 1,
        *,
        cap_error: Callable[[], BaseException],
    ) -> None:
        """Raise cap_error unless at least ``needed`` calls remain in the budget."""
        if self.max_calls - self.calls < needed:
            raise cap_error()

    def acquire_locked(
        self,
        cap_error: Callable[[], BaseException],
        *,
        checkpoint: Callable[[], None] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        """Reserve one call while the caller holds ``self.lock``."""
        if checkpoint is not None:
            checkpoint()
        if self.calls >= self.max_calls:
            raise cap_error()
        if self._last is not None:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                pause(wait, self.sleep if sleep is None else sleep, checkpoint)
        self._last = self.clock()
        self.calls += 1

    def acquire(
        self,
        cap_error: Callable[[], BaseException],
        *,
        checkpoint: Callable[[], None] | None = None,
        sleep: Callable[[float], None] | None = None,
        lock: Any = None,
    ) -> None:
        """Acquire ``lock`` (or ``self.lock``) and reserve one call."""
        active_lock = self.lock if lock is None else lock
        with active_lock:
            self.acquire_locked(cap_error, checkpoint=checkpoint, sleep=sleep)


class RequestBudgetMixin:
    """Shared RequestBudget property forwarding and dataclass budget wiring."""

    min_interval: float
    max_calls: int
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    _budget: RequestBudget

    def _init_budget(
        self,
        *,
        min_interval: float,
        max_calls: int,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        lock: Any = None,
    ) -> None:
        self._budget = RequestBudget(
            min_interval=min_interval,
            max_calls=max_calls,
            clock=clock,
            sleep=sleep,
            lock=lock,
        )
        self.min_interval = self._budget.min_interval

    def __post_init__(self) -> None:
        self._init_budget(
            min_interval=self.min_interval,
            max_calls=self.max_calls,
            clock=self.clock,
            sleep=self.sleep,
        )

    @property
    def calls(self) -> int:
        return self._budget.calls

    @calls.setter
    def calls(self, value: int) -> None:
        self._budget.calls = value

    @property
    def _last(self) -> float | None:
        return self._budget._last

    @_last.setter
    def _last(self, value: float | None) -> None:
        self._budget._last = value

    @property
    def _lock(self) -> Any:
        return self._budget.lock

    @_lock.setter
    def _lock(self, value: Any) -> None:
        self._budget.lock = value


class RateLimitedSession(RequestBudgetMixin):
    """Shared request spacing, session call cap, and bounded HTTP response reader."""

    def __init__(
        self,
        *,
        user_agent: str,
        max_bytes: int,
        cap_error: type[BaseException],
        transport_error: Callable[[str], BaseException],
        transport: Transport | None = None,
        min_interval: float = SEARCH_MIN_INTERVAL,
        max_calls: int = SEARCH_MAX_CALLS,
        timeout: float = SEARCH_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        lock: Any = None,
    ) -> None:
        self._init_budget(
            min_interval=min_interval,
            max_calls=max_calls,
            clock=clock,
            sleep=sleep,
            lock=lock,
        )
        self.transport = transport
        self.max_calls = max_calls
        self.timeout = timeout
        self.clock = clock
        self.sleep = sleep
        self._user_agent = user_agent
        self._max_bytes = max_bytes
        self._cap_error = cap_error
        self._transport_error = transport_error

    def ensure_capacity(self, needed: int = 1) -> None:
        """Raise cap_error unless at least ``needed`` calls remain in the budget."""
        self._budget.ensure_capacity(needed, cap_error=self._cap_error)

    def send(
        self,
        request: urllib.request.Request,
        *,
        open_response: Callable[[urllib.request.Request, float], Any],
        checkpoint: Callable[[], None] | None = None,
        lock: Any = None,
        transport: Transport | None = None,
    ) -> bytes:
        """Send one request under the session lock with interval and size bounds."""
        active_lock = self._budget.lock if lock is None else lock
        with active_lock:
            self._budget.acquire_locked(self._cap_error, checkpoint=checkpoint)
            if not request.has_header("User-agent"):
                request.add_header("User-Agent", self._user_agent)
            active_transport = self.transport if transport is None else transport
            try:
                if active_transport is not None:
                    data = active_transport(request, self.timeout)
                else:
                    with open_response(request, self.timeout) as response:
                        data = read_bounded_response(response, self._max_bytes)
            except InterruptedError:
                raise
            except OverflowError:
                raise self._transport_error("search_large") from None
            except (OSError, http.client.HTTPException, ValueError) as error:
                raise self._transport_error("search_failed") from error
            if len(data) > self._max_bytes:
                raise self._transport_error("search_large")
            return data


class RateLimitedSearchClient:
    """Declarative base class for search clients backed by RateLimitedSession."""

    _user_agent: str
    _max_bytes: int
    _cap_error: type[BaseException]
    _transport_error: Callable[[str], BaseException]
    _allowed_hosts: tuple[str, ...] = ()
    _require_https: bool = True
    _max_redirects: int | None = None
    _redirect_handler: type[urllib.request.HTTPRedirectHandler] | None = None
    _reentrant_lock: bool = False
    _supports_opener: bool = False

    def _build_opener(self) -> urllib.request.OpenerDirector | None:
        return None

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        min_interval: float = SEARCH_MIN_INTERVAL,
        max_calls: int = SEARCH_MAX_CALLS,
        timeout: float = SEARCH_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self._lock: Any = (
            threading.RLock() if self._reentrant_lock else threading.Lock()
        )
        max_bytes = self._max_bytes
        module = sys.modules.get(type(self).__module__)
        if module is not None:
            for attr in ("MAX_RESPONSE_BYTES", "MAX_BYTES"):
                if hasattr(module, attr):
                    max_bytes = int(getattr(module, attr))
                    break
        self._session = RateLimitedSession(
            user_agent=self._user_agent,
            max_bytes=max_bytes,
            cap_error=self._cap_error,
            transport_error=self._transport_error,
            transport=transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
            lock=self._lock,
        )
        self.min_interval = self._session.min_interval
        self.max_calls = max_calls
        self.timeout = timeout
        self.clock = clock
        self.sleep = sleep
        if self._supports_opener:
            self._opener: urllib.request.OpenerDirector | None = (
                self._build_opener() if transport is None else None
            )

    @property
    def calls(self) -> int:
        return self._session.calls

    @calls.setter
    def calls(self, value: int) -> None:
        self._session.calls = value

    def _open_response(self, request: urllib.request.Request, timeout: float) -> Any:
        opener = getattr(self, "_opener", None)
        if opener is not None:
            return opener.open(request, timeout=timeout)
        if not self._allowed_hosts:
            raise AssertionError("search client has no opener or allowed_hosts")
        open_fn = getattr(sys.modules.get(type(self).__module__), "open_url", open_url)
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "allowed_hosts": self._allowed_hosts,
            "require_https": self._require_https,
        }
        if self._max_redirects is not None:
            kwargs["max_redirects"] = self._max_redirects
        if self._redirect_handler is not None:
            kwargs["redirect_handler"] = self._redirect_handler
        return open_fn(request, **kwargs)

    def _send(
        self,
        request: urllib.request.Request,
        checkpoint: Callable[[], None] | None,
    ) -> bytes:
        return self._session.send(
            request,
            open_response=self._open_response,
            checkpoint=checkpoint,
            lock=self._lock,
            transport=self.transport,
        )


class PositionalSearchClient(RateLimitedSearchClient):
    """Preserve positional budget arguments on clients that already accept them."""

    def __init__(
        self,
        transport: Transport | None = None,
        min_interval: float = SEARCH_MIN_INTERVAL,
        max_calls: int = SEARCH_MAX_CALLS,
        timeout: float = SEARCH_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(
            transport,
            min_interval=min_interval,
            max_calls=max_calls,
            timeout=timeout,
            clock=clock,
            sleep=sleep,
        )
