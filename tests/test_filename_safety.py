"""Server-supplied names never carry NUL, control, or BiDi characters into a path.

Blackboard's CDN returns the real attachment name in ``Content-Disposition``.
That header is attacker-influenced input: a percent-encoded NUL used to reach
``os.replace``/``open()`` and crash the fetch with ``ValueError: embedded null
byte``, and BiDi controls can make a hostile name render as a different file
type. Every name that becomes a path component passes through one shared
sanitiser (:func:`archive_io.strip_unsafe_filename_chars`).
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard.archive_io import (
    ArchiveIntegrityError,
    safe_archive_path,
    safe_artifact_name,
    strip_unsafe_filename_chars,
)
from blackboard.content_rules import safe_filename
from blackboard.providers import attachment_download
from blackboard.safe_fetch import (
    HttpFetcher,
    filename_from_content_disposition,
)
from blackboard.site_config import SiteConfig
from blackboard.sync_models import Attachment
from http_fixture import ScriptedTransport, mock_response

SITE = SiteConfig(origin="https://blackboard.example.edu", trusted_hosts=("files.example.edu",))
ATTACHMENT_URL = "https://files.example.edu/course/xid-1"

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


class AttachmentDownloadRegressionTests(unittest.TestCase):
    """The real fetch path: a hostile Content-Disposition must not crash acquisition."""

    def _download(self, content_disposition: str) -> tuple[dict, Path]:
        body = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        mock = ScriptedTransport(mock_response(200, body=body, headers={
            "Content-Disposition": content_disposition,
            "Content-Length": str(len(body)),
        }))
        fetcher = HttpFetcher(site_config=SITE, transport=mock.transport)
        session = SimpleNamespace(transport=lambda: (None, fetcher))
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


if __name__ == "__main__":
    unittest.main()
