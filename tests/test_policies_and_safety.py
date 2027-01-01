"""URL, crawl, filename, and archive-boundary policy checks.

``is_safe_public_https_url`` is the syntactic check; ``is_resolved_public_https_url``
adds a resolver step so a public-looking hostname whose DNS answers are not all
public addresses — loopback, private, link-local (cloud metadata), CGNAT — is
rejected before any socket is opened. The resolver is reached only through the
``url_policy._resolve_host_ips`` seam, which every test here patches.
"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import shutil
import socket
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import panopto_transcripts
from blackboard import reading_lists
from blackboard import url_policy
from blackboard.archive_io import (
    ArchiveIntegrityError,
    safe_archive_path,
    safe_artifact_name,
    safe_path_component,
    strip_unsafe_filename_chars,
)
from blackboard.archive_repository import ArchiveState, MetadataWriter
from blackboard.content_rules import safe_filename
from blackboard.crawl_policy import evaluate_crawl_completeness
from blackboard.providers import attachment_download
from blackboard.safe_fetch import HttpFetcher, filename_from_content_disposition
from blackboard.site_config import SiteConfig
from blackboard.sync_models import Attachment, Page
from blackboard.url_policy import (
    _resolve_host_ips,
    is_resolved_public_https_url,
    is_safe_public_https_url,
    parse_course_id,
    require_blackboard_id,
)
from http_fixture import ScriptedTransport, mock_response
from site_fixture import EXAMPLE_SITE

# Captured at import time, before conftest's session-wide offline stub replaces
# the module attribute, so ResolveHostIpsTests can exercise the real resolver seam.
REAL_RESOLVE_HOST_IPS = url_policy._resolve_host_ips
assert REAL_RESOLVE_HOST_IPS.__module__ == "blackboard.url_policy"

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
HOST = "cdn.example.edu"
COURSE_ID = "_9007_1"
SITE = SiteConfig(origin="https://blackboard.example.edu", trusted_hosts=("files.example.edu",))
ATTACHMENT_URL = "https://files.example.edu/course/xid-1"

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
        # test_safe_fetch covers the full syntactic literal list; here we assert the
        # resolver is never consulted and that shorthand loopback forms stay rejected.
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


def _page(
    content_id: str,
    *,
    title: str | None = None,
    parent_id: str | None = None,
    parent_title: str | None = None,
    depth: int = 0,
    breadcrumbs: list[str] | None = None,
    body_text: str = 'Body',
) -> Page:
    label = title or f'Page {content_id}'
    return Page(
        content_id=content_id,
        title=label,
        parent_title=parent_title,
        parent_id=parent_id,
        depth=depth,
        breadcrumbs=breadcrumbs if breadcrumbs is not None else [label],
        url=f'https://learn.example.edu/ultra/courses/_1_1/outline/edit/document/{content_id}',
        body_text=body_text,
    )


def _make_flat_boundary(count: int) -> list[Page]:
    return [
        _page(
            f'_{i}_1',
            title=f'Item {i}',
            parent_id='_course_root_1',
            parent_title='_course_root_1',
            depth=0,
            breadcrumbs=[f'Item {i}'],
            body_text=f'Body {i}',
        )
        for i in range(count)
    ]


def _make_deep_chain(count: int) -> list[Page]:
    return [
        _page(
            f'_{i}_1',
            title=f'Node {i}',
            parent_id=None if i == 0 else f'_{i - 1}_1',
            parent_title=None if i == 0 else f'Node {i - 1}',
            depth=i,
            breadcrumbs=[f'Node {i}'],
            body_text=f'Body {i}',
        )
        for i in range(count)
    ]


class CrawlPolicyTests(unittest.TestCase):
    def test_duplicate_node_ids_are_flagged(self) -> None:
        pages = [_page('_1_1', title='First'), _page('_1_1', title='Duplicate')]
        result = evaluate_crawl_completeness(pages, {})
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(result['complete'])
        self.assertFalse(result['safe_to_replace'])
        self.assertEqual(result['reasons'], ['duplicate-node-id'])

    def test_boundary_parents_are_sorted_and_allowed(self) -> None:
        pages = [
            _page('_1_1', parent_id='_container_b', parent_title='_container_b', depth=0, breadcrumbs=['One']),
            _page('_2_1', parent_id='_container_a', parent_title='_container_a', depth=0, breadcrumbs=['Two']),
            _page('_3_1', parent_id='_container_b', parent_title='_container_b', depth=0, breadcrumbs=['Three']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertEqual(result['status'], 'complete')
        self.assertTrue(result['complete'])
        self.assertEqual(result['reasons'], [])
        self.assertEqual(result['boundary_parent_ids'], ['_container_a', '_container_b'])

    def test_missing_parent_is_flagged_when_not_boundary(self) -> None:
        cases = [
            # depth != 0
            _page('_1_1', parent_id='_missing_1', parent_title='_missing_1', depth=1, breadcrumbs=['One']),
            # len(breadcrumbs) != 1
            _page('_2_1', parent_id='_missing_2', parent_title='_missing_2', depth=0, breadcrumbs=['Root', 'Two']),
            # parent_title != parent_id
            _page('_3_1', parent_id='_missing_3', parent_title='Missing Folder', depth=0, breadcrumbs=['Three']),
        ]
        for page in cases:
            with self.subTest(content_id=page.content_id):
                result = evaluate_crawl_completeness([page], {})
                self.assertFalse(result['complete'])
                self.assertEqual(result['reasons'], ['missing-parent'])
                self.assertEqual(result['boundary_parent_ids'], [])

    def test_self_loop_is_detected(self) -> None:
        result = evaluate_crawl_completeness([_page('_1_1', parent_id='_1_1')], {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_multi_node_cycle_is_detected(self) -> None:
        pages = [
            _page('_1_1', parent_id='_3_1', depth=1, breadcrumbs=['A']),
            _page('_2_1', parent_id='_1_1', depth=1, breadcrumbs=['B']),
            _page('_3_1', parent_id='_2_1', depth=1, breadcrumbs=['C']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_lasso_cycle_is_detected(self) -> None:
        pages = [
            _page('_tail_1', parent_id='_entry_1', depth=2, breadcrumbs=['Tail']),
            _page('_entry_1', parent_id='_loop_1', depth=1, breadcrumbs=['Entry']),
            _page('_loop_1', parent_id='_entry_1', depth=1, breadcrumbs=['Loop']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_disconnected_cyclic_component_after_acyclic_components_is_detected_once(self) -> None:
        pages = [
            # Acyclic component populates the verified set first.
            _page('_ok_root', parent_id=None, depth=0),
            _page('_ok_child', parent_id='_ok_root', depth=1),
            _page('_ok_leaf', parent_id='_ok_child', depth=2),
            # Disconnected cyclic components later in iteration order.
            _page('_cyc1_a', parent_id='_cyc1_b', depth=1),
            _page('_cyc1_b', parent_id='_cyc1_a', depth=1),
            _page('_cyc2_a', parent_id='_cyc2_b', depth=1),
            _page('_cyc2_b', parent_id='_cyc2_a', depth=1),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])
        self.assertEqual(result['reasons'].count('parent-cycle'), 1)

    def test_scaling_remains_linear_for_deep_chain_and_flat_boundary(self) -> None:
        for name, builder in (('flat_boundary', _make_flat_boundary), ('deep_chain', _make_deep_chain)):
            with self.subTest(topology=name):
                small_pages = builder(200)
                large_pages = builder(2000)

                self.assertTrue(evaluate_crawl_completeness(small_pages, {})['complete'])
                self.assertTrue(evaluate_crawl_completeness(large_pages, {})['complete'])

                small_samples, large_samples = [], []
                for _ in range(5):
                    start = time.perf_counter()
                    evaluate_crawl_completeness(small_pages, {})
                    small_samples.append(time.perf_counter() - start)

                    start = time.perf_counter()
                    evaluate_crawl_completeness(large_pages, {})
                    large_samples.append(time.perf_counter() - start)

                ratio = statistics.median(large_samples) / statistics.median(small_samples)
                self.assertLess(
                    ratio, 25.0,
                    f'{name} 2000/200 median runtime ratio {ratio:.2f}x exceeded linear bound',
                )


#: Every character class the shared sanitiser must remove: C0 controls (U+0000–U+001F),
#: DEL, LRM/RLM, the BiDi embeddings/overrides, and the isolate marks.
FORBIDDEN = [*map(chr, range(0x20)), "\x7f", "\u200e", "\u200f",
             "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
             "\u2066", "\u2067", "\u2068", "\u2069"]

#: Ordinary text (including non-Latin scripts and combining marks) must survive untouched.
PRESERVED = [
    "lecture-1.pdf",
    "Week 03 - Guide (v2).docx",
    "Lecturé matériaux.xlsx",
    "讲义 03.pdf",
    "מבחן 03.pdf",
    "اختبار 03.pdf",
    "no\u0301te.pdf",
]


def _has_forbidden(value: str) -> bool:
    return any(ch in value for ch in FORBIDDEN)


class StripUnsafeFilenameCharsTests(unittest.TestCase):
    def test_removes_every_control_and_bidi_character(self) -> None:
        for ch in FORBIDDEN:
            with self.subTest(codepoint=f"U+{ord(ch):04X}"):
                self.assertEqual(strip_unsafe_filename_chars(f"a{ch}b"), "ab")

    def test_preserves_ordinary_text(self) -> None:
        for value in PRESERVED:
            with self.subTest(value=value):
                self.assertEqual(strip_unsafe_filename_chars(value), value)

    def test_handles_empty_and_none(self) -> None:
        self.assertEqual(strip_unsafe_filename_chars(""), "")
        self.assertEqual(strip_unsafe_filename_chars(None), "")  # type: ignore[arg-type]


class SafeArtifactNameTests(unittest.TestCase):
    def test_no_forbidden_character_survives_any_position(self) -> None:
        for ch in FORBIDDEN:
            for template in ("a{0}b.pdf", "{0}lead.pdf", "trail.pdf{0}", "x{0}y{0}z"):
                with self.subTest(codepoint=f"U+{ord(ch):04X}", template=template):
                    name = safe_artifact_name(template.format(ch))
                    self.assertFalse(_has_forbidden(name))
                    self.assertNotIn(ch, name)

    def test_nul_inside_a_real_name_is_removed_not_replaced(self) -> None:
        self.assertEqual(safe_artifact_name("abc\x00def.pdf"), "abcdef.pdf")
        self.assertEqual(safe_artifact_name("abc\u202edef.pdf"), "abcdef.pdf")
        self.assertEqual(safe_artifact_name("a\x01\x02b"), "ab")

    def test_falls_back_when_the_name_is_only_forbidden_characters(self) -> None:
        self.assertEqual(safe_artifact_name("\x00\x01\x1f\x7f"), "artifact")
        self.assertEqual(safe_artifact_name("\u202e\u202d", fallback="doc"), "doc")

    def test_every_sanitised_name_is_writable(self) -> None:
        """The OS must accept each result: no ``ValueError: embedded null byte``."""
        with tempfile.TemporaryDirectory() as tmp:
            for ch in FORBIDDEN:
                name = safe_artifact_name(f"week{ch}03.pdf")
                path = Path(tmp) / name
                path.write_bytes(b"x")
                self.assertEqual(path.read_bytes(), b"x")


class SafeFilenameTests(unittest.TestCase):
    def test_rfc5987_percent_encoded_nul_is_sanitised(self) -> None:
        # Blackboard's CDN form; %00 decodes to a literal NUL before sanitising.
        real = filename_from_content_disposition("inline; filename*=UTF-8''abc%00def.pdf")
        self.assertEqual(real, "abc\x00def.pdf")  # the header parser is verbatim by contract
        self.assertEqual(safe_filename(real, ATTACHMENT_URL), "abcdef.pdf")

    def test_control_and_bidi_characters_are_sanitised_in_names_and_hrefs(self) -> None:
        self.assertEqual(safe_filename("abc\x01def.pdf", ATTACHMENT_URL), "abcdef.pdf")
        self.assertEqual(safe_filename("report\u202eexe.pdf", ATTACHMENT_URL), "reportexe.pdf")
        self.assertEqual(safe_filename("a\u200fb.pdf", ATTACHMENT_URL), "ab.pdf")
        # The href fallback path is sanitised too.
        self.assertEqual(safe_filename(None, "https://files.example.edu/x\x00y.pdf"), "xy.pdf")
        self.assertEqual(safe_filename("\x00", ATTACHMENT_URL), "blackboard-file")

    def test_attachment_model_filename_never_carries_forbidden_characters(self) -> None:
        for ch in FORBIDDEN:
            with self.subTest(codepoint=f"U+{ord(ch):04X}"):
                name = Attachment(f"guide{ch}.pdf", ATTACHMENT_URL).filename
                self.assertFalse(_has_forbidden(name))
                self.assertTrue(name.endswith(".pdf"))


class SafeArchivePathTests(unittest.TestCase):
    def test_nul_or_control_character_in_relative_path_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ch in ("\x00", "\x01", "\n", "\x7f", "\u202e"):
                with self.subTest(codepoint=f"U+{ord(ch):04X}"):
                    with self.assertRaises(ArchiveIntegrityError):
                        safe_archive_path(root, f"00_Admin/abc{ch}def.pdf")
                    with self.assertRaises(ArchiveIntegrityError):
                        safe_archive_path(root, Path(f"00_Ad{ch}min") / "guide.pdf")

    def test_clean_relative_paths_still_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(safe_archive_path(root, "00_Admin/guide.pdf"), root.resolve() / "00_Admin" / "guide.pdf")

    def test_overlong_path_component_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exact_ascii = "a" * 255
            too_long_ascii = "a" * 256
            # 86 CJK characters = 258 UTF-8 bytes (> 255 bytes despite len() == 86).
            too_long_utf8 = "\u4e2d" * 86
            self.assertEqual(safe_path_component(exact_ascii, label="component"), exact_ascii)
            self.assertEqual(
                safe_archive_path(root, f"00_Admin/{exact_ascii}"),
                root.resolve() / "00_Admin" / exact_ascii,
            )
            for bad in (too_long_ascii, too_long_utf8):
                with self.subTest(byte_len=len(bad.encode("utf-8"))):
                    with self.assertRaises(ArchiveIntegrityError):
                        safe_path_component(bad, label="component")
                    with self.assertRaises(ArchiveIntegrityError):
                        safe_archive_path(root, f"00_Admin/{bad}")
                    with self.assertRaises(ArchiveIntegrityError):
                        safe_archive_path(root, f"{bad}/guide.pdf")


class AttachmentDownloadRegressionTests(unittest.TestCase):
    """The real fetch path: a hostile Content-Disposition must not crash acquisition."""

    def _download(self, content_disposition: str) -> tuple[dict, Path]:
        body = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        mock = ScriptedTransport(mock_response(200, body=body, headers={
            "Content-Disposition": content_disposition,
            "Content-Length": str(len(body)),
        }))
        fetcher = HttpFetcher(site_config=SITE, transport=mock.transport)
        session = SimpleNamespace(fetcher=fetcher, cookies=MagicMock())
        stage = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, stage, ignore_errors=True)
        result = attachment_download(
            session,
            Attachment("guide.pdf", ATTACHMENT_URL),
            Path("00_Admin/guide.pdf"),
            stage,
            site_config=SITE,
        )
        written = [p for p in stage.rglob("*") if p.is_file()]
        self.assertEqual(len(written), 1)
        return result, written[0]

    def test_percent_encoded_nul_header_downloads_with_a_clean_name(self) -> None:
        result, written = self._download("inline; filename*=UTF-8''abc%00def.pdf")
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(written.name, "abcdef.pdf")
        self.assertFalse(_has_forbidden(written.name))

    def test_control_and_bidi_headers_download_with_clean_names(self) -> None:
        for header, expected in (
            ("inline; filename*=UTF-8''report%01%E2%80%AEexe.pdf", "reportexe.pdf"),
            ('attachment; filename="a\x01b.pdf"', "ab.pdf"),
            # BiDi controls are not latin-1 encodable, so on the wire they only
            # ever arrive RFC 5987 percent-encoded.
            ("inline; filename*=UTF-8''x%E2%80%AEdfp.pdf", "xdfp.pdf"),
        ):
            with self.subTest(header=header):
                result, written = self._download(header)
                self.assertEqual(result["status"], "downloaded")
                self.assertEqual(written.name, expected)


class ArchiveBoundaryTests(unittest.TestCase):
    def test_corrupt_authoritative_tree_fails_closed_and_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tree = root / "_blackboard/course-tree.json"
            tree.parent.mkdir()
            tree.write_text("{truncated", encoding="utf-8")

            with self.assertRaises(ArchiveIntegrityError):
                ArchiveState(root)
            self.assertEqual(tree.read_text(encoding="utf-8"), "{truncated")

    def test_archive_path_rejects_traversal_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as outside_dir:
            root = Path(temp_dir)
            with self.assertRaises(ArchiveIntegrityError):
                safe_archive_path(root, "../outside")
            (root / "linked").symlink_to(Path(outside_dir), target_is_directory=True)
            with self.assertRaises(ArchiveIntegrityError):
                safe_archive_path(root, "linked/file.pdf")

    def test_blackboard_id_rejects_query_injection(self) -> None:
        with self.assertRaises(ValueError):
            parse_course_id(
                "https://learn.example.edu/ultra/courses/_9007_1/outline",
                "_9007_1?other=true",
                site_config=EXAMPLE_SITE,
            )

    def test_require_blackboard_id_enforces_max_length(self) -> None:
        exact_128 = f"_{'a' * 125}_1"
        self.assertEqual(len(exact_128), 128)
        self.assertEqual(require_blackboard_id(exact_128), exact_128)
        for overlong in (f"_{'a' * 126}_1", f"_{'a' * 260}_1"):
            with self.subTest(length=len(overlong)):
                with self.assertRaises(ValueError):
                    require_blackboard_id(overlong)


class ReadingListRegressionTests(unittest.TestCase):
    LIST_URL = "https://example.leganto.exlibrisgroup.com/leganto/nui/lists/12345678900000001"
    RIS_URL = "https://example.leganto.exlibrisgroup.com/leganto/rl/files/ris/list/12345678900000001?"

    def _export(self, ris_body: str) -> tuple[dict, list[str], bool, bool]:
        class FakeFetcher:
            def __init__(self):
                self.urls = []

            def download(self, url, destination, *, url_policy=None, headers=None, body=ris_body):
                self.urls.append(url)
                destination.write_text(body, encoding="utf-8")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tool = reading_lists.ReadingListTool(
                course_root=root,
                course_id=COURSE_ID,
                launch_url="https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement",
            )
            resolved = (self.LIST_URL, "Reading List")
            fetcher = FakeFetcher()
            with mock.patch.object(reading_lists, "resolve_leganto_list", return_value=resolved):
                result = reading_lists.export_reading_list(
                    fetcher, tool, formats=("ris",), site_config=EXAMPLE_SITE,
                )
            return (result, fetcher.urls,
                    Path(result["path"]).is_file(), Path(result["path"] + ".part").exists())

    def test_invalid_ris_export_fails_cleanly(self) -> None:
        for body in ("", "<html>Please sign in</html>"):
            with self.subTest(body=body):
                result, urls, exists, part_exists = self._export(body)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["reason"], "leganto-ris-invalid")
                self.assertEqual(result["list_id"], "12345678900000001")
                self.assertEqual(result["list_url"], self.LIST_URL)
                self.assertEqual(urls, [self.RIS_URL])
                self.assertFalse(exists)
                self.assertFalse(part_exists)

    def test_valid_ris_export_downloads_without_a_visible_citation_count(self) -> None:
        result, urls, exists, _ = self._export("TY  - BOOK\nTI  - One\nER  - \nTY  - CHAP\nTI  - Two\nER  - \n")
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(result["entry_count"], 2)
        self.assertNotIn("visible_citation_count", result)
        self.assertNotIn("candidate", result)
        self.assertTrue(exists)
        self.assertEqual(urls, [self.RIS_URL])


class ActiveTreeIntegrationTests(unittest.TestCase):
    def test_stale_lti_page_outside_current_tree_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            stale = root / "_blackboard/pages/stale"
            stale.mkdir(parents=True)
            (stale / "links.json").write_text(json.dumps({"external_links": [
                {
                    "text": "Reading List",
                    "href": "https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?x=1",
                    "kind": "lti_launch",
                    "handle": "leganto_reading_list",
                },
                {
                    "text": "Panopto",
                    "href": "https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?x=2",
                    "kind": "lti_launch",
                    "handle": "panopto",
                },
            ]}), encoding="utf-8")

            page = Page('active', 'Active', None, None, 0, ['Active'], '', 'Body')
            state = ArchiveState(root)
            writer = MetadataWriter(state, COURSE_ID, site_config=EXAMPLE_SITE)
            writer.write_page_artifacts([page], {'safe_to_replace': True})
            tree = ArchiveState(root).existing_tree
            pages = state.load_tree_pages(tree)
            self.assertEqual(
                reading_lists.iter_archived_reading_list_tools(root, tree=tree, pages=pages, site_config=EXAMPLE_SITE),
                [],
            )
            self.assertEqual(panopto_transcripts.archived_panopto_tools(pages, site_config=EXAMPLE_SITE), [])


class PanoptoPrivacyTests(unittest.TestCase):
    def test_transcript_archive_uses_allowlisted_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            link = panopto_transcripts.PanoptoLink(
                "https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=recording-1&token=secret",
                course_root=root,
            )
            data = {
                "ok": True,
                "delivery": {
                    "UserEmail": "private@example.com",
                    "DownloadUrl": "https://stream.invalid/signed?token=secret",
                    "Delivery": {
                        "SessionName": "Lecture 1",
                        "Duration": 60,
                        "Streams": [{"StreamUrl": "https://stream.invalid/private"}],
                        "AvailableCaptions": [{"Language": "en-AU"}],
                    },
                },
                "captions": [{
                    "language": "en-AU",
                    "content": [{
                        "Caption": "Welcome",
                        "Time": 0,
                        "CaptionDuration": 1.5,
                        "UserKey": "private-key",
                    }],
                }],
            }
            result = panopto_transcripts.save_transcripts(link, data, site_config=EXAMPLE_SITE)
            delivery = json.loads((Path(result["out_dir"]) / "delivery.json").read_text(encoding="utf-8"))
            source = json.loads((Path(result["out_dir"]) / "source.json").read_text(encoding="utf-8"))
            captions = json.loads((Path(result["out_dir"]) / "captions_en-AU.json").read_text(encoding="utf-8"))
            serialized = json.dumps(delivery)

            self.assertEqual(delivery["kind"], "panopto-recording-summary")
            self.assertNotIn("User", serialized)
            self.assertNotIn("Url", serialized)
            self.assertNotIn("secret", serialized)
            self.assertNotIn("token=secret", source["source_url"])
            self.assertEqual(set(captions[0]), {"Caption", "Time", "CaptionDuration"})


if __name__ == "__main__":
    unittest.main()
