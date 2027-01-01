from __future__ import annotations

import http.server
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import bbml
from blackboard import rest_crawler
from blackboard.browser_backend import SessionRequired
from blackboard.cookie_store import CookieStore
from blackboard.crawl_policy import evaluate_crawl_completeness
from blackboard.rest_crawler import RestCrawler, RestError
from blackboard.safe_fetch import FetchError, HttpFetcher
from blackboard.site_config import SiteConfig
from http_fixture import local_http_server, start_local_http_server
from site_fixture import EXAMPLE_SITE


# ---------------------------------------------------------------------------
# BBML parsing
# ---------------------------------------------------------------------------


class BbmlParseTests(unittest.TestCase):
    def test_malformed_hrefs_are_skipped_not_recorded_or_raised(self) -> None:
        body = (
            '<p>Before <a href="http://[::1/out.pdf">broken ipv6</a> '
            '<a href="https://learn.example.edu:bad/xid-1_1">bad port</a> '
            '<a href="https://evil.example/[::1">bracket in path</a> '
            '<a href="https://learn.example.edu/bbcswebdav/xid-2_1/lg.pdf">ok</a> after</p>'
        )
        parsed = bbml.parse_body(body, site_config=EXAMPLE_SITE)
        self.assertEqual([a.href for a in parsed.attachments], ["https://learn.example.edu/bbcswebdav/xid-2_1/lg.pdf"])
        # A bracket in the path (not the netloc) is a syntactically valid URL and still an external link.
        self.assertEqual(parsed.external_links, [{"text": "", "href": "https://evil.example/[::1"}])
        self.assertIn("Before", parsed.text)
        self.assertIn("after", parsed.text)


    def test_classify_content_handler_mappings(self) -> None:
        cases = {
            "resource/x-bb-lesson": "module",
            "resource/x-bb-document": "document",
            "resource/x-bb-file": "document",
            "resource/x-bb-folder": "module",
            "resource/x-bb-blti-link": "lti_tool",
            "resource/x-bb-bltiplacement-Zoom": "lti_tool",
            "resource/x-bb-externallink": "external",
            "resource/x-bb-assignment": "assessment",
            "resource/x-bb-discussionboard": "discussion_forum",
            "resource/x-bb-forum": "discussion_forum",
            None: "page",
            "": "page",
            "resource/x-bb-unknown": "page",
        }
        for handler, expected in cases.items():
            with self.subTest(handler=handler):
                self.assertEqual(bbml.classify_content_handler(handler), expected)


# ---------------------------------------------------------------------------
# RestCrawler — unit tests with a scripted fetcher
# ---------------------------------------------------------------------------


class _FakeFetcher:
    """Scripted fetcher that answers ``fetch_json(url)`` from a path-keyed map.

    The announcements, calendars, and books-and-tools endpoints default to empty
    results so tests focused on the content tree do not have to mock them.
    """

    _BASE = "https://learn.example.edu"
    _EMPTY_DEFAULTS: ClassVar[dict] = {
        "announcements": {"results": []},
        "calendars": {"results": []},
        "books_and_tools": {"results": []},
    }

    def __init__(self, responses: dict[str, Any], *, course_id: str = "_1_1") -> None:
        self.responses = dict(responses)
        self.responses.setdefault(
            f"/learn/api/public/v1/courses/{course_id}/announcements",
            self._EMPTY_DEFAULTS["announcements"],
        )
        self.responses.setdefault(
            f"/learn/api/public/v1/calendars/items?courseId={course_id}",
            self._EMPTY_DEFAULTS["calendars"],
        )
        self.responses.setdefault(
            f"/learn/api/public/v1/lti/placements?courseId={course_id}&type=Application",
            self._EMPTY_DEFAULTS["books_and_tools"],
        )
        self.calls: list[str] = []
        self.call_kwargs: list[dict[str, Any]] = []

    def fetch_json(self, url: str, **kwargs: Any) -> Any:
        path = url.removeprefix(self._BASE)
        self.calls.append(path)
        self.call_kwargs.append(dict(kwargs))
        payload = self.responses.get(path)
        if payload is None:
            raise FetchError(f"REST {path} failed: 404", http_status=404)
        if isinstance(payload, Exception):
            # Tests inject RestError/FetchError to simulate endpoint failures.
            # _rest_get catches FetchError and re-raises as RestError, so raise
            # a FetchError wrapper here to match the real CurlFetcher contract.
            if isinstance(payload, FetchError):
                raise payload
            raise FetchError(str(payload)) from payload
        return payload


def _scripted_crawler(responses: dict[str, Any], *, course_id: str = "_1_1") -> tuple[RestCrawler, _FakeFetcher]:
    """A RestCrawler over a scripted fetcher; the fetcher is returned for call assertions."""
    fetcher = _FakeFetcher(responses, course_id=course_id)
    return RestCrawler(fetcher, course_id, site_config=EXAMPLE_SITE), fetcher


def _make_node(
    node_id: str,
    title: str,
    *,
    has_children: bool = False,
    handler: str | None = None,
    body: str | None = None,
    parent_id: str | None = None,
) -> dict[str, Any]:
    node: dict[str, Any] = {"id": node_id, "title": title, "hasChildren": has_children}
    if handler is not None:
        node["contentHandler"] = {"id": handler}
    if body is not None:
        node["body"] = body
    if parent_id is not None:
        node["parentId"] = parent_id
    return node


