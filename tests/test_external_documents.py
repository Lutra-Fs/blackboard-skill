from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from blackboard.sync_models import Attachment, Page
from blackboard import external_documents as ed
from site_fixture import EXAMPLE_SITE


class UrlClassificationTests(unittest.TestCase):
    def test_is_external_document_url_classification(self) -> None:
        accept = (
            "https://www.birmingham.ac.uk/Documents/stem/getting-started.pdf",
            "https://example.com/report.docx",
            "https://example.com/slides.pptx",
            "https://example.com/data.xlsx",
            "https://example.com/book.epub",
        )
        for url in accept:
            self.assertTrue(ed.is_external_document_url(url, site_config=EXAMPLE_SITE), url)
        reject = (
            # Plain HTTP is never an external document source.
            "http://library.example.edu/x.pdf",
            # Hosts owned by other pipeline stages.
            "https://www.youtube.com/watch?v=x",
            "https://www.ted.com/talks/x",
            "https://learn.example.edu/bbcswebdav/x.pdf",
            "https://example.au.panopto.com/x.pdf",
            "https://example.leganto.exlibrisgroup.com/x.pdf",
            # Non-document extensions / no path.
            "https://example.com/page.html",
            "https://example.com/page",
            "https://example.com/",
        )
        for url in reject:
            self.assertFalse(ed.is_external_document_url(url, site_config=EXAMPLE_SITE), url)


class FilenameTests(unittest.TestCase):
    def test_filename_from_url_or_link_text(self) -> None:
        self.assertEqual(
            ed.filename_from_url("https://example.com/path/getting-started.pdf", None),
            "getting-started.pdf",
        )
        self.assertEqual(
            ed.filename_from_url("https://example.com/path/", "My Report"),
            "My Report.pdf",
        )


class LinkDiscoveryTests(unittest.TestCase):
    def _build_course(self, tmp: Path):
        course_root = tmp / "TEAC7116"
        pages = [
            Page('_9001_1', 'Resources', None, None, 0, ['Resources'], '', '',
                 external_links=[
                     {'text': '', 'href': 'https://www.birmingham.ac.uk/Documents/stem/getting-started.pdf'},
                     {'text': 'Milgram', 'href': 'https://www.youtube.com/watch?v=O1VOZhwRvWo'}]),
            Page('_9003_1', 'Resources', None, None, 0, ['Resources'], '', '',
                 attachments=[Attachment('Surrey', 'https://sru.soc.surrey.ac.uk/SRU56.pdf')],
                 external_links=[{'text': '', 'href': 'https://www.birmingham.ac.uk/Documents/stem/getting-started.pdf'}]),
            Page('_assessment_1', 'Resources', None, None, 0, ['Resources'], '', '',
                 child_links=[{'text': 'Surrey', 'href': 'https://sru.soc.surrey.ac.uk/SRU56.pdf'}]),
        ]
        tree = {'course_id': '_9008_1', 'nodes': [
            {'id': page.content_id, 'normalized_bucket': bucket}
            for page, bucket in zip(pages, ('12_Week_02', '13_Week_03', '50_Assessments/Assessment 1'))
        ]}
        return course_root, tree, pages

    def test_dedup_keeps_earliest_week_and_excludes_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            course_root, tree, pages = self._build_course(Path(tmpdir))
            docs = ed.iter_external_documents(course_root, tree=tree, pages=pages, site_config=EXAMPLE_SITE)
            urls = sorted(d.url for d in docs)
            # YouTube excluded; birmingham deduped to 1 (Week 2).
            self.assertEqual(len(docs), 2)
            birmingham = [d for d in docs if "birmingham" in d.url][0]
            self.assertEqual(birmingham.normalized_bucket, "12_Week_02")
            surrey = next(d for d in docs if "surrey" in d.url)
            self.assertEqual(surrey.normalized_bucket, "50_Assessments/Assessment 1")
            self.assertIn("https://sru.soc.surrey.ac.uk/SRU56.pdf", urls)
            self.assertNotIn("https://www.youtube.com/watch?v=O1VOZhwRvWo", urls)


class DryRunTests(unittest.TestCase):
    def test_dry_run_emits_planned_without_downloading(self) -> None:
        from blackboard import runtime

        runner = runtime.CommandRunner()
        doc = ed.ExternalDoc(
            "https://example.com/report.pdf",
            course_root=Path("/tmp/nonexistent-course"),
            normalized_bucket="12_Week_02",
            link_text="Report",
        )
        result = ed.download_document(doc, runner=runner, dry_run=True)
        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["bucket"], "12_Week_02")
        self.assertIn("destination", result)


