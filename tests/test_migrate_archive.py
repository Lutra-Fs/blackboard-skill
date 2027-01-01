from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import migrate_archive
from blackboard import course_service as svc
from blackboard.archive_io import ArchiveIntegrityError
from blackboard.resource_store import Store, resource_id
from blackboard.site_config import from_origin
from blackboard.sync_models import Attachment, Page

EXAMPLE_SITE = from_origin("https://learn.example.edu")
URL = f"{EXAMPLE_SITE.origin}/bbcswebdav/file.pdf"
PDF = b"%PDF-1.4\nbody\n%%EOF\n"


def _seed_archive(root: Path) -> str:
    page = Page(
        "_1_1",
        "Week 1",
        "Content",
        None,
        1,
        ["Content", "Week 1"],
        f"{EXAMPLE_SITE.origin}/ultra/courses/_1_1/outline",
        "Body",
        [Attachment("old.pdf", URL)],
        [],
        [],
        [],
    )
    svc.capture(root, "_1_1", None, pages=[page], source_status={"rest": {}}, site_config=EXAMPLE_SITE)
    with Store(root, create=True) as db:
        key = db.resource("attachments", URL)
        attempt = db.start(key, svc.status(root)["snapshot"])
        staged = root / "_blackboard/staging" / attempt / root.name / "old.pdf"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(PDF)
        db.prepare(attempt, [(staged, "old.pdf")])
        db.publish(attempt)
    return key


class MigrateArchiveTests(unittest.TestCase):
    def test_dry_run_does_not_write_and_apply_migrates_legacy_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "course_a"
            root.mkdir()
            key = _seed_archive(root)
            state_path = root / "_blackboard/state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["resources"][key]["ignore"] = {"reason": "Outside scope", "snapshot": "old"}
            state["resources"][key]["defer"] = {"reason": "Former temporary pause"}
            sha = state["resources"][key]["files"][0]["sha256"]
            state["file_cleanup"] = [
                {
                    "old": {"path": "old.pdf", "sha256": sha},
                    "new": {"path": "new.pdf", "sha256": sha},
                    "action": "remove_old",
                    "reason": "Legacy pending cleanup",
                }
            ]
            state_path.write_text(json.dumps(state), encoding="utf-8")
            raw_before = state_path.read_bytes()

            preview = migrate_archive.migrate_archive(root, apply=False)
            self.assertTrue(preview["needs_migration"])
            self.assertFalse(preview["applied"])
            self.assertEqual(
                preview["changes"],
                {"ignore_converted": 1, "defer_converted": 1, "cleanup_new_stripped": 1},
            )
            self.assertEqual(state_path.read_bytes(), raw_before)

            applied = migrate_archive.migrate_archive(root, apply=True)
            self.assertTrue(applied["applied"])
            with Store(root) as db:
                self.assertEqual(db.decision_info(key), {
                    "decision": "exclude",
                    "reason": "Outside scope",
                    "snapshot": "old",
                })
                self.assertEqual(len(db.cleanup_pending()), 1)
                self.assertNotIn("new", db.cleanup_pending()[0])
            migrated_row = json.loads(state_path.read_text(encoding="utf-8"))["resources"][key]
            self.assertEqual(migrated_row["previous_retry_note"], "Former temporary pause")
            self.assertNotIn("ignore", migrated_row)
            self.assertNotIn("defer", migrated_row)

            # Second pass is a clean no-op.
            again = migrate_archive.migrate_archive(root, apply=True)
            self.assertFalse(again["needs_migration"])
            self.assertFalse(again["applied"])

    def test_scan_discovers_multiple_archives_and_flags_legacy_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            courses = Path(tmp) / "Courses"
            a = courses / "Term1" / "CourseA"
            b = courses / "Term2" / "CourseB"
            a.mkdir(parents=True)
            b.mkdir(parents=True)
            key_a = _seed_archive(a)
            _seed_archive(b)

            state_a = json.loads((a / "_blackboard/state.json").read_text(encoding="utf-8"))
            state_a["resources"][key_a]["defer"] = {"reason": "Retry later"}
            (a / "_blackboard/state.json").write_text(json.dumps(state_a), encoding="utf-8")

            tree_b_path = b / "_blackboard/course-tree.json"
            tree_b = json.loads(tree_b_path.read_text(encoding="utf-8"))
            tree_b.pop("generation_id", None)
            tree_b["nodes"][0].pop("links", None)
            tree_b_path.write_text(json.dumps(tree_b), encoding="utf-8")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = migrate_archive.main(["--scan", str(courses), "--apply"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["errors"], [])
            by_name = {Path(row["root"]).name: row for row in payload["archives"]}
            self.assertTrue(by_name["CourseA"]["applied"])
            self.assertFalse(by_name["CourseA"]["needs_pull_pages_only"])
            self.assertFalse(by_name["CourseB"]["needs_migration"])
            self.assertTrue(by_name["CourseB"]["needs_pull_pages_only"])
            self.assertIn("missing_generation_id", by_name["CourseB"]["tree_legacy"])
            self.assertIn("missing_embedded_links", by_name["CourseB"]["tree_legacy"])
            with Store(a) as db:
                self.assertIsNone(db.decision_info(key_a))

    def test_invalid_legacy_ignore_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bad"
            root.mkdir()
            key = _seed_archive(root)
            state_path = root / "_blackboard/state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["resources"][key]["ignore"] = {"snapshot": "old"}  # missing reason
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaises(ArchiveIntegrityError):
                migrate_archive.migrate_archive(root, apply=True)
            self.assertEqual(resource_id("attachments", URL), key)


if __name__ == "__main__":
    unittest.main()
