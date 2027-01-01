"""Pure-HTTP LTI 1.1/1.3 handshake for Blackboard LTI tools, with minted-cookie capture.

A browser opening an LTI placement auto-submits the HTML forms Blackboard and the LTI
gateway return. This module replays that chain with ``httpx`` so a signed-in session's
cookies reach the tool without a browser navigation: Blackboard cookies are sent to the
Blackboard origin only, and the cookies the tool mints are taken from the client jar and
merged into the session's ``CookieStore``.

Every hop must stay on the Blackboard origin, Blackboard's LTI 1.3 gateway
(``developer.blackboard.com``) or the configured target origin; anything else is refused
with ``LtiHttpError`` so callers can fail closed. A Blackboard sign-in
redirect raises ``SessionRequired`` and is never masked.
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from .browser_backend import SessionRequired
from .cookie_store import CookieStore
from .safe_fetch import HttpFetcher, login_target
from .site_config import SiteConfig
from .url_policy import is_resolved_public_https_url, is_safe_public_https_url, is_valid_http_url

import httpx


DEVELOPER_GATEWAY_ORIGIN = "https://developer.blackboard.com"
"""Blackboard's LTI 1.3 OIDC gateway: the launch form posts the ``id_token`` here."""

_BLACKBOARD_LAUNCH_PREFIX = "/webapps/blackboard/"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_METHOD_REWRITE_STATUSES = frozenset({301, 302, 303})
# Redirect cap per step bounds cookie re-sending and policy checks to a fixed number of hops.
_MAX_REDIRECT_HOPS = 10
# A launch, the gateway handoff, the tool launch and Panopto's WebForms postback.
_MAX_FORM_SUBMISSIONS = 4
# Bounded cap for the in-memory HTML of each step.
_MAX_HTML_BYTES = 8 * 1024 * 1024
_CHUNK = 64 * 1024
_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
# LTI 1.3 (``id_token``), LTI 1.1 (``lti_message_type``), and LTI 1.3 OIDC login initiation
# forms (``login_hint`` + ``target_link_uri``) that a browser auto-submits during launch.
_LTI_LAUNCH_INPUTS = ("id_token", "lti_message_type")
_LTI_OIDC_LOGIN_INPUTS = ("login_hint", "target_link_uri")
# Panopto's LTI landing page posts back once it has checked whether it runs inside an iframe.
_WEBFORMS_POSTBACK_INPUTS = ("checkedLtiPostMessage", "hiddenInIFrame")
_WEBFORMS_POSTBACK_FIELDS = {
    "__EVENTTARGET": "checkedLtiPostMessage",
    "__EVENTARGUMENT": "",
    "checkedLtiPostMessage": "true",
    "hiddenInIFrame": "false",
}


@dataclass(frozen=True)
class LtiLaunchResult:
    """Where the handshake landed: the final URL, its bounded HTML and the cookies the target origin minted."""

    final_url: str
    html: str
    cookies: list[dict[str, Any]]


class LtiHttpError(RuntimeError):
    """The LTI handshake cannot be replayed over HTTP: a refused hop, a transfer failure or a bounded read."""


@dataclass
class _HtmlForm:
    action: str
    method: str
    inputs: dict[str, str]


