from __future__ import annotations
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
SCRIPT_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0,str(SCRIPT_DIR))
from blackboard import archive_io, archive_repository, course_service
from blackboard.archive_io import ArchiveIntegrityError
from blackboard.archive_repository import ArchiveState, MetadataWriter

SCRIPTS = SCRIPT_DIR
from blackboard.course_lock import CourseLock
from site_fixture import EXAMPLE_SITE
from blackboard.sync_models import Attachment, Page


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

            loaded = state.load_published_pages()[0]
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

