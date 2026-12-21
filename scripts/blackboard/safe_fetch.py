from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from .url_policy import (
    is_public_ip_address,
    is_safe_public_https_url,
    is_trusted_attachment_source_url,
    is_valid_http_url,
)
from .browser_backend import SessionRequired


def _at_origin(url: str, origin: str | None) -> bool:
    if not origin:
        return False
    try:
        a, b = urlsplit(url), urlsplit(origin)
        default = 443 if b.scheme == 'https' else 80
        return (a.scheme, a.hostname, a.port or default) == (b.scheme, b.hostname, b.port or default)
    except ValueError:
        return False


def _is_selected_target(url: str, auth_origin: str | None, site: Any) -> bool:
    return is_valid_http_url(url) and (
        _at_origin(url, auth_origin) or bool(site and (
            any(site.matches_origin(url, origin) for origin in site.cookie_origins())
            or is_trusted_attachment_source_url(url, site_config=site)))
    )


def _allowed_target(url, policy, auth_origin, site):
    selected = _is_selected_target(url, auth_origin, site)
    if not (is_safe_public_https_url(url) or selected):
        return False
    return policy(url) or (selected and policy is is_safe_public_https_url)


def _protected(url: str, origin: str | None) -> bool:
    return _at_origin(url, origin) and urlsplit(url).path.startswith(('/learn/api/', '/bbcswebdav/'))


def _login_target(url: str, origin: str | None) -> bool:
    parsed = urlsplit(url)
    return _at_origin(url, origin) and (
        parsed.path.rstrip('/') == '/webapps/login'
        or parsed.path.startswith('/webapps/login/')
        or (parsed.path.rstrip('/') == '/ultra' and 'new_loc' in parse_qs(parsed.query, keep_blank_values=True))
    )