def _recursive_response(course_id: str, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a responses dict with a single recursive contents payload."""
    return {
        f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
            "results": nodes
        }
    }


def _message(message_id: str, subject: str, text: str, *, children: int = 0) -> dict[str, Any]:
    """A discussion-board message (or reply) as the REST API returns it."""
    return {
        "id": message_id,
        "subject": subject,
        "body": {"rawText": f"<p>{text}</p>"},
        "messageStatus": {"numberOfChildren": children},
    }


def _discussion_responses(
    course_id: str,
    forums: list[tuple[str, str]],
    messages: dict[str, list[dict[str, Any]]],
    replies: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Base discussion responses: INTERACTIVE forum links plus per-forum messages and replies.

    ``messages`` is keyed by forum id; ``replies`` is keyed by the path after
    ``.../forums/`` (for example ``_f1_1/messages/_10_1/replies``).
    """
    base = f"/learn/api/v1/courses/{course_id}/discussionboards/default/forums"
    responses: dict[str, Any] = {
        f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {"results": []},
        f"/learn/api/v1/courses/{course_id}/contents/INTERACTIVE/children": {
            "results": [
                {
                    "id": f"_fl{index}_1",
                    "title": title,
                    "contentHandler": {"id": "resource/x-bb-forumlink"},
                    "contentDetailUrl": f"{base}/{forum_id}",
                }
                for index, (forum_id, title) in enumerate(forums, 1)
            ]
        },
    }
    for forum_id, rows in messages.items():
        responses[f"{base}/{forum_id}/messages"] = {"results": rows}
    for path, rows in (replies or {}).items():
        responses[f"{base}/{path}"] = {"results": rows}
    return responses


class RestCrawlerThrottleAndRetryTests(unittest.TestCase):
    PATH = "/learn/api/public/v1/courses/_1_1/contents"

    def _crawler(self, fetch_json: Any) -> tuple[RestCrawler, MagicMock]:
        fetcher = MagicMock()
        fetcher.fetch_json.side_effect = fetch_json
        return RestCrawler(fetcher, "_1_1", site_config=EXAMPLE_SITE), fetcher

    def test_default_delay_zero_never_sleeps(self) -> None:
        crawler, fetcher = self._crawler(lambda url, **kw: {"results": []})
        with (
            patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.0),
            patch.object(rest_crawler.time, "sleep") as sleep_mock,
        ):
            for _ in range(3):
                self.assertEqual(crawler._rest_get(self.PATH), {"results": []})
        sleep_mock.assert_not_called()
        self.assertEqual(fetcher.fetch_json.call_count, 3)

    def test_env_default_is_zero_when_bb_rest_delay_unset(self) -> None:
        import subprocess

        out = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, 'scripts'); "
                "from blackboard import rest_crawler; "
                "print(rest_crawler._REST_CALL_DELAY_SECONDS)",
            ],
            cwd=ROOT,
            env={k: v for k, v in os.environ.items() if k != "BB_REST_DELAY"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(out.stdout.strip(), "0.0")

    def test_positive_delay_first_call_unslept_and_compensates_remaining(self) -> None:
        clock = {"now": 100.0}
        sleeps: list[float] = []

        def fake_monotonic() -> float:
            return clock["now"]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock["now"] += seconds

        crawler, _ = self._crawler(lambda url, **kw: {"results": []})
        with (
            patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.2),
            patch.object(rest_crawler.time, "monotonic", side_effect=fake_monotonic),
            patch.object(rest_crawler.time, "sleep", side_effect=fake_sleep),
        ):
            crawler._rest_get(self.PATH)  # first call: no sleep
            clock["now"] += 0.05  # 50ms elapsed since first request
            crawler._rest_get(self.PATH)  # sleeps remaining 0.15s
            clock["now"] += 0.3  # more than full interval elapsed
            crawler._rest_get(self.PATH)  # no sleep

        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.15)

    def test_429_and_503_retry_then_succeed(self) -> None:
        for status in (429, 503):
            with self.subTest(status=status):
                outcomes: list[Any] = [
                    FetchError(f"HTTP {status}", http_status=status),
                    FetchError(f"HTTP {status}", http_status=status),
                    {"results": [{"id": "_1_1"}]},
                ]

                def _fetch(url: str, _outcomes: list[Any] = outcomes, **kw: Any) -> Any:
                    item = _outcomes.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item

                crawler, fetcher = self._crawler(_fetch)
                with (
                    patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.0),
                    patch.object(rest_crawler.time, "sleep") as sleep_mock,
                ):
                    result = crawler._rest_get(self.PATH)

                self.assertEqual(result, {"results": [{"id": "_1_1"}]})
                self.assertEqual(fetcher.fetch_json.call_count, 3)
                self.assertEqual(crawler.rest_status["api_calls"], 3)
                self.assertEqual(
                    [c.args[0] for c in sleep_mock.call_args_list],
                    [0.5, 1.0],
                )

    def test_retry_exhaustion_raises_rest_error_with_http_status(self) -> None:
        for status in (429, 503):
            with self.subTest(status=status):
                crawler, fetcher = self._crawler(
                    lambda url, s=status, **kw: (_ for _ in ()).throw(
                        FetchError(f"HTTP {s}", http_status=s)
                    )
                )
                with (
                    patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.0),
                    patch.object(rest_crawler.time, "sleep") as sleep_mock,
                ):
                    with self.assertRaises(RestError) as ctx:
                        crawler._rest_get(self.PATH)

                self.assertEqual(ctx.exception.http_status, status)
                self.assertEqual(fetcher.fetch_json.call_count, rest_crawler._REST_MAX_RETRIES + 1)
                self.assertEqual(sleep_mock.call_count, rest_crawler._REST_MAX_RETRIES)

    def test_non_transient_statuses_and_session_required_are_not_retried(self) -> None:
        for status in (400, 401, 403, 404, 500, None):
            with self.subTest(status=status):
                crawler, fetcher = self._crawler(
                    lambda url, s=status, **kw: (_ for _ in ()).throw(
                        FetchError("boom", http_status=s)
                    )
                )
                with (
                    patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.0),
                    patch.object(rest_crawler.time, "sleep") as sleep_mock,
                ):
                    with self.assertRaises(RestError) as ctx:
                        crawler._rest_get(self.PATH)

                self.assertEqual(ctx.exception.http_status, status)
                self.assertEqual(fetcher.fetch_json.call_count, 1)
                sleep_mock.assert_not_called()

        crawler, fetcher = self._crawler(
            lambda url, **kw: (_ for _ in ()).throw(SessionRequired("login required"))
        )
        with patch.object(rest_crawler.time, "sleep") as sleep_mock:
            with self.assertRaises(SessionRequired):
                crawler._rest_get(self.PATH)
        self.assertEqual(fetcher.fetch_json.call_count, 1)
        sleep_mock.assert_not_called()


