from __future__ import annotations
from contextlib import nullcontext
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0,str(SCRIPT_DIR))
from blackboard import archive_io, archive_repository, course_service
from blackboard.archive_io import ArchiveIntegrityError
from blackboard.archive_repository import ArchiveState, MetadataWriter
from blackboard import external_documents as ext
from blackboard import panopto_transcripts as pan
from blackboard import resource_store as store
from blackboard import youtube_transcripts as yt
from blackboard.cli import main
from blackboard.redaction import clean, is_secret_key, stable_url

SCRIPTS = SCRIPT_DIR
from blackboard.course_lock import CourseLock
from blackboard.course_lock import LockBusyError
from site_fixture import EXAMPLE_SITE
from blackboard.sync_models import Attachment, Page

STORE_URL = 'https://example.com/guide.pdf'


class CourseLockTests(unittest.TestCase):
    def test_second_process_fails_fast_and_lock_releases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with CourseLock(root, operation="primary", course_id="_1_1", run_id="run-primary"):
                code = """
import sys
from blackboard.course_lock import CourseLock, LockBusyError
try:
    with CourseLock(sys.argv[1], operation='contender', timeout=0):
        raise SystemExit(0)
except LockBusyError as exc:
    assert exc.owner.get('operation') == 'primary'
    raise SystemExit(75)
"""
                env = dict(os.environ)
                env["PYTHONPATH"] = str(SCRIPTS)
                result = subprocess.run(
                    [sys.executable, "-c", code, str(root)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 75, result.stderr)

            with CourseLock(root, operation="after-release", timeout=0):
                self.assertTrue((root / "_blackboard/.sync/writer.lock").exists())

    def test_exception_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with CourseLock(root, operation="failing"):
                    raise RuntimeError("boom")
            with CourseLock(root, operation="recovery", timeout=0):
                pass

    def test_stale_owner_is_diagnostic_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            owner = root / "_blackboard/.sync/owner.json"
            owner.parent.mkdir(parents=True)
            owner.write_text('{"operation":"stale","pid":999999}', encoding="utf-8")
            with CourseLock(root, operation="fresh", timeout=0):
                data = json.loads(owner.read_text(encoding="utf-8"))
                self.assertEqual(data["operation"], "fresh")

    def test_symlink_lock_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as outside_dir:
            root = Path(temp_dir)
            sync_dir = root / "_blackboard/.sync"
            sync_dir.mkdir(parents=True)
            (sync_dir / "writer.lock").symlink_to(Path(outside_dir) / "external.lock")
            with self.assertRaises(ArchiveIntegrityError):
                CourseLock(root, operation="unsafe").acquire()

    def test_different_courses_can_lock_independently(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            with CourseLock(first, operation="first"), CourseLock(second, operation="second"):
                self.assertTrue(Path(first, "_blackboard/.sync/owner.json").is_file())
                self.assertTrue(Path(second, "_blackboard/.sync/owner.json").is_file())

    def test_acquire_is_idempotent_and_release_repeatable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            lock = CourseLock(root, operation="once")
            self.assertFalse(lock.acquired)
            self.assertIs(lock.acquire(), lock)
            self.assertTrue(lock.acquired)
            self.assertIs(lock.acquire(), lock)
            lock.release()
            lock.release()
            self.assertFalse(lock.acquired)
            # The stable lock file outlives every holder.
            self.assertTrue((root / "_blackboard/.sync/writer.lock").exists())
            with CourseLock(root, operation="next", timeout=0):
                pass

    @unittest.skipIf(os.name == "nt", "file mode and inode checks are POSIX")
    def test_timeout_reports_the_busy_owner_and_keeps_the_lock_inode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            lock_file = root / "_blackboard/.sync/writer.lock"
            with CourseLock(root, operation="primary", run_id="run-primary"):
                inode = lock_file.stat().st_ino
                self.assertEqual(stat.S_IMODE(lock_file.stat().st_mode), 0o600)
                waiter = CourseLock(root, operation="waiter", timeout=0.2)
                started = time.monotonic()
                with self.assertRaises(LockBusyError) as ctx:
                    waiter.acquire()
                # The waiter polled until its deadline instead of failing fast.
                self.assertGreaterEqual(time.monotonic() - started, 0.15)
                self.assertFalse(waiter.acquired)
                self.assertEqual(ctx.exception.owner["operation"], "primary")
                self.assertEqual(ctx.exception.owner["run_id"], "run-primary")
                self.assertEqual(ctx.exception.owner["pid"], os.getpid())
                self.assertIn("Course archive is locked by primary", str(ctx.exception))
            self.assertFalse((root / "_blackboard/.sync/owner.json").exists())
            # writer.lock is never unlinked: contenders keep meeting the same inode.
            self.assertEqual(lock_file.stat().st_ino, inode)

    def test_timeout_waits_for_a_holder_that_releases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            holder_code = """
import sys, time
from blackboard.course_lock import CourseLock
with CourseLock(sys.argv[1], operation='holder'):
    print('held', flush=True)
    time.sleep(0.4)
"""
            env = dict(os.environ)
            env["PYTHONPATH"] = str(SCRIPTS)
            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(root)],
                env=env, stdout=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held", holder.poll())
                waiter = CourseLock(root, operation="waiter", timeout=10.0, poll_interval=0.02)
                started = time.monotonic()
                with waiter:
                    waited = time.monotonic() - started
                # Acquisition waited for the holder rather than reporting a conflict.
                self.assertGreaterEqual(waited, 0.2)
                self.assertFalse(waiter.acquired)
            finally:
                holder.wait(timeout=10)


class FsyncDirectoryTests(unittest.TestCase):
    def test_flushes_the_directory_and_closes_its_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            synced: list[int] = []
            real_fsync = os.fsync

            def tracking_fsync(descriptor: int) -> None:
                synced.append(descriptor)
                real_fsync(descriptor)

            with mock.patch("os.fsync", side_effect=tracking_fsync):
                archive_io.fsync_directory(Path(temp_dir))
            self.assertEqual(len(synced), 1)
            with self.assertRaises(OSError):
                os.close(synced[0])

    def test_missing_directory_propagates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(OSError):
                archive_io.fsync_directory(Path(temp_dir) / "missing")

    def test_no_op_without_directory_fsync_support(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, mock.patch("os.fsync") as fsync:
            temp_path = Path(temp_dir)
            with mock.patch.object(os, "O_DIRECTORY", 0, create=True):
                archive_io.fsync_directory(temp_path)
            with mock.patch.object(archive_io.os, "name", "nt"):
                archive_io.fsync_directory(temp_path)
            fsync.assert_not_called()


class MetadataGenerationTests(unittest.TestCase):
    @staticmethod
    def page(content_id: str, title: str = "Week 1") -> Page:
        return Page(
            content_id=content_id,
            title=title,
            parent_title=None,
            parent_id=None,
            depth=0,
            breadcrumbs=[title],
            url=f"https://learn.example.edu/ultra/courses/_1_1/outline/{content_id}",
            body_text=f"Body for {title}",
        )

    def test_tree_points_to_complete_immutable_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="run-one", site_config=EXAMPLE_SITE)
            result = writer.write_page_artifacts(
                [self.page("node-one")],
                {"status": "complete", "safe_to_replace": True},
            )

            self.assertEqual(result, (1, 0, True))
            tree = json.loads((root / "_blackboard/course-tree.json").read_text(encoding="utf-8"))
            self.assertEqual(tree["run_id"], "run-one")
            page_dir = root / tree["nodes"][0]["page_dir"]
            self.assertEqual(page_dir, root / "_blackboard/generations/run-one/pages/node-one")
            self.assertTrue((page_dir / "page.md").is_file())
            self.assertTrue((page_dir / "links.json").is_file())
            self.assertTrue((page_dir / "source.json").is_file())
            self.assertFalse((root / "_blackboard/generations/.run-one.staging").exists())

    def test_description_and_due_date_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            page = self.page("assessment", "Lesson Plan")
            page = replace(
                page,
                body_text="",
                description_text="Write a lesson plan.",
                due_at="2026-09-11T13:59:00.000Z",
            )
            writer = MetadataWriter(state, "_1_1", run_id="run-description", site_config=EXAMPLE_SITE)
            writer.write_page_artifacts([page], {"status": "complete", "safe_to_replace": True})

            tree = archive_io.load_course_tree(state.course_tree_path, required=True)
            loaded = state.load_tree_pages(tree)[0]
            self.assertEqual(loaded.description_text, "Write a lesson plan.")
            self.assertEqual(loaded.due_at, "2026-09-11T13:59:00.000Z")
            markdown = (root / "_blackboard/generations/run-description/pages/assessment/page.md").read_text(encoding="utf-8")
            self.assertIn("## Description", markdown)
            self.assertIn("## Blackboard Metadata", markdown)
            self.assertIn("Due (Australia/Sydney): `2026-09-11 23:59 AEST`", markdown)
            self.assertIn("Due (UTC source): `2026-09-11T13:59:00.000Z`", markdown)

    def test_deferred_generation_keeps_old_tree_until_explicit_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            blackboard = root / "_blackboard"
            blackboard.mkdir()
            old_tree = {"schema_version": 2, "course_id": "_1_1", "run_id": "old-run", "nodes": []}
            tree_path = blackboard / "course-tree.json"
            tree_path.write_text(json.dumps(old_tree), encoding="utf-8")
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="new-run", site_config=EXAMPLE_SITE)

            writer.write_page_artifacts(
                [self.page("new-node")],
                {"status": "complete", "safe_to_replace": True},
                defer_publish=True,
            )

            self.assertEqual(json.loads(tree_path.read_text(encoding="utf-8")), old_tree)
            prepared = state.load_generation_tree("new-run", expected_run_id="new-run")
            self.assertEqual(prepared["nodes"][0]["id"], "new-node")
            writer.publish_generation("new-run")
            self.assertEqual(json.loads(tree_path.read_text(encoding="utf-8"))["run_id"], "new-run")

    def test_generation_tree_cannot_mix_page_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="new-run", site_config=EXAMPLE_SITE)
            writer.write_page_artifacts(
                [self.page("new-node")],
                {"status": "complete", "safe_to_replace": True},
                defer_publish=True,
            )
            tree = state.load_generation_tree("new-run", expected_run_id="new-run")
            tree["nodes"][0]["page_dir"] = "_blackboard/generations/other-run/pages/new-node"

            with self.assertRaisesRegex(ArchiveIntegrityError, "mixes metadata generations"):
                state.load_tree_pages(tree, expected_run_id="new-run")

    def test_tree_publish_failure_preserves_previous_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            blackboard = root / "_blackboard"
            blackboard.mkdir()
            old_tree = {"schema_version": 2, "course_id": "_1_1", "run_id": "old-run", "nodes": []}
            tree_path = blackboard / "course-tree.json"
            tree_path.write_text(json.dumps(old_tree), encoding="utf-8")
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="run-two", site_config=EXAMPLE_SITE)
            real_write = archive_repository.atomic_write_json

            def fail_tree(path: Path, data: object) -> None:
                if Path(path).resolve() == tree_path.resolve():
                    raise OSError("injected tree publish failure")
                real_write(path, data)

            with mock.patch.object(archive_repository, "atomic_write_json", side_effect=fail_tree):
                with self.assertRaisesRegex(OSError, "injected tree publish failure"):
                    writer.write_page_artifacts(
                        [self.page("node-two")],
                        {"status": "complete", "safe_to_replace": True},
                    )

            self.assertEqual(json.loads(tree_path.read_text(encoding="utf-8")), old_tree)
            self.assertTrue((root / "_blackboard/generations/run-two/pages/node-two/source.json").is_file())

    def test_capture_performs_zero_page_or_tree_rereads_and_shares_source_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = [
                replace(
                    self.page(f"_node_{idx}_1", f"Week {idx}"),
                    description_text=f"Description for week {idx}",
                    due_at="2026-09-11T13:59:00.000Z" if idx == 0 else None,
                    attachments=[
                        Attachment(
                            text=f"Slides {idx}.pdf",
                            href=f"https://learn.example.edu/bbcswebdav/xid-{idx}_1",
                            mime_type="application/pdf",
                            source_kind="attachment",
                            original_filename=f"slides_{idx}.pdf",
                        )
                    ],
                )
                for idx in range(3)
            ]

            reread_paths: list[str] = []
            json_load_paths: list[str] = []
            source_for_calls = 0
            in_write_verify_publish = False

            real_read_text = Path.read_text
            real_load_json_object = archive_io.load_json_object
            real_write = MetadataWriter.write_page_artifacts
            real_publish = MetadataWriter.publish_generation
            real_source_for = MetadataWriter._source_for

            timestamps = iter(f"2026-09-01T00:00:0{i}+00:00" for i in range(20))

            def checked_read_text(path: Path, *args, **kwargs):
                if in_write_verify_publish and path.name in (
                    "page.md",
                    "links.json",
                    "source.json",
                    "course-tree.json",
                ):
                    reread_paths.append(str(path))
                return real_read_text(path, *args, **kwargs)

            def checked_load_json_object(path: Path, *args, **kwargs):
                if in_write_verify_publish and Path(path).name in (
                    "page.md",
                    "links.json",
                    "source.json",
                    "course-tree.json",
                ):
                    json_load_paths.append(str(path))
                return real_load_json_object(path, *args, **kwargs)

            def wrapped_write(writer_self: MetadataWriter, *args, **kwargs):
                nonlocal in_write_verify_publish
                in_write_verify_publish = True
                return real_write(writer_self, *args, **kwargs)

            def wrapped_publish(writer_self: MetadataWriter, *args, **kwargs):
                nonlocal in_write_verify_publish
                try:
                    return real_publish(writer_self, *args, **kwargs)
                finally:
                    in_write_verify_publish = False

            def counting_source_for(writer_self: MetadataWriter, *args, **kwargs):
                nonlocal source_for_calls
                source_for_calls += 1
                return real_source_for(writer_self, *args, **kwargs)

            with (
                mock.patch.object(Path, "read_text", checked_read_text),
                mock.patch.object(archive_io, "load_json_object", checked_load_json_object),
                mock.patch.object(archive_repository, "load_json_object", checked_load_json_object),
                mock.patch.object(MetadataWriter, "write_page_artifacts", wrapped_write),
                mock.patch.object(MetadataWriter, "publish_generation", wrapped_publish),
                mock.patch.object(MetadataWriter, "_source_for", counting_source_for),
                mock.patch.object(archive_repository, "utc_now_iso", side_effect=lambda: next(timestamps)),
            ):
                result = course_service.capture(
                    root,
                    "_1_1",
                    session=None,
                    site_config=EXAMPLE_SITE,
                    pages=pages,
                    source_status={"rest": {"errors": []}},
                )

            self.assertTrue(result["published"])
            self.assertEqual(reread_paths, [])
            self.assertEqual(json_load_paths, [])
            self.assertEqual(source_for_calls, len(pages))

            tree = json.loads((root / "_blackboard/course-tree.json").read_text(encoding="utf-8"))
            for node in tree["nodes"]:
                source = json.loads((root / node["page_dir"] / "source.json").read_text(encoding="utf-8"))
                self.assertEqual(node["captured_at"], source["captured_at"])

    def test_publish_generation_reuses_last_tree_payload_and_falls_back_for_other_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            writer_a = MetadataWriter(
                state,
                "_1_1",
                run_id="shared-run",
                generation_id="gen-a",
                site_config=EXAMPLE_SITE,
            )
            writer_a.write_page_artifacts(
                [self.page("node-a", "Page A")],
                {"status": "complete", "safe_to_replace": True},
            )

            state_b = ArchiveState(root)
            writer_b = MetadataWriter(
                state_b,
                "_1_1",
                run_id="shared-run",
                generation_id="gen-b",
                site_config=EXAMPLE_SITE,
            )
            writer_b.write_page_artifacts(
                [self.page("node-b", "Page B")],
                {"status": "complete", "safe_to_replace": True},
                defer_publish=True,
            )

            with mock.patch.object(
                state_b,
                "load_generation_tree",
                wraps=state_b.load_generation_tree,
            ) as load_tree:
                published_b = writer_b.publish_generation("gen-b")
                self.assertEqual(published_b["generation_id"], "gen-b")
                self.assertEqual(load_tree.call_count, 0)

                published_a = writer_b.publish_generation("gen-a")
                self.assertEqual(published_a["generation_id"], "gen-a")
                self.assertEqual(load_tree.call_count, 1)
                load_tree.assert_called_once_with("gen-a", expected_run_id="shared-run")

            tree = json.loads((root / "_blackboard/course-tree.json").read_text(encoding="utf-8"))
            self.assertEqual(tree["generation_id"], "gen-a")

    def test_validate_detects_modified_or_deleted_page_files(self) -> None:
        cases = [
            ("page.md", "modify"),
            ("page.md", "delete"),
            ("links.json", "modify"),
            ("links.json", "delete"),
            ("source.json", "modify"),
            ("source.json", "delete"),
        ]
        for filename, action in cases:
            with self.subTest(filename=filename, action=action):
                with tempfile.TemporaryDirectory() as temp_dir:
                    root = Path(temp_dir)
                    result = course_service.capture(
                        root,
                        "_1_1",
                        session=None,
                        site_config=EXAMPLE_SITE,
                        pages=[self.page("_10_1", "Week 1")],
                        source_status={"rest": {"errors": []}},
                    )
                    self.assertTrue(result["published"])
                    tree = json.loads((root / "_blackboard/course-tree.json").read_text(encoding="utf-8"))
                    target = root / tree["nodes"][0]["page_dir"] / filename
                    if action == "delete":
                        target.unlink()
                    elif filename == "page.md":
                        target.write_text("# Week 1\n\n## Body\n\nTampered body\n", encoding="utf-8")
                    elif filename == "links.json":
                        target.write_text('{"attachments": "not-a-list"}\n', encoding="utf-8")
                    elif filename == "source.json":
                        source = json.loads(target.read_text(encoding="utf-8"))
                        source["content_id"] = "_tampered_1"
                        target.write_text(json.dumps(source), encoding="utf-8")

                    with self.assertRaises(ArchiveIntegrityError):
                        course_service.validate(root, site_config=EXAMPLE_SITE)

    def test_write_page_artifacts_rejects_duplicate_and_unsafe_ids_without_staging(self) -> None:
        cases = [
            ("duplicate", [self.page("_100_1", "First"), self.page("_100_1", "Second")]),
            ("unsafe", [self.page("../bad", "Unsafe")]),
        ]
        for name, pages in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as temp_dir:
                    root = Path(temp_dir)
                    state = ArchiveState(root)
                    writer = MetadataWriter(state, "_1_1", run_id=f"run-{name}", site_config=EXAMPLE_SITE)
                    with self.assertRaises(ArchiveIntegrityError):
                        writer.write_page_artifacts(
                            pages,
                            {"status": "complete", "safe_to_replace": True},
                        )
                    generations = root / "_blackboard" / "generations"
                    self.assertFalse(generations.exists())

    def test_write_page_artifacts_cleans_up_staging_on_mid_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="run-fail-stage", site_config=EXAMPLE_SITE)

            def fail_stage_tree(path: Path, data: object) -> None:
                raise OSError("injected staging failure")

            with mock.patch.object(archive_repository, "atomic_write_json", side_effect=fail_stage_tree):
                with self.assertRaisesRegex(OSError, "injected staging failure"):
                    writer.write_page_artifacts(
                        [self.page("_100_1", "Week 1")],
                        {"status": "complete", "safe_to_replace": True},
                    )

            generations = root / "_blackboard" / "generations"
            self.assertEqual(list(generations.glob(".*.staging")), [])
            self.assertFalse((generations / "run-fail-stage").exists())

    def test_capture_duplicate_and_unsafe_rest_ids_block_cleanly_without_staging_orphans(self) -> None:
        import http.server
        from blackboard.cookie_store import CookieStore
        from blackboard.safe_fetch import HttpFetcher
        from blackboard.site_config import SiteConfig
        from http_fixture import local_http_server

        active_routes: dict[str, dict[str, object]] = {}

        class _RestHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                payload = active_routes.get(self.path, {"results": []})
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        with local_http_server(_RestHandler) as server, tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            site = SiteConfig(origin=server.origin)
            fake_browser = mock.MagicMock()
            fake_browser.cookies.return_value = [
                {
                    "name": "BbRouter",
                    "value": "test-router-token",
                    "domain": "127.0.0.1",
                    "path": "/",
                    "httpOnly": True,
                    "secure": False,
                },
            ]
            cookie_store = CookieStore(fake_browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookie_store, auth_origin=site.origin, site_config=site)
            fake_session = SimpleNamespace(transport=lambda: (fake_browser, fetcher))

            # Seed an existing valid snapshot so we can verify blocked runs preserve it.
            active_routes.clear()
            active_routes["/learn/api/public/v1/courses/_1_1/contents?recursive=true"] = {
                "results": [{"id": "_10_1", "title": "Initial Item", "body": "<p>Initial</p>"}],
            }
            initial = course_service.capture(root, "_1_1", fake_session, site_config=site)  # type: ignore[arg-type]
            self.assertEqual(initial["outcome"], "complete")
            self.assertTrue(initial["published"])
            initial_tree_text = (root / "_blackboard/course-tree.json").read_text(encoding="utf-8")

            scenarios = [
                (
                    "duplicate_content_ids",
                    {
                        "/learn/api/public/v1/courses/_1_1/contents?recursive=true": {
                            "results": [
                                {"id": "_100_1", "title": "First Item", "body": "<p>First</p>"},
                                {"id": "_100_1", "title": "Duplicate Item", "body": "<p>Second</p>"},
                            ]
                        },
                    },
                    "duplicate-node-id",
                ),
                (
                    "cross_endpoint_collision",
                    {
                        "/learn/api/public/v1/courses/_1_1/announcements": {
                            "results": [{"id": "_100_1", "title": "Announcement", "body": "<p>Ann</p>"}]
                        },
                        "/learn/api/public/v1/courses/_1_1/contents?recursive=true": {
                            "results": [{"id": "_100_1", "title": "Content", "body": "<p>Content</p>"}]
                        },
                    },
                    "duplicate-node-id",
                ),
                (
                    "unsafe_announcement_id",
                    {
                        "/learn/api/public/v1/courses/_1_1/announcements": {
                            "results": [{"id": "../bad", "title": "Unsafe Announcement", "body": "<p>Hello</p>"}]
                        },
                        "/learn/api/public/v1/courses/_1_1/contents?recursive=true": {
                            "results": [{"id": "_200_1", "title": "Valid Item", "body": "<p>Valid</p>"}]
                        },
                    },
                    "rest-errors",
                ),
            ]
            for name, routes, expected_reason in scenarios:
                with self.subTest(scenario=name):
                    active_routes.clear()
                    active_routes.update(routes)
                    result = course_service.capture(root, "_1_1", fake_session, site_config=site)  # type: ignore[arg-type]
                    self.assertEqual(result["outcome"], "blocked")
                    self.assertFalse(result["published"])
                    self.assertIn(expected_reason, result["crawl"]["reasons"])
                    self.assertEqual(
                        (root / "_blackboard/course-tree.json").read_text(encoding="utf-8"),
                        initial_tree_text,
                    )
                    self.assertEqual(
                        list((root / "_blackboard" / "generations").glob(".*.staging")),
                        [],
                    )

            # Direct blocked capture with an unsafe page ID also skips staging cleanly.
            direct = course_service.capture(
                root,
                "_1_1",
                session=None,
                site_config=site,
                pages=[self.page("../bad", "Unsafe Direct")],
                source_status={"rest": {"errors": [{"phase": "test", "error": "invalid id"}]}},
            )
            self.assertEqual(direct["outcome"], "blocked")
            self.assertFalse(direct["published"])
            self.assertEqual(
                (root / "_blackboard/course-tree.json").read_text(encoding="utf-8"),
                initial_tree_text,
            )
            self.assertEqual(
                list((root / "_blackboard" / "generations").glob(".*.staging")),
                [],
            )

    def test_markdown_heading_and_marker_delimiters_round_trip_and_validate(self) -> None:
        from blackboard.content_rules import normalize_block

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tricky_description = (
                "Summary line\n\n"
                "## Details\n\n"
                "More info\n\n"
                "## Body\n\n"
                "Fake body injected inside description\n\n"
                "## Blackboard Metadata\n\n"
                "<!-- blackboard-section:body:start:0123456789abcdef -->\n"
                "<!-- blackboard-section:description:end:0123456789abcdef -->\n"
                "<!-- blackboard-section-boundary: 0123456789abcdef -->\n"
                "```markdown\n## Code Heading\n```"
            )
            tricky_body = (
                "Intro line\n\n"
                "## Notes\n\n"
                "Second line\n\n"
                "## Body\n\n"
                "Fake nested body\n\n"
                "## Description\n\n"
                "Fake description inside body\n\n"
                "## Blackboard Metadata\n\n"
                "- Fake due date\n"
                "<!-- blackboard-section:body:end:0123456789abcdef -->\n"
                "<!-- blackboard-section-boundary: 0123456789abcdef -->\n"
                "````\nclosing fence\n````"
            )
            page = replace(
                self.page("_10_1", "Week 1"),
                body_text=tricky_body,
                description_text=tricky_description,
                due_at="2026-09-11T13:59:00.000Z",
            )
            result = course_service.capture(
                root,
                "_1_1",
                session=None,
                site_config=EXAMPLE_SITE,
                pages=[page],
                source_status={"rest": {"errors": []}},
            )
            self.assertTrue(result["published"])

            validation = course_service.validate(root, site_config=EXAMPLE_SITE)
            self.assertTrue(validation["ok"])

            state = ArchiveState(root)
            loaded = state.load_tree_pages(state.existing_tree)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].body_text, normalize_block(tricky_body))
            self.assertEqual(loaded[0].description_text, normalize_block(tricky_description))

    def test_bbml_parsed_heading_lines_pass_cli_validate(self) -> None:
        from blackboard.bbml import parse_body

        raw_body_html = "<p>Intro line</p>\n<p>## Notes</p>\n<p>Second line</p>"
        raw_desc_html = "<p>Summary</p>\n<p>## Details</p>\n<p>More info</p>"
        body_text = parse_body(raw_body_html, site_config=EXAMPLE_SITE).text
        desc_text = parse_body(raw_desc_html, site_config=EXAMPLE_SITE).text

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            page = replace(
                self.page("_20_1", "Announcement"),
                body_text=body_text,
                description_text=desc_text,
            )
            result = course_service.capture(
                root,
                "_1_1",
                session=None,
                site_config=EXAMPLE_SITE,
                pages=[page],
                source_status={"rest": {"errors": []}},
            )
            self.assertTrue(result["published"])
            self.assertEqual(main(["validate", "--root", str(root)]), 0)

            state = ArchiveState(root)
            loaded = state.load_tree_pages(state.existing_tree)
            self.assertEqual(len(loaded), 1)
            self.assertIn("## Notes", loaded[0].body_text)
            self.assertIn("## Details", loaded[0].description_text)
            self.assertEqual(loaded[0].body_text, body_text)
            self.assertEqual(loaded[0].description_text, desc_text)

    def test_empty_and_literal_placeholder_body_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            empty_page = replace(
                self.page("_30_1", "Empty Page"),
                body_text="",
                description_text="   \n  ",
            )
            literal_page = replace(
                self.page("_30_2", "Literal Placeholder Page"),
                body_text="No visible body text extracted.",
                description_text="",
            )
            result = course_service.capture(
                root,
                "_1_1",
                session=None,
                site_config=EXAMPLE_SITE,
                pages=[empty_page, literal_page],
                source_status={"rest": {"errors": []}},
            )
            self.assertTrue(result["published"])
            self.assertTrue(course_service.validate(root, site_config=EXAMPLE_SITE)["ok"])

            state = ArchiveState(root)
            loaded_by_id = {p.content_id: p for p in state.load_tree_pages(state.existing_tree)}
            self.assertEqual(loaded_by_id["_30_1"].body_text, "")
            self.assertEqual(loaded_by_id["_30_1"].description_text, "")
            self.assertEqual(loaded_by_id["_30_2"].body_text, "No visible body text extracted.")

    def test_legacy_page_markdown_without_boundary_markers_still_validates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            page = replace(
                self.page("_40_1", "Legacy Week"),
                body_text="Legacy body text",
                description_text="Legacy description text",
                due_at="2026-09-11T13:59:00.000Z",
            )
            result = course_service.capture(
                root,
                "_1_1",
                session=None,
                site_config=EXAMPLE_SITE,
                pages=[page],
                source_status={"rest": {"errors": []}},
            )
            self.assertTrue(result["published"])
            tree = json.loads((root / "_blackboard/course-tree.json").read_text(encoding="utf-8"))
            page_md = root / tree["nodes"][0]["page_dir"] / "page.md"
            page_md.write_text(
                "# Legacy Week\n\n"
                "- Content ID: `_40_1`\n\n"
                "## Description\n\n"
                "Legacy description text\n\n"
                "## Body\n\n"
                "Legacy body text\n\n"
                "## Blackboard Metadata\n\n"
                "- Due (UTC source): `2026-09-11T13:59:00.000Z`\n",
                encoding="utf-8",
            )

            self.assertTrue(course_service.validate(root, site_config=EXAMPLE_SITE)["ok"])
            state = ArchiveState(root)
            loaded = state.load_tree_pages(state.existing_tree)[0]
            self.assertEqual(loaded.body_text, "Legacy body text")
            self.assertEqual(loaded.description_text, "Legacy description text")

    def test_validate_staged_page_rejects_round_trip_hash_mismatch(self) -> None:
        from blackboard.content_rules import sha256_text

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = ArchiveState(root)
            writer = MetadataWriter(state, "_1_1", run_id="run-stage-check", site_config=EXAMPLE_SITE)
            page = replace(
                self.page("_50_1", "Staged"),
                body_text="Expected body",
                description_text="Expected description",
            )
            page_hash = sha256_text("Expected body")
            desc_hash = sha256_text("Expected description")
            source = writer._source_for(page, page_hash, description_hash=desc_hash)
            links = {"attachments": [], "child_pages": [], "external_links": [], "unresolved_embedded_assets": []}

            with self.assertRaisesRegex(ArchiveIntegrityError, "body round-trip"):
                writer._validate_staged_page(
                    page,
                    page_hash,
                    desc_hash,
                    root / "staged",
                    markdown="# Staged\n\n## Description\n\nExpected description\n\n## Body\n\nTruncated\n",
                    source=source,
                    links=links,
                )

            with self.assertRaisesRegex(ArchiveIntegrityError, "description round-trip"):
                writer._validate_staged_page(
                    page,
                    page_hash,
                    desc_hash,
                    root / "staged",
                    markdown="# Staged\n\n## Description\n\nTruncated\n\n## Body\n\nExpected body\n",
                    source=source,
                    links=links,
                )


