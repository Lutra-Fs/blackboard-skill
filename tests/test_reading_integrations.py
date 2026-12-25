from __future__ import annotations
import sys
import tempfile
import unittest
from pathlib import Path
SCRIPT_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0,str(SCRIPT_DIR))
from blackboard.sync_models import Page
from blackboard.crawl_policy import evaluate_crawl_completeness
from site_fixture import EXAMPLE_SITE
from blackboard.archive_repository import ArchiveState, MetadataWriter
from blackboard import reading_lists
from blackboard import panopto_transcripts

COURSE_ID = '_9007_1'
BASE = f'https://learn.example.edu/ultra/courses/{COURSE_ID}'


class BooksAndToolsStageTests(unittest.TestCase):
    def test_ris_validation_requires_balanced_complete_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            valid = Path(temp_dir) / "valid.ris"
            valid.write_text("TY  - BOOK\nTI  - One\nER  -\nTY  - JOUR\nTI  - Two\nER  -\n", encoding="utf-8")
            invalid = Path(temp_dir) / "invalid.ris"
            invalid.write_text("TY  - BOOK\nTI  - Truncated\n", encoding="utf-8")
            self.assertEqual(reading_lists.ris_entry_count(valid), 2)
            self.assertEqual(reading_lists.ris_entry_count(invalid), 0)

    def test_archived_panopto_lti_launch_is_preferred(self) -> None:
        page = Page('ultra-lti-_1173_1', 'Panopto', None, None, 0, ['Panopto'], '', '',
                    external_links=[{
                        "text": "Panopto",
                        "href": "https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1",
                        "kind": "lti_launch",
                        "handle": "panopto",
                        "placement_id": "_1173_1",
                    }])
        tools = panopto_transcripts.archived_panopto_tools([page], site_config=EXAMPLE_SITE)
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["source"], "ultra-books-and-tools-archive")

    def test_prepared_tree_tools_are_visible_before_course_tree_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            leganto_url = (
                "https://learn.example.edu/webapps/blackboard/execute/blti/"
                "launchPlacement?blti_placement_id=_977_1"
            )
            panopto_url = (
                "https://learn.example.edu/webapps/blackboard/execute/blti/"
                "launchPlacement?blti_placement_id=_1173_1"
            )
            page = Page('tools', 'Books & Tools', None, None, 0, ['Books & Tools'], '', '',
                        external_links=[
                            {"text": "Reading List", "href": leganto_url,
                             "kind": "lti_launch", "handle": "leganto_reading_list"},
                            {"text": "Panopto", "href": panopto_url,
                             "kind": "lti_launch", "handle": "panopto"},
                        ])
            state = ArchiveState(root)
            writer = MetadataWriter(state, COURSE_ID, site_config=EXAMPLE_SITE)
            writer.write_page_artifacts([page], {'safe_to_replace': True}, defer_publish=True)
            prepared_tree = writer.last_tree_payload
            pages = state.load_tree_pages(prepared_tree)

            reading_tools = reading_lists.iter_archived_reading_list_tools(
                root, tree=prepared_tree, pages=pages, site_config=EXAMPLE_SITE,
            )
            panopto_tools = panopto_transcripts.archived_panopto_tools(
                pages,
                site_config=EXAMPLE_SITE,
            )

            self.assertFalse((root / "_blackboard/course-tree.json").exists())
            self.assertEqual([tool.launch_url for tool in reading_tools], [leganto_url])
            self.assertEqual([tool["href"] for tool in panopto_tools], [panopto_url])

    def test_empty_books_and_tools_route_is_not_reported_complete(self) -> None:
        page = Page(
            content_id="ultra-books-and-tools",
            title="Books & Tools",
            parent_title=None,
            parent_id=None,
            depth=0,
            breadcrumbs=["Books & Tools"],
            url=f"{BASE}/outline/booksAndTools",
            body_text="",
        )
        source_status = {
            "rest": {
                "attempted": True,
                "pages": 1,
                "api_calls": 1,
                "errors": [],
            },
        }
        result = evaluate_crawl_completeness([page], source_status, None)
        # A route-shell-only crawl (no substantive pages) must block publication.
        self.assertEqual(result["status"], "blocked")
        self.assertIn("route-shell-only", result["reasons"])

    def test_export_leganto_excel_and_reading_list_propagate_verified_evidence(self) -> None:
        import io
        import zipfile
        from unittest.mock import patch
        from blackboard import resource_store
        from blackboard.content_rules import sha256_file as real_sha256_file

        xlsx_buf = io.BytesIO()
        with zipfile.ZipFile(xlsx_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("xl/workbook.xml", "<workbook/>")
        xlsx_bytes = xlsx_buf.getvalue()
        ris_text = "TY  - BOOK\nTI  - One\nER  -\n"

        class FakeFetcher:
            def download(self, url, destination, *, url_policy=None, headers=None):
                Path(destination).parent.mkdir(parents=True, exist_ok=True)
                if "/excel/" in url:
                    Path(destination).write_bytes(xlsx_bytes)
                else:
                    Path(destination).write_text(ris_text, encoding="utf-8")

        class FakeBrowser:
            pass

        list_url = "https://example.leganto.exlibrisgroup.com/leganto/nui/lists/75083168910001571"

        # 1. Direct export_leganto_excel() returns VERIFIED_EVIDENCE_KEY keyed by resolved path.
        with tempfile.TemporaryDirectory() as temp_dir:
            out_path = Path(temp_dir) / "course-reading-list.xlsx"
            res = reading_lists.export_leganto_excel(FakeFetcher(), list_url, out_path, site_config=EXAMPLE_SITE)
            self.assertEqual(res["status"], "downloaded")
            verified = res.get(resource_store.VERIFIED_EVIDENCE_KEY)
            self.assertIsInstance(verified, dict)
            assert isinstance(verified, dict)
            self.assertEqual(set(verified.keys()), {out_path.resolve()})
            stat_key, evidence = verified[out_path.resolve()]
            self.assertEqual(stat_key, resource_store.file_stat_key(out_path))
            self.assertEqual(evidence["sha256"], real_sha256_file(out_path))

        # 2. export_reading_list() promotes VERIFIED_EVIDENCE_KEY out of nested excel dict
        #    and Store.acquisition() reuses it without leaking Path keys or re-hashing the xlsx.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "COMP1001_Course"
            root.mkdir(parents=True)
            xlsx_sha_calls: list[Path] = []

            def counted_sha256(path):
                p = Path(path)
                if p.name.lower().endswith((".xlsx", ".xlsx.part")):
                    xlsx_sha_calls.append(p)
                return real_sha256_file(p)

            resolved = (list_url, "Reading List", 1)
            with (
                patch.object(reading_lists, "resolve_leganto_list", return_value=resolved),
                patch.object(resource_store, "sha256_file", side_effect=counted_sha256),
            ):
                with resource_store.Store(root, create=True) as db:
                    key = db.asset("reading-list", list_url)
                    with db.acquisition(key, "snapshot") as acq:
                        tool = reading_lists.ReadingListTool(
                            course_root=acq.stage,
                            course_id=COURSE_ID,
                            launch_url="https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement",
                        )
                        result = reading_lists.export_reading_list(
                            FakeBrowser(), FakeFetcher(), tool,
                            wait_seconds=0.01, retry_count=1,
                            formats=("ris", "xlsx"),
                            site_config=EXAMPLE_SITE,
                        )
                        self.assertIn(resource_store.VERIFIED_EVIDENCE_KEY, result)
                        self.assertNotIn(resource_store.VERIFIED_EVIDENCE_KEY, result["excel"])
                        acq.result = result
                    self.assertEqual(acq.outcome["status"], "downloaded")

            self.assertEqual(len(xlsx_sha_calls), 1, f"Expected 1 xlsx sha256_file call, got {xlsx_sha_calls}")
            state_text = (root / "_blackboard/state.json").read_text(encoding="utf-8")
            self.assertNotIn(resource_store.VERIFIED_EVIDENCE_KEY, state_text)