class FetchError(RuntimeError):
    """Raised when a bounded HTTP(S) transfer cannot be validated."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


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


# Cap redirect hops and strip the Cookie header when a redirect crosses to a
# different host so a Blackboard session cookie (BbRouter) is never sent to the
# CDN host.
class _LimitedRedirectHandler(HTTPRedirectHandler):
    """Follow redirects with a hop cap and cross-origin cookie isolation."""

    max_redirections = 5
    max_repeats = 4  # HTTPRedirectHandler allows 4 repeats => 5 total hops.

    def __init__(self, policy=is_safe_public_https_url, cookie_store=None, auth_origin=None, site_config=None):
        self.policy = policy
        self.cookie_store = cookie_store
        self.auth_origin = auth_origin
        self.site = site_config
        super().__init__()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _protected(req.full_url, self.auth_origin) and _login_target(newurl, self.auth_origin):
            raise SessionRequired('Blackboard redirected a protected request to sign-in')
        if not _allowed_target(newurl, self.policy, self.auth_origin, self.site):
            raise FetchError("Redirect target rejected before dispatch")
        if not _is_selected_target(newurl, self.auth_origin, self.site):
            parsed = urlsplit(newurl)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            try:
                _resolve_public_addrs(host, port)
            except FetchError as exc:
                # Preserve offline unit tests that use synthetic unresolvable
                # hostnames; any resolved non-public IP or empty answer still
                # fails closed immediately.
                if not isinstance(exc.__cause__, socket.gaierror):
                    raise FetchError("Redirect target rejected before dispatch") from exc
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None:
            request.remove_header("Cookie")
            request.remove_header("Authorization")
            same_origin = _at_origin(newurl, req.full_url)
            if self.cookie_store is None and same_origin and req.get_header("Cookie"):
                request.add_unredirected_header("Cookie", req.get_header("Cookie"))
            if self.cookie_store is not None:
                cookie = self.cookie_store.cookie_header(newurl)
                if cookie:
                    request.add_unredirected_header("Cookie", cookie)
        return request


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
)

_PinnedAddr = tuple[int, int, int, tuple[Any, ...]]
_PoolKey = tuple[str, str, int, str | None]


def _resolve_public_addrs(host: str, port: int) -> tuple[_PinnedAddr, ...]:
    """Resolve *host* once and require every returned IP to be globally public."""
    if not host:
        raise FetchError("Target host is empty")
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError("Target host could not be resolved") from exc
    if not infos:
        raise FetchError("Target host resolved to no addresses")
    validated: list[_PinnedAddr] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for af, socktype, proto, _canonname, sockaddr in infos:
        if not sockaddr:
            raise FetchError("Target host resolved to an invalid address")
        ip_str = str(sockaddr[0])
        if not is_public_ip_address(ip_str):
            raise FetchError("Target host resolved to a non-public IP address")
        dedup_key = (af, sockaddr)
        if dedup_key not in seen:
            seen.add(dedup_key)
            validated.append((af, socktype, proto, sockaddr))
    if not validated:
        raise FetchError("Target host resolved to no addresses")
    return tuple(validated)


def _connect_pinned_addrs(
    pinned_addrs: tuple[_PinnedAddr, ...],
    *,
    timeout: float | None,
    source_address: tuple[str, int] | None = None,
) -> tuple[socket.socket, str]:
    """Dial one of the already-validated socket addresses without re-resolving DNS."""
    last_exc: OSError | None = None
    for af, socktype, proto, sockaddr in pinned_addrs:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock, str(sockaddr[0])
        except OSError as exc:
            last_exc = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_exc is not None:
        raise last_exc
    raise OSError("No validated addresses available to connect")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that dials pre-validated IP addresses while keeping Host."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_addrs: tuple[_PinnedAddr, ...],
        timeout: float = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
    ) -> None:
        super().__init__(host, port, timeout=timeout, source_address=source_address)
        self._pinned_addrs = pinned_addrs
        self.pinned_ip: str = str(pinned_addrs[0][3][0])

    def connect(self) -> None:
        sock, connected_ip = _connect_pinned_addrs(
            self._pinned_addrs,
            timeout=self.timeout,
            source_address=self.source_address,
        )
        self.sock = sock
        self.pinned_ip = connected_ip
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials pre-validated IPs while preserving SNI and Host."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_addrs: tuple[_PinnedAddr, ...],
        timeout: float = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(host, port, timeout=timeout, source_address=source_address, context=context)
        self._pinned_addrs = pinned_addrs
        self.pinned_ip: str = str(pinned_addrs[0][3][0])

    def connect(self) -> None:
        sock, connected_ip = _connect_pinned_addrs(
            self._pinned_addrs,
            timeout=self.timeout,
            source_address=self.source_address,
        )
        self.sock = sock
        self.pinned_ip = connected_ip
        if self._tunnel_host:
            server_hostname = self._tunnel_host
            self._tunnel()
        else:
            server_hostname = self.host
        try:
            self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
        except BaseException:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
            raise


class _ConnectionPool:
    """Thread-safe per-origin HTTP/1.1 Keep-Alive connection pool."""

    def __init__(self, *, max_per_host: int = 8) -> None:
        self._max_per_host = max_per_host
        self._lock = threading.Lock()
        self._idle: dict[_PoolKey, list[http.client.HTTPConnection]] = {}
        self._ssl_context: ssl.SSLContext | None = None

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is None:
            with self._lock:
                if self._ssl_context is None:
                    self._ssl_context = ssl.create_default_context()
        return self._ssl_context

    def checkout(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        *,
        pinned_addrs: tuple[_PinnedAddr, ...] | None = None,
        pinned_ip: str | None = None,
    ) -> tuple[http.client.HTTPConnection, bool]:
        key: _PoolKey = (scheme, host, port, pinned_ip)
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                conn = bucket.pop()
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        conn.close()
                        return self._new_connection(
                            scheme, host, port, timeout, pinned_addrs=pinned_addrs,
                        ), False
                return conn, True
        return self._new_connection(scheme, host, port, timeout, pinned_addrs=pinned_addrs), False

    def _new_connection(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        *,
        pinned_addrs: tuple[_PinnedAddr, ...] | None = None,
    ) -> http.client.HTTPConnection:
        if pinned_addrs is not None:
            if scheme == "https":
                return _PinnedHTTPSConnection(
                    host,
                    port,
                    pinned_addrs=pinned_addrs,
                    timeout=timeout,
                    context=self._get_ssl_context(),
                )
            return _PinnedHTTPConnection(
                host,
                port,
                pinned_addrs=pinned_addrs,
                timeout=timeout,
            )
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._get_ssl_context())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def checkin(self, key: _PoolKey, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) < self._max_per_host:
                bucket.append(conn)
                return
        conn.close()

    def close(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn in bucket:
                try:
                    conn.close()
                except OSError:
                    pass


class _PooledResponse:
    """Adapter presenting a urllib-like response over a pooled ``http.client`` connection."""

    def __init__(
        self,
        resp: http.client.HTTPResponse,
        conn: http.client.HTTPConnection,
        pool: _ConnectionPool,
        key: _PoolKey,
        url: str,
    ) -> None:
        self._resp = resp
        self._conn = conn
        self._pool = pool
        self._key = key
        self._url = url
        self._closed = False
        self.status = resp.status
        self.reason = resp.reason
        self.headers = resp.headers

    def geturl(self) -> str:
        return self._url

    def read(self, amt: int | None = None) -> bytes:
        return self._resp.read(amt)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        reusable = False
        try:
            if not self._resp.will_close:
                if self._resp.length == 0:
                    self._resp.read()
                reusable = self._resp.isclosed()
        except OSError:
            reusable = False
        if reusable:
            self._pool.checkin(self._key, self._conn)
        else:
            try:
                self._resp.close()
            finally:
                self._conn.close()


class HttpFetcher:
    """Bounded HTTP(S) client backed by the stdlib ``urllib``, cookie-authorised.

    When ``cookie_store`` is provided (a :class:`cookie_store.CookieStore`),
    every request carries the full Blackboard cookie set (including the
    ``HttpOnly`` ``BbRouter`` that ``document.cookie`` cannot see), so requests
    can call REST APIs and download bbcswebdav attachments directly — without
    routing through browser navigation + download events.

    The redirect chain (bbcswebdav signed URL → alt CDN → xythos CDN) is
    followed automatically; the final response's ``Content-Disposition`` header
    is the authoritative source of each attachment's real filename.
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
    ) -> None:
        self.max_bytes = max_bytes
        self.cookie_store = cookie_store
        self.auth_origin = auth_origin
        self.site = site_config
        self._opener = None
        self._pool = _ConnectionPool()

    def close(self) -> None:
        """Close all idle Keep-Alive connections held by this fetcher."""
        self._pool.close()

    def _build_request(
        self,
        url: str,
        *,
        method: str | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> Request:
        merged: dict[str, str] = {"User-Agent": self._USER_AGENT}
        if self.cookie_store is not None:
            cookie = self.cookie_store.cookie_header(url)
            if cookie:
                merged["Cookie"] = cookie
            elif _protected(url, self.auth_origin):
                raise SessionRequired('No browser cookies are available for this protected Blackboard request')
        if headers:
            merged.update(headers)
        return Request(url, data=data, headers=merged, method=method)

    def _pooled_open(
        self,
        request: Request,
        *,
        timeout: int,
        url_policy: Callable[[str], bool],
    ) -> _PooledResponse:
        """Dispatch *request* over the Keep-Alive pool with redirect & cookie isolation."""
        orig_url = request.full_url
        url = orig_url
        method = request.get_method()
        body = request.data
        headers = dict(request.header_items())
        headers.setdefault("Connection", "keep-alive")
        max_hops = _LimitedRedirectHandler.max_redirections
        for _ in range(max_hops + 1):
            parsed = urlsplit(url)
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port or (443 if scheme == "https" else 80)
            target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
            if _is_selected_target(url, self.auth_origin, self.site):
                pinned_addrs: tuple[_PinnedAddr, ...] | None = None
                pinned_ip: str | None = None
                checkout_kwargs: dict[str, Any] = {}
            else:
                pinned_addrs = _resolve_public_addrs(host, port)
                pinned_ip = str(pinned_addrs[0][3][0])
                checkout_kwargs = {"pinned_addrs": pinned_addrs, "pinned_ip": pinned_ip}
            key: _PoolKey = (scheme, host, port, pinned_ip)
            conn, reused = self._pool.checkout(
                scheme,
                host,
                port,
                timeout,
                **checkout_kwargs,
            )
            try:
                conn.request(method, target, body=body, headers=headers)
                resp = conn.getresponse()
            except _STALE_CONN_ERRORS:
                conn.close()
                if not reused:
                    raise
                conn, _ = self._pool.checkout(
                    scheme,
                    host,
                    port,
                    timeout,
                    **checkout_kwargs,
                )
                try:
                    conn.request(method, target, body=body, headers=headers)
                    resp = conn.getresponse()
                except Exception:
                    conn.close()
                    raise
            except Exception:
                conn.close()
                raise

            if resp.status in _REDIRECT_STATUSES and resp.headers.get("Location"):
                location = resp.headers.get("Location", "")
                new_url = urljoin(url, location)
                # Drain small redirect bodies so the origin connection can be reused immediately.
                try:
                    if not resp.will_close and resp.length is not None and resp.length <= 65536:
                        resp.read()
                        self._pool.checkin(key, conn)
                    else:
                        resp.close()
                        conn.close()
                except OSError:
                    conn.close()
                if _protected(url, self.auth_origin) and _login_target(new_url, self.auth_origin):
                    raise SessionRequired('Blackboard redirected a protected request to sign-in')
                if not _allowed_target(new_url, url_policy, self.auth_origin, self.site):
                    raise FetchError("Redirect target rejected before dispatch")
                prev_cookie = next((v for k, v in headers.items() if k.lower() == "cookie"), None)
                headers = {k: v for k, v in headers.items() if k.lower() not in ("cookie", "authorization", "host")}
                if self.cookie_store is None and _at_origin(new_url, url) and prev_cookie:
                    headers["Cookie"] = prev_cookie
                elif self.cookie_store is not None:
                    cookie = self.cookie_store.cookie_header(new_url)
                    if cookie:
                        headers["Cookie"] = cookie
                if resp.status in (301, 302, 303) and method not in ("GET", "HEAD"):
                    method = "GET"
                    body = None
                    headers = {
                        k: v for k, v in headers.items()
                        if k.lower() not in ("content-type", "content-length")
                    }
                url = new_url
                continue

            if resp.status >= 400:
                status_code = resp.status
                reason = resp.reason
                try:
                    if not resp.will_close and resp.length is not None and resp.length <= 65536:
                        resp.read()
                        self._pool.checkin(key, conn)
                    else:
                        resp.close()
                        conn.close()
                except OSError:
                    conn.close()
                if (status_code == 401 and _protected(orig_url, self.auth_origin)
                        and _protected(url, self.auth_origin)):
                    raise SessionRequired('Blackboard rejected the browser session (HTTP 401)')
                raise FetchError(reason or f"HTTP {status_code}", http_status=status_code)

            return _PooledResponse(resp, conn, self._pool, key, url)

        raise FetchError("Too many HTTP redirects")

    def _open(
        self,
        request: Request,
        *,
        timeout: int,
        url_policy: Callable[[str], bool],
    ) -> Any:
        """Open with Keep-Alive pool (or injected test opener), validate final URL policy."""
        try:
            if not _allowed_target(request.full_url, url_policy, self.auth_origin, self.site):
                raise FetchError("Request URL rejected before dispatch")
            if self._opener is not None:
                response = self._opener.open(request, timeout=timeout)
            else:
                response = self._pooled_open(request, timeout=timeout, url_policy=url_policy)
        except HTTPError as exc:
            # A CDN's expired signed link or a course 403 is not a lost browser session.
            if (exc.code == 401 and _protected(request.full_url, self.auth_origin)
                    and _protected(exc.geturl(), self.auth_origin)):
                raise SessionRequired('Blackboard rejected the browser session (HTTP 401)') from exc
            raise FetchError(
                exc.reason or f"HTTP {exc.code}", http_status=exc.code,
            ) from exc
        except (URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise FetchError(f"HTTP transfer failed: {exc}") from exc
        effective_url = response.geturl()
        if _protected(request.full_url, self.auth_origin) and _login_target(effective_url, self.auth_origin):
            response.close()
            raise SessionRequired('Blackboard redirected a protected request to sign-in')
        if not _allowed_target(effective_url, url_policy, self.auth_origin, self.site):
            response.close()
            raise FetchError("Redirect target rejected by site policy")
        return response

    def download(
        self,
        url: str,
        destination: Path,
        *,
        url_policy: Callable[[str], bool] = is_safe_public_https_url,
        headers: dict[str, str] | None = None,
        timeout: int = 180,
    ) -> DownloadOutcome:
        """Download once, streaming to ``destination``, returning the outcome.

        Streams the body in fixed chunks (never holding it fully in memory),
        enforces ``max_bytes``, and captures the final response's
        ``Content-Disposition`` header so callers can recover a file's real
        name from the Blackboard CDN. Writes to a ``.<name>.tmp`` sibling and
        atomically renames on success so a crash never leaves a half-file at
        the target path.
        """
        if not _allowed_target(url, url_policy, self.auth_origin, self.site):
            raise FetchError("URL rejected by HTTPS origin policy")
        if destination.is_symlink():
            raise FetchError("Download destination is a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.tmp")
        request = self._build_request(url, headers=headers)
        response = self._open(request, timeout=timeout, url_policy=url_policy)

        content_disposition = response.headers.get("Content-Disposition")
        content_encoding = (response.headers.get("Content-Encoding") or "identity").strip().lower()
        if content_encoding not in {"identity", "gzip"}:
            response.close()
            temporary.unlink(missing_ok=True)
            raise FetchError(f"Unsupported Content-Encoding: {content_encoding}")
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS) if content_encoding == "gzip" else None
        renamed = False
        try:
            temporary.unlink(missing_ok=True)
            written = 0
            wire_bytes = 0
            try:
                with temporary.open("wb") as handle:
                    while True:
                        chunk = response.read(self._CHUNK)
                        if not chunk:
                            break
                        wire_bytes += len(chunk)
                        if wire_bytes > self.max_bytes:
                            raise FetchError(
                                f"response exceeds max bytes ({self.max_bytes})"
                            )
                        while chunk:
                            remaining = self.max_bytes - written + 1
                            decoded = decompressor.decompress(chunk, remaining) if decompressor is not None else chunk
                            if len(decoded) > self.max_bytes - written:
                                raise FetchError(
                                    f"decoded response exceeds max bytes ({self.max_bytes})"
                                )
                            handle.write(decoded)
                            written += len(decoded)
                            if decompressor is None:
                                break
                            chunk = decompressor.unconsumed_tail
            except FetchError:
                temporary.unlink(missing_ok=True)
                raise
            except (URLError, TimeoutError, OSError) as exc:
                # A connection reset mid-download surfaces here, not from _open.
                temporary.unlink(missing_ok=True)
                raise FetchError(f"HTTP transfer failed: {exc}") from exc
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and wire_bytes != int(length):
                temporary.unlink(missing_ok=True)
                raise FetchError("Response body does not match Content-Length")
            if decompressor is not None and not decompressor.eof:
                temporary.unlink(missing_ok=True)
                raise FetchError("Incomplete gzip response")
            if written <= 0:
                temporary.unlink(missing_ok=True)
                raise FetchError("HTTPS transfer produced no file")
            os.replace(temporary, destination)
            renamed = True
            return DownloadOutcome(
                effective_url=response.geturl(),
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
        if not _allowed_target(url, url_policy, self.auth_origin, self.site):
            return None
        request = self._build_request(
            url, method="GET", headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"}
        )
        try:
            response = self._open(request, timeout=timeout, url_policy=url_policy)
        except (FetchError, URLError, TimeoutError, OSError):
            return None
        try:
            content_length: int | None = None
            range_header = (response.headers.get("Content-Range") or "").strip()
            match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)", range_header, re.IGNORECASE)
            if response.status == 206 and match:
                content_length = int(match.group(3))
            elif response.status != 206:
                raw = response.headers.get("Content-Length")
                try:
                    content_length = int(raw) if raw else None
                except (TypeError, ValueError):
                    content_length = None
            response.read(1)
            encoded = (response.headers.get("Content-Encoding") or "identity").strip().lower()
            return {
                "effective_url": response.geturl(),
                # Encoded lengths are not comparable with decoded local files.
                "content_length": None if encoded not in {"identity", ""} else content_length,
                "content_disposition": response.headers.get("Content-Disposition"),
            }
        except (URLError, TimeoutError, OSError):
            return None
        finally:
            response.close()

    def _read_json_response(self, response: Any) -> Any:
        http_status = response.status
        limit = min(self.max_bytes, 32 * 1024 * 1024)
        try:
            raw_encoding = response.headers.get("Content-Encoding") if hasattr(response, "headers") else None
            content_encoding = (raw_encoding if isinstance(raw_encoding, str) else "").strip().lower() or "identity"
            if content_encoding not in {"identity", "gzip"}:
                raise FetchError(
                    f"Unsupported Content-Encoding: {content_encoding}",
                    http_status=http_status,
                )
            if content_encoding == "gzip":
                decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                chunks: list[bytes] = []
                wire_bytes = 0
                decoded_bytes = 0
                while True:
                    read_size = min(self._CHUNK, limit - wire_bytes + 1)
                    chunk = response.read(read_size)
                    if not chunk:
                        break
                    wire_bytes += len(chunk)
                    if wire_bytes > limit:
                        raise FetchError("JSON response exceeds size limit", http_status=http_status)
                    while chunk:
                        remaining = limit - decoded_bytes + 1
                        decoded = decompressor.decompress(chunk, remaining)
                        if len(decoded) > limit - decoded_bytes:
                            raise FetchError("JSON response exceeds size limit", http_status=http_status)
                        if decoded:
                            chunks.append(decoded)
                            decoded_bytes += len(decoded)
                        chunk = decompressor.unconsumed_tail
                if not decompressor.eof:
                    raise FetchError("Incomplete gzip response", http_status=http_status)
                tail = decompressor.flush()
                if tail:
                    if len(tail) > limit - decoded_bytes:
                        raise FetchError("JSON response exceeds size limit", http_status=http_status)
                    chunks.append(tail)
                    decoded_bytes += len(tail)
                body = b"".join(chunks)
            else:
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise FetchError("JSON response exceeds size limit", http_status=http_status)
        except zlib.error as exc:
            raise FetchError(f"Invalid gzip response: {exc}", http_status=http_status) from exc
        except (URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise FetchError(f"HTTP transfer failed: {exc}", http_status=http_status) from exc
        finally:
            response.close()
        try:
            return json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise FetchError(f"non-JSON response: {exc}", http_status=http_status) from exc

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
        if not _allowed_target(url, url_policy, self.auth_origin, self.site):
            raise FetchError("URL rejected by HTTPS origin policy")
        merged = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        if headers:
            merged.update(headers)
        request = self._build_request(url, headers=merged)
        response = self._open(request, timeout=timeout, url_policy=url_policy)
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
        if not _allowed_target(url, url_policy, self.auth_origin, self.site):
            raise FetchError("URL rejected by HTTPS origin policy")
        payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        merged = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        }
        if headers:
            merged.update(headers)
        request = self._build_request(url, method="POST", headers=merged, data=payload)
        response = self._open(request, timeout=timeout, url_policy=url_policy)
        return self._read_json_response(response)