def test_unmodified_stage_keeps_bytes_and_verified_evidence(tmp_path):
    with store.Store(tmp_path, create=True) as db:
        key = db.resource('attachments', STORE_URL)
        with patch.object(store, 'file_evidence', wraps=store.file_evidence) as evidence:
            with db.acquisition(key, 'snapshot') as acq:
                verified = {}
                for suffix in ('json', 'md', 'srt', 'vtt'):
                    path = acq.stage / f'item.{suffix}'
                    path.write_bytes(b'{ "text": "hello" }\r\n')
                    stat_key = store.file_stat_key(path)
                    row = store.file_evidence(path)
                    verified[path.resolve()] = (stat_key, row)
                    store.record_stage_evidence(path, stat_key, row)
                evidence.reset_mock()
                acq.result = {'status': 'downloaded'}
            evidence.assert_not_called()
        assert acq.outcome['status'] == 'downloaded'
        assert len(verified) == 4
        assert acq.verified_evidence == verified
        for source in verified:
            assert (tmp_path / source.name).read_bytes() == b'{ "text": "hello" }\r\n'


@pytest.mark.parametrize('batch', [False, True])
def test_existing_target_hashed_once(tmp_path, batch):
    target = tmp_path.resolve() / 'item.md'
    target.write_text('hello')
    with store.Store(tmp_path, create=True) as db:
        key = db.resource('attachments', STORE_URL)
        with patch.object(store, 'sha256_file', wraps=store.sha256_file) as digest:
            batching = db.batch() if batch else nullcontext()
            with batching, db.acquisition(key, 'snapshot') as acq:
                (acq.stage / target.name).write_text('hello')
                acq.result = {'status': 'downloaded'}
            assert acq.outcome['status'] == 'downloaded'
            assert sum(call.args[0] == target for call in digest.call_args_list) == 1


