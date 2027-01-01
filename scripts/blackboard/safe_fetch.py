from __future__ import annotations

import email.utils
import ipaddress
import json
import os
import re
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from . import RUNTIME_DEPENDENCIES_HINT
from .archive_io import AcquisitionError

try:
    import httpx
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(f"Network acquisition needs httpx. {RUNTIME_DEPENDENCIES_HINT}") from exc

from .url_policy import (
    _safe_https_host,
    is_public_ip_address,
    is_resolved_public_https_url,
    is_safe_public_https_url,
    is_trusted_attachment_source_url,
    is_valid_http_url,
)
from .browser_backend import SessionRequired


FetchErrorCode = Literal["redirect_rejected", "non_json"]


class FetchError(AcquisitionError):
    """Raised when a bounded HTTP(S) transfer cannot be validated.

    ``http_status`` carries the response status when one was received and
    ``code`` the structured reason callers branch on (``redirect_rejected``, ``non_json``).
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retry_after: float | None = None,
        code: FetchErrorCode | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after
        self.code: FetchErrorCode | None = code


class RateLimitedError(AcquisitionError):
    """Raised when the remote server rate-limits requests (HTTP 429) past retry bounds.

    A sibling of ``FetchError`` (not a subclass) so ``except FetchError`` handlers cannot
    swallow it: a rate limit ends the run so the shared backoff can do its job.
    """

    def __init__(
        self,
        message: str = "HTTP 429 Too Many Requests",
        *,
        http_status: int = 429,
        retry_after: float | None = None,
        origin: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status: int | None = http_status
        self.retry_after: float | None = retry_after
        self.origin: str | None = origin
        self.code: FetchErrorCode | None = None


OriginKey = tuple[str, str, int]


def _origin_key(url: str) -> OriginKey:
    """Normalize *url* to ``(scheme, hostname, port)`` for per-origin rate-limit scoping."""
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        default_port = 443 if scheme == "https" else 80
        port = parsed.port or default_port
    except ValueError:
        return ("", "", 0)
    return (scheme, host, port)


def _format_origin(origin_key: OriginKey) -> str | None:
    scheme, host, port = origin_key
    if not scheme or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    if port and port != default_port:
        netloc = f"{netloc}:{port}"
    return f"{scheme}://{netloc}"


def _at_origin(url: str, origin: str | None) -> bool:
    if not origin:
        return False
    try:
        a, b = urlsplit(url), urlsplit(origin)
        default = 443 if b.scheme == 'https' else 80
        return (a.scheme, a.hostname, a.port or default) == (b.scheme, b.hostname, b.port or default)
    except ValueError:
        return False


def _protected(url: str, origin: str | None) -> bool:
    return _at_origin(url, origin) and urlsplit(url).path.startswith(
        ('/learn/api/', '/bbcswebdav/', '/webapps/blackboard/')
    )


def _login_target(url: str, origin: str | None) -> bool:
    parsed = urlsplit(url)
    return _at_origin(url, origin) and (
        parsed.path.rstrip('/') == '/webapps/login'
        or parsed.path.startswith('/webapps/login/')
        or (parsed.path.rstrip('/') == '/ultra' and 'new_loc' in parse_qs(parsed.query, keep_blank_values=True))
    )


def cdn_path_key(effective_url: str) -> str:
    """Strip query parameters from a CDN URL to get a stable dedup key.

    Blackboard CDN URLs carry S3 signature/AWS params that change per request.
    """
    return effective_url.split("?", 1)[0] if effective_url else ""


@dataclass(frozen=True)
class DownloadOutcome:
    """Result of a bounded download: the effective URL plus the final ``Content-Disposition`` header.

    Blackboard's CDN sets ``inline; filename*=UTF-8''<real name>`` on every
    attachment, so ``content_disposition`` is the authoritative source of a file's
    real name — far more reliable than a BBML body anchor (a signed ``xid-`` token).
    """

    effective_url: str
    content_disposition: str | None = None

    def __str__(self) -> str:
        return self.effective_url


# RFC 5987 filename*= form (used by Blackboard's CDN) plus legacy quoted/bare filename=.
_DISPOSITION_FILENAME = re.compile(
    r"filename\*\s*=\s*([^''\s]+)''(?P<ext>.*?)"
    r"(?:;|$)",
    re.IGNORECASE,
)
_DISPOSITION_FILENAME_QUOTED = re.compile(
    r'filename\s*=\s*"(?P<q>[^"]+)"',
    re.IGNORECASE,
)
_DISPOSITION_FILENAME_BARE = re.compile(
    r"filename\s*=\s*(?P<bare>[^;]+)",
    re.IGNORECASE,
)


def filename_from_content_disposition(disposition: str | None) -> str | None:
    """Decode the filename from a ``Content-Disposition`` header, or None."""
    if not disposition:
        return None
    text = disposition.strip()
        # RFC 5987 filename*= takes precedence over filename=.
    match = _DISPOSITION_FILENAME.search(text)
    if match:
        encoded = match.group("ext").strip().strip('"')
        decoded = unquote(encoded)
        if decoded:
            return decoded
    match = _DISPOSITION_FILENAME_QUOTED.search(text)
    if match:
        value = match.group("q").strip()
        if value:
            return value
    match = _DISPOSITION_FILENAME_BARE.search(text)
    if match:
        value = match.group("bare").strip().strip('"')
        if value:
            return value
    return None


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# 301/302/303 invite the client to rewrite a non-GET/HEAD request as GET.
_METHOD_REWRITE_STATUSES = frozenset({301, 302, 303})
# Stripped across a redirect: credentials are recomputed per origin; Host belongs to the new URL.
_HOP_STRIPPED_HEADERS = ("cookie", "authorization", "host")
_BODY_STRIPPED_HEADERS = ("content-type", "content-length")
# Redirect cap bounds cookie re-sending and policy checks to a fixed number of hops.
_MAX_REDIRECT_HOPS = 10
# Draining up to this size keeps a redirect/error response's pooled connection reusable.
_DRAIN_LIMIT = 65536
# Parsed JSON never legitimately approaches this size.
_JSON_LIMIT = 32 * 1024 * 1024
# Bounded cap for in-memory text/HTML fetches (e.g. classic course menu pages).
_TEXT_LIMIT = 8 * 1024 * 1024
# httpcore's exact wording when a pooled connection was closed by the server
# before any response bytes arrived. If that wording ever changes the retry
# below simply stops happening; nothing else depends on it.
_STALE_CONNECTION_MESSAGE = "Server disconnected without sending a response."
# Raised by httpx computing `response.next_request` (never used here) for an unparseable Location.
_INVALID_LOCATION_PREFIX = "Invalid URL in location header"
# Per-origin rate-limit (HTTP 429 / Retry-After) guardrails across worker threads so
# institutional WAFs are never hammered after a throttle response without letting one
# external host poison unrelated origins.
_RATE_LIMIT_MAX_RETRIES = 2
_RATE_LIMIT_BASE_DELAY_SECONDS = 1.0
_RATE_LIMIT_MAX_DELAY_SECONDS = 30.0
_RATE_LIMIT_TRIP_THRESHOLD = 2
_RATE_LIMIT_MAX_ORIGINS = 256


@dataclass
class _OriginRateLimitState:
    until: float = 0.0
    consecutive: int = 0
    tripped: bool = False
# Per-fetcher DNS validation cache so repeated hops to the same CDN host skip getaddrinfo.
_DNS_CACHE_TTL_SECONDS = 60.0
_DNS_CACHE_MAX_ENTRIES = 256


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header into non-negative delay seconds."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return max(0.0, seconds)


class HttpFetcher:
    """Bounded HTTP(S) client backed by ``httpx``, carrying ``cookie_store`` cookies (incl. ``HttpOnly`` ``BbRouter``).

    The redirect chain (bbcswebdav signed URL → alt CDN → xythos CDN) is followed hop by hop
    here, never by httpx: each hop passes ``url_policy`` and gets origin-scoped cookies so a
    Blackboard session cookie never reaches a CDN host.
    """

    # Stream chunk size for downloads — large enough to amortise syscall overhead,
    # small enough that a size-cap violation aborts promptly.
    _CHUNK = 256 * 1024
    _USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"

    def __init__(
        self,
        *,
        max_bytes: int = 1024 * 1024 * 1024,
        cookie_store: Any = None,
        auth_origin: str | None = None,
        site_config=None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self.cookie_store = cookie_store
        self.auth_origin = auth_origin
        self.site = site_config
        # Kept so an in-process HTTP handshake (e.g. the LTI launch) can share
        # this fetcher's injected transport; None means the network.
        self.transport = transport
        # Built directly rather than via Client.build_request() so httpx's cookie
        # jar never replays Set-Cookie: only the per-hop scoped Cookie header is sent.
        self._client = httpx.Client(transport=transport, follow_redirects=False)
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_states: dict[OriginKey, _OriginRateLimitState] = {}
        self._dns_lock = threading.Lock()
        self._dns_cache: dict[tuple[str, int], tuple[float, bool]] = {}

    def close(self) -> None:
        self._client.close()

    def _is_resolved_public_cached(self, url: str) -> bool:
        """Per-fetcher short-TTL wrapper around :func:`is_resolved_public_https_url`."""
        host = _safe_https_host(url)
        if host is None:
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            return is_public_ip_address(address)
        try:
            port = urlsplit(url).port or 443
        except ValueError:
            return False
        cache_key = (host, port)
        now = time.monotonic()
        with self._dns_lock:
            entry = self._dns_cache.get(cache_key)
            if entry is not None and entry[0] > now:
                return entry[1]
        allowed = is_resolved_public_https_url(url)
        if allowed:
            with self._dns_lock:
                if len(self._dns_cache) >= _DNS_CACHE_MAX_ENTRIES:
                    self._dns_cache.clear()
                self._dns_cache[cache_key] = (time.monotonic() + _DNS_CACHE_TTL_SECONDS, True)
        return allowed

    def _is_allowed_target(self, url: str, policy: Callable[[str], bool]) -> bool:
        # Selected targets (the site origin, its integration origins, configured
        # trusted attachment hosts) honour the operator's SiteConfig even when it
        # names an internal or plain-HTTP host. Everything else — CDN redirect hops,
        # external documents — must be a public HTTPS URL whose DNS answers are
        # public too, so a hostname cannot rebind to loopback/private/link-local.
        selected = is_valid_http_url(url) and (
            _at_origin(url, self.auth_origin) or bool(self.site and (
                any(self.site.matches_origin(url, origin) for origin in self.site.cookie_origins())
                or is_trusted_attachment_source_url(url, site_config=self.site))))
        if not (selected or self._is_resolved_public_cached(url)):
            return False
        return policy(url) or (selected and policy is is_safe_public_https_url)

    def _evict_rate_limit_states_locked(self, now: float) -> None:
        if len(self._rate_limit_states) < _RATE_LIMIT_MAX_ORIGINS:
            return
        expired = [
            key for key, state in self._rate_limit_states.items()
            if not state.tripped and state.until <= now
        ]
        for key in expired:
            del self._rate_limit_states[key]
        if len(self._rate_limit_states) < _RATE_LIMIT_MAX_ORIGINS:
            return
        for key, state in list(self._rate_limit_states.items()):
            if not state.tripped:
                del self._rate_limit_states[key]
                if len(self._rate_limit_states) < _RATE_LIMIT_MAX_ORIGINS:
                    return
        auth_key = _origin_key(self.auth_origin) if self.auth_origin else None
        for key in list(self._rate_limit_states):
            if key != auth_key:
                del self._rate_limit_states[key]
                if len(self._rate_limit_states) < _RATE_LIMIT_MAX_ORIGINS:
                    return

    def _get_or_create_rate_limit_state_locked(self, key: OriginKey, now: float) -> _OriginRateLimitState:
        state = self._rate_limit_states.get(key)
        if state is None:
            self._evict_rate_limit_states_locked(now)
            state = _OriginRateLimitState()
            self._rate_limit_states[key] = state
        return state

    def _wait_rate_limit_cooldown(self, url: str) -> None:
        """Respect per-origin 429 cooldown across threads and fail fast once tripped."""
        key = _origin_key(url)
        slept_until = 0.0
        while True:
            with self._rate_limit_lock:
                state = self._rate_limit_states.get(key)
                if state is None:
                    return
                if state.tripped:
                    raise RateLimitedError(
                        "Rate limit circuit breaker open after repeated HTTP 429 responses",
                        origin=_format_origin(key),
                    )
                until = state.until
            if until <= slept_until:
                return
            wait = until - time.monotonic()
            if wait <= 0:
                return
            time.sleep(wait)
            slept_until = until

    def _schedule_rate_limit_cooldown(self, url: str, delay: float) -> None:
        if delay <= 0:
            return
        key = _origin_key(url)
        now = time.monotonic()
        deadline = now + delay
        with self._rate_limit_lock:
            state = self._get_or_create_rate_limit_state_locked(key, now)
            if deadline > state.until:
                state.until = deadline

    def _record_rate_limit_exhausted(self, url: str, *, trip_immediately: bool = False) -> None:
        key = _origin_key(url)
        now = time.monotonic()
        with self._rate_limit_lock:
            state = self._get_or_create_rate_limit_state_locked(key, now)
            state.consecutive += 1
            if trip_immediately or state.consecutive >= _RATE_LIMIT_TRIP_THRESHOLD:
                state.tripped = True

    def _record_non_rate_limited(self, url: str) -> None:
        key = _origin_key(url)
        now = time.monotonic()
        with self._rate_limit_lock:
            state = self._rate_limit_states.get(key)
            if state is not None:
                state.consecutive = 0
                if not state.tripped and state.until <= now:
                    del self._rate_limit_states[key]

    @staticmethod
    def _new_request(
        method: str,
        url: str,
        headers: httpx.Headers,
        content: bytes | None,
        *,
        timeout: float,
        rejection: str,
        rejection_code: FetchErrorCode | None = None,
    ) -> httpx.Request:
        """Build one hop for *url*, which the URL policy has already approved."""
        try:
            request = httpx.Request(
                method, url, headers=headers, content=content,
                extensions={"timeout": httpx.Timeout(timeout).as_dict()},
            )
        except httpx.InvalidURL as exc:
            raise FetchError(rejection, code=rejection_code) from exc
        # httpx normalises URLs (IDNA, case, default ports). Policy ran on *url*,
        # so the wire request must still name the very same scheme, host, and port.
        if not _at_origin(str(request.url), url):
            raise FetchError(rejection, code=rejection_code)
        return request

    def _build_request(
        self,
        url: str,
        *,
        method: str | None = None,
        headers: httpx.Headers | dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 30,
    ) -> httpx.Request:
        merged = httpx.Headers({"User-Agent": self._USER_AGENT})
        if self.cookie_store is not None:
            cookie = self.cookie_store.cookie_header(url)
            if cookie:
                merged["Cookie"] = cookie
            elif _protected(url, self.auth_origin):
                raise SessionRequired('No browser cookies are available for this protected Blackboard request')
        # httpx.Headers.update() replaces case-insensitively, so a caller's
        # `accept-encoding` overrides rather than duplicates `Accept-Encoding`.
        merged.update(headers)
        return self._new_request(
            method or ("POST" if data else "GET"), url, merged, data or None,
            timeout=timeout, rejection="Request URL rejected before dispatch",
        )

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        """Send one hop, streaming; the caller owns closing the response."""
        for attempt in (1, 2):
            try:
                return self._client.send(request, stream=True, auth=None, follow_redirects=False)
            except httpx.RemoteProtocolError as exc:
                message = str(exc)
                if message.startswith(_INVALID_LOCATION_PREFIX):
                    # A Location that cannot even be parsed is a target refused before dispatch.
                    raise FetchError("Redirect target rejected before dispatch", code="redirect_rejected") from exc
                # A pooled Keep-Alive connection the server closed idle fails
                # like this before any response arrives: retry once on a fresh
                # connection.
                if attempt > 1 or message != _STALE_CONNECTION_MESSAGE:
                    raise FetchError(f"HTTP transfer failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise FetchError(f"HTTP transfer failed: {exc}") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _discard(response: httpx.Response) -> None:
        """Release a redirect or error response, draining a small body so its connection stays pooled."""
        try:
            drained = 0
            for chunk in response.iter_raw(chunk_size=_DRAIN_LIMIT):
                drained += len(chunk)
                if drained >= _DRAIN_LIMIT:
                    break
        except httpx.HTTPError:
            pass
        finally:
            response.close()

    def _redirect_request(
        self, previous: httpx.Request, status_code: int, new_url: str, *, from_url: str, timeout: float,
    ) -> httpx.Request:
        """Derive the next hop: credentials are recomputed for the new origin and never forwarded."""
        headers = previous.headers.copy()
        previous_cookie = headers.get("Cookie")
        for name in _HOP_STRIPPED_HEADERS:
            headers.pop(name, None)
        if self.cookie_store is None and _at_origin(new_url, from_url) and previous_cookie:
            headers["Cookie"] = previous_cookie
        elif self.cookie_store is not None:
            cookie = self.cookie_store.cookie_header(new_url)
            if cookie:
                headers["Cookie"] = cookie
        method, content = previous.method, previous.content or None
        if status_code in _METHOD_REWRITE_STATUSES and method not in ("GET", "HEAD"):
            method, content = "GET", None
            for name in _BODY_STRIPPED_HEADERS:
                headers.pop(name, None)
        return self._new_request(
            method, new_url, headers, content,
            timeout=timeout, rejection="Redirect target rejected before dispatch",
            rejection_code="redirect_rejected",
        )

    def _open(
        self,
        url: str,
        request: httpx.Request,
        *,
        timeout: float,
        url_policy: Callable[[str], bool],
        validated: bool = False,
    ) -> tuple[httpx.Response, str]:
        """Follow redirects hop by hop under policy; returns the final streaming response (caller closes)."""
        if not validated and not self._is_allowed_target(url, url_policy):
            raise FetchError("Request URL rejected before dispatch")
        current_url, current = url, request
        rate_retries = 0
        hops = 0
        while hops <= _MAX_REDIRECT_HOPS:
            self._wait_rate_limit_cooldown(current_url)
            response = self._dispatch(current)
            location = response.headers.get("Location") if response.status_code in _REDIRECT_STATUSES else None
            if location:
                new_url = urljoin(current_url, location)
                self._discard(response)
                self._record_non_rate_limited(current_url)
                if _protected(current_url, self.auth_origin) and _login_target(new_url, self.auth_origin):
                    raise SessionRequired('Blackboard redirected a protected request to sign-in')
                if not self._is_allowed_target(new_url, url_policy):
                    raise FetchError("Redirect target rejected before dispatch", code="redirect_rejected")
                current = self._redirect_request(
                    current, response.status_code, new_url, from_url=current_url, timeout=timeout,
                )
                if _origin_key(new_url) != _origin_key(current_url):
                    rate_retries = 0
                current_url = new_url
                hops += 1
                continue
            if response.status_code == 429:
                reason = response.reason_phrase
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                self._discard(response)
                origin = _format_origin(_origin_key(current_url))
                if retry_after is not None and retry_after > _RATE_LIMIT_MAX_DELAY_SECONDS:
                    self._record_rate_limit_exhausted(current_url, trip_immediately=True)
                    raise RateLimitedError(
                        f"{reason or 'HTTP 429'} (Retry-After {int(retry_after)}s exceeds limit)",
                        retry_after=retry_after,
                        origin=origin,
                    )
                if rate_retries < _RATE_LIMIT_MAX_RETRIES:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else _RATE_LIMIT_BASE_DELAY_SECONDS * (2 ** rate_retries)
                    )
                    rate_retries += 1
                    self._schedule_rate_limit_cooldown(current_url, delay)
                    continue
                self._record_rate_limit_exhausted(current_url)
                raise RateLimitedError(reason or "HTTP 429", retry_after=retry_after, origin=origin)
            if response.status_code >= 400:
                status_code, reason = response.status_code, response.reason_phrase
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                self._discard(response)
                if (status_code == 401 and _protected(url, self.auth_origin)
                        and _protected(current_url, self.auth_origin)):
                    raise SessionRequired('Blackboard rejected the browser session (HTTP 401)')
                raise FetchError(reason or f"HTTP {status_code}", http_status=status_code, retry_after=retry_after)
            self._record_non_rate_limited(current_url)
            return response, current_url
        raise FetchError("Too many HTTP redirects")

    def _read_body(
        self,
        response: httpx.Response,
        limit: int,
        sink: Callable[[bytes], object],
        *,
        wire_overflow: str,
        decoded_overflow: str,
        incomplete: str,
        http_status: int | None = None,
    ) -> int:
        """Stream *response* into *sink* under *limit* on wire and decoded bytes; returns the wire byte count.

        Decompresses ``iter_raw`` ourselves because httpx's decoder has no per-step
        output bound and a highly compressible gzip payload must never inflate in one step.
        """
        content_encoding = (response.headers.get("Content-Encoding") or "").strip().lower() or "identity"
        if content_encoding not in {"identity", "gzip"}:
            raise FetchError(f"Unsupported Content-Encoding: {content_encoding}", http_status=http_status)
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS) if content_encoding == "gzip" else None
        try:
            wire_bytes = decoded_bytes = 0
            for chunk in response.iter_raw(chunk_size=self._CHUNK):
                wire_bytes += len(chunk)
                if wire_bytes > limit:
                    raise FetchError(wire_overflow, http_status=http_status)
                if decompressor is None:
                    decoded_bytes += len(chunk)
                    sink(chunk)
                    continue
                while chunk:
                    step_limit = min(self._CHUNK, limit - decoded_bytes + 1)
                    decoded = decompressor.decompress(chunk, step_limit)
                    if len(decoded) > limit - decoded_bytes:
                        raise FetchError(decoded_overflow, http_status=http_status)
                    if decoded:
                        decoded_bytes += len(decoded)
                        sink(decoded)
                    chunk = decompressor.unconsumed_tail
            if decompressor is not None:
                if not decompressor.eof:
                    raise FetchError(incomplete, http_status=http_status)
                tail = decompressor.flush()
                if tail:
                    if len(tail) > limit - decoded_bytes:
                        raise FetchError(decoded_overflow, http_status=http_status)
                    sink(tail)
        except zlib.error as exc:
            raise FetchError(f"Invalid gzip response: {exc}", http_status=http_status) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise FetchError(f"HTTP transfer failed: {exc}", http_status=http_status) from exc
        return wire_bytes

    def download(
        self,
        url: str,
        destination: Path,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 180,
        max_bytes: int | None = None,
    ) -> DownloadOutcome:
        """Stream a download to ``destination`` under ``max_bytes``, capturing ``Content-Disposition``.

        Writes to a ``.<name>.tmp`` sibling and renames atomically so a crash never leaves a half-file.
        """
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        limit = self.max_bytes if max_bytes is None else min(self.max_bytes, max_bytes)
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        if destination.is_symlink():
            raise FetchError("Download destination is a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.tmp")
        request = self._build_request(url, headers=headers, timeout=timeout)
        response, effective_url = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        renamed = False
        try:
            content_disposition = response.headers.get("Content-Disposition")
            temporary.unlink(missing_ok=True)
            with temporary.open("wb") as handle:
                wire_bytes = self._read_body(
                    response, limit, handle.write,
                    wire_overflow=f"response exceeds max bytes ({limit})",
                    decoded_overflow=f"decoded response exceeds max bytes ({limit})",
                    incomplete="Incomplete gzip response",
                )
                written = handle.tell()
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and wire_bytes != int(length):
                raise FetchError("Response body does not match Content-Length")
            if written <= 0:
                raise FetchError("HTTPS transfer produced no file")
            os.replace(temporary, destination)
            renamed = True
            return DownloadOutcome(
                effective_url=effective_url,
                content_disposition=content_disposition,
            )
        finally:
            response.close()
            if not renamed:
                temporary.unlink(missing_ok=True)

    def probe(
        self,
        url: str,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        timeout: int = 15,
    ) -> dict[str, Any] | None:
        """Check revision with a one-byte GET instead of a HEAD.

        Some Blackboard deployments reject HEAD with an unredirected 302 while an
        authenticated Range GET succeeds. For 206 the object size comes from
        ``Content-Range``, never its one-byte ``Content-Length``.
        """
        if not self._is_allowed_target(url, url_policy):
            return None
        try:
            request = self._build_request(
                url, method="GET", timeout=timeout,
                headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            )
            response, effective_url = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        except (FetchError, RateLimitedError, httpx.HTTPError, OSError):
            return None
        try:
            content_length: int | None = None
            range_header = (response.headers.get("Content-Range") or "").strip()
            match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)", range_header, re.IGNORECASE)
            if response.status_code == 206 and match:
                content_length = int(match.group(3))
            elif response.status_code != 206:
                raw = response.headers.get("Content-Length")
                try:
                    content_length = int(raw) if raw else None
                except (TypeError, ValueError):
                    content_length = None
            # Drain small probe bodies (1 byte on 206) to EOF so httpcore
            # returns the connection to the Keep-Alive pool instead of closing it.
            drained = 0
            for chunk in response.iter_raw(chunk_size=_DRAIN_LIMIT):
                drained += len(chunk)
                if drained >= _DRAIN_LIMIT:
                    break
            encoded = (response.headers.get("Content-Encoding") or "").strip().lower()
            return {
                "effective_url": effective_url,
                # Encoded lengths are not comparable with decoded local files.
                "content_length": None if encoded not in {"identity", ""} else content_length,
                "content_disposition": response.headers.get("Content-Disposition"),
            }
        except (httpx.HTTPError, OSError):
            return None
        finally:
            response.close()

    def _read_json_response(self, response: httpx.Response) -> Any:
        http_status = response.status_code
        limit = min(self.max_bytes, _JSON_LIMIT)
        chunks: list[bytes] = []
        try:
            self._read_body(
                response, limit, chunks.append,
                wire_overflow="JSON response exceeds size limit",
                decoded_overflow="JSON response exceeds size limit",
                incomplete="Incomplete gzip response",
                http_status=http_status,
            )
        finally:
            response.close()
        try:
            return json.loads(b"".join(chunks))
        except RecursionError as exc:
            raise FetchError(f"JSON response exceeds nesting depth limit: {exc}", http_status=http_status) from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise FetchError(f"non-JSON response: {exc}", http_status=http_status, code="non_json") from exc

    def fetch_text(
        self,
        url: str,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
        max_bytes: int | None = None,
    ) -> str:
        """GET a text/HTML endpoint with cookie auth under an explicit ``url_policy`` and size cap."""
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        limit = min(self.max_bytes, _TEXT_LIMIT)
        if max_bytes is not None:
            limit = min(limit, max_bytes)
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        merged = httpx.Headers({"Accept": "text/html, text/plain, */*; q=0.1", "Accept-Encoding": "gzip"})
        merged.update(headers)
        request = self._build_request(url, headers=merged, timeout=timeout)
        response, _ = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        http_status = response.status_code
        chunks: list[bytes] = []
        try:
            self._read_body(
                response, limit, chunks.append,
                wire_overflow="Text response exceeds size limit",
                decoded_overflow="Text response exceeds size limit",
                incomplete="Incomplete gzip response",
                http_status=http_status,
            )
            encoding = response.charset_encoding or "utf-8"
        finally:
            response.close()
        raw = b"".join(chunks)
        try:
            return raw.decode(encoding, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")

    def fetch_json(
        self,
        url: str,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> Any:
        """GET a JSON endpoint with cookie auth.

        Raises ``FetchError`` on non-2xx, policy rejection or non-JSON; its ``http_status``
        distinguishes 404 (absent), 401 (cookie expired) and 500.
        """
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        merged = httpx.Headers({"Accept": "application/json", "Accept-Encoding": "gzip"})
        merged.update(headers)
        request = self._build_request(url, headers=merged, timeout=timeout)
        response, _ = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        return self._read_json_response(response)

    def post_form_json(
        self,
        url: str,
        body: str | bytes,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> Any:
        """POST a form-encoded body with cookie auth and return JSON under ``fetch_json``'s policy and size cap."""
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        payload = body.encode("utf-8") if isinstance(body, str) else body
        merged = httpx.Headers({
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        })
        merged.update(headers)
        request = self._build_request(url, method="POST", headers=merged, data=payload, timeout=timeout)
        response, _ = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        return self._read_json_response(response)

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> Any:
        """POST a JSON body with cookie auth and return JSON under ``fetch_json``'s policy and size cap."""
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        merged = httpx.Headers({
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/json; charset=utf-8",
        })
        merged.update(headers)
        request = self._build_request(url, method="POST", headers=merged, data=body, timeout=timeout)
        response, _ = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        return self._read_json_response(response)