class RestCrawlerTests(unittest.TestCase):

    def test_recursive_enumerates_full_tree(self) -> None:
        responses = _recursive_response("_9006_1", [
            _make_node("_1_1", "Module 1", has_children=True, handler="resource/x-bb-lesson"),
            _make_node("_2_1", "Standalone doc", handler="resource/x-bb-document", parent_id="_1_1",
                       body=(
                           '<p>Read the guide.</p>'
                           '<a href="https://learn.example.edu/bbcswebdav/pid-9000-dt-content-rid-8637221_1/lg.pdf">Learning Guide</a>'
                           '<a href="https://learn.example.edu/bbcswebdav/pid-9000-dt-content-rid-8637221_1/lg.pdf">preview</a>'
                           '<a href="https://learn.example.edu/bbcswebdav/pid-9000-dt-content-rid-8637221_1/lg.pdf">download</a>'
                           '<a href="https://learn.example.edu/ultra/courses/_9006_1/outline">internal</a>'
                           '<a href="https://learn.example.edu/ultra/courses/_1_1/outline">internal</a>'
                           '<a href="https://www.ted.com/talks/x">TED</a>'
                       )),
            _make_node("_3_1", "Child doc", handler="resource/x-bb-document", parent_id="_1_1", body=""),
            {
                "id": "_4_1",
                "title": "Panopto",
                "contentHandler": {
                    "id": "resource/x-bb-bltiplacement-Panopto",
                    "placementHandle": "Panopto",
                    "url": "https://example.au.panopto.com/launch",
                },
            },
            {
                "id": "_5_1",
                "title": "Dan Meyer Video",
                "contentHandler": {
                    "id": "resource/x-bb-externallink",
                    "url": "https://www.ted.com/talks/dan_meyer",
                },
            },
        ])
        crawler, fetcher = _scripted_crawler(responses, course_id="_9006_1")
        pages = crawler.crawl()

        ids = {p.content_id for p in pages}
        self.assertIn("_1_1", ids)
        self.assertIn("_2_1", ids)
        self.assertIn("_3_1", ids)
        # Route shells are also present
        route_ids = {
            "ultra-outline", "ultra-announcements", "ultra-calendar",
            "ultra-discussions", "ultra-books-and-tools",
        }
        self.assertEqual({p.content_id for p in pages if p.node_type == "route"}, route_ids)
        for page in pages:
            if page.content_id in route_ids:
                self.assertEqual(page.depth, 0)
                self.assertEqual(page.node_type, "route")
                self.assertIn("/ultra/courses/_9006_1/", page.url)
        # The document with a body should carry its attachment
        doc = next(p for p in pages if p.content_id == "_2_1")
        self.assertEqual(len(doc.attachments), 1)
        self.assertIn("/bbcswebdav/", doc.attachments[0].href)
        self.assertEqual(doc.attachments[0].href, "https://learn.example.edu/bbcswebdav/pid-9000-dt-content-rid-8637221_1/lg.pdf")
        self.assertEqual(doc.attachments[0].filename, "lg.pdf")
        self.assertEqual(doc.attachments[0].source_kind, "rest-bbml")
        self.assertIn("Read the guide.", doc.body_text)
        self.assertEqual(doc.external_links, [{"text": "", "href": "https://www.ted.com/talks/x"}])
        self.assertEqual(doc.node_type, "document")
        for content_id in ("_1_1", "_3_1"):
            empty = next(p for p in pages if p.content_id == content_id)
            self.assertEqual(empty.body_text, "")
            self.assertEqual(empty.attachments, [])
        lti = next(p for p in pages if p.content_id == "_4_1")
        self.assertEqual(len(lti.attachments), 1)
        self.assertEqual(lti.attachments[0].href, "https://example.au.panopto.com/launch")
        self.assertEqual(lti.attachments[0].source_kind, "rest-lti-launch")
        self.assertIn("Panopto", lti.attachments[0].text)
        external = next(p for p in pages if p.content_id == "_5_1")
        self.assertEqual(len(external.attachments), 1)
        self.assertEqual(external.attachments[0].href, "https://www.ted.com/talks/dan_meyer")
        self.assertEqual(external.attachments[0].source_kind, "rest-external-link")
        # Status recorded. api_calls = 1 recursive contents + announcements + calendar + books_and_tools.
        self.assertTrue(crawler.rest_status["attempted"])
        self.assertEqual(crawler.rest_status["pages"], len(pages))
        self.assertEqual(crawler.rest_status["errors"], [])

    def test_lti_content_preserves_description_and_due_date(self) -> None:
        """Ultra LTI items often put all visible instructions in description."""
        course_id = "_1_1"
        responses = _recursive_response(course_id, [
            {
                "id": "_assessment_1",
                "title": "Lesson Plan",
                "description": "Write a lesson plan.",
                "contentHandler": {
                    "id": "resource/x-bb-blti-link",
                    "grading": {"due": "2026-09-11T13:59:00.000Z"},
                },
            }
        ])
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        assessment = next(p for p in pages if p.content_id == "_assessment_1")
        self.assertEqual(assessment.body_text, "")
        self.assertEqual(assessment.description_text, "Write a lesson plan.")
        self.assertEqual(assessment.due_at, "2026-09-11T13:59:00.000Z")

    def test_announcements_and_calendar_fetched_as_child_pages(self) -> None:
        responses = {
            "/learn/api/public/v1/courses/_1_1/contents": {"results": []},
            "/learn/api/public/v1/courses/_1_1/announcements": {
                "results": [
                    {
                        "id": "_9009_1",
                        "title": "Welcome",
                        "created": "2026-07-14T22:21:01.433Z",
                        "body": "<p>Hi everyone, welcome to the course.</p>",
                    }
                ]
            },
            "/learn/api/public/v1/calendars/items?courseId=_1_1": {
                "results": [
                    {
                        "id": "_cal1_1",
                        "title": "Assignment 1 due",
                        "calendarType": "Assignment",
                        "start": "2026-08-15T23:59:00Z",
                        "end": "2026-08-15T23:59:00Z",
                    }
                ]
            },
        }
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()
        ann = [p for p in pages if p.node_type == "announcement"]
        self.assertEqual(len(ann), 1)
        self.assertEqual(ann[0].content_id, "_9009_1")
        self.assertIn("Welcome", ann[0].title)
        self.assertIn("2026-07-14", ann[0].title)  # created date in title
        self.assertIn("Hi everyone", ann[0].body_text)
        self.assertEqual(ann[0].parent_id, "ultra-announcements")
        self.assertEqual(ann[0].depth, 1)
        cal = [p for p in pages if p.node_type == "calendar"]
        self.assertEqual(len(cal), 1)
        self.assertEqual(cal[0].content_id, "_cal1_1")
        self.assertIn("Assignment 1 due", cal[0].title)
        self.assertIn("Assignment", cal[0].body_text)
        self.assertEqual(cal[0].parent_id, "ultra-calendar")

    def test_discussions_discovered_from_interactive_and_messages_fetched(self) -> None:
        # Discussion forums are discovered from INTERACTIVE content children:
        # one call returns forumlink nodes with forum ID in contentDetailUrl.
        responses = {
            "/learn/api/public/v1/courses/_1_1/announcements": {"results": []},
            "/learn/api/public/v1/calendars/items?courseId=_1_1": {"results": []},
            "/learn/api/public/v1/courses/_1_1/contents?recursive=true": {"results": []},
            # INTERACTIVE children → forumlink nodes with forum IDs.
            "/learn/api/v1/courses/_1_1/contents/INTERACTIVE/children": {
                "results": [
                    {
                        "id": "_fl1_1",
                        "title": "General questions and discussion",
                        "contentHandler": {"id": "resource/x-bb-forumlink"},
                        "contentDetailUrl": "/learn/api/v1/courses/_1_1/discussionboards/_conf1_1/forums/_f1_1",
                    }
                ]
            },
            # Messages for forum _f1_1.
            "/learn/api/v1/courses/_1_1/discussionboards/default/forums/_f1_1/messages": {
                "results": [
                    {
                        "id": "_m1_1",
                        "subject": "When is Assignment 1 due?",
                        "body": {"rawText": "<p>Can someone remind me?</p>"},
                        "userId": "_9005_1",
                        "postDate": "2026-07-20T10:00:00.000Z",
                        "messageStatus": {"numberOfChildren": 1},
                    }
                ]
            },
            # Replies to _m1_1 — carries givenName/familyName.
            "/learn/api/v1/courses/_1_1/discussionboards/default/forums/_f1_1/messages/_m1_1/replies": {
                "results": [
                    {
                        "id": "_r1_1",
                        "subject": "Re: When is Assignment 1 due?",
                        "body": {"rawText": "<p>It is due in Week 5.</p>"},
                        "givenName": "Example",
                        "familyName": "Instructor",
                        "postDate": "2026-07-20T11:00:00.000Z",
                        "messageStatus": {"numberOfChildren": 0},
                    }
                ]
            },
        }
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()

        forums = [p for p in pages if p.node_type == "discussion_forum"]
        messages = [p for p in pages if p.node_type == "discussion_message"]

        self.assertEqual(len(forums), 1)
        self.assertEqual(forums[0].content_id, "discussion-forum-_f1_1")
        self.assertEqual(forums[0].parent_id, "ultra-discussions")
        self.assertIn("General questions", forums[0].title)

        # Top-level message + one reply = 2 message pages.
        self.assertEqual(len(messages), 2)
        top_msg = [m for m in messages if m.content_id == "discussion-forum-_f1_1-_m1_1"][0]
        self.assertEqual(top_msg.parent_id, "discussion-forum-_f1_1")
        self.assertIn("Can someone remind me", top_msg.body_text)
        self.assertIn("Author: _9005_1", top_msg.body_text)
        self.assertIn("2026-07-20", top_msg.title)

        reply = [m for m in messages if m.content_id == "discussion-forum-_f1_1-_r1_1"][0]
        self.assertEqual(reply.parent_id, "discussion-forum-_f1_1-_m1_1")
        self.assertIn("due in Week 5", reply.body_text)
        self.assertIn("Example Instructor", reply.body_text)

    def test_no_discussion_forums_means_no_discussion_pages(self) -> None:
        # A course whose INTERACTIVE children have no forumlink nodes (or 404)
        # produces no discussion pages and no errors. This is the normal case
        # for a course without discussion boards.
        responses = {
            "/learn/api/public/v1/courses/_1_1/announcements": {"results": []},
            "/learn/api/public/v1/calendars/items?courseId=_1_1": {"results": []},
            "/learn/api/public/v1/courses/_1_1/contents?recursive=true": {
                "results": [
                    {"id": "_doc1_1", "title": "A document", "contentHandler": {"id": "resource/x-bb-document"}},
                ]
            },
            # INTERACTIVE returns empty (no forums).
            "/learn/api/v1/courses/_1_1/contents/INTERACTIVE/children": {"results": []},
        }
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()
        discussion_pages = [p for p in pages if p.node_type and p.node_type.startswith("discussion")]
        self.assertEqual(discussion_pages, [])
        discussion_errors = [
            e for e in crawler.rest_status.get("errors", [])
            if "discussion" in str(e.get("phase", ""))
        ]
        self.assertEqual(discussion_errors, [], f"no forums should not produce errors: {discussion_errors}")

    def test_discussion_self_referential_reply_cycle_stops_safely(self) -> None:
        message = _message("_10_1", "Cyclic Thread", "Self-referencing post", children=1)
        reply_path = "_f1_1/messages/_10_1/replies"
        responses = _discussion_responses(
            "_1_1", [("_f1_1", "General Forum")],
            messages={"_f1_1": [message]}, replies={reply_path: [message]},
        )
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()

        messages = [p for p in pages if p.node_type == "discussion_message"]
        self.assertEqual([m.content_id for m in messages], ["discussion-forum-_f1_1-_10_1"])
        self.assertEqual(
            fetcher.calls.count(f"/learn/api/v1/courses/_1_1/discussionboards/default/forums/{reply_path}"), 1
        )
        self.assertEqual(crawler.rest_status["errors"], [])
        completeness = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(completeness["safe_to_replace"], completeness)

    def test_discussion_two_node_reply_cycle_fetches_each_message_once(self) -> None:
        reply_10 = "_f1_1/messages/_10_1/replies"
        reply_20 = "_f1_1/messages/_10_2/replies"
        responses = _discussion_responses(
            "_1_1", [("_f1_1", "General Forum")],
            messages={"_f1_1": [_message("_10_1", "Node A", "A", children=1)]},
            replies={
                reply_10: [_message("_10_2", "Node B", "B", children=1)],
                reply_20: [_message("_10_1", "Node A", "A", children=1)],
            },
        )
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()

        messages = [p for p in pages if p.node_type == "discussion_message"]
        self.assertEqual(
            [m.content_id for m in messages],
            ["discussion-forum-_f1_1-_10_1", "discussion-forum-_f1_1-_10_2"],
        )
        self.assertEqual(messages[1].parent_id, "discussion-forum-_f1_1-_10_1")
        base = "/learn/api/v1/courses/_1_1/discussionboards/default/forums/"
        self.assertEqual(fetcher.calls.count(base + reply_10), 1)
        self.assertEqual(fetcher.calls.count(base + reply_20), 1)
        self.assertEqual(crawler.rest_status["errors"], [])
        completeness = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(completeness["safe_to_replace"], completeness)

    def test_discussion_linear_reply_chain_respects_max_depth_cap(self) -> None:
        course_id = "_1_1"
        max_depth = rest_crawler._MAX_DISCUSSION_REPLY_DEPTH
        chain_len = max_depth + 5
        replies = {
            f"_f1_1/messages/_{i}_1/replies": [
                _message(f"_{i + 1}_1", f"Msg {i + 1}", f"Msg {i + 1}", children=1 if i + 1 < chain_len else 0)
            ]
            for i in range(1, chain_len)
        }
        responses = _discussion_responses(
            course_id, [("_f1_1", "Deep Forum")],
            messages={"_f1_1": [_message("_1_1", "Msg 1", "Msg 1", children=1)]},
            replies=replies,
        )

        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        messages = [p for p in pages if p.node_type == "discussion_message"]
        # Top-level message starts at depth 2; cap keeps message at depth == max_depth
        # and skips fetching replies for it.
        expected_msg_count = max_depth - 1
        self.assertEqual(len(messages), expected_msg_count)
        self.assertEqual(max(m.depth for m in messages), max_depth)
        reply_calls = [c for c in fetcher.calls if c.endswith("/replies")]
        self.assertEqual(len(reply_calls), expected_msg_count - 1)
        self.assertEqual(len(reply_calls), len(set(reply_calls)))
        self.assertEqual(crawler.rest_status["errors"], [])
        completeness = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(completeness["safe_to_replace"], completeness)

    def test_discussion_visited_ids_are_scoped_per_forum(self) -> None:
        course_id = "_1_1"
        responses = _discussion_responses(
            course_id, [("_f1_1", "Forum One"), ("_f2_1", "Forum Two")],
            messages={
                "_f1_1": [_message("_10_1", "Same ID in Forum 1", "One")],
                "_f2_1": [_message("_10_1", "Same ID in Forum 2", "Two")],
            },
        )
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        messages = [p for p in pages if p.node_type == "discussion_message"]
        self.assertEqual(
            [m.content_id for m in messages],
            ["discussion-forum-_f1_1-_10_1", "discussion-forum-_f2_1-_10_1"],
        )
        self.assertEqual(crawler.rest_status["errors"], [])
        completeness = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(completeness["safe_to_replace"], completeness)

    def test_discussion_20_deep_reply_chain_keeps_bounded_ids_and_parent_links(self) -> None:
        course_id = "_100_1"
        forum_id = "_200_1"
        msg_ids = [f"_{1000000000 + i}_1" for i in range(1, 21)]
        replies = {
            f"{forum_id}/messages/{msg_ids[i]}/replies": [
                _message(msg_ids[i + 1], f"Reply {i + 2}", f"Body {i + 2}", children=1 if i + 2 < len(msg_ids) else 0)
            ]
            for i in range(len(msg_ids) - 1)
        }
        responses = _discussion_responses(
            course_id,
            [(forum_id, "Deep Chain Forum")],
            messages={forum_id: [_message(msg_ids[0], "Root Post", "Body 1", children=1)]},
            replies=replies,
        )
        crawler, _ = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        messages = [p for p in pages if p.node_type == "discussion_message"]
        self.assertEqual(len(messages), 20)
        self.assertEqual(len({m.content_id for m in messages}), 20)
        for msg in messages:
            self.assertLessEqual(len(msg.content_id.encode("utf-8")), 180)
        self.assertEqual(messages[0].parent_id, f"discussion-forum-{forum_id}")
        for parent, child in zip(messages, messages[1:], strict=False):
            self.assertEqual(child.parent_id, parent.content_id)

    def test_discussion_long_valid_ids_are_deterministically_hashed(self) -> None:
        course_id = "_100_1"
        forum_id = f"_{'f' * 125}_1"
        msg_id = f"_{'m' * 125}_1"
        reply_id = f"_{'r' * 125}_1"
        self.assertEqual(len(forum_id), 128)
        self.assertEqual(len(msg_id), 128)
        responses = _discussion_responses(
            course_id,
            [(forum_id, "Long ID Forum")],
            messages={forum_id: [_message(msg_id, "Top", "Top body", children=1)]},
            replies={f"{forum_id}/messages/{msg_id}/replies": [_message(reply_id, "Reply", "Reply body", children=0)]},
        )
        crawler1, _ = _scripted_crawler(responses, course_id=course_id)
        crawler2, _ = _scripted_crawler(responses, course_id=course_id)
        pages1 = crawler1.crawl()
        pages2 = crawler2.crawl()

        msgs1 = [p for p in pages1 if p.node_type == "discussion_message"]
        msgs2 = [p for p in pages2 if p.node_type == "discussion_message"]
        self.assertEqual(len(msgs1), 2)
        self.assertEqual([m.content_id for m in msgs1], [m.content_id for m in msgs2])
        for msg in msgs1:
            self.assertTrue(msg.content_id.startswith("discussion-forum-sha256-"))
            self.assertLessEqual(len(msg.content_id.encode("utf-8")), 180)
        self.assertEqual(msgs1[0].parent_id, f"discussion-forum-{forum_id}")
        self.assertEqual(msgs1[1].parent_id, msgs1[0].content_id)

    def test_books_and_tools_via_rest(self) -> None:
        # Panopto + Reading List (both allowStudents=true, Application type).
        responses = {
            "/learn/api/public/v1/courses/_9006_1/contents": {"results": []},
            "/learn/api/public/v1/lti/placements?courseId=_9006_1&type=Application": {
                "results": [
                    {
                        "id": "_1173_1",
                        "name": "Panopto",
                        "handle": "panopto",
                        "type": "Application",
                        "availability": {"available": "Yes"},
                        "allowStudents": True,
                        "launchInNewWindow": False,
                        "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1&wrapped=true",
                    },
                    {
                        "id": "_977_1",
                        "name": "Reading List",
                        "handle": "leganto_reading_list",
                        "type": "Application",
                        "availability": {"available": "Yes"},
                        "allowStudents": True,
                        "launchInNewWindow": True,
                        "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_977_1&wrapped=true",
                    },
                    # allowStudents=false (instructor-only) tools are dropped.
                    {
                        "id": "_2_1",
                        "name": "Accessibility Report",
                        "handle": "ally-instructor-report",
                        "type": "Application",
                        "availability": {"available": "Yes"},
                        "allowStudents": False,
                        "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_2_1",
                    },
                ]
            },
        }
        crawler, fetcher = _scripted_crawler(responses, course_id="_9006_1")
        pages = crawler.crawl()
        tools = {p.content_id: p for p in pages if p.node_type == "lti_tool"}
        self.assertEqual(set(tools), {"ultra-lti-_1173_1", "ultra-lti-_977_1"})

        # Panopto Page contract (downstream panopto_transcripts depends on this).
        panopto = tools["ultra-lti-_1173_1"]
        self.assertEqual(panopto.parent_id, "ultra-books-and-tools")
        self.assertEqual(panopto.depth, 1)
        launch = next(
            link for link in panopto.external_links if link["kind"] == "lti_launch"
        )
        self.assertEqual(launch["handle"], "panopto")
        self.assertEqual(launch["placement_id"], "_1173_1")
        self.assertIn("/webapps/blackboard/execute/blti/launchPlacement", launch["href"])
        self.assertIn("blti_placement_id=_1173_1", launch["href"])
        self.assertIn("course_id=_9006_1", launch["href"])
        self.assertIn("from_ultra=true", launch["href"])

        # Reading List Page contract (downstream reading_lists depends on this).
        leganto = tools["ultra-lti-_977_1"]
        leganto_launch = next(
            link for link in leganto.external_links if link["kind"] == "lti_launch"
        )
        self.assertEqual(leganto_launch["handle"], "leganto_reading_list")

    def test_books_and_tools_error_isolated(self) -> None:
        # Placements endpoint 500s; content tree still crawls.
        responses = _recursive_response("_1_1", [
            _make_node("_1_1", "Doc", handler="resource/x-bb-document")
        ])
        responses["/learn/api/public/v1/lti/placements?courseId=_1_1&type=Application"] = FetchError(
            "server error: HTTP 500"
        )
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()
        self.assertIn("_1_1", {p.content_id for p in pages})
        # _fetch_collection records errors as "<phase>-page-<N>".
        phases = {e["phase"] for e in crawler.rest_status["errors"]}
        self.assertTrue(any(p.startswith("books_and_tools") for p in phases), phases)


    def test_contents_recursive_error_is_recorded_not_raised(self) -> None:
        # The recursive contents endpoint 404s; crawl still returns route shells
        # and other endpoints' pages, with the error recorded.
        responses = {}
        crawler, fetcher = _scripted_crawler(responses)  # no contents response -> 404
        pages = crawler.crawl()
        # Route shells still present.
        self.assertIn("ultra-outline", {p.content_id for p in pages})
        self.assertTrue(crawler.rest_status["errors"])
        self.assertNotIn("pagination_truncated", crawler.rest_status)
        self.assertNotIn("truncated_at_page", crawler.rest_status)


    def test_breadcrumbs_built_from_parent_chain(self) -> None:
        # Breadcrumbs are rebuilt from parentId chain, not traversal order.
        responses = _recursive_response("_1_1", [
            _make_node("_1_1", "Top", handler="resource/x-bb-lesson"),
            _make_node("_2_1", "Middle", handler="resource/x-bb-folder", parent_id="_1_1"),
            _make_node("_3_1", "Leaf", handler="resource/x-bb-document", parent_id="_2_1"),
        ])
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()
        leaf = next(p for p in pages if p.content_id == "_3_1")
        self.assertEqual(leaf.breadcrumbs, ["Top", "Middle", "Leaf"])
        self.assertEqual(leaf.parent_title, "Middle")
        self.assertEqual(leaf.parent_id, "_2_1")

    def test_breadcrumbs_deep_reverse_ordered_parent_chain_avoids_recursion_error(self) -> None:
        # Deepest-first 1,200-node linear parentId chain exceeds Python's default
        # recursion limit (~1000) and must resolve iteratively with accurate metadata.
        depth_count = 1200
        nodes = [
            _make_node(
                f"_{i}_1",
                f"Node {i}",
                handler="resource/x-bb-folder",
                parent_id=f"_{i - 1}_1" if i > 1 else None,
            )
            for i in range(depth_count, 0, -1)
        ]
        crawler, _ = _scripted_crawler(_recursive_response("_1_1", nodes), course_id="_1_1")
        pages = crawler.crawl()

        content_pages = [p for p in pages if p.node_type != "route"]
        self.assertEqual(len(content_pages), depth_count)
        self.assertEqual(crawler.rest_status["errors"], [])

        by_id = {p.content_id: p for p in content_pages}
        root = by_id["_1_1"]
        self.assertEqual(root.depth, 0)
        self.assertEqual(root.breadcrumbs, ["Node 1"])
        self.assertIsNone(root.parent_id)
        self.assertIsNone(root.parent_title)

        mid = by_id["_600_1"]
        self.assertEqual(mid.depth, 599)
        self.assertEqual(mid.parent_id, "_599_1")
        self.assertEqual(mid.parent_title, "Node 599")
        self.assertEqual(mid.breadcrumbs[0], "Node 1")
        self.assertEqual(mid.breadcrumbs[-1], "Node 600")
        self.assertEqual(len(mid.breadcrumbs), 600)

        leaf = by_id[f"_{depth_count}_1"]
        self.assertEqual(leaf.depth, depth_count - 1)
        self.assertEqual(leaf.parent_id, f"_{depth_count - 1}_1")
        self.assertEqual(leaf.parent_title, f"Node {depth_count - 1}")
        self.assertEqual(leaf.breadcrumbs, [f"Node {i}" for i in range(1, depth_count + 1)])

        gate = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(gate["complete"], gate)

    def test_breadcrumbs_cycle_and_reverse_boundary_parent_semantics(self) -> None:
        # Reverse-ordered child before boundary-parent root must still preserve
        # parent_title == parent_id on the cache hit for the boundary root.
        boundary_nodes = [
            _make_node("_2_1", "Child", handler="resource/x-bb-document", parent_id="_1_1"),
            _make_node("_1_1", "Root Under Container", handler="resource/x-bb-folder", parent_id="_container_1"),
        ]
        crawler, _ = _scripted_crawler(_recursive_response("_1_1", boundary_nodes), course_id="_1_1")
        pages = crawler.crawl()
        by_id = {p.content_id: p for p in pages}
        self.assertEqual(by_id["_1_1"].breadcrumbs, ["Root Under Container"])
        self.assertEqual(by_id["_1_1"].depth, 0)
        self.assertEqual(by_id["_1_1"].parent_title, "_container_1")
        self.assertEqual(by_id["_2_1"].breadcrumbs, ["Root Under Container", "Child"])
        self.assertEqual(by_id["_2_1"].depth, 1)
        self.assertEqual(by_id["_2_1"].parent_title, "Root Under Container")
        gate = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertTrue(gate["complete"], gate)
        self.assertEqual(gate["boundary_parent_ids"], ["_container_1"])

        # Cyclic parentId graph must terminate cleanly and surface parent-cycle.
        cycle_nodes = [
            _make_node("_1_1", "Node A", handler="resource/x-bb-folder", parent_id="_2_1"),
            _make_node("_2_1", "Node B", handler="resource/x-bb-folder", parent_id="_1_1"),
        ]
        cycle_crawler, _ = _scripted_crawler(_recursive_response("_1_1", cycle_nodes), course_id="_1_1")
        cycle_pages = cycle_crawler.crawl()
        self.assertEqual(cycle_crawler.rest_status["errors"], [])
        cycle_gate = evaluate_crawl_completeness(cycle_pages, {"rest": cycle_crawler.rest_status})
        self.assertFalse(cycle_gate["complete"])
        self.assertIn("parent-cycle", cycle_gate["reasons"])

    def test_bucket_derived_from_breadcrumbs(self) -> None:
        # REST-derived pages flow through the same bucket logic as DOM pages.
        responses = _recursive_response("_1_1", [
            _make_node("_1_1", "Assessment Hub", handler="resource/x-bb-lesson"),
            _make_node("_2_1", "Assessment 1", handler="resource/x-bb-document", parent_id="_1_1"),
        ])
        crawler, fetcher = _scripted_crawler(responses)
        pages = crawler.crawl()
        assessment = next(p for p in pages if p.content_id == "_2_1")
        self.assertEqual(assessment.bucket, "assessments/assessment-1")

    def test_recursive_follows_pagination_nextPage(self) -> None:
        """The recursive contents endpoint paginates at 200 nodes; the crawler
        must follow ``paging.nextPage`` until exhausted or nodes are lost."""
        course_id = "_1_1"
        page1 = [_make_node(f"_{i}_1", f"Node{i}", handler="resource/x-bb-document") for i in range(200)]
        page2 = [_make_node(f"_{i}_1", f"Node{i}", handler="resource/x-bb-document") for i in range(200, 237)]
        responses = {
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                "results": page1,
                "paging": {"nextPage": f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true&offset=200"},
            },
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true&offset=200": {
                "results": page2,
            },
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        content_pages = [p for p in pages if p.node_type != "route"]
        self.assertEqual(len(content_pages), 237)
        # Both pages were fetched
        contents_calls = [c for c in fetcher.calls if "/contents" in c and "recursive" in c]
        self.assertEqual(len(contents_calls), 2)

    def test_pagination_break_marks_truncated(self) -> None:
        """A page-2+ REST failure must mark the crawl truncated so crawl_policy
        refuses to publish the partial enumeration. The first-page nodes are
        still returned so the candidate tree can be inspected for diagnosis."""
        course_id = "_1_1"
        page1 = [_make_node(f"_{i}_1", f"Node{i}", handler="resource/x-bb-document") for i in range(200)]
        responses = {
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                "results": page1,
                "paging": {"nextPage": f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true&offset=200"},
            },
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true&offset=200": RestError("page 2 HTTP 500"),
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        # First-page content nodes are preserved for diagnosis.
        content_pages = [p for p in pages if p.node_type != "route"]
        self.assertEqual(len(content_pages), 200)
        # Truncation is flagged for crawl_policy to act on.
        self.assertTrue(crawler.rest_status.get("pagination_truncated"))
        self.assertEqual(crawler.rest_status.get("truncated_at_page"), 2)
        # The error is also recorded for forensics.
        phases = [e.get("phase") for e in crawler.rest_status.get("errors") or []]
        self.assertIn("contents-recursive-page-2", phases)


    # ------------------------------------------------------------------
    # _fetch_collection: unified pagination + envelope validation
    # (announcements / calendar / books_and_tools / file-attachments)
    # ------------------------------------------------------------------

    def test_announcements_follow_pagination(self) -> None:
        """Announcements paginating via nextPage must yield all pages, not
        just the first. Validates _fetch_collection on a non-recursive
        collection endpoint."""
        course_id = "_1_1"
        responses = _recursive_response(course_id, [])
        ann_path = f"/learn/api/public/v1/courses/{course_id}/announcements"
        responses[ann_path] = {
            "results": [
                {"id": "_a1_1", "title": "First", "created": "2026-07-01T00:00:00Z", "body": "<p>1</p>"},
                {"id": "_a2_1", "title": "Second", "created": "2026-07-02T00:00:00Z", "body": "<p>2</p>"},
            ],
            "paging": {"nextPage": ann_path + "&offset=2"},
        }
        responses[ann_path + "&offset=2"] = {
            "results": [
                {"id": "_a3_1", "title": "Third", "created": "2026-07-03T00:00:00Z", "body": "<p>3</p>"},
            ],
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        ann_titles = {p.title.split(" (")[0] for p in pages if p.node_type == "announcement"}
        self.assertEqual(ann_titles, {"First", "Second", "Third"})
        # Both pages fetched.
        ann_calls = [c for c in fetcher.calls if "/announcements" in c]
        self.assertEqual(len(ann_calls), 2)

    def test_collection_malformed_envelope_recorded(self) -> None:
        """A non-list or missing 'results' field is recorded as an integration
        error, not silently treated as empty. The crawl continues."""
        course_id = "_1_1"
        responses = _recursive_response(course_id, [
            _make_node("_1_1", "Doc", handler="resource/x-bb-document")
        ])
        responses[f"/learn/api/public/v1/courses/{course_id}/announcements"] = {
            "not_results": [{"id": "_a1_1"}],
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        # Content node still present.
        self.assertIn("_1_1", {p.content_id for p in pages})
        # Malformed envelope recorded, not silent.
        phases = {e["phase"] for e in crawler.rest_status["errors"]}
        self.assertTrue(any(p.startswith("announcements") for p in phases), phases)
        # No announcement pages produced.
        self.assertEqual([p for p in pages if p.node_type == "announcement"], [])
        # Not flagged as truncated (page-1 malformed is not truncation).
        self.assertNotIn("pagination_truncated", crawler.rest_status)

    def test_file_attachments_follow_pagination(self) -> None:
        """A file node whose attachments span two pages must surface every
        attachment. Validates _fetch_collection through _fetch_file_attachments."""
        course_id = "_1_1"
        node = _make_node("_f1_1", "File node", handler="resource/x-bb-file")
        responses = _recursive_response(course_id, [node])
        att_path = f"/learn/api/public/v1/courses/{course_id}/contents/_f1_1/attachments"
        responses[att_path] = {
            "results": [{"id": "_att1_1", "fileName": "a.pdf", "mimeType": "application/pdf"}],
            "paging": {"nextPage": att_path + "&offset=1"},
        }
        responses[att_path + "&offset=1"] = {
            "results": [{"id": "_att2_1", "fileName": "b.pdf", "mimeType": "application/pdf"}],
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        file_page = next(p for p in pages if p.content_id == "_f1_1")
        hrefs = {a.href for a in file_page.attachments}
        self.assertTrue(any(h.endswith("/_att1_1/download") for h in hrefs), hrefs)
        self.assertTrue(any(h.endswith("/_att2_1/download") for h in hrefs), hrefs)
        # Both attachment pages fetched.
        att_calls = [c for c in fetcher.calls if "/attachments" in c]
        self.assertEqual(len(att_calls), 2)

    # ------------------------------------------------------------------
    # Origin policy, REST path validation, pagination cursors, and IDs
    # ------------------------------------------------------------------

    def test_rest_get_passes_site_matches_origin_url_policy(self) -> None:
        responses = _recursive_response("_1_1", [])
        crawler, fetcher = _scripted_crawler(responses, course_id="_1_1")
        crawler.crawl()
        self.assertTrue(fetcher.call_kwargs)
        for kwargs in fetcher.call_kwargs:
            self.assertEqual(kwargs.get("url_policy"), EXAMPLE_SITE.matches_origin)

    def test_rest_get_rejects_invalid_paths_before_fetch(self) -> None:
        crawler, fetcher = _scripted_crawler({}, course_id="_1_1")
        invalid_paths = [
            ":8443/canary",
            ".canary.test/canary",
            "//evil.example/learn/api/public/v1/courses/_1_1/contents",
            "https://learn.example.edu/learn/api/public/v1/courses/_1_1/contents",
            "/webapps/login",
            "/learn/api/public/v1/courses/_1_1/../../../webapps/login",
            "/learn/api/public/v1/courses/_1_1/%2e%2e/%2e%2e/webapps/login",
            "/learn/api/public/v1/courses/_1_1/contents\\..\\secret",
            "/learn/api/public/v1/courses/_1_1/contents with space",
            "/learn/api/public/v1/courses/_1_1/contents\r\nX-Injected: 1",
            "/learn/api/public/v1/courses/_1_1/contents#frag",
        ]
        for bad_path in invalid_paths:
            with self.subTest(path=bad_path):
                with self.assertRaises(RestError):
                    crawler._rest_get(bad_path)
        self.assertEqual(fetcher.calls, [])

    def test_rest_get_redacts_path_and_fetch_error_secrets(self) -> None:
        secret_path = (
            "/learn/api/public/v1/courses/_1_1/contents"
            ";jsessionid=MARKER_JSESS_001?access_token=MARKER_REL_TOK_003&offset=200"
        )
        crawler, fetcher = _scripted_crawler(
            {
                secret_path: FetchError(
                    "HTTP 500 (Cookie: BbRouter=MARKER_COOKIE_004; Authorization: Basic MARKER_BASIC_005)",
                    http_status=500,
                )
            },
            course_id="_1_1",
        )
        with self.assertRaises(RestError) as ctx:
            crawler._rest_get(secret_path)
        message = str(ctx.exception)
        for marker in (
            "MARKER_JSESS_001",
            "MARKER_REL_TOK_003",
            "MARKER_COOKIE_004",
            "MARKER_BASIC_005",
        ):
            self.assertNotIn(marker, message)
        self.assertIn("/learn/api/public/v1/courses/_1_1/contents?offset=200", message)

    def test_pagination_rejects_non_relative_and_cross_origin_cursors(self) -> None:
        course_id = "_1_1"
        bad_cursors = [
            ":8443/canary",
            ".canary.test/canary",
            "//evil.example/learn/api/public/v1/courses/_1_1/contents",
            "https://evil.example/learn/api/public/v1/courses/_1_1/contents",
            "https://learn.example.edu:8443/learn/api/public/v1/courses/_1_1/contents",
            "https://learn.example.edu/webapps/other",
            "/learn/api/public/v1/courses/_1_1/../../webapps/other",
        ]
        for cursor in bad_cursors:
            with self.subTest(cursor=cursor):
                responses = {
                    f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                        "results": [_make_node("_1_1", "Safe", handler="resource/x-bb-document")],
                        "paging": {"nextPage": cursor},
                    },
                    cursor: {
                        "results": [_make_node("_999_1", "INJECTED_FROM_CURSOR", handler="resource/x-bb-document")],
                    },
                }
                crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
                pages = crawler.crawl()
                self.assertNotIn(cursor, fetcher.calls)
                self.assertFalse(any("INJECTED_FROM_" in p.title for p in pages))
                self.assertTrue(crawler.rest_status.get("pagination_truncated"))
                self.assertTrue(
                    any("pagination cursor" in str(e.get("error", "")) for e in crawler.rest_status["errors"]),
                    crawler.rest_status["errors"],
                )

    def test_pagination_accepts_same_origin_full_rest_url(self) -> None:
        course_id = "_1_1"
        next_rel = f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true&offset=1"
        responses = {
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                "results": [_make_node("_1_1", "First", handler="resource/x-bb-document")],
                "paging": {"nextPage": f"{EXAMPLE_SITE.origin}{next_rel}"},
            },
            next_rel: {
                "results": [_make_node("_2_1", "Second", handler="resource/x-bb-document")],
            },
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()
        ids = {p.content_id for p in pages}
        self.assertIn("_1_1", ids)
        self.assertIn("_2_1", ids)
        self.assertNotIn("pagination_truncated", crawler.rest_status)

    def test_malformed_ids_with_traversal_are_skipped(self) -> None:
        course_id = "_1_1"
        responses = {
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                "results": [
                    _make_node("../evil", "Bad File", handler="resource/x-bb-file"),
                    _make_node("_f1_1", "Good File", handler="resource/x-bb-file"),
                ],
            },
            f"/learn/api/public/v1/courses/{course_id}/contents/_f1_1/attachments": {
                "results": [
                    {"id": "../bad_att", "fileName": "bad.pdf", "mimeType": "application/pdf"},
                    {"id": "_att1_1", "fileName": "good.pdf", "mimeType": "application/pdf"},
                ],
            },
            f"/learn/api/v1/courses/{course_id}/contents/INTERACTIVE/children": {
                "results": [
                    {
                        "id": "_fl_bad_1",
                        "title": "Bad Forum",
                        "contentHandler": {"id": "resource/x-bb-forumlink"},
                        "contentDetailUrl": "/learn/api/v1/courses/_1_1/discussionboards/default/forums/../admin",
                    },
                    {
                        "id": "_fl_good_1",
                        "title": "Good Forum",
                        "contentHandler": {"id": "resource/x-bb-forumlink"},
                        "contentDetailUrl": "/learn/api/v1/courses/_1_1/discussionboards/default/forums/_f1_1",
                    },
                ],
            },
            f"/learn/api/v1/courses/{course_id}/discussionboards/default/forums/_f1_1/messages": {
                "results": [
                    {
                        "id": "../../evil_msg",
                        "subject": "Bad Msg",
                        "body": {"rawText": "<p>bad</p>"},
                        "messageStatus": {"numberOfChildren": 1},
                    },
                    {
                        "id": "_m1_1",
                        "subject": "Good Msg",
                        "body": {"rawText": "<p>good</p>"},
                        "messageStatus": {"numberOfChildren": 0},
                    },
                ],
            },
        }
        crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        # No REST call should contain traversal segments or malformed IDs.
        for call in fetcher.calls:
            self.assertNotIn("..", call)
            self.assertNotIn("evil", call)
            self.assertNotIn("admin", call)

        # Good items still succeeded; bad attachment and bad forum/message were skipped.
        file_page = next(p for p in pages if p.content_id == "_f1_1")
        self.assertEqual([a.original_filename for a in file_page.attachments], ["good.pdf"])
        discussion_msgs = [p for p in pages if p.node_type == "discussion_message"]
        self.assertEqual(len(discussion_msgs), 1)
        self.assertEqual(discussion_msgs[0].content_id, "discussion-forum-_f1_1-_m1_1")
        self.assertNotIn("../evil", {p.content_id for p in pages})
        self.assertTrue(crawler.rest_status["errors"])

    def test_malformed_ids_rejected_across_announcements_calendar_contents_and_lti(self) -> None:
        course_id = "_1_1"
        launch_link = "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        responses = {
            f"/learn/api/public/v1/courses/{course_id}/announcements": {
                "results": [
                    {"id": "../bad", "title": "Unsafe Announcement", "body": "<p>Bad</p>"},
                    {"id": "_a1_1", "title": "Good Announcement", "body": "<p>Good</p>"},
                ],
            },
            f"/learn/api/public/v1/calendars/items?courseId={course_id}": {
                "results": [
                    {"id": "../../bad_cal", "title": "Unsafe Calendar"},
                    {"id": "_c1_1", "title": "Good Calendar"},
                ],
            },
            f"/learn/api/public/v1/lti/placements?courseId={course_id}&type=Application": {
                "results": [
                    {
                        "id": "../bad_lti",
                        "name": "Bad Placement ID",
                        "handle": "valid_handle",
                        "allowStudents": True,
                        "availability": {"available": "Yes"},
                        "launchLink": launch_link,
                    },
                    {
                        "id": "",
                        "name": "DotDot Handle",
                        "handle": "bad..handle",
                        "allowStudents": True,
                        "availability": {"available": "Yes"},
                        "launchLink": launch_link,
                    },
                    {
                        "id": "bad\nid",
                        "name": "Control Char Placement ID",
                        "handle": "panopto",
                        "allowStudents": True,
                        "availability": {"available": "Yes"},
                        "launchLink": launch_link,
                    },
                    {
                        "id": "",
                        "name": "Standard Handle Tool",
                        "handle": "com.example.tool-1_2",
                        "allowStudents": True,
                        "availability": {"available": "Yes"},
                        "launchLink": launch_link,
                    },
                    {
                        "id": "_1173_1",
                        "name": "Panopto",
                        "handle": "panopto",
                        "allowStudents": True,
                        "availability": {"available": "Yes"},
                        "launchLink": launch_link,
                    },
                ],
            },
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {
                "results": [
                    _make_node("../evil_doc", "Unsafe Content", handler="resource/x-bb-document"),
                    _make_node("_200_1", "Valid Content", handler="resource/x-bb-document"),
                ],
            },
        }
        crawler, _ = _scripted_crawler(responses, course_id=course_id)
        pages = crawler.crawl()

        ids = {p.content_id for p in pages}
        self.assertIn("_a1_1", ids)
        self.assertIn("_c1_1", ids)
        self.assertIn("_200_1", ids)
        self.assertIn("ultra-lti-com.example.tool-1_2", ids)
        self.assertIn("ultra-lti-_1173_1", ids)
        for bad_id in ("../bad", "../../bad_cal", "../evil_doc", "ultra-lti-../bad_lti", "ultra-lti-bad..handle"):
            self.assertNotIn(bad_id, ids)
        self.assertFalse(any("bad" in pid and pid.startswith("ultra-lti-") for pid in ids))

        phases = [e.get("phase") for e in crawler.rest_status["errors"]]
        self.assertIn("announcements", phases)
        self.assertIn("calendar", phases)
        self.assertIn("contents-recursive", phases)
        self.assertEqual(phases.count("books_and_tools"), 3)

        completeness = evaluate_crawl_completeness(pages, {"rest": crawler.rest_status})
        self.assertFalse(completeness["safe_to_replace"])
        self.assertIn("rest-errors", completeness["reasons"])

    def test_http_fetcher_blocks_alternate_port_and_cross_origin_redirects_and_preserves_login_redirect(self) -> None:
        alt_hits: list[tuple[str, str | None]] = []

        class _AltHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                alt_hits.append((self.path, self.headers.get("Cookie")))
                body = json.dumps({
                    "results": [{"id": "_99_1", "title": "INJECTED_FROM_ALT", "body": "<p>pwn</p>"}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        alt_server = start_local_http_server(_AltHandler)
        self.addCleanup(alt_server.stop)
        alt_port = alt_server.port

        login_redirect_mode = {"enabled": False}

        class _OriginHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if login_redirect_mode["enabled"]:
                    self.send_response(302)
                    self.send_header("Location", "/webapps/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path.startswith("/learn/api/public/v1/courses/_1_1/contents"):
                    payload = {"results": [], "paging": {"nextPage": f":{alt_port}/canary-port"}}
                elif self.path.startswith("/learn/api/public/v1/courses/_1_1/announcements"):
                    payload = {"results": [], "paging": {"nextPage": ".canary.test/canary-host"}}
                elif self.path.startswith("/learn/api/public/v1/calendars/items"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{alt_port}/canary-redirect")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                else:
                    payload = {"results": []}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        with local_http_server(_OriginHandler) as origin_server:
            origin_port = origin_server.port
            site = SiteConfig(origin=f"http://127.0.0.1:{origin_port}")
            fake_browser = MagicMock()
            fake_browser.cookies.return_value = [
                {"name": "BbRouter", "value": "secret-router-token", "domain": "127.0.0.1", "path": "/", "httpOnly": True, "secure": False},
            ]
            cookie_store = CookieStore(fake_browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookie_store, auth_origin=site.origin, site_config=site)
            crawler = RestCrawler(fetcher, "_1_1", site_config=site)
            pages = crawler.crawl()

            self.assertEqual(alt_hits, [])
            self.assertFalse(any("INJECTED_FROM_" in p.title for p in pages))
            self.assertTrue(crawler.rest_status.get("pagination_truncated"))

            # Verify same-origin redirect to /webapps/login still raises SessionRequired.
            login_redirect_mode["enabled"] = True
            with self.assertRaises(SessionRequired):
                RestCrawler(fetcher, "_1_1", site_config=site).crawl()

    def test_pagination_stops_at_max_collection_pages(self) -> None:
        course_id = "_1_1"
        ann_base = f"/learn/api/public/v1/courses/{course_id}/announcements"
        responses = _recursive_response(course_id, [])
        for idx in range(6):
            key = ann_base if idx == 0 else f"{ann_base}?offset={idx}"
            responses[key] = {
                "results": [
                    {
                        "id": f"_a{idx}_1",
                        "title": f"Announcement {idx}",
                        "body": "<p>probe</p>",
                    }
                ],
                "paging": {"nextPage": f"{ann_base}?offset={idx + 1}"},
            }

        with patch.object(rest_crawler, "_MAX_COLLECTION_PAGES", 3):
            crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
            pages = crawler.crawl()

        ann_calls = [c for c in fetcher.calls if "/announcements" in c]
        self.assertEqual(len(ann_calls), 3)
        ann_pages = [p for p in pages if p.node_type == "announcement"]
        self.assertEqual(len(ann_pages), 3)
        self.assertTrue(crawler.rest_status.get("pagination_truncated"))
        self.assertEqual(crawler.rest_status.get("truncated_at_page"), 4)
        self.assertTrue(
            any(
                e.get("phase") == "announcements-page-4" and "page limit" in str(e.get("error", ""))
                for e in crawler.rest_status["errors"]
            ),
            crawler.rest_status["errors"],
        )

        # Exact boundary: 3 pages with no nextPage on page 3 does not truncate.
        exact_responses = _recursive_response(course_id, [])
        for idx in range(3):
            key = ann_base if idx == 0 else f"{ann_base}?offset={idx}"
            entry: dict[str, Any] = {
                "results": [
                    {
                        "id": f"_a{idx}_1",
                        "title": f"Announcement {idx}",
                        "body": "<p>probe</p>",
                    }
                ],
            }
            if idx < 2:
                entry["paging"] = {"nextPage": f"{ann_base}?offset={idx + 1}"}
            exact_responses[key] = entry

        with patch.object(rest_crawler, "_MAX_COLLECTION_PAGES", 3):
            crawler, fetcher = _scripted_crawler(exact_responses, course_id=course_id)
            pages = crawler.crawl()

        self.assertEqual(len([p for p in pages if p.node_type == "announcement"]), 3)
        self.assertNotIn("pagination_truncated", crawler.rest_status)
        self.assertEqual(crawler.rest_status["errors"], [])

    def test_pagination_stops_at_max_collection_items(self) -> None:
        course_id = "_1_1"
        ann_base = f"/learn/api/public/v1/courses/{course_id}/announcements"
        responses = _recursive_response(course_id, [])
        responses[ann_base] = {
            "results": [
                {"id": f"_a{i}_1", "title": f"Ann {i}", "body": "<p>body</p>"}
                for i in range(3)
            ],
            "paging": {"nextPage": f"{ann_base}?offset=3"},
        }
        responses[f"{ann_base}?offset=3"] = {
            "results": [
                {"id": f"_a{i}_1", "title": f"Ann {i}", "body": "<p>body</p>"}
                for i in range(3, 6)
            ],
            "paging": {"nextPage": f"{ann_base}?offset=6"},
        }

        with patch.object(rest_crawler, "_MAX_COLLECTION_ITEMS", 5):
            crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
            pages = crawler.crawl()

        ann_calls = [c for c in fetcher.calls if "/announcements" in c]
        self.assertEqual(len(ann_calls), 2)
        ann_pages = [p for p in pages if p.node_type == "announcement"]
        self.assertEqual(len(ann_pages), 3)
        self.assertTrue(crawler.rest_status.get("pagination_truncated"))
        self.assertEqual(crawler.rest_status.get("truncated_at_page"), 2)
        self.assertTrue(
            any(
                e.get("phase") == "announcements-page-2" and "item limit" in str(e.get("error", ""))
                for e in crawler.rest_status["errors"]
            ),
            crawler.rest_status["errors"],
        )

        # Single-page overflow on page 1 also truncates without appending items.
        with patch.object(rest_crawler, "_MAX_COLLECTION_ITEMS", 2):
            crawler, fetcher = _scripted_crawler(responses, course_id=course_id)
            pages = crawler.crawl()

        self.assertEqual([p for p in pages if p.node_type == "announcement"], [])
        self.assertTrue(crawler.rest_status.get("pagination_truncated"))
        self.assertEqual(crawler.rest_status.get("truncated_at_page"), 1)
        self.assertTrue(
            any(
                e.get("phase") == "announcements-page-1" and "item limit" in str(e.get("error", ""))
                for e in crawler.rest_status["errors"]
            ),
            crawler.rest_status["errors"],
        )

        # Exact boundary: 3 + 2 == 5 items with no further pages does not truncate.
        exact_responses = _recursive_response(course_id, [])
        exact_responses[ann_base] = {
            "results": [
                {"id": f"_a{i}_1", "title": f"Ann {i}", "body": "<p>body</p>"}
                for i in range(3)
            ],
            "paging": {"nextPage": f"{ann_base}?offset=3"},
        }
        exact_responses[f"{ann_base}?offset=3"] = {
            "results": [
                {"id": f"_a{i}_1", "title": f"Ann {i}", "body": "<p>body</p>"}
                for i in range(3, 5)
            ],
        }
        with patch.object(rest_crawler, "_MAX_COLLECTION_ITEMS", 5):
            crawler, fetcher = _scripted_crawler(exact_responses, course_id=course_id)
            pages = crawler.crawl()

        self.assertEqual(len([p for p in pages if p.node_type == "announcement"]), 5)
        self.assertNotIn("pagination_truncated", crawler.rest_status)
        self.assertEqual(crawler.rest_status["errors"], [])

    def test_pagination_page_limit_local_http_probe(self) -> None:
        announcement_requests = 0

        class _ProbeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                nonlocal announcement_requests
                if self.path.startswith("/learn/api/public/v1/courses/_1_1/announcements"):
                    n = announcement_requests
                    announcement_requests += 1
                    payload: dict[str, Any] = {
                        "results": [
                            {
                                "id": f"_ann_{n}_1",
                                "title": f"Announcement {n}",
                                "body": "<p>probe</p>",
                            }
                        ],
                    }
                    if n < 1200:
                        payload["paging"] = {
                            "nextPage": f"/learn/api/public/v1/courses/_1_1/announcements?offset={n + 1}"
                        }
                else:
                    payload = {"results": []}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        with local_http_server(_ProbeHandler) as server:
            site = SiteConfig(origin=server.origin)
            fake_browser = MagicMock()
            fake_browser.cookies.return_value = [
                {"name": "BbRouter", "value": "probe-token", "domain": "127.0.0.1", "path": "/", "httpOnly": True, "secure": False},
            ]
            cookie_store = CookieStore(fake_browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookie_store, auth_origin=site.origin, site_config=site)
            with patch.object(rest_crawler, "_REST_CALL_DELAY_SECONDS", 0.0):
                crawler = RestCrawler(fetcher, "_1_1", site_config=site)
                pages = crawler.crawl()

            self.assertTrue(crawler.rest_status.get("pagination_truncated"))
            self.assertEqual(crawler.rest_status.get("truncated_at_page"), rest_crawler._MAX_COLLECTION_PAGES + 1)
            self.assertLessEqual(announcement_requests, rest_crawler._MAX_COLLECTION_PAGES)
            self.assertEqual(announcement_requests, rest_crawler._MAX_COLLECTION_PAGES)
            self.assertEqual(
                len([p for p in pages if p.node_type == "announcement"]),
                rest_crawler._MAX_COLLECTION_PAGES,
            )