@pytest.mark.parametrize('reopen', [False, True])
def test_publish_rechecks_target_after_change_or_reopen(tmp_path, reopen):
    source = tmp_path / 'source.md'
    target = tmp_path / 'target.md'
    source.write_text('hello')
    target.write_text('hello')
    with store.Store(tmp_path, create=True) as db:
        attempt = db.start(db.resource('attachments', STORE_URL), 'snapshot')
        db.prepare(attempt, [(source, Path(target.name))])
        if not reopen:
            target.write_text('changed')
            with pytest.raises(store.ArchiveIntegrityError, match='destination changed'):
                db.publish(attempt)
            return
    with (
        store.Store(tmp_path, writable=True) as db,
        patch.object(store, 'sha256_file', wraps=store.sha256_file) as digest,
    ):
        db.publish(attempt)
        digest.assert_called_once_with(target.resolve())


def test_files_cli_only_stats_requested_page(tmp_path, capsys, monkeypatch):
    with store.Store(tmp_path, create=True) as db:
        key = db.resource('attachments', STORE_URL)
        with db.acquisition(key, 'snapshot') as acq:
            for name in ('c.md', 'b.md', 'a.md'):
                (acq.stage / name).write_text(name)
            acq.result = {'status': 'downloaded'}
        assert db.files_page(key, offset=3, limit=1) == ([], 3)
    (tmp_path / 'b.md').unlink()
    checked = []
    is_file = Path.is_file

    def counted(path):
        if path.suffix == '.md':
            checked.append(path.name)
        return is_file(path)

    monkeypatch.setattr(Path, 'is_file', counted)
    assert main(['files', '--root', str(tmp_path), '--offset', '1', '--limit', '1', '--format', 'data']) == 0
    page = json.loads(capsys.readouterr().out)
    assert checked == ['b.md']
    assert (page['total'], page['next_offset']) == (3, 2)
    assert page['files'][0]['status'] == 'missing'


