from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse

from .site_config import SiteConfig


# Video transcript hosts supported by the youtube_transcripts stage (yt-dlp
# driven). TED talks use /talks/<slug> and are captured through the same
# transcript pipeline as YouTube.
VIDEO_HOSTS = frozenset({
    "www.youtube.com",
    "youtube.com",
    "youtu.be",
    "www.youtube-nocookie.com",
    "youtube-nocookie.com",
    "www.ted.com",
    "ted.com",
})


def require_blackboard_id(value: str, *, label: str = "Blackboard id") -> str:
    value = str(value or "").strip()
    if not re.fullmatch(r"_[A-Za-z0-9-]+_\d+", value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def is_public_ip_address(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only when *value* is a globally routable public IP address."""
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        address = value
    else:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address.sixtofour is not None:
            if not is_public_ip_address(address.sixtofour):
                return False
        elif address.teredo is not None:
            server, client = address.teredo
            if not (is_public_ip_address(server) and is_public_ip_address(client)):
                return False
    if (
        address.is_loopback
        or address.is_link_local
        or address.is_private
        or address.is_reserved
        or address.is_unspecified
        or address.is_multicast
        or not address.is_global
    ):
        return False
    return True


def _is_noncanonical_ip_literal(host: str) -> bool:
    """Return True if *host* is a shorthand, decimal, hex, or octal IPv4 literal."""
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        pass
    last_label = host.rsplit(".", 1)[-1]
    return bool(re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)", last_label))


def _safe_https_host(url: str) -> str | None:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
        if (
            parsed.scheme.lower() != "https"
            or not host
            or any(c.isspace() for c in host)
            or parsed.username
            or parsed.password
            or (port is not None and not (0 < port <= 65535))
        ):
            return None
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            return host if is_public_ip_address(address) else None
        if _is_noncanonical_ip_literal(host):
            return None
        return host
    except ValueError:
        return None


def is_safe_public_https_url(url: str) -> bool:
    return _safe_https_host(url) is not None


def _resolve_host_ips(host: str, port: int) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve *host* to its stream-capable A/AAAA answers.

    A patchable seam so the test suite never reaches a resolver. Raises
    ``OSError`` (``socket.gaierror``) when the name does not resolve. Scoped
    IPv6 literals (``fe80::1%en0``) are reduced to the bare address.
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return {ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos}


def is_resolved_public_https_url(url: str) -> bool:
    """``True`` only when *url* is a public HTTPS URL whose DNS answers are all public.

    Extends :func:`is_safe_public_https_url` (syntax only) with a resolver
    check, closing the SSRF/DNS-rebinding path where a public-looking hostname
    answers with a loopback, private, or link-local address. IP literals are
    checked directly, without the resolver. Fails closed: an empty answer set,
    or any ``OSError``/``ValueError`` from the resolver, rejects the URL.
    """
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
        port = urlparse(url).port or 443
        resolved = _resolve_host_ips(host, port)
    except (OSError, ValueError):
        return False
    if not resolved:
        return False
    return all(is_public_ip_address(ip) for ip in resolved)


def is_valid_http_url(url: str) -> bool:
    """Syntax check for a user-selected site, including internal addresses."""
    try:
        parsed = urlparse(url)
        return (parsed.scheme.lower() in {'http', 'https'} and bool(parsed.hostname)
                and not any(c.isspace() for c in parsed.hostname)
                and not parsed.username and not parsed.password
                and (parsed.port is None or 0 < parsed.port <= 65535))
    except ValueError:
        return False


def is_blackboard_url(
    url: str,
    *,
    prefixes: tuple[str, ...] = (),
    site_config: SiteConfig,
) -> bool:
    if not is_valid_http_url(url) or not site_config.matches_origin(url):
        return False
    if not prefixes:
        return True
    return urlparse(url).path.startswith(prefixes)


def parse_course_id(course_url: str, explicit: str | None, *, site_config: SiteConfig) -> str:
    """Infer, or confirm, the ``_NNNNN_1`` course id a Blackboard course URL names.

    The URL must belong to the configured site. An explicit id has to agree
    with the one the URL carries; otherwise the id is read from the
    ``/courses/{id}`` path or the ``course_id`` query parameter.
    """
    if not is_blackboard_url(course_url, site_config=site_config):
        raise RuntimeError(f"Course URL must use {site_config.origin}")
    inferred: str | None = None
    for pattern in (r"/courses/([^/]+)", r"[?&]course_id=([^&]+)"):
        match = re.search(pattern, course_url)
        if match:
            inferred = match.group(1)
            break
    if explicit:
        explicit = require_blackboard_id(explicit, label="Blackboard course id")
        if inferred and inferred != explicit:
            raise RuntimeError(f"Explicit course id {explicit} does not match the course URL id {inferred}")
        return explicit
    if inferred:
        return require_blackboard_id(inferred, label="Blackboard course id")
    raise RuntimeError("Could not infer course id from the course URL, e.g. https://<origin>/ultra/courses/_58445_1/outline")


def canonical_ultra_course_url(course_id: str, *, site_config: SiteConfig) -> str:
    """Return the current native Ultra outline route (without the legacy /cl segment)."""
    return f"{site_config.origin}/ultra/courses/{course_id}/outline"


def is_leganto_url(url: str, *, site_config: SiteConfig) -> bool:
    return bool(site_config.leganto_origin and site_config.matches_origin(url, site_config.leganto_origin))


def is_panopto_url(url: str, *, site_config: SiteConfig) -> bool:
    return bool(site_config.panopto_origin and site_config.matches_origin(url, site_config.panopto_origin))


def is_video_transcript_url(url: str) -> bool:
    """YouTube and TED — the two transcript-capable video hosts."""
    return _safe_https_host(url) in VIDEO_HOSTS


def is_trusted_attachment_source_url(url: str, *, site_config: SiteConfig) -> bool:
    if not is_valid_http_url(url):
        return False
    parsed = urlparse(url)
    host = parsed.hostname
    if site_config.is_blackboard_host(host):
        return site_config.matches_origin(url)
    # Blackboard's own WebDAV path is always eligible. A configured trusted
    # host/suffix may also serve an attachment or a site-specific redirect.
    if is_blackboard_url(url, prefixes=("/bbcswebdav/",), site_config=site_config):
        return True
    if not site_config.is_trusted_host(host):
        return False
    if urlparse(site_config.origin).scheme.lower() == "https" and parsed.scheme.lower() != "https":
        return False
    return True
