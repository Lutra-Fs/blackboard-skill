"""Tests for iCloud Drive SF_DATALESS avoidance and single-file snapshot reads."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from blackboard import cli, course_changes, course_service as service, resource_store
from blackboard.archive_io import ArchiveIntegrityError, SF_DATALESS, is_dataless
from blackboard.cli_requests import UsageError
from blackboard.content_rules import sha256_file
from blackboard.course_changes import ChangeStale
from blackboard.resource_store import Store, matches_registered_file
from blackboard.sync_models import Attachment, Page
from site_fixture import EXAMPLE_SITE as SITE


def _fake_stat(real_stat: os.stat_result, *, dataless: bool = False, size: int | None = None) -> SimpleNamespace:
    flags = getattr(real_stat, "st_flags", 0)
    if dataless:
        flags |= SF_DATALESS
    else:
        flags &= ~SF_DATALESS
    return SimpleNamespace(
        st_mode=real_stat.st_mode,
        st_size=real_stat.st_size if size is None else size,
        st_flags=flags,
        st_mtime_ns=real_stat.st_mtime_ns,
    )


class ICloudDatalessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.site = SITE
        self.page = Page(
            content_id="_10_1",
            title="Week 1",
            parent_title="Content",
            parent_id=None,
            depth=1,
            breadcrumbs=["Content", "Week 1"],
            url=f"{self.site.origin}/ultra/courses/_10_1/outline",
            body_text="Lecture notes",
            attachments=[Attachment("Slides.pdf", f"{self.site.origin}/bbcswebdav/slides.pdf")],
            external_links=[{"href": "https://example.com/reading.pdf"}],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv, "--root", str(self.root)])
        return code, json.loads(out.getvalue())

    def _capture(self, pages=None):
        return service.capture(
            self.root,
            "_10_1",
            None,
            site_config=self.site,
            pages=pages or [self.page],
            source_status={"rest": {"errors": []}},
        )

    def _register_pdf(self, relative="11_Week_01/Slides.pdf", content=b"%PDF-1.4\nbody\n%%EOF\n"):
        with Store(self.root, create=True) as db:
            key = db.resource("attachments", f"{self.site.origin}/bbcswebdav/slides.pdf")
            snapshot = json.loads((self.root / "_blackboard/course-tree.json").read_text())["generation_id"]
            attempt = db.start(key, snapshot)
            stage = self.root / "_blackboard/staging" / attempt / self.root.name / relative
            stage.parent.mkdir(parents=True, exist_ok=True)
            stage.write_bytes(content)
            db.prepare(attempt, [(stage, Path(relative))])
            db.publish(attempt)
        return self.root / relative

    def test_is_dataless_uses_lstat_flags(self):
        sample = self.root / "sample.txt"
        sample.write_text("hello", encoding="utf-8")
        real = os.lstat(sample)
        with patch("os.lstat", return_value=_fake_stat(real, dataless=True)):
            self.assertTrue(is_dataless(sample))
        with patch("os.lstat", return_value=_fake_stat(real, dataless=False)):
            self.assertFalse(is_dataless(sample))
        self.assertFalse(is_dataless(self.root / "missing.txt"))

    def test_capture_skips_reading_old_generation_pages_even_for_legacy_tree(self):
        first = self._capture()
        old_gen = first["snapshot"]
        old_pages_dir = self.root / "_blackboard/generations" / old_gen / "pages"
        # Strip embedded links to simulate a legacy archive captured before this change.
        tree_path = self.root / "_blackboard/course-tree.json"
        tree = json.loads(tree_path.read_text(encoding="utf-8"))
        for node in tree["nodes"]:
            node.pop("links", None)
        tree_path.write_text(json.dumps(tree), encoding="utf-8")

        original_open = Path.open
        def forbid_old_page_open(path, *args, **kwargs):
            if old_pages_dir in path.resolve().parents:
                raise TimeoutError(f"iCloud dataless read triggered: {path}")
            return original_open(path, *args, **kwargs)

        updated_page = Page(
            content_id="_10_1",
            title="Week 1",
            parent_title="Content",
            parent_id=None,
            depth=1,
            breadcrumbs=["Content", "Week 1"],
            url=f"{self.site.origin}/ultra/courses/_10_1/outline",
            body_text="Updated lecture notes",
            attachments=self.page.attachments,
            external_links=self.page.external_links,
        )
        with patch.object(Path, "open", forbid_old_page_open):
            second = self._capture([updated_page])

        self.assertTrue(second["published"])
        self.assertEqual(len(second["crawl"]["diff"]["changed_nodes"]), 1)
        new_tree = json.loads(tree_path.read_text(encoding="utf-8"))
        self.assertIn("links", new_tree["nodes"][0])

    def test_status_and_fetch_dry_run_never_open_page_files_on_new_snapshot(self):
        result = self._capture()
        pages_dir = self.root / "_blackboard/generations" / result["snapshot"] / "pages"
        original_open = Path.open

        def forbid_page_open(path, *args, **kwargs):
            if pages_dir in path.resolve().parents:
                raise TimeoutError(f"iCloud dataless read triggered: {path}")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", forbid_page_open):
            status_code, status_payload = self.invoke("status")
            fetch_code, fetch_payload = self.invoke("pull", "--files-only", "--dry-run")

        self.assertEqual(status_code, 0, status_payload)
        self.assertEqual(fetch_code, 0, fetch_payload)
        self.assertEqual(len(fetch_payload["data"]["results"]), 2)

    def test_change_diff_avoids_downloading_dataless_files_unless_verify_cloud(self):
        self._capture()
        pdf = self._register_pdf()
        real_stat = os.lstat(pdf)
        original_lstat = os.lstat
        original_open = Path.open

        pdf_str = str(pdf)

        def fake_lstat(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == pdf_str:
                return _fake_stat(real_stat, dataless=True)
            return original_lstat(path, *args, **kwargs)

        def forbid_pdf_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == pdf_str:
                raise TimeoutError("iCloud download triggered for dataless PDF")
            return original_open(path, *args, **kwargs)

        # Unchanged size: no download, cloud_only=True, locally_modified=None.
        with patch("os.lstat", side_effect=fake_lstat), patch.object(Path, "open", forbid_pdf_open):
            code, payload = self.invoke("status", "--diff")
        self.assertEqual(code, 0, payload)
        row = payload["data"]["files"][0]
        self.assertTrue(row["cloud_only"])
        self.assertIsNone(row["current_sha256"])
        self.assertIsNone(row["locally_modified"])

        # Changed size on dataless placeholder: detects modification without download.
        def fake_lstat_changed_size(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == pdf_str:
                return _fake_stat(real_stat, dataless=True, size=real_stat.st_size + 42)
            return original_lstat(path, *args, **kwargs)

        with patch("os.lstat", side_effect=fake_lstat_changed_size), patch.object(Path, "open", forbid_pdf_open):
            diff = course_changes.change_diff(self.root)
        self.assertTrue(diff["files"][0]["cloud_only"])
        self.assertTrue(diff["files"][0]["locally_modified"])

        # Explicit --verify-cloud hashes the file normally.
        with patch("os.lstat", side_effect=fake_lstat):
            code, payload = self.invoke("status", "--diff", "--verify-cloud")
        self.assertEqual(code, 0, payload)
        row = payload["data"]["files"][0]
        self.assertFalse(row["cloud_only"])
        self.assertEqual(row["current_sha256"], row["sha256"])
        self.assertFalse(row["locally_modified"])

    def test_validate_skips_dataless_content_reads_by_default_and_checks_size(self):
        captured = self._capture()
        pdf = self._register_pdf()
        pages_dir = self.root / "_blackboard/generations" / captured["snapshot"] / "pages"
        real_pdf_stat = os.lstat(pdf)
        original_lstat = os.lstat
        original_open = Path.open

        pdf_str = str(pdf)
        pages_prefix = str(pages_dir) + os.sep

        def fake_lstat(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            st = original_lstat(path, *args, **kwargs)
            if norm == pdf_str or norm.startswith(pages_prefix):
                return _fake_stat(st, dataless=True)
            return st

        def forbid_dataless_open(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm == pdf_str or norm.startswith(pages_prefix):
                raise TimeoutError(f"iCloud download triggered: {path}")
            return original_open(path, *args, **kwargs)

        with patch("os.lstat", side_effect=fake_lstat), patch.object(Path, "open", forbid_dataless_open):
            result = service.validate(self.root, site_config=self.site)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["cloud_only_files"], 1)
        self.assertEqual(result["cloud_only_pages"], 1)

        # Size mismatch on dataless file still surfaces as an integrity issue without download.
        def fake_lstat_bad_size(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            st = original_lstat(path, *args, **kwargs)
            if norm == pdf_str:
                return _fake_stat(real_pdf_stat, dataless=True, size=real_pdf_stat.st_size + 5)
            if norm.startswith(pages_prefix):
                return _fake_stat(st, dataless=True)
            return st

        with patch("os.lstat", side_effect=fake_lstat_bad_size), patch.object(Path, "open", forbid_dataless_open):
            bad = service.validate(self.root, site_config=self.site)
        self.assertTrue(any("Cloud placeholder size mismatch" in issue for issue in bad["issues"]))

        # --deep forces full verification.
        with patch("os.lstat", side_effect=fake_lstat):
            deep = service.validate(self.root, site_config=self.site, deep=True)
        self.assertEqual(deep["issues"], [])
        self.assertEqual(deep["cloud_only_files"], 0)
        self.assertEqual(deep["cloud_only_pages"], 0)

    def test_store_prepare_and_publish_avoid_downloading_registered_dataless_target(self):
        self._capture()
        content = b"%PDF-1.4\nsame\n%%EOF\n"
        pdf = self._register_pdf(content=content)
        real_stat = os.lstat(pdf)
        original_lstat = os.lstat
        original_open = Path.open

        pdf_str = str(pdf)

        def fake_lstat(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == pdf_str:
                return _fake_stat(real_stat, dataless=True)
            return original_lstat(path, *args, **kwargs)

        def forbid_pdf_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == pdf_str:
                raise TimeoutError("iCloud download triggered during prepare/publish")
            return original_open(path, *args, **kwargs)

        with patch("os.lstat", side_effect=fake_lstat), patch.object(Path, "open", forbid_pdf_open):
            with Store(self.root, create=True) as db:
                key = db.resource("attachments", f"{self.site.origin}/bbcswebdav/slides.pdf")
                snapshot = json.loads((self.root / "_blackboard/course-tree.json").read_text())["generation_id"]
                attempt = db.start(key, snapshot)
                stage = self.root / "_blackboard/staging" / attempt / self.root.name / "11_Week_01/Slides.pdf"
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(content)
                prepared = db.prepare(attempt, [(stage, Path("11_Week_01/Slides.pdf"))])
                published = db.publish(attempt)

        self.assertEqual(prepared[0]["path"], "11_Week_01/Slides.pdf")
        self.assertEqual(published[0]["path"], "11_Week_01/Slides.pdf")

    def _dataless_guards(self, *pdfs):
        """Patches that make the listed files look evicted and fail loudly on any download or hash."""
        stats = {str(pdf): os.lstat(pdf) for pdf in pdfs}
        original_lstat = os.lstat
        original_open = Path.open

        def fake_lstat(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm in stats:
                return _fake_stat(stats[norm], dataless=True)
            return original_lstat(path, *args, **kwargs)

        def forbid_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) in stats:
                raise TimeoutError(f"iCloud download triggered: {path}")
            return original_open(path, *args, **kwargs)

        def forbid_hash(*args, **kwargs):
            raise AssertionError(f"Unexpected sha256_file call on dataless file: {args}")

        return (
            patch("os.lstat", side_effect=fake_lstat),
            patch.object(Path, "open", forbid_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
            patch.object(course_changes, "sha256_file", side_effect=forbid_hash),
        )

    def test_rm_avoids_hydrating_dataless_files(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        old_ref = {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)}
        new_ref = {"path": "11_Week_01/New.pdf", "sha256": sha256_file(new_pdf)}
        reason = "Supersedes old cloud-only file"
        with contextlib.ExitStack() as stack:
            for guard in self._dataless_guards(old_pdf, new_pdf):
                stack.enter_context(guard)
            dry_result = course_changes.remove_files(self.root, [old_ref["path"]], reason, dry_run=True)
            self.assertTrue(dry_result["dry_run"])
            self.assertEqual(dry_result["removed"], [old_ref])
            self.assertEqual(dry_result["completed"], [])
            self.assertTrue(old_pdf.exists())

            # Old.pdf is one of two files of its resource, so no exclusion is needed.
            code, payload = self.invoke("rm", old_ref["path"], "--reason", reason)
            self.assertEqual(code, 0, payload)
            self.assertFalse(old_pdf.exists())
            self.assertTrue(new_pdf.exists())
            self.assertEqual(payload["data"]["removed"], [old_ref])
            self.assertEqual(payload["data"]["completed"][0]["old"], old_ref)
            self.assertFalse(payload["data"]["completed"][0]["force"])
            with Store(self.root) as db:
                self.assertEqual([f["path"] for f in db.files()], ["11_Week_01/New.pdf"])
                self.assertEqual(db.cleanup_pending(), [])

            # Removing the last file excludes the resource in the same atomic rm.
            code, payload = self.invoke("rm", new_ref["path"], "--reason", reason, "--exclude-superseded")
            self.assertEqual(code, 0, payload)
            self.assertFalse(new_pdf.exists())
            self.assertEqual([row["decision"] for row in payload["data"]["excluded_resources"]], ["exclude"])
            with Store(self.root) as db:
                self.assertEqual([f["path"] for f in db.files()], [])
                self.assertEqual(db.cleanup_pending(), [])

    def test_rm_detects_dataless_size_mismatch_and_force_never_downloads(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        old_ref = {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)}
        old_stat = os.lstat(old_pdf)
        original_lstat = os.lstat

        def fake_lstat(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == str(old_pdf):
                return _fake_stat(old_stat, dataless=True, size=old_stat.st_size + 7)
            return original_lstat(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("os.lstat", side_effect=fake_lstat))
            for guard in self._dataless_guards(old_pdf)[1:]:
                stack.enter_context(guard)
            # A replaced placeholder differs in size alone; nothing is ever opened or hashed.
            with self.assertRaises(ChangeStale) as error:
                course_changes.remove_files(self.root, ["11_Week_01/Old.pdf"], "Reviewed removal")
            self.assertIn("locally modified", str(error.exception))
            self.assertIn("--force", str(error.exception))
            self.assertTrue(old_pdf.exists())

            # --force takes the digest from registration and unlinks the placeholder without a download.
            code, payload = self.invoke(
                "rm", "11_Week_01/Old.pdf", "--reason", "Reviewed removal", "--force", "--exclude-superseded",
            )
        self.assertEqual(code, 0, payload)
        self.assertFalse(old_pdf.exists())
        self.assertEqual(payload["data"]["removed"], [old_ref])
        self.assertTrue(payload["data"]["completed"][0]["force"])
        with Store(self.root) as db:
            self.assertEqual(db.cleanup_pending(), [])

    def test_rm_rejects_unregistered_and_symlinked_dataless_files(self):
        self._capture()
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        new_sha = sha256_file(new_pdf)
        unregistered = self.root / "11_Week_01/Unregistered.pdf"
        unregistered.write_bytes(b"%PDF-1.4\nextra\n%%EOF\n")
        link_path = self.root / "11_Week_01/Link.pdf"
        link_path.symlink_to(new_pdf)
        with contextlib.ExitStack() as stack:
            for guard in self._dataless_guards(new_pdf, unregistered):
                stack.enter_context(guard)
            self.assertFalse(matches_registered_file(unregistered, new_sha, []))
            self.assertFalse(matches_registered_file(link_path, new_sha, [{"sha256": new_sha, "size": new_pdf.stat().st_size}]))
            with self.assertRaises(UsageError) as error:
                course_changes.remove_files(self.root, ["11_Week_01/Unregistered.pdf"], "Reviewed")
            self.assertIn("not registered", str(error.exception))
            with self.assertRaises(ArchiveIntegrityError):
                course_changes.remove_files(self.root, ["11_Week_01/Link.pdf"], "Reviewed")
        self.assertTrue(new_pdf.exists())
        self.assertTrue(unregistered.exists())

    def test_recover_cleanup_avoids_hydrating_dataless_files_and_rejects_mismatches(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        old_sha = sha256_file(old_pdf)
        new_sha = sha256_file(new_pdf)
        old_stat = os.lstat(old_pdf)
        new_stat = os.lstat(new_pdf)
        original_lstat = os.lstat
        original_open = Path.open
        entry = {
            "old": {"path": "11_Week_01/Old.pdf", "sha256": old_sha},
            "new": {"path": "11_Week_01/New.pdf", "sha256": new_sha},
            "action": "remove_old",
            "reason": "Recover pending cleanup",
        }
        with Store(self.root, create=True) as db:
            db.begin_cleanup([entry])

        protected = {str(old_pdf), str(new_pdf)}

        def forbid_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) in protected:
                raise TimeoutError(f"iCloud download triggered during recover_cleanup: {path}")
            return original_open(path, *args, **kwargs)

        def forbid_hash(*args, **kwargs):
            raise AssertionError(f"Unexpected sha256_file call during recover_cleanup: {args}")

        # Size mismatch on either dataless replacement or target fails closed without hydration.
        for bad_target in (str(new_pdf), str(old_pdf)):
            def fake_lstat_bad(path, *args, _bad=bad_target, **kwargs):
                norm = os.path.normpath(os.fspath(path))
                if norm == str(old_pdf):
                    return _fake_stat(old_stat, dataless=True, size=old_stat.st_size + (9 if norm == _bad else 0))
                if norm == str(new_pdf):
                    return _fake_stat(new_stat, dataless=True, size=new_stat.st_size + (9 if norm == _bad else 0))
                return original_lstat(path, *args, **kwargs)

            with (
                patch("os.lstat", side_effect=fake_lstat_bad),
                patch.object(Path, "open", forbid_open),
                patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
                Store(self.root, create=True) as db,
                self.assertRaises(ArchiveIntegrityError),
            ):
                db.recover_cleanup()
            self.assertTrue(old_pdf.exists())

        # Matching dataless sizes & registered hashes complete cleanup without hydration.
        def fake_lstat_ok(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm == str(old_pdf):
                return _fake_stat(old_stat, dataless=True)
            if norm == str(new_pdf):
                return _fake_stat(new_stat, dataless=True)
            return original_lstat(path, *args, **kwargs)

        with (
            patch("os.lstat", side_effect=fake_lstat_ok),
            patch.object(Path, "open", forbid_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
            Store(self.root, create=True) as db,
        ):
            completed = db.recover_cleanup()
            self.assertEqual(completed, [entry])
            self.assertEqual(db.cleanup_pending(), [])
        self.assertFalse(old_pdf.exists())
        self.assertTrue(new_pdf.exists())

    def test_recover_cleanup_without_replacement_avoids_hydrating_dataless_file(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        old_stat = os.lstat(old_pdf)
        original_lstat = os.lstat
        original_open = Path.open
        entry = {
            "old": {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)},
            "new": None,
            "action": "remove_old",
            "reason": "Orphan cleanup",
        }
        with Store(self.root, create=True) as db:
            db.begin_cleanup([entry])

        def fake_lstat(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == str(old_pdf):
                return _fake_stat(old_stat, dataless=True)
            return original_lstat(path, *args, **kwargs)

        def forbid_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == str(old_pdf):
                raise TimeoutError(f"iCloud download triggered during orphan cleanup: {path}")
            return original_open(path, *args, **kwargs)

        def forbid_hash(*args, **kwargs):
            raise AssertionError(f"Unexpected sha256_file call during orphan cleanup: {args}")

        with (
            patch("os.lstat", side_effect=fake_lstat),
            patch.object(Path, "open", forbid_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
            Store(self.root, create=True) as db,
        ):
            completed = db.recover_cleanup()
            self.assertEqual(completed, [entry])
            self.assertEqual(db.cleanup_pending(), [])
        self.assertFalse(old_pdf.exists())
        self.assertEqual([f["path"] for f in Store(self.root).files()], [])

    def test_recover_cleanup_force_verifies_a_local_file_hash_before_unlink(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        entry = {
            "old": {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)},
            "action": "remove_old",
            "reason": "Forced cleanup",
            "force": True,
        }
        with Store(self.root, create=True) as db:
            db.begin_cleanup([entry])
        # A forced local file must still hash to the reviewed digest at recovery time.
        old_pdf.write_bytes(b"%PDF-1.4\nedited\n%%EOF\n")
        with Store(self.root, create=True) as db, self.assertRaises(ArchiveIntegrityError):
            db.recover_cleanup()
        self.assertTrue(old_pdf.exists())
        old_pdf.write_bytes(b"%PDF-1.4\nold\n%%EOF\n")
        with Store(self.root, create=True) as db:
            self.assertEqual(db.recover_cleanup(), [entry])
            self.assertEqual(db.cleanup_pending(), [])
        self.assertFalse(old_pdf.exists())

    def test_recover_cleanup_force_unlinks_a_size_mismatched_dataless_file(self):
        self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        old_stat = os.lstat(old_pdf)
        original_lstat = os.lstat
        entry = {
            "old": {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)},
            "action": "remove_old",
            "reason": "Forced cleanup",
            "force": True,
        }
        with Store(self.root, create=True) as db:
            db.begin_cleanup([entry])

        def fake_lstat(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) == str(old_pdf):
                return _fake_stat(old_stat, dataless=True, size=old_stat.st_size + 9)
            return original_lstat(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("os.lstat", side_effect=fake_lstat))
            for guard in self._dataless_guards(old_pdf)[1:]:
                stack.enter_context(guard)
            with Store(self.root, create=True) as db:
                self.assertEqual(db.recover_cleanup(), [entry])
                self.assertEqual(db.cleanup_pending(), [])
        self.assertFalse(old_pdf.exists())

    def test_publish_generation_auto_prunes_older_generations(self):
        first = self._capture()["snapshot"]
        second = self._capture()["snapshot"]
        third = self._capture()["snapshot"]
        gens_dir = self.root / "_blackboard/generations"
        remaining = sorted(p.name for p in gens_dir.iterdir() if p.is_dir())
        self.assertEqual(remaining, sorted([second, third]))
        self.assertNotIn(first, remaining)

if __name__ == "__main__":
    unittest.main()