class NoScanDict(dict):
    """A resources mapping that fails if the code iterates it instead of using a direct key lookup."""

    def items(self):
        raise AssertionError('unexpected full resource scan via items()')

    def __iter__(self):
        raise AssertionError('unexpected full resource scan via __iter__()')


def _seed_two_resources(db, first_url, second_url, first_names, second_names):
    for url, names in ((first_url, first_names), (second_url, second_names)):
        with db.acquisition(db.resource('attachments', url), 'snapshot') as acq:
            for name in names:
                (acq.stage / name).write_text(name)
            acq.result = {'status': 'downloaded'}


def test_files_page_uses_direct_lookup_for_single_key(tmp_path):
    with store.Store(tmp_path, create=True) as db:
        _seed_two_resources(db, 'https://example.com/first.pdf', 'https://example.com/second.pdf',
                         ('b.md', 'a.md'), ('c.md',))
        first = db.resource('attachments', 'https://example.com/first.pdf')

        original = db._data['resources']
        db._data['resources'] = NoScanDict(original)
        try:
            rows, total = db.files_page(key=first)
            assert total == 2
            assert [row['path'] for row in rows] == ['a.md', 'b.md']
            assert all(row['resource_id'] == first and row['present'] for row in rows)

            sliced, sliced_total = db.files_page(key=first, offset=1, limit=1)
            assert sliced_total == 2
            assert [row['path'] for row in sliced] == ['b.md']

            assert db.files_page(key='attachments:missing') == ([], 0)
            assert db.files_page(key='attachments:missing', offset=2, limit=5) == ([], 0)
        finally:
            db._data['resources'] = original

        all_none, total_none = db.files_page(key=None)
        all_empty, total_empty = db.files_page(key='')
        assert total_none == total_empty == 3
        assert [row['path'] for row in all_none] == ['a.md', 'b.md', 'c.md']
        assert all_empty == all_none


