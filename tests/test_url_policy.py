"""Public-URL policy: syntax plus DNS answers.

``is_safe_public_https_url`` is the syntactic check. ``is_resolved_public_https_url``
adds a resolver step so a public-looking hostname whose DNS answers are not all
public addresses — loopback, private, link-local (cloud metadata), CGNAT — is
rejected before any socket is opened. The resolver is reached only through the
``url_policy._resolve_host_ips`` seam, which every test here patches.
"""
from __future__ import annotations

import contextlib
import ipaddress
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import url_policy
from blackboard.url_policy import (
    _resolve_host_ips,
    is_resolved_public_https_url,
    is_safe_public_https_url,
)

# Captured at import time, before conftest's session-wide offline stub replaces
# the module attribute, so ResolveHostIpsTests can exercise the real resolver seam.
REAL_RESOLVE_HOST_IPS = url_policy._resolve_host_ips
assert REAL_RESOLVE_HOST_IPS.__module__ == "blackboard.url_policy"

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
HOST = "cdn.example.edu"

#: Hostnames answering with any of these must be rejected.
NON_PUBLIC_ANSWERS = [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "::1",
    "192.168.1.1", "172.16.0.1", "0.0.0.0", "100.64.0.1", "::ffff:127.0.0.1", "fe80::1", "fd00::1",
]


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return ipaddress.ip_address(value)


def _resolver(*answers: str):
    """Patch the resolver seam to return ``answers`` (or raise when given an exception)."""
    if len(answers) == 1 and isinstance(answers[0], BaseException):
        return patch("blackboard.url_policy._resolve_host_ips", side_effect=answers[0])
    return patch("blackboard.url_policy._resolve_host_ips", return_value={_ip(a) for a in answers})


def _never_resolve():
    return patch("blackboard.url_policy._resolve_host_ips", side_effect=AssertionError("resolver must not be reached"))


@contextlib.contextmanager
def _real_resolver(**getaddrinfo_kwargs):
    """Restore the real seam on top of the conftest stub and script ``socket.getaddrinfo``."""
    with patch("blackboard.url_policy._resolve_host_ips", REAL_RESOLVE_HOST_IPS), \
            patch("blackboard.url_policy.socket.getaddrinfo", **getaddrinfo_kwargs) as getaddrinfo:
        yield getaddrinfo


class ResolvedPublicHttpsUrlTests(unittest.TestCase):
    def test_public_hostname_with_public_answers_is_accepted(self) -> None:
        for answers in ((PUBLIC_V4,), (PUBLIC_V6,), (PUBLIC_V4, PUBLIC_V6)):
            with self.subTest(answers=answers), _resolver(*answers) as resolve:
                self.assertTrue(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))
                self.assertEqual(resolve.call_count, 1)
                resolve.assert_called_once_with(HOST, 443)

    def test_explicit_port_is_passed_to_the_resolver(self) -> None:
        with _resolver(PUBLIC_V4) as resolve:
            self.assertTrue(is_resolved_public_https_url(f"https://{HOST}:8443/doc.pdf"))
        resolve.assert_called_once_with(HOST, 8443)

    def test_hostname_resolving_to_loopback_private_or_link_local_is_rejected(self) -> None:
        # The brief's four canonical SSRF targets plus the rest of the non-public space.
        for answer in NON_PUBLIC_ANSWERS:
            with self.subTest(answer=answer), _resolver(answer):
                self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))
                self.assertFalse(is_resolved_public_https_url(f"https://{HOST}:8443/latest/meta-data/"))

    def test_mixed_public_and_non_public_answers_are_rejected(self) -> None:
        # Every answer must be public: one bad record is enough to refuse.
        for answers in ((PUBLIC_V4, "10.0.0.1"), ("127.0.0.1", PUBLIC_V4), (PUBLIC_V4, PUBLIC_V6, "::1")):
            with self.subTest(answers=answers), _resolver(*answers):
                self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))

    def test_empty_answer_set_is_rejected(self) -> None:
        with _resolver():
            self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))

    def test_resolver_errors_fail_closed(self) -> None:
        for error in (socket.gaierror(-2, "Name or service not known"), OSError("resolver unreachable"),
                      ValueError("bad idna"), UnicodeError("encoding")):
            with self.subTest(error=type(error).__name__), _resolver(error):
                self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))

    def test_ip_literals_are_judged_without_the_resolver(self) -> None:
        with _never_resolve():
            self.assertTrue(is_resolved_public_https_url(f"https://{PUBLIC_V4}/doc.pdf"))
            self.assertTrue(is_resolved_public_https_url(f"https://[{PUBLIC_V6}]/doc.pdf"))
            for literal in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "[::1]", "2130706433", "0x7f000001", "127.1"):
                with self.subTest(literal=literal):
                    self.assertFalse(is_resolved_public_https_url(f"https://{literal}/doc.pdf"))

    def test_syntactically_unsafe_urls_never_reach_the_resolver(self) -> None:
        with _never_resolve():
            for url in (
                f"http://{HOST}/doc.pdf", f"https://{HOST}:0/doc.pdf", f"https://{HOST}:70000/doc.pdf",
                f"https://user:pw@{HOST}/doc.pdf", "https://localhost/doc.pdf", f"https://{HOST}.local/doc.pdf",
                f"https://{HOST}.internal/doc.pdf", "https:///doc.pdf", f"https://{HOST} /doc.pdf", "not a url",
            ):
                with self.subTest(url=url):
                    self.assertFalse(is_resolved_public_https_url(url))

    def test_syntactic_check_stays_offline(self) -> None:
        # is_safe_public_https_url must remain a pure syntax check (used for planning).
        with _never_resolve():
            self.assertTrue(is_safe_public_https_url(f"https://{HOST}/doc.pdf"))
            self.assertFalse(is_safe_public_https_url("https://127.0.0.1/doc.pdf"))

    def test_resolved_check_closes_the_gap_the_syntactic_check_leaves_open(self) -> None:
        url = f"https://{HOST}/latest/meta-data/"
        with _resolver("169.254.169.254"):
            self.assertTrue(is_safe_public_https_url(url))  # looks fine on paper
            self.assertFalse(is_resolved_public_https_url(url))  # but resolves to the metadata service


class ResolveHostIpsTests(unittest.TestCase):
    """The real seam (restored over the conftest stub) against a scripted ``getaddrinfo``."""

    def test_uses_getaddrinfo_with_stream_sockets_and_parses_both_families(self) -> None:
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_V4, 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (PUBLIC_V6, 443, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%en0", 443, 0, 5)),
        ]
        with _real_resolver(return_value=infos) as getaddrinfo:
            resolved = _resolve_host_ips(HOST, 8443)
        getaddrinfo.assert_called_once_with(HOST, 8443, type=socket.SOCK_STREAM)
        self.assertEqual(resolved, {_ip(PUBLIC_V4), _ip("93.184.216.35"), _ip(PUBLIC_V6), _ip("fe80::1")})

    def test_scoped_link_local_answer_is_rejected_through_the_policy(self) -> None:
        infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%en0", 443, 0, 5))]
        with _real_resolver(return_value=infos):
            self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))

    def test_resolver_exceptions_propagate_to_the_policy(self) -> None:
        for error in (socket.gaierror(-2, "Name or service not known"), OSError("temporary failure")):
            with self.subTest(error=type(error).__name__), _real_resolver(side_effect=error):
                with self.assertRaises(OSError):
                    _resolve_host_ips(HOST, 443)
                self.assertFalse(is_resolved_public_https_url(f"https://{HOST}/doc.pdf"))


if __name__ == "__main__":
    unittest.main()
