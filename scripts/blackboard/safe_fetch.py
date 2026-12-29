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
    ``code`` names the structured reason for the failures callers branch on
    (``redirect_rejected`` for a redirect target the policy refused,
    ``non_json`` for a body that is not JSON).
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


class RateLimitedError(FetchError):
    """Raised when the remote server rate-limits requests (HTTP 429) past retry bounds."""

    def __init__(
        self,
        message: str = "HTTP 429 Too Many Requests",
        *,
        http_status: int = 429,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, http_status=http_status, retry_after=retry_after)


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
    return _at_origin(url, origin) and urlsplit(url).path.startswith(('/learn/api/', '/bbcswebdav/'))


def _login_target(url: str, origin: str | None) -> bool:
    parsed = urlsplit(url)
    return _at_origin(url, origin) and (
        parsed.path.rstrip('/') == '/webapps/login'
        or parsed.path.startswith('/webapps/login/')
        or (parsed.path.rstrip('/') == '/ultra' and 'new_loc' in parse_qs(parsed.query, keep_blank_values=True))
    )


def cdn_path_key(effective_url: str) -> str:
    """Strip query parameters from a CDN URL to get a stable dedup key.

    Blackboard CDN URLs carry S3 signature/AWS params in the query string
    that change per request, but the path identifies the file stably.
    """
    return effective_url.split("?", 1)[0] if effective_url else ""


@dataclass(frozen=True)
class DownloadOutcome:
    """Result of a bounded download: the effective URL plus optional headers.

    ``content_disposition`` carries the final response's ``Content-Disposition``
    header verbatim (or ``None`` when absent). Blackboard's CDN sets
    ``inline; filename*=UTF-8''<real name>`` for every attachment, so this is
    the authoritative source of a file's real name — far more reliable than a
    BBML body anchor (which degrades to a signed ``xid-`` token).
    """

    effective_url: str
    content_disposition: str | None = None

    def __str__(self) -> str:
        return self.effective_url