class _FormParser(HTMLParser):
    """Collect every ``<form>`` with its enabled hidden inputs (character references decoded)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_HtmlForm] = []
        self._form: _HtmlForm | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.lower(): value for key, value in attrs}
        if tag == "form":
            self._flush()
            self._form = _HtmlForm(
                action=attributes.get("action") or "",
                method=(attributes.get("method") or "get").lower(),
                inputs={},
            )
        elif tag == "input" and self._form is not None:
            if (attributes.get("type") or "text").lower() != "hidden" or "disabled" in attributes:
                return
            name = attributes.get("name")
            if name:
                self._form.inputs[name] = attributes.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._flush()

    def close(self) -> None:
        self._flush()
        super().close()

    def _flush(self) -> None:
        if self._form is not None:
            self.forms.append(self._form)
            self._form = None


def _auto_submit_form(html: str) -> tuple[_HtmlForm, bool] | None:
    """The first POST form a browser would submit on its own, as ``(form, is_webforms_postback)``.

    An LTI launch handoff carries ``id_token`` or ``lti_message_type``; Panopto's LTI landing
    page carries its iframe/postMessage check inputs and is posted back in place. The LTI
    handoffs are checked first so a landing page that embeds both is never mistaken for a postback.
    """
    parser = _FormParser()
    parser.feed(html)
    parser.close()
    postbacks: list[_HtmlForm] = []
    for form in parser.forms:
        if form.method != "post":
            continue
        if any(name in form.inputs for name in _LTI_LAUNCH_INPUTS):
            return form, False
        if all(name in form.inputs for name in _LTI_OIDC_LOGIN_INPUTS):
            return form, False
        if all(name in form.inputs for name in _WEBFORMS_POSTBACK_INPUTS):
            postbacks.append(form)
    if postbacks:
        return postbacks[0], True
    return None


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def _validated_launch_url(launch_url: str, site_config: SiteConfig) -> str:
    if not is_valid_http_url(launch_url) or not site_config.matches_origin(launch_url):
        raise LtiHttpError("LTI launch URL must be on the Blackboard site origin")
    if not urlsplit(launch_url).path.startswith(_BLACKBOARD_LAUNCH_PREFIX):
        raise LtiHttpError("LTI launch URL must be under /webapps/blackboard/")
    return launch_url


def _validated_target_origin(target_origin: str) -> str:
    parts = urlsplit(target_origin or "")
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or not is_valid_http_url(target_origin)
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise LtiHttpError("LTI target origin must be an HTTPS origin without a path")
    return f"https://{parts.netloc}"


def _allowed(url: str, site_config: SiteConfig, target_origin: str, *, resolve_dns: bool) -> bool:
    """Only the Blackboard origin, its LTI 1.3 gateway and the target origin may carry the handshake."""
    if site_config.matches_origin(url) or site_config.matches_origin(url, target_origin):
        return True
    if not site_config.matches_origin(url, DEVELOPER_GATEWAY_ORIGIN):
        return False
    # The gateway is not operator-configured like the other two origins: on the network
    # it must also resolve to public addresses. An injected transport skips the resolver.
    return is_resolved_public_https_url(url) if resolve_dns else is_safe_public_https_url(url)


def transport_for(fetcher: Any) -> httpx.BaseTransport | None:
    """The ``HttpFetcher``'s transport: an injected ``httpx`` transport, or ``None`` for the network.

    A fetcher double without a ``transport`` attribute, or with one that is not an ``httpx``
    transport, disables the HTTP handshake (``LtiHttpError``) so callers fail closed.
    """
    if not hasattr(fetcher, "transport"):
        raise LtiHttpError("Fetcher exposes no HTTP transport")
    transport = getattr(fetcher, "transport", None)
    if transport is not None and not isinstance(transport, httpx.BaseTransport):
        raise LtiHttpError("Fetcher transport is not an httpx.BaseTransport")
    return transport


def _minted_cookies(
    client: httpx.Client, target_origin: str, site_config: SiteConfig,
) -> list[dict[str, Any]]:
    """Cookies the target origin set during the handshake, as ``CookieStore``-compatible dicts.

    Blackboard's own host is never a minting target: a tool response cannot overwrite the
    browser's Blackboard session cookie in the store.
    """
    target_host = (urlsplit(target_origin).hostname or "").lower()
    blackboard_host = (urlsplit(site_config.origin).hostname or "").lower()
    minted: list[dict[str, Any]] = []
    for cookie in client.cookies.jar:
        host = (cookie.domain or "").lower().lstrip(".")
        if host != target_host or host == blackboard_host or cookie.value is None:
            continue
        minted.append({
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "secure": cookie.secure,
            "httpOnly": cookie.has_nonstandard_attr("HttpOnly"),
            "expires": cookie.expires,
        })
    return minted


def _decode(response: httpx.Response, raw: bytes) -> str:
    try:
        encoding = response.charset_encoding or "utf-8"
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _gunzip(data: bytes, limit: int) -> bytes:
    """Inflate gzip in bounded steps so a small wire body cannot inflate without limit."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    pending = data
    try:
        while pending:
            step = decompressor.decompress(pending, _CHUNK)
            if len(out) + len(step) > limit:
                raise LtiHttpError(f"LTI response exceeds {limit} decoded bytes")
            out.extend(step)
            pending = decompressor.unconsumed_tail
        if not decompressor.eof:
            raise LtiHttpError("Incomplete gzip response")
        tail = decompressor.flush()
    except zlib.error as exc:
        raise LtiHttpError(f"Invalid gzip response: {exc}") from exc
    if len(out) + len(tail) > limit:
        raise LtiHttpError(f"LTI response exceeds {limit} decoded bytes")
    out.extend(tail)
    return bytes(out)