def test_registered_files_and_local_size_avoid_scans_and_stats(tmp_path, monkeypatch):
    from blackboard import providers
    from blackboard.cli_requests import FetchRequest

    with store.Store(tmp_path, create=True) as db:
        key = db.resource('attachments', STORE_URL)
        with db.acquisition(key, 'snapshot') as acq:
            (acq.stage / 'guide.md').write_text('hello world')
            acq.result = {'status': 'downloaded', 'cdn_path': STORE_URL}
        other = db.resource('attachments', 'https://example.com/other.pdf')
        with db.acquisition(other, 'snapshot') as acq:
            (acq.stage / 'other.md').write_text('other')
            acq.result = {'status': 'downloaded'}

        reusable = db.reusable(key)
        assert reusable is not None
        original = db._data['resources']
        db._data['resources'] = NoScanDict(original)
        stat_calls = []
        monkeypatch.setattr(Path, 'is_file', lambda self: stat_calls.append(self) or True)
        try:
            reg = db.registered_files(key)
            assert len(reg) == 1
            assert reg[0]['path'] == 'guide.md'
            assert reg[0]['size'] == len('hello world')
            reg[0]['size'] = -1
            reg.clear()
            assert db.registered_files(key)[0]['size'] == len('hello world')
            assert db.registered_files('attachments:missing') == []

            # The revision check compares the remote length with the registered
            # size, never with a filesystem stat.
            provider = providers.AttachmentsProvider()
            item = providers.WorkItem('attachments', STORE_URL, {}, lambda _stage: {'status': 'downloaded'})

            def check(files, content_length, snapshot):
                fetcher = SimpleNamespace(probe=lambda _url, **_kwargs: {
                    'effective_url': STORE_URL, 'content_length': content_length,
                })
                ctx = providers.FetchContext(
                    root=tmp_path, tree={}, pages=[], site=EXAMPLE_SITE, request=FetchRequest(),
                    snapshot=snapshot,
                    session_factory=lambda: SimpleNamespace(transport=lambda: (None, fetcher)),
                )
                return provider.check_revision(db, ctx, item, {**reusable, 'files': files}, batch_save=True)

            assert check(reusable['files'], len('hello world'), 'snap-1') is not None
            assert check([], len('hello world'), 'snap-2') is not None
            assert check(reusable['files'] + ['extra.md'], len('hello world'), 'snap-3') is not None
            assert check(['wrong.md'], len('hello world'), 'snap-4') is not None
            assert check(reusable['files'], len('hello world') + 1, 'snap-5') is None
            assert stat_calls == []
        finally:
            db._data['resources'] = original