# Parse a ``Content-Disposition`` header into a filename. Handles both the
# legacy ``filename="..."`` and the RFC 5987 ``filename*=UTF-8''<pct-encoded>``
# forms. Blackboard's CDN uses the RFC 5987 form with percent-encoded UTF-8.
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
    """Extract a decoded filename from a ``Content-Disposition`` header value.

    Returns ``None`` when the header is absent or carries no filename. Handles
    the RFC 5987 ``filename*=UTF-8''<pct-encoded>`` form (URL-decoded) used by
    the Blackboard CDN, plus the quoted/bare ``filename="..."`` fallbacks.
    """
    if not disposition:
        return None
    text = disposition.strip()
    # RFC 5987 extended form takes precedence: filename*=charset''<pct-encoded>
    match = _DISPOSITION_FILENAME.search(text)
    if match:
        encoded = match.group("ext").strip().strip('"')
        # The value is percent-encoded UTF-8; unquote decodes %20 etc.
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
# Never forwarded verbatim across a redirect: credentials are recomputed for
# the new origin below, and the Host header belongs to the new URL.
_HOP_STRIPPED_HEADERS = ("cookie", "authorization", "host")
_BODY_STRIPPED_HEADERS = ("content-type", "content-length")
# Redirect hops followed before giving up; the cap bounds cookie re-sending and
# policy checks to a fixed number of hops.
_MAX_REDIRECT_HOPS = 10
# A redirect or error body up to this size is drained so its pooled connection
# stays reusable.
_DRAIN_LIMIT = 65536
# Parsed JSON never legitimately approaches this size.
_JSON_LIMIT = 32 * 1024 * 1024
# httpcore's exact wording when a pooled connection was closed by the server
# before any response bytes arrived. If that wording ever changes the retry
# below simply stops happening; nothing else depends on it.
_STALE_CONNECTION_MESSAGE = "Server disconnected without sending a response."
# httpx raises this while computing `response.next_request` (never used here)
# for a Location header it cannot parse at all.
_INVALID_LOCATION_PREFIX = "Invalid URL in location header"
# Shared rate-limit (HTTP 429 / Retry-After) guardrails across worker threads so
# institutional WAFs are never hammered after a throttle response.
_RATE_LIMIT_MAX_RETRIES = 2
_RATE_LIMIT_BASE_DELAY_SECONDS = 1.0
_RATE_LIMIT_MAX_DELAY_SECONDS = 30.0
_RATE_LIMIT_TRIP_THRESHOLD = 2
# Per-fetcher DNS validation cache so repeated downloads/probes to the same CDN
# host do not repeat blocking getaddrinfo calls on every hop.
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
    """Bounded HTTP(S) client backed by ``httpx``, cookie-authorised.

    When ``cookie_store`` is provided (a :class:`cookie_store.CookieStore`),
    every request carries the full Blackboard cookie set (including the
    ``HttpOnly`` ``BbRouter`` that ``document.cookie`` cannot see), so requests
    can call REST APIs and download bbcswebdav attachments directly — without
    routing through browser navigation + download events.

    The redirect chain (bbcswebdav signed URL → alt CDN → xythos CDN) is
    followed hop by hop here, never by httpx: each target passes the URL policy
    before dispatch and gets a Cookie header scoped to its own origin, so a
    Blackboard session cookie never reaches a CDN host. The final response's
    ``Content-Disposition`` header is the authoritative source of each
    attachment's real filename.

    ``transport`` replaces the network (e.g. ``httpx.MockTransport``) for
    offline tests; production code leaves it as ``None``.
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
        # Requests are built directly rather than through Client.build_request()
        # so httpx's own cookie jar can never replay a Set-Cookie value: the only
        # Cookie header ever sent is the one scoped per hop below.
        self._client = httpx.Client(transport=transport, follow_redirects=False)
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_until: float = 0.0
        self._consecutive_rate_limits: int = 0
        self._rate_limit_tripped: bool = False
        self._dns_lock = threading.Lock()
        self._dns_cache: dict[tuple[str, int], tuple[float, bool]] = {}

    def close(self) -> None:
        """Close all idle Keep-Alive connections held by this fetcher."""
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

    def _wait_rate_limit_cooldown(self) -> None:
        """Respect shared 429 cooldown across threads and fail fast once tripped."""
        slept_until = 0.0
        while True:
            with self._rate_limit_lock:
                if self._rate_limit_tripped:
                    raise RateLimitedError(
                        "Rate limit circuit breaker open after repeated HTTP 429 responses"
                    )
                until = self._rate_limit_until
            if until <= slept_until:
                return
            wait = until - time.monotonic()
            if wait <= 0:
                return
            time.sleep(wait)
            slept_until = until

    def _schedule_rate_limit_cooldown(self, delay: float) -> None:
        if delay <= 0:
            return
        deadline = time.monotonic() + delay
        with self._rate_limit_lock:
            if deadline > self._rate_limit_until:
                self._rate_limit_until = deadline

    def _record_rate_limit_exhausted(self, *, trip_immediately: bool = False) -> None:
        with self._rate_limit_lock:
            self._consecutive_rate_limits += 1
            if trip_immediately or self._consecutive_rate_limits >= _RATE_LIMIT_TRIP_THRESHOLD:
                self._rate_limit_tripped = True

    def _record_non_rate_limited(self) -> None:
        with self._rate_limit_lock:
            self._consecutive_rate_limits = 0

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
        """Merge the User-Agent, origin-scoped cookies, and caller headers for *url*."""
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
        """Send *request* for *url*, following redirects hop by hop under policy.

        Returns the final streaming response and its effective URL. The caller
        owns closing the response.
        """
        if not validated and not self._is_allowed_target(url, url_policy):
            raise FetchError("Request URL rejected before dispatch")
        current_url, current = url, request
        rate_retries = 0
        hops = 0
        while hops <= _MAX_REDIRECT_HOPS:
            self._wait_rate_limit_cooldown()
            response = self._dispatch(current)
            location = response.headers.get("Location") if response.status_code in _REDIRECT_STATUSES else None
            if location:
                new_url = urljoin(current_url, location)
                self._discard(response)
                if _protected(current_url, self.auth_origin) and _login_target(new_url, self.auth_origin):
                    raise SessionRequired('Blackboard redirected a protected request to sign-in')
                if not self._is_allowed_target(new_url, url_policy):
                    raise FetchError("Redirect target rejected before dispatch", code="redirect_rejected")
                current = self._redirect_request(
                    current, response.status_code, new_url, from_url=current_url, timeout=timeout,
                )
                current_url = new_url
                hops += 1
                continue
            if response.status_code == 429:
                reason = response.reason_phrase
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                self._discard(response)
                if retry_after is not None and retry_after > _RATE_LIMIT_MAX_DELAY_SECONDS:
                    self._record_rate_limit_exhausted(trip_immediately=True)
                    raise RateLimitedError(
                        f"{reason or 'HTTP 429'} (Retry-After {int(retry_after)}s exceeds limit)",
                        retry_after=retry_after,
                    )
                if rate_retries < _RATE_LIMIT_MAX_RETRIES:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else _RATE_LIMIT_BASE_DELAY_SECONDS * (2 ** rate_retries)
                    )
                    rate_retries += 1
                    self._schedule_rate_limit_cooldown(delay)
                    continue
                self._record_rate_limit_exhausted()
                raise RateLimitedError(reason or "HTTP 429", retry_after=retry_after)
            if response.status_code >= 400:
                status_code, reason = response.status_code, response.reason_phrase
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                self._discard(response)
                if (status_code == 401 and _protected(url, self.auth_origin)
                        and _protected(current_url, self.auth_origin)):
                    raise SessionRequired('Blackboard rejected the browser session (HTTP 401)')
                raise FetchError(reason or f"HTTP {status_code}", http_status=status_code, retry_after=retry_after)
            self._record_non_rate_limited()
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
        """Stream *response* into *sink*, enforcing *limit* on wire and decoded bytes.

        The single bounded reader behind both ``download()`` and JSON reads.
        Raw (still compressed) bytes come from ``iter_raw`` so decompression
        stays ours: httpx's own decoder has no per-step output bound, and a highly
        compressible gzip payload must never be inflated in one step. Returns the
        wire byte count.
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
        """Download once, streaming to ``destination``, returning the outcome.

        Streams the body in fixed chunks (never holding it fully in memory),
        enforces ``max_bytes``, and captures the final response's
        ``Content-Disposition`` header so callers can recover a file's real
        name from the Blackboard CDN. Writes to a ``.<name>.tmp`` sibling and
        atomically renames on success so a crash never leaves a half-file at
        the target path.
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
            # Only clean up the temp file if the rename did not consume it;
            # after a successful rename the temp path no longer exists.
            if not renamed:
                temporary.unlink(missing_ok=True)

    def probe(
        self,
        url: str,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        timeout: int = 15,
    ) -> dict[str, Any] | None:
        """Check revision with a one-byte GET instead of transferring a file.

        Some Blackboard deployments reject the HEAD probe with an unredirected
        302 while an authenticated Range GET succeeds.  For a 206 response the
        full object size comes from ``Content-Range``; its one-byte
        ``Content-Length`` is never mistaken for the object size.
        """
        if not self._is_allowed_target(url, url_policy):
            return None
        try:
            request = self._build_request(
                url, method="GET", timeout=timeout,
                headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            )
            response, effective_url = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        except (FetchError, httpx.HTTPError, OSError):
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
        """Parse one JSON body through the shared bounded reader (32 MiB cap)."""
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

    def fetch_json(
        self,
        url: str,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> Any:
        """GET a JSON endpoint with cookie auth. Returns the parsed object.

        Raises :class:`FetchError` on non-2xx, policy rejection, or a non-JSON body.
        The ``http_status`` attribute on :class:`FetchError` carries the HTTP
        response code so callers can distinguish 404 (resource absent) from
        401 (cookie expired) from 500 (server).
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
        """POST a form-encoded body with cookie auth and return parsed JSON.

        Enforces *url_policy* on the initial target and every redirect hop,
        attaches origin-scoped cookies from ``cookie_store``, and applies the
        same 32 MiB JSON response limit as :meth:`fetch_json`.
        """
        if not self._is_allowed_target(url, url_policy):
            raise FetchError("URL rejected by HTTPS origin policy")
        payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        merged = httpx.Headers({
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        })
        merged.update(headers)
        request = self._build_request(url, method="POST", headers=merged, data=payload, timeout=timeout)
        response, _ = self._open(url, request, timeout=timeout, url_policy=url_policy, validated=True)
        return self._read_json_response(response)
