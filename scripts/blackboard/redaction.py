"""Single redaction module: one secret-key vocabulary, two scrubbing behaviors.

Two redaction behaviors share this module:

* key-name based scrubbing of values persisted to archive state or printed in
  CLI envelopes, and
* URL/query based scrubbing of error text.

Both use ONE vocabulary here, so a key considered secret in one context
(OAuth ``code`` in a redirect URL) is considered secret in the other (an
envelope field named ``code``). ``resource_store`` and ``browser_backend``
import from this module instead of keeping private copies.

Key matching normalizes like browser-backend errors always did: the key is
URL-unquoted up to 6 times, NFKC-normalized, and stripped to alphanumeric
compact form, then matched against :data:`SECRET_KEY_NAMES` (exact match),
:data:`SECRET_KEY_MARKERS` (substring match), or :data:`SECRET_KEY_PREFIXES`
(AWS/GCS signed-header prefixes).
"""

from __future__ import annotations

import functools
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

# ---------------------------------------------------------------------------
# Shared secret-key vocabulary
# ---------------------------------------------------------------------------

#: Exact compact-match key names that always denote a secret bearer value:
#: OAuth/SAML grant parameters and cloud-signing key ids. These apply to
#: envelope field names too (see module docs).
SECRET_KEY_NAMES = frozenset({
    "accesstoken", "apikey", "assertion", "auth", "authorization",
    "awsaccesskeyid", "clientsecret", "code", "credential",
    "googleaccessid", "idtoken", "jwt", "key", "keypairid", "nonce",
    "oauthsignature", "oauthtoken", "oauthverifier", "password", "passwd",
    "refreshtoken", "relaystate", "samlart", "samlrequest", "samlresponse",
    "secret", "session", "sessionid", "sharedaccesssignature", "sig",
    "sigalg", "signature", "state", "subscriptionkey", "ticket", "token",
})

#: Substring markers: any key whose compact form contains one of these is
#: treated as secret-bearing. Persister scrubbing contributes ``tabid`` and
#: URL-canonicalization contributes ``sign``/``auth``/``policy``/``key``
#: beyond the error-redaction markers, so both contexts stay equally strict.
SECRET_KEY_MARKERS = frozenset({
    "accesstoken", "apikey", "assertion", "auth", "authcode", "authorization",
    "clientsecret", "codeverifier", "cookie", "credential", "csrf",
    "devicecode", "idtoken", "jwt", "key", "nonce", "oauth", "password",
    "passwd", "policy", "privatekey", "refreshtoken", "relaystate", "saml",
    "secret", "sessid", "session", "sharedaccesssignature", "sign",
    "signature", "subscriptionkey", "tabid", "ticket", "token", "usercode",
    "xsrf",
})

#: Signed-request header prefixes (AWS ``X-Amz-*``, GCS ``X-Goog-*``).
SECRET_KEY_PREFIXES = ("xamz", "xgoog")


def _bounded_decode(value: str) -> str:
    decoded = str(value)
    for _ in range(6):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    return unicodedata.normalize("NFKC", decoded)


@functools.lru_cache(maxsize=4096)
def is_secret_key(value: str) -> bool:
    """True when a field/query key name marks its value as a secret.

    The key is unquoted (bounded), NFKC-normalized, and compacted to
    alphanumerics before matching, so ``Key-Pair-Id``, ``key_pair_id``, and
    ``keypairid`` all behave identically.
    """
    compact = re.sub(r"[^a-z0-9]", "", _bounded_decode(value).casefold())
    return bool(
        compact in SECRET_KEY_NAMES
        or compact.startswith(SECRET_KEY_PREFIXES)
        or any(marker in compact for marker in SECRET_KEY_MARKERS)
    )


# ---------------------------------------------------------------------------
# URL/query redaction for error text
# ---------------------------------------------------------------------------

_URL_IN_TEXT = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)
_NETWORK_PATH_REF_IN_TEXT = re.compile(
    r"(?<![:/\w])//[^\s<>'\"]+"
)
_RELATIVE_URL_IN_TEXT = re.compile(
    r"(?<![:/\w])/(?!/)[^\s<>'\"#)\]}]+"
)
_QUERY_ASSIGNMENT_IN_TEXT = re.compile(
    r"(?<![\w%.\-\[\]])(?P<key>[\w%.\-\[\]]++(?:[ \t]++[\w%.\-\[\]]++){0,2}+)[ \t]*+="
    r"(?P<value>[^&\s#]+)",
    re.UNICODE,
)
_AUTH_OR_COOKIE_HEADER_IN_TEXT = re.compile(
    r"(?i)\b((?:(?:Proxy-)?Authorization|(?:Set-)?Cookie2?)[ \t]*+:[ \t]*+)([^\r\n)\]}]+)"
)
_BEARER_TOKEN_IN_TEXT = re.compile(r"(?i)\bBearer\s+[^\s,;]+")


def _value_contains_secret_assignment(value: str) -> bool:
    decoded = _bounded_decode(value)
    if "=" not in decoded:
        return False
    for match in _QUERY_ASSIGNMENT_IN_TEXT.finditer(decoded):
        if is_secret_key(match.group("key")):
            return True
    return False


