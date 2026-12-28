"""Blackboard cookie cache + RFC 6265 origin filtering over one browser session.

``document.cookie`` cannot see ``HttpOnly`` cookies used by Blackboard REST
and attachment sessions. :class:`CookieStore` therefore reads cookies through
the :class:`browser_backend.BrowserSession` it was constructed with (the
ego-browser page's CDP ``Network.getCookies``) and has no transport logic of
its own. Navigation and cookies consequently always come from the same browser,
and a fetch failure is a single-backend failure, never a silent switch to
another browser's cookie jar.

This module's single responsibility is cookie lifecycle: cache the raw
CDP-style cookie set for ``max_age_seconds``, and filter it per request by
RFC 6265 domain/path/secure matching so a Blackboard request only carries
Blackboard cookies and a Leganto request only carries Leganto cookies. The
resulting ``Cookie:`` header authorises :class:`safe_fetch.HttpFetcher` to
call REST APIs and download attachments directly.
"""

from __future__ import annotations

import threading
import time
from typing import Any
from urllib.parse import urlparse

from .browser_backend import BrowserSession, BrowserUnavailable


def _is_expired(cookie: dict[str, Any], now: float) -> bool:
    raw_expires = cookie.get("expires")
    if raw_expires is None or isinstance(raw_expires, bool):
        return False
    try:
        expires = float(raw_expires)
    except (TypeError, ValueError):
        return False
    return expires > 0 and expires <= now


class CookieStore:
    """Cached cookie set from the session's browser backend, filtered per-request by origin.

    Cookies are cached for ``max_age_seconds`` (default 5 minutes); call
    :meth:`refresh` to force a re-fetch when the session may have expired.
    ``domains`` names the origins whose cookies this store reads (the site's
    ``cookie_origins()``); reads are scoped to the selected site and integrations.
    """

    def __init__(self, browser: BrowserSession, *, domains: tuple[str, ...]) -> None:
        self._browser = browser
        self.domains = tuple(domains)
        self._cached: list[dict[str, Any]] | None = None
        self._cache_at: float = 0.0
        self._lock = threading.Lock()

    def cookie_header(self, url: str = "", *, max_age_seconds: float = 300.0) -> str:
        """Return a ``name=value; name=value; ...`` string for the URL's origin.

        If ``url`` is empty, returns all cached cookies (backwards compat for
        callers that don't pass a URL). Otherwise filters by RFC 6265 domain
        matching so cross-origin cookies are not leaked.
        """
        now = time.time()
        cache_at = self._cache_at
        cached = self._cached
        if cached is None or (now - cache_at) > max_age_seconds:
            with self._lock:
                cached = self._cached
                if cached is None or (now - self._cache_at) > max_age_seconds:
                    cached = self._fetch_raw()
                    self._cached = cached
                    self._cache_at = now
        if not url:
            return self._all_cookies_header(cached)
        return self._filtered_header(url, cached, now=now)

    def refresh(self) -> str:
        """Force a re-fetch on the next :meth:`cookie_header` call."""
        with self._lock:
            self._cached = None
            cached = self._fetch_raw()
            self._cached = cached
            self._cache_at = time.time()
        return self._all_cookies_header(cached)

    def cached_cookie_header(self, url: str = "") -> str | None:
        """Return the filtered header from the current cache without fetching, or ``None`` if cold."""
        cached = self._cached
        if cached is None:
            return None
        if not url:
            return self._all_cookies_header(cached)
        return self._filtered_header(url, cached)

    def update(self, cookies: list[dict[str, Any]]) -> str:
        """Inject a freshly fetched CDP cookie snapshot into the cache."""
        valid = [
            dict(c) for c in cookies
            if isinstance(c, dict) and c.get("name") and c.get("value")
        ]
        with self._lock:
            self._cached = valid
            self._cache_at = time.time()
        return self._all_cookies_header(valid)

    def _all_cookies_header(self, cookies: list[dict[str, Any]] | None = None) -> str:
        cookie_list = self._cached if cookies is None else cookies
        pairs = [f"{c['name']}={c['value']}" for c in (cookie_list or []) if c.get("name") and c.get("value")]
        return "; ".join(pairs)

    def _filtered_header(
        self,
        url: str,
        cookies: list[dict[str, Any]] | None = None,
        *,
        now: float | None = None,
    ) -> str:
        cookie_list = self._cached if cookies is None else cookies
        parsed_url = urlparse(url)
        request_host = (parsed_url.hostname or "").lower().rstrip(".")
        if not request_host:
            return ""
        request_path = parsed_url.path or "/"
        current_time = time.time() if now is None else now
        pairs: list[str] = []
        for cookie in cookie_list or []:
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
        """Fetch raw CDP-style cookies through the session's ego-browser backend.

        An empty cookie set is a valid read result; transport failures surface
        as browser dependencies, not authentication failures.
        """
        try:
            return self._browser.cookies(list(self.domains))
        except RuntimeError as exc:
            raise BrowserUnavailable(
                f"cookie fetch via {self._browser.backend} backend failed: {exc}"
            ) from exc
