"""Offline tests for pure-HTTP Gradebook, feedback, rubric, and submission archival."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from blackboard import course_service as svc  # noqa: E402
from blackboard import grades as gb  # noqa: E402
from blackboard import providers  # noqa: E402
from blackboard.archive_repository import ArchiveState  # noqa: E402
from blackboard.browser_backend import SessionRequired  # noqa: E402
from blackboard.cli_requests import UsageError  # noqa: E402
from blackboard.cli_requests import FetchRequest  # noqa: E402
from blackboard.cookie_store import CookieStore  # noqa: E402
from blackboard.safe_fetch import FetchError, HttpFetcher, RateLimitedError  # noqa: E402
from blackboard.course_changes import _registered_files, remove_files  # noqa: E402
from blackboard.resource_store import Store  # noqa: E402
from blackboard.site_config import SiteConfig  # noqa: E402
from blackboard.sync_models import Attachment, Page  # noqa: E402

SITE = SiteConfig(
    origin="https://learn.example.edu",
    panopto_origin="https://video.example.edu",
    trusted_hosts=("files.example.edu",),
)


class _ScriptedTransport(httpx.BaseTransport):
    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        path_query = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        hit = self.routes.get(url) or self.routes.get(path_query) or self.routes.get(request.url.path)
        if hit is None:
            return httpx.Response(404, stream=httpx.ByteStream(b'{"status":404,"message":"not found"}'),
                                  headers={"Content-Type": "application/json"}, request=request)
        status, headers, body = hit
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body), request=request)


def _json_route(data: object, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(data).encode("utf-8")


def _make_fetcher(routes: dict[str, tuple[int, dict[str, str], bytes]]) -> tuple[HttpFetcher, _ScriptedTransport]:
    transport = _ScriptedTransport(routes)
    cookies = CookieStore(SimpleNamespace(cookies=lambda domains: []), domains=[SITE.origin])
    cookies.update([{"name": "BbRouter", "value": "ok", "domain": "learn.example.edu", "path": "/", "secure": True}])
    fetcher = HttpFetcher(cookie_store=cookies, auth_origin=SITE.origin, site_config=SITE, transport=transport)
    return fetcher, transport


def _seed_archive(root: Path, *, course_id: str = "_101_1", pages: list[Page] | None = None) -> ArchiveState:
    if pages is None:
        pages = [
            Page(
                content_id="_201_1",
                title="Assessment 1",
                parent_id=None,
                parent_title=None,
                depth=0,
                breadcrumbs=["Assessments", "Assessment 1"],
                url="https://learn.example.edu/ultra/courses/_101_1/outline/document/_201_1",
                body_text="Submit here",
                attachments=[Attachment("Turnitin Launch", "https://api.turnitin.com/api/lti/1p3/launch")],
            ),
        ]
    svc.capture(root, course_id, None, pages=pages, source_status={"rest": {}}, site_config=SITE)
    return ArchiveState(root)


def _sample_routes(*, score: float = 24.0, version: int = 2, published_a2: bool = False) -> dict[str, tuple[int, dict[str, str], bytes]]:
    file_bytes = b"%PDF-1.4\n% sample student submission\n%%EOF\n"
    return {
        "/learn/api/public/v1/users/me": _json_route({"id": "_900_1"}),
        "/learn/api/v1/courses/_101_1/gradebook/columns?limit=100": _json_route({
            "results": [
                {
                    "id": "_10_1",
                    "columnName": "Overall Grade",
                    "calculationType": "WEIGHTED",
                    "possible": 100.0,
                    "position": 0,
                    "gradesReleased": True,
                },
                {
                    "id": "_11_1",
                    "columnName": "Assessment 1: Position Paper",
                    "contentId": "_202_1",
                    "possible": 30.0,
                    "dueDate": "2026-08-15T13:59:00.000Z",
                    "position": 1,
                    "gradesReleased": True,
                    "scoreProviderHandle": "resource/x-bb-assessment",
                },
                {
                    "id": "_12_1",
                    "columnName": "Assessment 2: Turnitin Essay",
                    "contentId": "_201_1",
                    "possible": 40.0,
                    "dueDate": "2026-09-10T13:59:00.000Z",
                    "position": 2,
                    "gradesReleased": True,
                    "scoreProviderHandle": "resource/x-bb-blti-link",
                    "ltiDomainId": "_145_1",
                },
                {
                    "id": "_13_1",
                    "columnName": "Assessment 3: Reflection",
                    "contentId": "_203_1",
                    "possible": 30.0,
                    "dueDate": "2026-10-01T13:59:00.000Z",
                    "position": 3,
                    "gradesReleased": True,
                    "scoreProviderHandle": "resource/x-bb-assessment",
                },
            ]
        }),
        "/learn/api/v1/courses/_101_1/gradebook/grades?userId=_900_1&limit=100": _json_route({
            "results": [
                {
                    "columnId": "_10_1",
                    "isCalculatedColumnGrade": True,
                    "displayGrade": {"score": 80.0, "grade": "D"},
                    "version": version,
                },
                {
                    "columnId": "_11_1",
                    "status": "GRADED",
                    "displayGrade": {"score": score},
                    "firstAttemptId": "_301_1",
                    "lastAttemptId": "_301_1",
                    "version": version,
                },
                {
                    "columnId": "_12_1",
                    "status": "GRADED",
                    "displayGrade": {"score": 32.0},
                    "firstAttemptId": "_302_1",
                    "lastAttemptId": "_302_1",
                    "version": 1,
                },
                {
                    "columnId": "_13_1",
                    "status": "NEEDS_GRADING",
                    "displayGrade": {"requiresSchemaKnowledgeToDisplay": False},
                    "firstAttemptId": "_303_1",
                    "lastAttemptId": "_303_1",
                    "version": 1,
                },
            ]
        }),
        "/learn/api/v1/courses/_101_1/gradebook/columns/_11_1?expand=gradebookCategory,associatedRubrics,externalGrade": _json_route({
            "id": "_11_1",
            "gradebookCategory": {"title": "Assignment"},
            "rubricAssociations": [{
                "id": "_601_1",
                "rubricId": "_701_1",
                "rubricDefinition": {
                    "title": "Essay Rubric",
                    "rubricType": "NONNUMERIC",
                    "columnHeaders": [
                        {"id": "_c1_1", "header": "HD", "position": 0},
                        {"id": "_c2_1", "header": "D", "position": 1},
                    ],
                    "rows": [
                        {
                            "id": "_r1_1",
                            "header": "Argument quality",
                            "position": 0,
                            "cells": [
                                {"id": "_cell1_1", "rubricColumnId": "_c1_1", "description": "Insightful thesis.", "points": 15.0},
                                {"id": "_cell2_1", "rubricColumnId": "_c2_1", "description": "Clear thesis.", "points": 12.0},
                            ],
                        },
                    ],
                },
            }],
        }),
        "/learn/api/v1/courses/_101_1/gradebook/attempts/_301_1": _json_route({
            "id": "_301_1",
            "status": "COMPLETED",
            "attemptDate": "2026-08-14T10:00:00Z",
            "attemptLastGradedDate": "2026-08-20T09:00:00Z",
            "displayGrade": {"score": score},
            "feedbackToUser": {"displayText": "<p>Strong analysis and well-structured argument.</p>"},
            "studentSubmission": {"rawText": "Submitted via PDF."},
            # Blackboard frequently sets published=False even when graded cells are visible.
            "rubricEvaluation": {
                "id": "_ev1_1",
                "rubricAssociationId": "_601_1",
                "completed": True,
                "published": False,
                "maxScore": 30.0,
                "cells": [
                    {"id": "_ec1_1", "rubricRowId": "_r1_1", "rubricCellId": "_cell2_1", "feedback": "Well supported."},
                ],
            },
            "studentSubmissionFiles": [
                {
                    "id": "_f1_1",
                    "name": "position_paper.pdf",
                    "fileType": "STUDENT",
                    "file": {
                        "fileName": "position_paper.pdf",
                        "mimeType": "application/pdf",
                        "permanentUrl": "https://learn.example.edu/bbcswebdav/xid-555_1",
                    },
                },
            ],
        }),
        "/learn/api/v1/courses/_101_1/gradebook/attempts/_302_1": _json_route({
            "id": "_302_1",
            "status": "COMPLETED",
            "attemptLastGradedDateViaLtiAgs": "2026-09-18T12:00:00Z",
            "displayGrade": {"score": 32.0},
            "feedbackToUser": {"rawText": ""},
        }),
        "/learn/api/v1/courses/_101_1/gradebook/attempts/_303_1": _json_route({
            "id": "_303_1",
            "status": "NEEDS_GRADING",
            "attemptDate": "2026-09-30T11:00:00Z",
            "displayGrade": {"requiresSchemaKnowledgeToDisplay": False},
            "feedbackToUser": {"rawText": ""},
            "rubricEvaluation": {
                "id": "_ev3_1",
                "rubricAssociationId": "_603_1",
                "completed": True,
                "published": published_a2,
                "maxScore": 30.0,
            },
            "studentSubmissionFiles": [
                {
                    "id": "_f3_1",
                    "name": "untrusted.pdf",
                    "fileType": "STUDENT",
                    "file": {"permanentUrl": "https://evil.invalid/steal.pdf"},
                },
            ],
        }),
        "https://learn.example.edu/bbcswebdav/xid-555_1": (
            200,
            {"Content-Type": "application/pdf"},
            file_bytes,
        ),
    }


class GradebookUnitTests(unittest.TestCase):
    def test_fetch_and_save_resolves_rubric_unpublished_state_sources_and_submission_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            pages = [
                Page(
                    content_id="_201_1",
                    title="Turnitin Essay",
                    parent_id=None,
                    parent_title=None,
                    depth=0,
                    breadcrumbs=["Assessments"],
                    url="https://learn.example.edu/ultra/courses/_101_1/outline/document/_201_1",
                    body_text="",
                    attachments=[Attachment("Turnitin", "https://api.turnitin.com/api/lti/1p3/launch")],
                ),
            ]
            fetcher, _ = _make_fetcher(_sample_routes())
            try:
                with patch("blackboard.safe_fetch.is_resolved_public_https_url", return_value=True):
                    payload = gb.fetch_gradebook(fetcher, "_101_1", site_config=SITE, pages=pages)
                    outcome = gb.save_gradebook(stage, payload, fetcher, site_config=SITE)
            finally:
                fetcher.close()

            self.assertEqual(outcome["status"], "downloaded")
            self.assertEqual(outcome["item_count"], 4)
            self.assertEqual(outcome["graded_count"], 3)
            self.assertEqual(outcome["submission_file_count"], 1)

            saved = json.loads((stage / "_blackboard" / "grades.json").read_text(encoding="utf-8"))
            by_col = {item["column_id"]: item for item in saved["items"]}
            self.assertEqual(by_col["_10_1"]["source"], "calculated")
            self.assertEqual(by_col["_11_1"]["source"], "blackboard")
            self.assertEqual(by_col["_12_1"]["source"], "turnitin")

            # Graded rubric resolves criterion title, column header, points, and marker comment
            rubric1 = by_col["_11_1"]["attempts"][0]["rubric"]
            self.assertEqual(rubric1["status"], "graded")
            self.assertEqual(rubric1["title"], "Essay Rubric")
            self.assertEqual(rubric1["criteria"][0]["criterion"], "Argument quality")
            self.assertEqual(rubric1["criteria"][0]["level"], "D")
            self.assertEqual(rubric1["criteria"][0]["points"], 12.0)
            self.assertEqual(rubric1["criteria"][0]["feedback"], "Well supported.")

            # Unpublished marked rubric does not fabricate scores or criteria
            rubric3 = by_col["_13_1"]["attempts"][0]["rubric"]
            self.assertEqual(rubric3["status"], "marked_unpublished")
            self.assertNotIn("criteria", rubric3)

            # Trusted submission file downloaded; untrusted host rejected cleanly
            sub_file = by_col["_11_1"]["attempts"][0]["submission_files"][0]
            self.assertEqual(sub_file["local_name"], "position_paper.pdf")
            self.assertTrue((stage / sub_file["local_path"]).is_file())
            untrusted = by_col["_13_1"]["attempts"][0]["submission_files"][0]
            self.assertIn("untrusted", untrusted["download_error"])

            # Markdown summaries exist and contain resolved content
            readme = (stage / "assessments" / "grades.md").read_text(encoding="utf-8")
            self.assertIn("Assessment 1: Position Paper", readme)
            self.assertIn("24 / 30", readme)
            # Unified layout: JSON metadata lives under _blackboard/, feedback beside its assessment.
            self.assertEqual(by_col["_11_1"]["feedback_path"], "assessments/assessment-1/feedback/feedback.md")
            self.assertEqual(by_col["_12_1"]["feedback_path"], "assessments/assessment-2/feedback/feedback.md")
            self.assertEqual(by_col["_13_1"]["feedback_path"], "assessments/assessment-3/feedback/feedback.md")
            self.assertIn("assessment-1/feedback/feedback.md", readme)
            # Calculated summary column without attempts gets no folder.
            self.assertNotIn("feedback_path", by_col["_10_1"])
            self.assertFalse((stage / "assessments" / "feedback").exists())
            fb1 = (stage / by_col["_11_1"]["feedback_path"]).read_text(encoding="utf-8")
            self.assertIn("Strong analysis and well-structured argument.", fb1)
            self.assertIn("Argument quality", fb1)
            self.assertIn("Well supported.", fb1)
            fb3 = (stage / by_col["_13_1"]["feedback_path"]).read_text(encoding="utf-8")
            self.assertIn("not yet published", fb3)


def _column(column_id: str, name: str, *, content_id: str | None = None, with_attempt: bool = True) -> dict:
    return {
        "column_id": column_id,
        "content_id": content_id,
        "name": name,
        "source": "blackboard",
        "status": "GRADED" if with_attempt else None,
        "display_grade": {"score": 10.0} if with_attempt else {},
        "points_possible": 20.0,
        "due_at": "2026-08-15T13:59:00.000Z",
        "attempts": [{"attempt_id": f"{column_id}_a1", "submission_files": []}] if with_attempt else [],
    }


def _save_payload(stage: Path, columns: list[dict], *, pages: list[Page] | None = None) -> dict:
    payload = {"course_id": "_101_1", "revision_fingerprint": "fp-test", "items": columns}
    fetcher = SimpleNamespace(download=lambda *a, **kw: None)
    gb.save_gradebook(stage, payload, fetcher, site_config=SITE, pages=pages)
    return payload


class GradebookLayoutTests(unittest.TestCase):
    def test_same_name_submission_files_in_one_attempt_never_overwrite_each_other(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            downloaded: dict[str, bytes] = {}

            def _download(url: str, dest: Path, **_kwargs: object) -> None:
                content = b"%PDF-1.4\n% " + url.encode("utf-8") + b"\n%%EOF\n"
                downloaded[url] = content
                dest.write_bytes(content)

            column = _column("_51_1", "Assessment 1: Report")
            column["attempts"][0]["submission_files"] = [
                {"name": "report.pdf", "url": "https://files.example.edu/report.pdf"},
                {"name": "report.pdf", "url": "https://files.example.edu/report-v2.pdf"},
                {"name": "report.pdf", "url": "https://files.example.edu/report-v3.pdf"},
            ]
            payload = {"course_id": "_101_1", "revision_fingerprint": "fp-test", "items": [column]}
            gb.save_gradebook(stage, payload, SimpleNamespace(download=_download), site_config=SITE)

            files = payload["items"][0]["attempts"][0]["submission_files"]
            self.assertEqual([f["local_name"] for f in files], ["report.pdf", "report_2.pdf", "report_3.pdf"])
            for entry in files:
                self.assertEqual((stage / entry["local_path"]).read_bytes(), downloaded[entry["url"]])

    def test_assignment_and_assessment_task_titles_map_to_numbered_assessment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            payload = _save_payload(stage, [
                _column("_21_1", "Assignment 1: Workbook"),
                _column("_22_1", "Assessment Task 2: Presentation"),
            ])
            paths = {item["column_id"]: item["feedback_path"] for item in payload["items"]}
            self.assertEqual(paths["_21_1"], "assessments/assessment-1/feedback/feedback.md")
            self.assertEqual(paths["_22_1"], "assessments/assessment-2/feedback/feedback.md")
            for rel in paths.values():
                self.assertTrue((stage / rel).is_file(), rel)

    def test_columns_sharing_an_assessment_number_get_slug_subdirectories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            payload = _save_payload(stage, [
                _column("_31_1", "Assessment 1a: Proposal"),
                _column("_32_1", "Assessment 1b: Report"),
            ])
            paths = {item["column_id"]: item["feedback_path"] for item in payload["items"]}
            self.assertEqual(
                paths["_31_1"],
                "assessments/assessment-1/feedback/assessment-1a-proposal/feedback.md",
            )
            self.assertEqual(
                paths["_32_1"],
                "assessments/assessment-1/feedback/assessment-1b-report/feedback.md",
            )
            self.assertTrue((stage / "assessments/assessment-1/feedback/assessment-1a-proposal").is_dir())
            self.assertTrue((stage / "assessments/assessment-1/feedback/assessment-1b-report").is_dir())
            # No bare feedback.md collides at the shared assessment level.
            self.assertFalse((stage / "assessments/assessment-1/feedback/feedback.md").exists())

    def test_unnumbered_column_with_attempt_writes_under_assessments_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            payload = _save_payload(stage, [
                _column("_41_1", "Participation Log", with_attempt=True),
                _column("_42_1", "Overall Grade", with_attempt=False),
            ])
            paths = {item["column_id"]: item.get("feedback_path") for item in payload["items"]}
            self.assertEqual(paths["_41_1"], "assessments/feedback/participation-log/feedback.md")
            self.assertIsNone(paths["_42_1"])
            self.assertTrue((stage / "assessments/feedback/participation-log/feedback.md").is_file())
            self.assertFalse((stage / "assessments/feedback/overall-grade").exists())
            self.assertEqual(
                sorted(p.name for p in (stage / "assessments/feedback").iterdir()),
                ["participation-log"],
            )


class GradesProviderIntegrationTests(unittest.TestCase):
    def test_opt_in_excluded_from_default_pull_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_archive(root)
            st = svc.status(root, site_config=SITE)
            self.assertEqual(st["coverage"]["expected_resources"], 0)
            self.assertTrue(st["ready"])
            # Default fetch does not plan or touch grades
            res = svc.fetch(root, FetchRequest(dry_run=True), session=None, site_config=SITE)
            self.assertEqual(res["results"], [])

    def test_pull_kind_grades_registers_files_reuses_and_refetches_on_grade_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_archive(root)

            def _run_fetch(routes: dict[str, tuple[int, dict[str, str], bytes]]) -> tuple[dict, _ScriptedTransport]:
                fetcher, transport = _make_fetcher(routes)
                session = SimpleNamespace(transport=lambda: (SimpleNamespace(), fetcher), close=lambda: None)
                try:
                    with patch("blackboard.safe_fetch.is_resolved_public_https_url", return_value=True):
                        result = svc.fetch(root, FetchRequest(kinds=("grades",)), session=session, site_config=SITE)
                finally:
                    fetcher.close()
                return result, transport

            # 1. Initial opt-in fetch
            first, _ = _run_fetch(_sample_routes(score=24.0, version=2))
            self.assertEqual(first["outcome"], "complete")
            self.assertEqual(first["results"][0]["status"], "downloaded")
            self.assertTrue((root / "_blackboard" / "grades.json").is_file())
            self.assertTrue((root / "assessments" / "grades.md").is_file())
            self.assertTrue(first["coverage"]["complete"])
            self.assertEqual(first["coverage"]["expected_resources"], 1)

            # Offline validate & files track registered gradebook artifacts
            val = svc.validate(root, site_config=SITE)
            self.assertTrue(val["ok"])
            self.assertTrue(val["coverage"]["complete"])

            # 2. Second pull with unchanged remote gradebook reuses without downloading files
            second, second_transport = _run_fetch(_sample_routes(score=24.0, version=2))
            self.assertEqual(second["outcome"], "complete")
            self.assertEqual(second["results"][0]["status"], "skipped")
            self.assertFalse(any("xid-555_1" in call for call in second_transport.calls))

            # 3. Remote grade changes -> check_revision detects new fingerprint and re-fetches
            third, _ = _run_fetch(_sample_routes(score=27.0, version=3))
            self.assertEqual(third["outcome"], "complete")
            self.assertEqual(third["results"][0]["status"], "downloaded")
            # Unchanged submission PDF is deduplicated; updated grades.json preserves old copy
            pdf_matches = list((root / "assessments").rglob("*position_paper*.pdf"))
            self.assertEqual(len(pdf_matches), 1)
            json_matches = list((root / "_blackboard").glob("grades*.json"))
            self.assertEqual(len(json_matches), 2)

            # 4. Transient error during revision check preserves local archive
            err_fetcher = SimpleNamespace(
                fetch_json=lambda *a, **kw: (_ for _ in ()).throw(FetchError("temporary 503", http_status=503)),
            )
            err_session = SimpleNamespace(transport=lambda: (SimpleNamespace(), err_fetcher), close=lambda: None)
            fourth = svc.fetch(root, FetchRequest(kinds=("grades",)), session=err_session, site_config=SITE)
            self.assertTrue(fourth["results"][0].get("revision_check_skipped"))

            # 5. Auth expiry during revision check surfaces needs_action
            auth_fetcher = SimpleNamespace(
                fetch_json=lambda *a, **kw: (_ for _ in ()).throw(SessionRequired("Sign in required")),
            )
            auth_session = SimpleNamespace(transport=lambda: (SimpleNamespace(), auth_fetcher), close=lambda: None)
            fifth = svc.fetch(root, FetchRequest(kinds=("grades",)), session=auth_session, site_config=SITE)
            self.assertEqual(fifth["results"][0]["status"], "failed")
            self.assertTrue(fifth["results"][0]["needs_action"])

    def test_registry_and_cli_kinds_stay_aligned(self) -> None:
        self.assertIn("grades", providers.REGISTRY)
        self.assertIn("grades", providers.OPT_IN_KINDS)
        self.assertNotIn("grades", providers.DEFAULT_KINDS)

    def test_rm_of_last_grades_file_requires_exclude_superseded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_archive(root)
            fetcher, _ = _make_fetcher(_sample_routes())
            session = SimpleNamespace(transport=lambda: (SimpleNamespace(), fetcher), close=lambda: None)
            try:
                with patch("blackboard.safe_fetch.is_resolved_public_https_url", return_value=True):
                    svc.fetch(root, FetchRequest(kinds=("grades",)), session=session, site_config=SITE)
            finally:
                fetcher.close()
            grades_json = "_blackboard/grades.json"
            self.assertTrue((root / grades_json).is_file())
            with Store(root) as db:
                grades_files = sorted(
                    rel for rel, rows in _registered_files(db).items()
                    if any(row["kind"] == "grades" for row in rows)
                )
            self.assertIn(grades_json, grades_files)
            self.assertGreater(len(grades_files), 1)
            with self.assertRaises(UsageError) as error:
                remove_files(root, grades_files, "reviewed")
            self.assertIn("--exclude-superseded", str(error.exception))
            self.assertIn("grades:", str(error.exception))
            self.assertTrue((root / grades_json).is_file())
            result = remove_files(root, grades_files, "reviewed", exclude_superseded=True)
            self.assertTrue(any(row["resource_id"].startswith("grades:") for row in result["excluded_resources"]))
            self.assertFalse((root / grades_json).exists())
            self.assertTrue(svc.validate(root, site_config=SITE)["ok"])


class GradebookRateLimitTests(unittest.TestCase):
    """A 429 is never swallowed by the per-column/per-attempt fallbacks."""

    @staticmethod
    def _fetcher(rate_limited_fragment: str) -> SimpleNamespace:
        def _fetch_json(url: str, **_kwargs: object) -> object:
            if rate_limited_fragment in url:
                raise RateLimitedError("HTTP 429 Too Many Requests", origin=SITE.origin)
            if "gradebook/columns?" in url:
                return {"results": [{"id": "_11_1", "columnName": "Assessment 1", "position": 0}]}
            if "gradebook/grades?" in url:
                return {"results": [{"columnId": "_11_1", "firstAttemptId": "_7_1", "lastAttemptId": "_8_1"}]}
            return {"id": "_900_1"}

        return SimpleNamespace(fetch_json=_fetch_json)

    def test_rate_limit_in_column_detail_and_attempt_fetch_propagates(self) -> None:
        for fragment in ("?expand=", "/gradebook/attempts/_7_1"):
            with self.subTest(fragment=fragment):
                with self.assertRaises(RateLimitedError):
                    gb.fetch_gradebook(self._fetcher(fragment), "_101_1", site_config=SITE)

    def test_rate_limit_in_multi_attempt_lookup_propagates(self) -> None:
        with self.assertRaises(RateLimitedError):
            gb._collect_attempt_ids(
                self._fetcher("/attempts?"), "_101_1", "_11_1", "_900_1",
                {"firstAttemptId": "_7_1", "lastAttemptId": "_8_1"}, site_config=SITE,
            )


class GradebookOptionalDetailTests(unittest.TestCase):
    """Only HTTP 403/404 make per-attempt detail optional; a server error must fail the run."""

    @staticmethod
    def _fetcher(failing_fragment: str, status: int | None) -> SimpleNamespace:
        def _fetch_json(url: str, **_kwargs: object) -> object:
            if failing_fragment in url:
                raise FetchError(f"HTTP {status}", http_status=status)
            if "gradebook/columns?" in url:
                return {"results": [{"id": "_11_1", "columnName": "Assessment 1", "position": 0}]}
            if "gradebook/grades?" in url:
                return {"results": [{"columnId": "_11_1", "firstAttemptId": "_7_1", "lastAttemptId": "_8_1",
                                     "status": "GRADED"}]}
            return {"id": "_900_1"}

        return SimpleNamespace(fetch_json=_fetch_json)

    def test_server_error_on_attempt_fetch_fails_the_run(self) -> None:
        for status in (500, 502, 503, None):
            with self.subTest(status=status):
                with self.assertRaises(FetchError) as caught:
                    gb.fetch_gradebook(self._fetcher("/gradebook/attempts/_7_1", status), "_101_1", site_config=SITE)
                self.assertEqual(caught.exception.http_status, status)

    def test_server_error_on_column_detail_fails_the_run(self) -> None:
        with self.assertRaises(FetchError):
            gb.fetch_gradebook(self._fetcher("?expand=", 500), "_101_1", site_config=SITE)

    def test_server_error_on_multi_attempt_lookup_fails_the_run(self) -> None:
        with self.assertRaises(FetchError):
            gb._collect_attempt_ids(
                self._fetcher("/attempts?", 500), "_101_1", "_11_1", "_900_1",
                {"firstAttemptId": "_7_1", "lastAttemptId": "_8_1"}, site_config=SITE,
            )

    def test_forbidden_or_missing_attempt_detail_stays_optional(self) -> None:
        for status in (403, 404):
            with self.subTest(status=status):
                fetcher = self._fetcher("/gradebook/attempts/", status)
                payload = gb.fetch_gradebook(fetcher, "_101_1", site_config=SITE)
                self.assertEqual([a["attempt_id"] for a in payload["items"][0]["attempts"]], [])


if __name__ == "__main__":
    unittest.main()