def _redact_path(path: str) -> str:
    safe_segments: list[str] = []
    for raw_segment in path.split("/"):
        segment = re.split(
            r";|%(?:25)*3b",
            raw_segment,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        decoded = _bounded_decode(segment)
        if (
            re.search(r"https?://", decoded, flags=re.IGNORECASE)
            or re.search(r"//[^/\s]*@", decoded)
            or _value_contains_secret_assignment(decoded)
        ):
            safe_segments.append("redacted")
        else:
            safe_segments.append(segment)
    return "/".join(safe_segments)


def _redact_relative_url_for_error(match: re.Match[str]) -> str:
    raw = match.group(0)
    if "?" in raw:
        return _redact_path(raw.split("?", 1)[0])
    if ";" in raw or "%3b" in raw.lower() or "%25" in raw:
        return _redact_path(raw)
    return raw


def _redact_secret_assignments(text: str) -> str:
    if "=" not in text:
        return text

    def redact_assignment(match: re.Match[str]) -> str:
        if (
            is_secret_key(match.group("key"))
            or _value_contains_secret_assignment(match.group("value"))
        ):
            return f"{match.group('key')}=<redacted>"
        return match.group(0)

    return _QUERY_ASSIGNMENT_IN_TEXT.sub(redact_assignment, text)


def redact_url_for_error(url: str) -> str:
    """Keep a URL useful for diagnosis without retaining auth-bearing parts."""
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError:
        return "<redacted-url>"
    if not parsed.scheme or not hostname:
        return "<redacted-url>"
    host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    safe_path = _redact_path(parsed.path)
    return urlunsplit((parsed.scheme, netloc, safe_path, "", ""))


def redact_urls_for_error(text: str) -> str:
    """Scrub URLs, auth/cookie headers, and secret assignments from error text.

    Absolute URLs keep scheme/host/path but drop queries and auth-bearing path
    segments; relative URLs strip queries and matrix parameters; auth/cookie
    headers, Bearer tokens, and bare ``key=value`` assignments whose key is in
    the shared vocabulary are masked. Used for backend and CLI error messages
    (never for archived course content).
    """
    normalized = text.replace("\\/", "/")
    redacted = _URL_IN_TEXT.sub(
        lambda match: redact_url_for_error(match.group(0)),
        normalized,
    )
    redacted = _NETWORK_PATH_REF_IN_TEXT.sub(
        lambda match: redact_url_for_error(
            "https:" + match.group(0)
        ).removeprefix("https:"),
        redacted,
    )
    redacted = _RELATIVE_URL_IN_TEXT.sub(
        _redact_relative_url_for_error,
        redacted,
    )
    redacted = _AUTH_OR_COOKIE_HEADER_IN_TEXT.sub(r"\1<redacted>", redacted)
    redacted = _BEARER_TOKEN_IN_TEXT.sub("Bearer [redacted]", redacted)
    return _redact_secret_assignments(redacted)


# ---------------------------------------------------------------------------
# Key-name based scrubbing for persisted values
# ---------------------------------------------------------------------------

_URL_IN_VALUE = re.compile(r'https?://[^\s<>"\x27)]+')
_NETWORK_PATH_REF_IN_VALUE = re.compile(
    r'(?<![:/\w])//(?:localhost|[^\s/.<>"\x27)]++(?:\.[^\s/.<>"\x27)]++)++)(?::\d++)?/[^\s<>"\x27)]*+'
)
_RELATIVE_URL_IN_VALUE = re.compile(
    r'(?<![:/\w])/(?!/)[^\s<>"\x27)]+'
)
_RELATIVE_URL_HAS_PARAMS = re.compile(
    r'(?:\?[^#\s]*=|(?:;|%(?:25)*3b)[^/\s]*=)',
    re.IGNORECASE,
)


def _scrub_relative_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    if _RELATIVE_URL_HAS_PARAMS.search(raw) or "/bbcswebdav/" in raw:
        return stable_url(raw)
    return raw


def stable_url(value: str) -> str:
    """Drop transient auth parameters while preserving existing asset IDs."""
    try:
        p = urlsplit(value)
    except ValueError:
        return "<redacted-url>"
    safe_path = _redact_path(p.path)
    if "/bbcswebdav/" in safe_path or "blackboardcdn" in p.netloc:
        query = ""
    else:
        query = urlencode([
            (k, v)
            for k, v in parse_qsl(p.query, keep_blank_values=True)
            if not is_secret_key(k) and not _value_contains_secret_assignment(v)
        ])
    return urlunsplit((p.scheme, p.netloc.split("@")[-1], safe_path, query, ""))


def clean(value):
    """Recursively drop credential-bearing keys and scrub URLs from a value.

    Dict keys are checked against the shared secret-key vocabulary; strings
    have their absolute URLs, protocol-relative URLs, and parameterized
    relative URLs canonicalized through :func:`stable_url`, and Bearer tokens
    masked. Used before values or archived course text are persisted to archive
    state or printed in CLI envelopes (error strings should also pass through
    :func:`redact_urls_for_error`).
    """
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if not is_secret_key(str(k))}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        text = _URL_IN_VALUE.sub(lambda m: stable_url(m[0]), value)
        text = _NETWORK_PATH_REF_IN_VALUE.sub(lambda m: stable_url(m[0]), text)
        text = _RELATIVE_URL_IN_VALUE.sub(_scrub_relative_url, text)
        return _BEARER_TOKEN_IN_TEXT.sub("Bearer [redacted]", text)
    return value