def test_private_providers_defer_fsync_to_publish(tmp_path):
    def download(url, path, *, headers):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'%PDF-1.4\nexample\n%%EOF\n')

    with store.Store(tmp_path, create=True) as db:
        key = db.resource('attachments', STORE_URL)
        with db.acquisition(key, 'snapshot') as acq:
            link = yt.YouTubeLink('https://www.youtube.com/watch?v=abc123', course_root=acq.stage)
            doc = ext.ExternalDoc(STORE_URL, course_root=acq.stage, normalized_bucket='Week_02')
            with patch('os.fsync') as sync:
                yt.save_transcripts(link, {}, languages=['en'], cookies_browser=None)
                acq.result = ext.download_document(doc, fetcher=SimpleNamespace(download=download))
                sync.assert_not_called()
        assert acq.outcome['status'] == 'downloaded'
        assert not store.is_private_stage(acq.stage)


def _sample_panopto_payload() -> dict:
    return {
        'ok': True,
        'delivery': {
            'Delivery': {
                'SessionName': 'Week 1 Lecture',
                'Duration': 120.5,
                'SessionStartTime': '2026-03-01T10:00:00Z',
                'AvailableCaptions': [{'Language': 'en-AU'}],
            }
        },
        'captions': [
            {
                'language': 'en-AU',
                'content': [
                    {'Caption': 'Welcome to class.', 'Time': 0.0, 'CaptionDuration': 2.5},
                    {'Caption': 'Today we cover staging.', 'Time': 2.5, 'CaptionDuration': 3.0},
                ],
            }
        ],
    }