def _zip_bytes(entries: list[tuple[str, bytes | str]], *, encrypted: bool = False) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries:
            zf.writestr(name, payload)
    raw = buf.getvalue()
    if not encrypted:
        return raw
    data = bytearray(raw)
    for sig, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = 0
        while True:
            idx = data.find(sig, pos)
            if idx < 0:
                break
            data[idx + flag_offset] |= 0x01
            pos = idx + 4
    return bytes(data)


class DownloadValidationTests(unittest.TestCase):
    def test_valid_pdf_docx_epub_download_without_subprocess_and_emit_verified_evidence(self) -> None:
        from unittest.mock import MagicMock, patch
        from blackboard import resource_store, safe_fetch

        valid_cases = [
            (
                "https://example.com/files/guide.pdf",
                b"%PDF-1.4\nhello world\n%%EOF\n",
                "application/pdf",
            ),
            (
                "https://example.com/files/notes.docx",
                _zip_bytes([("[Content_Types].xml", "<Types/>"), ("word/document.xml", "<w:document/>")]),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            (
                "https://example.com/files/book.epub",
                _zip_bytes([("mimetype", b"application/epub+zip\n"), ("META-INF/container.xml", "<container/>")]),
                "application/epub+zip",
            ),
        ]
        for url, payload, expected_mime in valid_cases:
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmpdir:
                course_root = Path(tmpdir)
                doc = ed.ExternalDoc(url, course_root=course_root, normalized_bucket="12_Week_02")
                runner = MagicMock()
                runner.run.side_effect = AssertionError("CommandRunner.run must not be called")

                def fake_download(_self, _url, dest, *, headers=None):
                    Path(dest).parent.mkdir(parents=True, exist_ok=True)
                    Path(dest).write_bytes(payload)

                with patch.object(safe_fetch.HttpFetcher, "download", new=fake_download):
                    result = ed.download_document(doc, runner=runner)

                runner.run.assert_not_called()
                self.assertEqual(result["status"], "downloaded")
                self.assertEqual(result["mime"], expected_mime)
                dest_path = Path(result["destination"])
                self.assertTrue(dest_path.is_file())
                verified = result.get(resource_store.VERIFIED_EVIDENCE_KEY)
                self.assertIsInstance(verified, dict)
                assert isinstance(verified, dict)
                self.assertEqual(set(verified.keys()), {dest_path.resolve()})
                stat_key, evidence = verified[dest_path.resolve()]
                self.assertEqual(stat_key, resource_store.file_stat_key(dest_path))
                self.assertEqual(evidence["sha256"], result["sha256"])
                self.assertEqual(evidence["size"], len(payload))

    def test_download_document_allows_omitting_runner(self) -> None:
        from unittest.mock import patch
        from blackboard import safe_fetch

        with tempfile.TemporaryDirectory() as tmpdir:
            doc = ed.ExternalDoc(
                "https://example.com/files/guide.pdf",
                course_root=Path(tmpdir),
                normalized_bucket="12_Week_02",
            )

            def fake_download(_self, _url, dest, *, headers=None):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"%PDF-1.4\nok\n%%EOF\n")

            with patch.object(safe_fetch.HttpFetcher, "download", new=fake_download):
                result = ed.download_document(doc)
            self.assertEqual(result["status"], "downloaded")

    def test_rejects_html_login_wall_invalid_epub_and_unsupported_suffix(self) -> None:
        from unittest.mock import MagicMock, patch
        from blackboard import safe_fetch

        invalid_cases = [
            ("https://example.com/login.pdf", b"<!DOCTYPE html><html><body>Sign in</body></html>"),
            ("https://example.com/no-mimetype.epub", _zip_bytes([("META-INF/container.xml", "<container/>")])),
            ("https://example.com/wrong-mimetype.epub", _zip_bytes([("mimetype", b"application/zip")])),
            ("https://example.com/not-a-zip.epub", b"plain text pretending to be epub"),
            (
                "https://example.com/encrypted.docx",
                _zip_bytes([("[Content_Types].xml", "<Types/>"), ("word/document.xml", "<w:document/>")], encrypted=True),
            ),
            (
                "https://example.com/encrypted.epub",
                _zip_bytes([("mimetype", b"application/epub+zip"), ("META-INF/container.xml", "<container/>")], encrypted=True),
            ),
            ("https://example.com/archive.txt", b"hello"),
        ]
        for url, payload in invalid_cases:
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmpdir:
                course_root = Path(tmpdir)
                doc = ed.ExternalDoc(url, course_root=course_root, normalized_bucket="12_Week_02")
                runner = MagicMock()
                runner.run.side_effect = AssertionError("CommandRunner.run must not be called")

                def fake_download(_self, _url, dest, *, headers=None):
                    Path(dest).parent.mkdir(parents=True, exist_ok=True)
                    Path(dest).write_bytes(payload)

                with patch.object(safe_fetch.HttpFetcher, "download", new=fake_download):
                    result = ed.download_document(doc, runner=runner)

                runner.run.assert_not_called()
                self.assertEqual(result["status"], "failed")
                self.assertEqual(list(course_root.rglob("*.part")), [])

    def test_same_content_existing_skips_without_overwriting(self) -> None:
        from unittest.mock import patch
        from blackboard import safe_fetch

        payload = b"%PDF-1.4\nexisting\n%%EOF\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            course_root = Path(tmpdir)
            dest = course_root / "12_Week_02" / "guide.pdf"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            orig_ino = dest.stat().st_ino
            doc = ed.ExternalDoc(
                "https://example.com/files/guide.pdf",
                course_root=course_root,
                normalized_bucket="12_Week_02",
            )

            def fake_download(_self, _url, target, *, headers=None):
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(payload)

            with patch.object(safe_fetch.HttpFetcher, "download", new=fake_download):
                result = ed.download_document(doc)

            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], "same-content-existing")
            self.assertEqual(dest.stat().st_ino, orig_ino)