def _read_bounded(response: httpx.Response) -> bytes:
    """Read at most ``_MAX_HTML_BYTES`` wire and decoded bytes; the response is always closed."""
    try:
        encoding = (response.headers.get("Content-Encoding") or "").strip().lower() or "identity"
        if encoding not in {"identity", "gzip"}:
            raise LtiHttpError(f"Unsupported Content-Encoding: {encoding}")
        wire = bytearray()
        for chunk in response.iter_raw(chunk_size=_CHUNK):
            if len(wire) + len(chunk) > _MAX_HTML_BYTES:
                raise LtiHttpError(f"LTI response exceeds {_MAX_HTML_BYTES} bytes")
            wire.extend(chunk)
    except httpx.HTTPError as exc:
        raise LtiHttpError(f"HTTP transfer failed: {exc}") from exc
    finally:
        response.close()
    return _gunzip(bytes(wire), _MAX_HTML_BYTES) if encoding == "gzip" else bytes(wire)


def _send(
    client: httpx.Client, method: str, url: str, headers: dict[str, str], body: bytes | None,
) -> httpx.Response:
    """Dispatch one hop; the caller owns the streaming response."""
    try:
        request = httpx.Request(method, url, headers=httpx.Headers(headers), content=body)
    except httpx.InvalidURL as exc:
        raise LtiHttpError("LTI request URL rejected before dispatch") from exc
    try:
        return client.send(request, stream=True, auth=None, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise LtiHttpError(f"HTTP transfer failed: {exc}") from exc


def _hop_headers(
    url: str,
    *,
    client: httpx.Client,
    site_config: SiteConfig,
    cookie_store: CookieStore,
    post_from: tuple[str, str] | None,
) -> dict[str, str]:
    """Headers for one hop: Blackboard cookies only to the Blackboard origin, jar cookies elsewhere.

    ``post_from`` is the ``(page_url, page_origin)`` whose form is being submitted, for the
    ``Origin``/``Referer`` a browser would send (full URL same-origin, origin only across).
    """
    headers: dict[str, str] = {}
    if site_config.matches_origin(url):
        cookie = cookie_store.cookie_header(url)
    else:
        # The client jar is consulted explicitly: it only ever holds cookies a handshake
        # response set for its own host, never the browser's Blackboard session.
        probe = httpx.Request("GET", url)
        client.cookies.set_cookie_header(probe)
        cookie = probe.headers.get("Cookie") or ""
    if cookie:
        headers["Cookie"] = cookie
    if post_from is not None:
        page_url, page_origin = post_from
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Origin"] = page_origin
        headers["Referer"] = page_url if site_config.matches_origin(page_url, _origin_of(url)) else page_origin
    return headers


def _follow_redirects(
    client: httpx.Client,
    url: str,
    method: str,
    body: bytes | None,
    *,
    site_config: SiteConfig,
    target_origin: str,
    resolve_dns: bool,
    cookie_store: CookieStore,
    post_from: tuple[str, str] | None,
) -> tuple[str, httpx.Response]:
    """Follow up to ``_MAX_REDIRECT_HOPS`` redirects under the origin policy; returns the final streaming response."""
    hops = 0
    while True:
        headers = _hop_headers(
            url, client=client, site_config=site_config, cookie_store=cookie_store, post_from=post_from,
        )
        response = _send(client, method, url, headers, body)
        location = response.headers.get("Location") if response.status_code in _REDIRECT_STATUSES else None
        if location is None:
            if response.status_code == 401 and site_config.matches_origin(url):
                response.close()
                raise SessionRequired('Blackboard rejected the browser session (HTTP 401)')
            return url, response
        status_code = response.status_code
        response.close()
        try:
            next_url = urljoin(url, location)
        except ValueError as exc:
            raise LtiHttpError("LTI redirect target rejected before dispatch") from exc
        if login_target(next_url, site_config.origin):
            raise SessionRequired('Blackboard redirected the LTI launch to sign-in')
        if not _allowed(next_url, site_config, target_origin, resolve_dns=resolve_dns):
            raise LtiHttpError("LTI redirect target outside the allowed origins")
        if status_code in _METHOD_REWRITE_STATUSES and method != "GET":
            method, body = "GET", None
        # Redirects are fresh navigations: no form Origin/Referer carries over.
        post_from = None
        url, hops = next_url, hops + 1
        if hops > _MAX_REDIRECT_HOPS:
            raise LtiHttpError("Too many HTTP redirects")


def launch_lti_http(
    launch_url: str,
    *,
    site_config: SiteConfig,
    target_origin: str,
    cookie_store: CookieStore,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 30.0,
) -> LtiLaunchResult:
    """Replay one LTI placement launch over HTTP and return where it landed.

    GETs ``launch_url`` with the session's Blackboard cookies, follows redirects and the HTML
    forms a browser would auto-submit (LTI 1.1/1.3 handoffs, Panopto's WebForms postback), and
    merges the cookies the target origin minted into ``cookie_store``. Hops are limited to
    the Blackboard origin, ``developer.blackboard.com`` and ``target_origin``.

    Raises ``SessionRequired`` on a Blackboard sign-in redirect (never masked by a fallback)
    and ``LtiHttpError`` for anything else that stops the handshake.
    """
    launch_url = _validated_launch_url(launch_url, site_config)
    target_origin = _validated_target_origin(target_origin)
    if transport is not None and not isinstance(transport, httpx.BaseTransport):
        raise LtiHttpError("Transport must be an httpx.BaseTransport")
    resolve_dns = transport is None
    url, method, body, post_from = launch_url, "GET", None, None
    with httpx.Client(
        transport=transport,
        follow_redirects=False,
        timeout=timeout,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    ) as client:
        for _ in range(_MAX_FORM_SUBMISSIONS + 1):
            final_url, response = _follow_redirects(
                client, url, method, body,
                site_config=site_config, target_origin=target_origin, resolve_dns=resolve_dns,
                cookie_store=cookie_store, post_from=post_from,
            )
            html = _decode(response, _read_bounded(response))
            if login_target(final_url, site_config.origin):
                raise SessionRequired('Blackboard redirected the LTI launch to sign-in')
            auto = _auto_submit_form(html)
            if auto is None:
                minted = _minted_cookies(client, target_origin, site_config)
                if minted:
                    cookie_store.merge(minted)
                return LtiLaunchResult(final_url, html, minted)
            form, postback = auto
            try:
                action = urljoin(final_url, form.action)
            except ValueError as exc:
                raise LtiHttpError("LTI form action rejected before dispatch") from exc
            if not _allowed(action, site_config, target_origin, resolve_dns=resolve_dns):
                raise LtiHttpError("LTI form action outside the allowed origins")
            fields = dict(form.inputs)
            if postback:
                fields.update(_WEBFORMS_POSTBACK_FIELDS)
            url, method, body = action, "POST", urlencode(fields).encode("utf-8")
            post_from = (final_url, _origin_of(final_url))
    raise LtiHttpError("Too many LTI form submissions")


def launch_for_fetcher(
    launch_url: str,
    *,
    fetcher: HttpFetcher,
    site_config: SiteConfig,
    target_origin: str,
    cookie_store: CookieStore | None = None,
) -> LtiLaunchResult:
    """Replay one LTI launch through *fetcher*: its transport and, unless given, its cookie store.

    The one entry point for callers holding a session fetcher; ``LtiHttpError`` is raised
    before any request when no cookie store is attached or ``target_origin`` is unconfigured.
    """
    if not target_origin:
        raise LtiHttpError("LTI target origin is not configured")
    store = cookie_store if cookie_store is not None else fetcher.cookie_store
    if store is None:
        raise LtiHttpError("Fetcher exposes no cookie store")
    return launch_lti_http(
        launch_url,
        site_config=site_config,
        target_origin=target_origin,
        cookie_store=store,
        transport=transport_for(fetcher),
    )
