from __future__ import annotations
import contextlib
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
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


@contextlib.contextmanager
def virtual_clock() -> Iterator[tuple[MagicMock, list[float]]]:
    """Make ``time.sleep`` advance ``time.monotonic`` instantly.

    Yields the sleep mock and the virtual clock, so a test can assert the exact
    intervals and the total time a poll loop spent.
    """
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with (
        patch.object(time, 'sleep', side_effect=sleep) as sleep_mock,
        patch.object(time, 'monotonic', side_effect=lambda: now[0]),
    ):
        yield sleep_mock, now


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


class LegantoResolutionTests(unittest.TestCase):
    """resolve_leganto_list polls the launched page at short intervals; it never sleeps blind."""

    LAUNCH_URL = f'{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_977_1'
    LIST_URL = 'https://example.leganto.exlibrisgroup.com/leganto/nui/lists/75083168910001571'

    def resolve(self, reads, **options) -> tuple:
        """Resolve once against a browser whose page reads come from ``reads``."""
        browser = SimpleNamespace(open=MagicMock(), eval_json=MagicMock(side_effect=list(reads)))
        tool = reading_lists.ReadingListTool(Path.cwd(), COURSE_ID, self.LAUNCH_URL)
        settings = {'wait_seconds': 2, 'retry_count': 2, 'site_config': EXAMPLE_SITE, **options}
        with virtual_clock() as (sleep, clock):
            resolved = reading_lists.resolve_leganto_list(browser, tool, **settings)
        return resolved, browser, sleep, clock

    @staticmethod
    def launch_page() -> dict:
        return {'url': LegantoResolutionTests.LAUNCH_URL, 'title': '', 'citationCount': 0}

    def test_settled_launch_is_read_at_once_without_sleep(self) -> None:
        resolved, browser, sleep, _clock = self.resolve(
            [{'url': self.LIST_URL, 'title': 'Week 1 readings', 'citationCount': 3}])
        self.assertEqual(resolved, (self.LIST_URL, 'Week 1 readings', 3))
        browser.open.assert_called_once_with(self.LAUNCH_URL)
        self.assertEqual(browser.eval_json.call_count, 1)
        sleep.assert_not_called()

    def test_unsettled_launch_is_polled_at_short_intervals(self) -> None:
        resolved, browser, sleep, _clock = self.resolve(
            [self.launch_page(), self.launch_page(), {'url': self.LIST_URL, 'citationCount': 2}])
        # A list page without a title falls back to the tool's own title.
        self.assertEqual(resolved, (self.LIST_URL, 'Reading List', 2))
        self.assertEqual(browser.eval_json.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.25])

    def test_unresolved_launch_spends_the_budget_without_a_trailing_sleep(self) -> None:
        resolved, browser, sleep, clock = self.resolve([self.launch_page()] * 40)
        self.assertIsNone(resolved)
        # One read per 0.25 s inside the 4 s budget (2 s x 2 retries); no sleep follows the last read.
        self.assertEqual(clock[0], 4.0)
        self.assertEqual(browser.eval_json.call_count, 17)
        self.assertEqual(sleep.call_count, 16)

    def test_small_wait_scales_the_budget(self) -> None:
        resolved, browser, sleep, clock = self.resolve(
            [self.launch_page()] * 5, wait_seconds=0.1, retry_count=1)
        self.assertIsNone(resolved)
        self.assertAlmostEqual(clock[0], 0.1)
        self.assertEqual(browser.eval_json.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.1])
