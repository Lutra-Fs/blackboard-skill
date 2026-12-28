"""Tests for iCloud Drive SF_DATALESS avoidance and single-file snapshot reads."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
            key = db.asset("attachments", f"{self.site.origin}/bbcswebdav/slides.pdf")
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
            fetch_code, fetch_payload = self.invoke("fetch", "--dry-run")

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
            code, payload = self.invoke("change", "diff")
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
            code, payload = self.invoke("change", "diff", "--verify-cloud")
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
                key = db.asset("attachments", f"{self.site.origin}/bbcswebdav/slides.pdf")
                snapshot = json.loads((self.root / "_blackboard/course-tree.json").read_text())["generation_id"]
                attempt = db.start(key, snapshot)
                stage = self.root / "_blackboard/staging" / attempt / self.root.name / "11_Week_01/Slides.pdf"
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(content)
                prepared = db.prepare(attempt, [(stage, Path("11_Week_01/Slides.pdf"))])
                published = db.publish(attempt)

        self.assertEqual(prepared[0]["path"], "11_Week_01/Slides.pdf")
        self.assertEqual(published[0]["path"], "11_Week_01/Slides.pdf")

    def test_change_apply_avoids_hydrating_dataless_old_and_new_files(self):
        captured = self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        old_sha = sha256_file(old_pdf)
        new_sha = sha256_file(new_pdf)
        old_stat = os.lstat(old_pdf)
        new_stat = os.lstat(new_pdf)
        original_lstat = os.lstat
        original_open = Path.open
        dataless_paths = {str(old_pdf): old_stat, str(new_pdf): new_stat}

        def fake_lstat(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm in dataless_paths:
                return _fake_stat(dataless_paths[norm], dataless=True)
            return original_lstat(path, *args, **kwargs)

        def forbid_dataless_open(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm in dataless_paths:
                raise TimeoutError(f"iCloud download triggered during change apply: {path}")
            return original_open(path, *args, **kwargs)

        def forbid_call(*args, **kwargs):
            raise AssertionError(f"Unexpected content read/hash on dataless file: {args}")

        plan = {
            "version": 1,
            "base_snapshot": captured["snapshot"],
            "files": [
                {
                    "old": {"path": "11_Week_01/Old.pdf", "sha256": old_sha},
                    "new": {"path": "11_Week_01/New.pdf", "sha256": new_sha},
                    "action": "keep_both",
                    "reason": "Keep both cloud-only versions",
                }
            ],
        }
        with (
            patch("os.lstat", side_effect=fake_lstat),
            patch.object(Path, "open", forbid_dataless_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_call),
            patch.object(course_changes, "sha256_file", side_effect=forbid_call),
            patch.object(course_changes, "validate_file_signature", side_effect=forbid_call),
        ):
            keep_result = course_changes.apply_plan(self.root, plan)
            self.assertEqual(len(keep_result["files"]), 1)

            plan["files"][0]["action"] = "remove_old"
            plan["files"][0]["reason"] = "Supersedes old cloud-only file"
            dry_result = course_changes.apply_plan(self.root, plan, dry_run=True)
            self.assertTrue(dry_result["dry_run"])
            self.assertTrue(old_pdf.exists())

            plan_path = self.root / "plan.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            code, payload = self.invoke("change", "apply", str(plan_path))

        self.assertEqual(code, 0, payload)
        self.assertFalse(old_pdf.exists())
        self.assertTrue(new_pdf.exists())
        self.assertEqual(len(payload["data"]["completed"]), 1)
        with Store(self.root) as db:
            self.assertEqual([f["path"] for f in db.files()], ["11_Week_01/New.pdf"])
            self.assertEqual(db.cleanup_pending(), [])

    def test_change_apply_rejects_dataless_mismatches_unregistered_and_symlinks(self):
        captured = self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        old_sha = sha256_file(old_pdf)
        new_sha = sha256_file(new_pdf)
        old_stat = os.lstat(old_pdf)
        new_stat = os.lstat(new_pdf)
        original_lstat = os.lstat
        original_open = Path.open
        protected = {str(old_pdf), str(new_pdf)}

        def forbid_open(path, *args, **kwargs):
            if os.path.normpath(os.fspath(path)) in protected:
                raise TimeoutError(f"iCloud download triggered: {path}")
            return original_open(path, *args, **kwargs)

        def forbid_hash(*args, **kwargs):
            raise AssertionError(f"Unexpected sha256_file call on dataless file: {args}")

        def make_plan(*, old_path="11_Week_01/Old.pdf", old_hash=old_sha, new_path="11_Week_01/New.pdf", new_hash=new_sha):
            return {
                "version": 1,
                "base_snapshot": captured["snapshot"],
                "files": [
                    {
                        "old": {"path": old_path, "sha256": old_hash},
                        "new": {"path": new_path, "sha256": new_hash},
                        "action": "remove_old",
                        "reason": "Reviewed replacement",
                    }
                ],
            }

        # Size mismatch on dataless old or new file -> ChangeStale without hydration.
        for bad_target in (str(old_pdf), str(new_pdf)):
            def fake_lstat_bad_size(path, *args, _bad=bad_target, **kwargs):
                norm = os.path.normpath(os.fspath(path))
                if norm == str(old_pdf):
                    return _fake_stat(old_stat, dataless=True, size=old_stat.st_size + (7 if norm == _bad else 0))
                if norm == str(new_pdf):
                    return _fake_stat(new_stat, dataless=True, size=new_stat.st_size + (7 if norm == _bad else 0))
                return original_lstat(path, *args, **kwargs)

            with (
                patch("os.lstat", side_effect=fake_lstat_bad_size),
                patch.object(Path, "open", forbid_open),
                patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
                self.assertRaises(ChangeStale),
            ):
                course_changes.apply_plan(self.root, make_plan())
            self.assertTrue(old_pdf.exists())

        # Registered sha256 mismatch on dataless file -> ChangeStale without hydration.
        def fake_lstat_both(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm == str(old_pdf):
                return _fake_stat(old_stat, dataless=True)
            if norm == str(new_pdf):
                return _fake_stat(new_stat, dataless=True)
            return original_lstat(path, *args, **kwargs)

        with (
            patch("os.lstat", side_effect=fake_lstat_both),
            patch.object(Path, "open", forbid_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
            self.assertRaises(ChangeStale),
        ):
            course_changes.apply_plan(self.root, make_plan(new_hash="0" * 64))
        self.assertTrue(old_pdf.exists())

        # Unregistered dataless file -> UsageError in apply_plan and False in matches_registered_file.
        unregistered = self.root / "11_Week_01/Unregistered.pdf"
        unregistered.write_bytes(b"%PDF-1.4\nextra\n%%EOF\n")
        unreg_stat = os.lstat(unregistered)
        protected.add(str(unregistered))

        def fake_lstat_unreg(path, *args, **kwargs):
            norm = os.path.normpath(os.fspath(path))
            if norm == str(unregistered):
                return _fake_stat(unreg_stat, dataless=True)
            return fake_lstat_both(path, *args, **kwargs)

        with (
            patch("os.lstat", side_effect=fake_lstat_unreg),
            patch.object(Path, "open", forbid_open),
            patch.object(resource_store, "sha256_file", side_effect=forbid_hash),
        ):
            self.assertFalse(matches_registered_file(unregistered, new_sha, []))
            with self.assertRaises(UsageError):
                course_changes.apply_plan(self.root, make_plan(new_path="11_Week_01/Unregistered.pdf"))

        # Symlink to dataless file -> rejected by matches_registered_file and apply_plan.
        link_path = self.root / "11_Week_01/Link.pdf"
        link_path.symlink_to(new_pdf)
        with patch("os.lstat", side_effect=fake_lstat_both):
            self.assertFalse(matches_registered_file(link_path, new_sha, [{"sha256": new_sha, "size": new_stat.st_size}]))
            with self.assertRaises(ArchiveIntegrityError):
                course_changes.apply_plan(self.root, make_plan(new_path="11_Week_01/Link.pdf"))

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

    def test_change_apply_still_runs_validate_file_signature_for_non_dataless_replacement(self):
        captured = self._capture()
        old_pdf = self._register_pdf("11_Week_01/Old.pdf", b"%PDF-1.4\nold\n%%EOF\n")
        new_pdf = self._register_pdf("11_Week_01/New.pdf", b"%PDF-1.4\nnew-content\n%%EOF\n")
        plan = {
            "version": 1,
            "base_snapshot": captured["snapshot"],
            "files": [
                {
                    "old": {"path": "11_Week_01/Old.pdf", "sha256": sha256_file(old_pdf)},
                    "new": {"path": "11_Week_01/New.pdf", "sha256": sha256_file(new_pdf)},
                    "action": "remove_old",
                    "reason": "Non-dataless replacement must be signature-validated",
                }
            ],
        }
        with patch.object(
            course_changes, "validate_file_signature", wraps=course_changes.validate_file_signature
        ) as sig_spy:
            course_changes.apply_plan(self.root, plan)
        self.assertEqual(sig_spy.call_count, 1)
        self.assertFalse(old_pdf.exists())
        self.assertTrue(new_pdf.exists())

    def test_publish_generation_auto_prunes_older_generations(self):
        first = self._capture()["snapshot"]
        second = self._capture()["snapshot"]
        third = self._capture()["snapshot"]
        gens_dir = self.root / "_blackboard/generations"
        remaining = sorted(p.name for p in gens_dir.iterdir() if p.is_dir())
        self.assertEqual(remaining, sorted([second, third]))
        self.assertNotIn(first, remaining)

    def test_cli_import_stays_lazy(self):
        import subprocess
        import sys

        probe = (
            "import sys; sys.path.insert(0, 'scripts'); "
            "import blackboard.cli; "
            "heavy = [m for m in ('ssl', 'urllib.request', 'http.cookiejar', "
            "'httpx', 'httpcore', 'filelock', 'yt_dlp', "
            "'blackboard.rest_crawler', 'blackboard.safe_fetch', 'blackboard.browser_backend', "
            "'blackboard.course_lock') "
            "if m in sys.modules]; "
            "assert not heavy, f'eagerly loaded: {heavy}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_offline_service_import_needs_no_runtime_dependency(self):
        """Offline read commands (status, files, validate, change diff) stay standard-library only."""
        import subprocess
        import sys

        probe = (
            "import sys; sys.path.insert(0, 'scripts'); "
            "import blackboard.cli, blackboard.course_service, blackboard.course_changes; "
            "heavy = [m for m in ('httpx', 'httpcore', 'filelock', 'yt_dlp', "
            "'blackboard.safe_fetch', 'blackboard.course_lock') "
            "if m in sys.modules]; "
            "assert not heavy, f'eagerly loaded: {heavy}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_http_fetcher_reuses_keep_alive_connection(self):
        import http.server
        import threading
        from blackboard.safe_fetch import HttpFetcher

        accepted = []

        class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                body = json.dumps({"path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        class CountingServer(http.server.ThreadingHTTPServer):
            def get_request(self):
                req, addr = super().get_request()
                accepted.append(addr)
                return req, addr

        server = CountingServer(("127.0.0.1", 0), KeepAliveHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fetcher = HttpFetcher(auth_origin=f"http://127.0.0.1:{port}")
        try:
            for i in range(5):
                data = fetcher.fetch_json(
                    f"http://127.0.0.1:{port}/item/{i}",
                    url_policy=lambda u: u.startswith(f"http://127.0.0.1:{port}/"),
                )
                self.assertEqual(data["path"], f"/item/{i}")
            # All 5 sequential requests reused 1 single Keep-Alive TCP connection.
            self.assertEqual(len(accepted), 1)
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()

    def test_materialize_batches_checked_snapshot_and_runs_probes_concurrently(self):
        import threading
        from blackboard import providers
        from blackboard.cli_requests import FetchRequest

        urls = [f"{self.site.origin}/bbcswebdav/file_{i}.pdf" for i in range(service._PROBE_WORKERS)]
        page = Page(
            content_id="_10_1",
            title="Week 1",
            parent_title="Content",
            parent_id=None,
            depth=1,
            breadcrumbs=["Content", "Week 1"],
            url=f"{self.site.origin}/ultra/courses/_10_1/outline",
            body_text="Notes",
            attachments=[Attachment(f"File_{i}.pdf", u) for i, u in enumerate(urls)],
        )
        first = self._capture([page])
        with Store(self.root, create=True) as db:
            for i, u in enumerate(urls):
                key = db.asset("attachments", u, {"cdn_path": f"https://cdn.example/f{i}", "checked_snapshot": first["snapshot"]})
                attempt = db.start(key, first["snapshot"])
                rel = Path(f"11_Week_01/File_{i}.pdf")
                stage = self.root / "_blackboard/staging" / attempt / self.root.name / rel
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(b"%PDF-1.4\nok\n%%EOF\n")
                db.prepare(attempt, [(stage, rel)], result={"cdn_path": f"https://cdn.example/f{i}"})
                db.publish(attempt)

        second = self._capture([page])
        barrier = threading.Barrier(service._PROBE_WORKERS, timeout=5)
        probe_threads: set[int] = set()

        def fake_probe(url, **_kwargs):
            probe_threads.add(threading.get_ident())
            idx = urls.index(url)
            barrier.wait()
            return {"effective_url": f"https://cdn.example/f{idx}?sig=new"}

        fake_fetcher = SimpleNamespace(probe=fake_probe)
        fake_session = SimpleNamespace(transport=lambda: (None, fake_fetcher), close=lambda: None)
        ctx = providers.FetchContext(
            root=self.root,
            tree=json.loads((self.root / "_blackboard/course-tree.json").read_text()),
            pages=[page],
            site=self.site,
            request=FetchRequest(kinds=("attachments",)),
            snapshot=second["snapshot"],
            session_factory=lambda: fake_session,
        )
        work = [("attachments", u, {}, lambda _s: {"status": "downloaded"}) for u in urls]
        with Store(self.root, create=True) as db:
            with patch.object(db, "save", wraps=db.save) as save_spy:
                results, failed, outcome = service._materialize_work(db, ctx, work, [])
            self.assertFalse(failed)
            self.assertEqual(outcome, "complete")
            self.assertEqual(len(results), service._PROBE_WORKERS)
            self.assertTrue(all(r["status"] == "skipped" for r in results))
            # All probes met at the barrier concurrently, and state.json was saved once.
            self.assertEqual(len(probe_threads), service._PROBE_WORKERS)
            self.assertEqual(save_spy.call_count, 1)
            for u in urls:
                key = f"attachments:{__import__('hashlib').sha256(u.encode()).hexdigest()[:24]}"
                self.assertEqual(db.revision(key)["checked_snapshot"], second["snapshot"])


if __name__ == "__main__":
    unittest.main()