class FetcherLifecycleTests(unittest.TestCase):
    PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    def _make_doc(self, root: Path, name: str = "report.pdf") -> ed.ExternalDoc:
        return ed.ExternalDoc(
            f"https://public.example.edu/{name}",
            course_root=root,
            normalized_bucket="12_Week_02",
            link_text=name,
        )

    def test_standalone_download_closes_local_fetcher_on_success(self) -> None:
        from unittest.mock import MagicMock, patch
        from blackboard import runtime, safe_fetch

        fake_fetcher = MagicMock()

        def write_pdf(url: str, dest: Path, **_kwargs) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.PDF_BYTES)

        fake_fetcher.download.side_effect = write_pdf

        with tempfile.TemporaryDirectory() as tmpdir:
            doc = self._make_doc(Path(tmpdir))
            with patch.object(safe_fetch, "HttpFetcher", return_value=fake_fetcher) as ctor:
                result = ed.download_document(doc, runner=runtime.CommandRunner())

        self.assertEqual(result["status"], "downloaded")
        ctor.assert_called_once_with()
        fake_fetcher.close.assert_called_once_with()

    def test_standalone_download_closes_local_fetcher_on_fetch_error(self) -> None:
        from unittest.mock import MagicMock, patch
        from blackboard import runtime, safe_fetch

        fake_fetcher = MagicMock()
        fake_fetcher.download.side_effect = safe_fetch.FetchError("network down")

        with tempfile.TemporaryDirectory() as tmpdir:
            doc = self._make_doc(Path(tmpdir))
            with patch.object(safe_fetch, "HttpFetcher", return_value=fake_fetcher) as ctor:
                result = ed.download_document(doc, runner=runtime.CommandRunner())

        self.assertEqual(result["status"], "failed")
        self.assertIn("fetch-failed", result["reason"])
        ctor.assert_called_once_with()
        fake_fetcher.close.assert_called_once_with()

    def test_shared_fetcher_is_reused_and_not_closed(self) -> None:
        from unittest.mock import MagicMock, patch
        from blackboard import runtime, safe_fetch

        shared = MagicMock()

        def download_behavior(url: str, dest: Path, **_kwargs) -> None:
            if url.endswith("fail.pdf"):
                raise safe_fetch.FetchError("upstream 502")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.PDF_BYTES)

        shared.download.side_effect = download_behavior

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            doc_ok = self._make_doc(root, "ok.pdf")
            doc_fail = self._make_doc(root, "fail.pdf")
            with patch.object(safe_fetch, "HttpFetcher", side_effect=AssertionError("unexpected local fetcher")):
                res_ok = ed.download_document(doc_ok, runner=runtime.CommandRunner(), fetcher=shared)
                res_fail = ed.download_document(doc_fail, runner=runtime.CommandRunner(), fetcher=shared)

        self.assertEqual(res_ok["status"], "downloaded")
        self.assertEqual(res_fail["status"], "failed")
        self.assertEqual(shared.download.call_count, 2)
        shared.close.assert_not_called()

    def test_dry_run_does_not_allocate_fetcher(self) -> None:
        from unittest.mock import patch
        from blackboard import runtime, safe_fetch

        doc = self._make_doc(Path("/tmp/nonexistent-course"))
        with patch.object(safe_fetch, "HttpFetcher", side_effect=AssertionError("dry_run must not construct fetcher")):
            result = ed.download_document(doc, runner=runtime.CommandRunner(), dry_run=True)
        self.assertEqual(result["status"], "planned")

    def test_course_fetch_reuses_one_unauthenticated_fetcher_and_closes_on_exit(self) -> None:
        from unittest.mock import patch
        from blackboard import course_service as service, safe_fetch
        from blackboard.cli_requests import FetchRequest

        created: list[safe_fetch.HttpFetcher] = []
        used_by: list[tuple[safe_fetch.HttpFetcher, str]] = []
        closed: list[safe_fetch.HttpFetcher] = []

        orig_init = safe_fetch.HttpFetcher.__init__
        orig_close = safe_fetch.HttpFetcher.close

        def spy_init(fetcher_self, *args, **kwargs):
            orig_init(fetcher_self, *args, **kwargs)
            created.append(fetcher_self)

        def fake_download(fetcher_self, url: str, dest: Path, **_kwargs):
            used_by.append((fetcher_self, url))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.PDF_BYTES)

        def spy_close(fetcher_self):
            closed.append(fetcher_self)
            orig_close(fetcher_self)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            page = Page(
                "_10_1",
                "Week 1",
                None,
                None,
                0,
                ["Week 1"],
                f"{EXAMPLE_SITE.origin}/ultra/courses/_10_1/outline",
                "Readings",
                external_links=[
                    {"text": "Doc 1", "href": "https://files.example.org/doc1.pdf"},
                    {"text": "Doc 2", "href": "https://files.example.org/doc2.pdf"},
                    {"text": "Doc 3", "href": "https://files.example.org/doc3.pdf"},
                ],
            )
            service.capture(root, "_10_1", None, pages=[page], source_status={"rest": {}}, site_config=EXAMPLE_SITE)

            with (
                patch.object(service, "BrowserSession", side_effect=AssertionError("must not start browser")),
                patch.object(safe_fetch.HttpFetcher, "__init__", spy_init),
                patch.object(safe_fetch.HttpFetcher, "download", fake_download),
                patch.object(safe_fetch.HttpFetcher, "close", spy_close),
            ):
                result = service.fetch(
                    root,
                    FetchRequest(kinds=("external-docs",)),
                    None,
                    site_config=EXAMPLE_SITE,
                )

        self.assertTrue(result["complete"], result)
        self.assertEqual([r["status"] for r in result["results"]], ["downloaded", "downloaded", "downloaded"])
        self.assertEqual(len(created), 1)
        fetcher = created[0]
        self.assertIsNone(fetcher.cookie_store)
        self.assertIsNone(fetcher.auth_origin)
        self.assertIsNone(fetcher.site)
        self.assertEqual(len(used_by), 3)
        self.assertTrue(all(instance is fetcher for instance, _ in used_by))
        self.assertEqual(closed, [fetcher])

    def test_course_fetch_dry_run_does_not_allocate_external_fetcher(self) -> None:
        from unittest.mock import patch
        from blackboard import course_service as service, safe_fetch
        from blackboard.cli_requests import FetchRequest

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            page = Page(
                "_10_1",
                "Week 1",
                None,
                None,
                0,
                ["Week 1"],
                f"{EXAMPLE_SITE.origin}/ultra/courses/_10_1/outline",
                "Readings",
                external_links=[
                    {"text": "Doc 1", "href": "https://files.example.org/doc1.pdf"},
                    {"text": "Doc 2", "href": "https://files.example.org/doc2.pdf"},
                ],
            )
            service.capture(root, "_10_1", None, pages=[page], source_status={"rest": {}}, site_config=EXAMPLE_SITE)

            with (
                patch.object(service, "BrowserSession", side_effect=AssertionError("must not start browser")),
                patch.object(safe_fetch, "HttpFetcher", side_effect=AssertionError("dry_run must not allocate fetcher")),
            ):
                result = service.fetch(
                    root,
                    FetchRequest(kinds=("external-docs",), dry_run=True),
                    None,
                    site_config=EXAMPLE_SITE,
                )

        self.assertTrue(result["complete"], result)
        self.assertTrue(result["dry_run"], result)
        self.assertEqual(
            [r["url"] for r in result["results"]],
            ["https://files.example.org/doc1.pdf", "https://files.example.org/doc2.pdf"],
        )


if __name__ == "__main__":
    unittest.main()