def test_panopto_save_transcripts_defers_fsync_in_private_stage(tmp_path):
    url = f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-stage'
    payload = _sample_panopto_payload()

    with store.Store(tmp_path, create=True) as db:
        key = db.resource('panopto', url)
        with db.acquisition(key, 'snapshot') as acq:
            link = pan.PanoptoLink(url, course_root=acq.stage, link_title='Week 1 Lecture')
            with patch('os.fsync') as sync:
                acq.result = pan.save_transcripts(link, payload, site_config=EXAMPLE_SITE)
                sync.assert_not_called()
        assert acq.outcome is not None
        assert acq.outcome['status'] == 'downloaded'
        assert not store.is_private_stage(acq.stage)

    published_dir = tmp_path / '_blackboard' / 'panopto' / 'Week 1 Lecture rec-stage'
    assert sorted(p.name for p in published_dir.iterdir()) == [
        'captions_en-AU.json',
        'captions_en-AU.srt',
        'delivery.json',
        'source.json',
        'transcript_en-AU.md',
    ]


def test_panopto_save_transcripts_uses_atomic_writes_outside_stage(tmp_path):
    url = f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-direct'
    payload = _sample_panopto_payload()
    fixed_now = '2026-04-01T00:00:00+00:00'

    direct_root = tmp_path / 'direct'
    staged_root = tmp_path / 'staged'
    direct_link = pan.PanoptoLink(url, course_root=direct_root, link_title='Week 1 Lecture')

    with patch.object(pan, 'utc_now_iso', return_value=fixed_now), \
         patch.object(archive_io, 'utc_now_iso', return_value=fixed_now), \
         patch.object(pan, 'atomic_write_json', wraps=pan.atomic_write_json) as atomic_json, \
         patch.object(pan, 'atomic_write_text', wraps=pan.atomic_write_text) as atomic_text:
        direct_result = pan.save_transcripts(direct_link, payload, site_config=EXAMPLE_SITE)
        assert atomic_json.call_count == 3
        assert atomic_text.call_count == 2

    with store.Store(staged_root, create=True) as db:
        key = db.resource('panopto', url)
        with patch.object(pan, 'utc_now_iso', return_value=fixed_now), \
             patch.object(archive_io, 'utc_now_iso', return_value=fixed_now):
            with db.acquisition(key, 'snapshot') as acq:
                staged_link = pan.PanoptoLink(url, course_root=acq.stage, link_title='Week 1 Lecture')
                acq.result = pan.save_transcripts(staged_link, payload, site_config=EXAMPLE_SITE)

    assert direct_result['status'] == 'downloaded'
    direct_dir = direct_root / '_blackboard' / 'panopto' / 'Week 1 Lecture rec-direct'
    staged_dir = staged_root / '_blackboard' / 'panopto' / 'Week 1 Lecture rec-direct'
    direct_files = sorted(p.name for p in direct_dir.iterdir())
    staged_files = sorted(p.name for p in staged_dir.iterdir())
    assert direct_files == staged_files
    for name in direct_files:
        direct_bytes = (direct_dir / name).read_bytes()
        staged_bytes = (staged_dir / name).read_bytes()
        if name == 'source.json':
            direct_obj = json.loads(direct_bytes.decode('utf-8'))
            staged_obj = json.loads(staged_bytes.decode('utf-8'))
            direct_obj['course_root'] = '<ROOT>'
            staged_obj['course_root'] = '<ROOT>'
            assert direct_obj == staged_obj
        else:
            assert direct_bytes == staged_bytes


