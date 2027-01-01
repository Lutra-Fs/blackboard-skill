"""Blackboard cookie cache + RFC 6265 origin filtering over one cookie source.

``document.cookie`` misses ``HttpOnly`` cookies, so cookies come from a ``CookieProvider``:
in production the ego-browser session reading them via CDP ``Network.getCookies``. The store
depends only on the protocol, so tests (or other runtimes) can supply any cookie source.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Protocol
from urllib.parse import urlparse

from .browser_backend import BrowserUnavailable


class CookieProvider(Protocol):
    """The one thing ``CookieStore`` needs from a runtime: read cookies, then close."""

    backend: str

    def cookies(self, urls: list[str]) -> list[dict[str, Any]]: ...

    def close(self) -> None: ...


def _is_expired(cookie: dict[str, Any], now: float) -> bool:
    raw_expires = cookie.get("expires")
    if raw_expires is None or isinstance(raw_expires, bool):
        return False
    try:
        expires = float(raw_expires)
    except (TypeError, ValueError):
        return False
    return expires > 0 and expires <= now


def _cookie_key(cookie: dict[str, Any]) -> tuple[str, str, str]:
    """RFC 6265 identity of a cookie: name, domain (dots ignored) and path."""
    return (
        str(cookie.get("name") or ""),
        str(cookie.get("domain") or "").lower().strip("."),
        str(cookie.get("path") or "/"),
    )


class CookieStore:
    """Cookie cache from a ``CookieProvider``, filtered per request URL (no all-origins header).

    ``domains`` names the origins whose cookies are read (the site's ``cookie_origins()``).
    """

    def __init__(self, source: CookieProvider, *, domains: tuple[str, ...]) -> None:
        self._browser = source
        self.domains = tuple(domains)
        self._cached: list[dict[str, Any]] | None = None
        # Cookies minted in-process (an HTTP LTI handshake). They never reach the browser, so
        # every browser re-read overlays them again until ``update``/``refresh`` resets them.
        self._minted: list[dict[str, Any]] = []
        self._cache_at: float = 0.0
        self._lock = threading.Lock()

    def cookie_header(self, url: str, *, max_age_seconds: float = 300.0) -> str:
        """Return the ``name=value; ...`` cookies RFC 6265 lets ``url`` carry.

        Re-reads the cache when older than ``max_age_seconds``.
        """
        if not url:
            raise ValueError("cookie_header requires the request URL")
        now = time.time()
        return self._filtered_header(url, self._snapshot(now, max_age_seconds), now=now)

    def warm(self, *, max_age_seconds: float = 300.0) -> None:
        """Fill the cache now so later headers on any thread need no fetch."""
        self._snapshot(time.time(), max_age_seconds)

    def refresh(self) -> None:
        """Drop the cache (and any in-process minted cookies) and re-read the browser.

        A failed re-read leaves the cache empty so the next read retries rather than serving stale cookies.
        """
        with self._lock:
            self._cached = None
            self._cached = self._fetch_raw()
            self._cache_at = time.time()
            self._minted = []

    def update(self, cookies: list[dict[str, Any]]) -> None:
        """Inject a freshly captured CDP cookie snapshot into the cache, dropping minted cookies."""
        valid = [
            dict(c) for c in cookies
            if isinstance(c, dict) and c.get("name") and c.get("value")
        ]
        with self._lock:
            self._cached = valid
            self._minted = []
            self._cache_at = time.time()

    def merge(self, cookies: list[dict[str, Any]]) -> None:
        """Overlay cookies minted in-process (an HTTP LTI handshake) onto the browser's snapshot.

        ``update`` replaces the cache with what the browser holds; minted cookies never
        reach the browser, so they replace same name/domain/path entries and leave the rest.
        They are also kept in ``self._minted`` so the 300 s TTL re-read overlays them again.
        """
        incoming = [
            dict(c) for c in cookies
            if isinstance(c, dict) and c.get("name") and c.get("value")
        ]
        if not incoming:
            return
        self.warm()
        with self._lock:
            replaced = {_cookie_key(c) for c in incoming}
            self._minted = [c for c in self._minted if _cookie_key(c) not in replaced] + incoming
            self._cached = self._overlay(self._cached or [])
            self._cache_at = time.time()

    def _overlay(self, browser_cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Browser cookies with the non-expired minted ones on top (same key replaced)."""
        live = [c for c in self._minted if not _is_expired(c, time.time())]
        replaced = {_cookie_key(c) for c in live}
        return [c for c in browser_cookies if _cookie_key(c) not in replaced] + live

    def _snapshot(self, now: float, max_age_seconds: float) -> list[dict[str, Any]]:
        cached = self._cached
        if cached is not None and (now - self._cache_at) <= max_age_seconds:
            return cached
        with self._lock:
            cached = self._cached
            if cached is None or (now - self._cache_at) > max_age_seconds:
                cached = self._overlay(self._fetch_raw())
                self._cached = cached
                self._cache_at = now
            return cached

    def _filtered_header(
        self,
        url: str,
        cookies: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> str:
        parsed_url = urlparse(url)
        request_host = (parsed_url.hostname or "").lower().rstrip(".")
        if not request_host:
            return ""
        request_path = parsed_url.path or "/"
        current_time = time.time() if now is None else now
        pairs: list[str] = []
        for cookie in cookies:
            name = str(cookie.get("name") or "")
            value = str(cookie.get("value") or "")
            if not name or not value:
                continue
            if _is_expired(cookie, current_time):
                continue
            raw_domain = str(cookie.get("domain") or "")
            cookie_domain = raw_domain.lower().strip(".")
            if not cookie_domain:
                continue
            # RFC 6265 host-only cookies match exactly; domain cookies match
            # the domain itself or a subdomain. CDP may omit hostOnly for
            # older sessions, where a leading dot is the useful signal.
            host_only = cookie.get("hostOnly")
            if host_only is True or (host_only is None and not raw_domain.startswith(".")):
                host_match = request_host == cookie_domain
            else:
                host_match = request_host == cookie_domain or request_host.endswith("." + cookie_domain)
            cookie_path = str(cookie.get("path") or "/")
            if not cookie_path.startswith("/"):
                cookie_path = "/"
            path_match = (
                request_path == cookie_path
                or (cookie_path.endswith("/") and request_path.startswith(cookie_path))
                or (
                    request_path.startswith(cookie_path)
                    and request_path[len(cookie_path)] == "/"
                )
            )
            secure_match = not cookie.get("secure") or parsed_url.scheme.lower() == "https"
            if host_match and path_match and secure_match:
                pairs.append(f"{name}={value}")
        return "; ".join(pairs)

    def _fetch_raw(self) -> list[dict[str, Any]]:
        """Fetch raw CDP-style cookies through the ego-browser backend: an empty set is a valid read result."""
        try:
            return self._browser.cookies(list(self.domains))
        except RuntimeError as exc:
            raise BrowserUnavailable(
                f"cookie fetch via {self._browser.backend} backend failed: {exc}"
            ) from exc