def test_revision_keys_survive_clean():
    """Store.prepare persists exactly these revision keys; redaction must never strip one."""
    snapshot = "snap-20260101-0123456789abcdef"
    cdn_path = stable_url("https://cdn.blackboardcdn.com/xid-123_1/guide.pdf")
    fingerprint = hashlib.sha256(b"gradebook").hexdigest()
    assert clean({"cdn_path": cdn_path, "checked_snapshot": snapshot}) == {
        "cdn_path": cdn_path, "checked_snapshot": snapshot}
    assert clean({"fingerprint": fingerprint, "checked_snapshot": snapshot}) == {
        "fingerprint": fingerprint, "checked_snapshot": snapshot}
    for key in ("cdn_path", "revision_fingerprint", "checked_snapshot", "fingerprint"):
        assert not is_secret_key(key)


def test_secret_key_cache_preserves_non_string_dict_keys():
    is_secret_key.cache_clear()
    assert clean({1: 'a', 'access_token': 'hidden'}) == {1: 'a'}
    assert is_secret_key('access_token')
    assert is_secret_key.cache_info().hits == 1
    assert is_secret_key.cache_info().maxsize == 4096


def test_write_page_artifacts_cleans_up_staging_dir_on_error(tmp_path):
    state = ArchiveState(tmp_path)
    gen_dir = tmp_path / "_blackboard" / "generations"

    bad_page = Page(
        content_id="x" * 260,
        title="Overlong ID",
        parent_title=None,
        parent_id=None,
        depth=0,
        breadcrumbs=["Overlong ID"],
        url="https://learn.example.edu/ultra/courses/_1_1/outline",
        body_text="body",
    )
    writer = MetadataWriter(state, "_1_1", run_id="gen-overlong", site_config=EXAMPLE_SITE)
    with pytest.raises(ArchiveIntegrityError):
        writer.write_page_artifacts([bad_page], {"safe_to_replace": True})
    assert not gen_dir.exists() or not [p for p in gen_dir.iterdir() if p.name.endswith(".staging")]

    ok_page = Page(
        content_id="_1_1",
        title="Good Page",
        parent_title=None,
        parent_id=None,
        depth=0,
        breadcrumbs=["Good Page"],
        url="https://learn.example.edu/ultra/courses/_1_1/outline",
        body_text="body",
    )
    writer2 = MetadataWriter(state, "_1_1", run_id="gen-oserror", site_config=EXAMPLE_SITE)
    with patch.object(archive_repository.os, "replace", side_effect=OSError("simulated replace failure")):
        with pytest.raises(OSError, match="simulated replace failure"):
            writer2.write_page_artifacts([ok_page], {"safe_to_replace": True})
    assert not [p for p in gen_dir.iterdir() if p.name.endswith(".staging")]


