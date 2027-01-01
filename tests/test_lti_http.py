"""Pure-HTTP LTI 1.1/1.3 handshake: cookie scoping, form replay, Panopto/Leganto resolution and fail-closed paths.

Synthetic deployment: Blackboard on ``learn.example.edu``, Panopto on ``video.example.edu``
and Leganto on ``reading.example.edu``; every hop goes through ``httpx.MockTransport``.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import lti_http
from blackboard import panopto_transcripts as pan
from blackboard import providers
from blackboard import reading_lists as rl
from blackboard.browser_backend import SessionRequired
from blackboard.cli_requests import FetchRequest
from blackboard.cookie_store import CookieStore
from blackboard.safe_fetch import FetchError, HttpFetcher
from blackboard.site_config import SiteConfig
from blackboard.sync_models import Page
from http_fixture import mock_response

LEARN = "https://learn.example.edu"
VIDEO = "https://video.example.edu"
READING = "https://reading.example.edu"
GATEWAY = f"{lti_http.DEVELOPER_GATEWAY_ORIGIN}/api/v1/gateway/oidcauth"
LAUNCH = f"{LEARN}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
BB_COOKIE = {"name": "session", "value": "bb-1", "domain": "learn.example.edu", "path": "/", "secure": True}
LIST_ID = "12345678900000001"
LIST_URL = f"{READING}/leganto/nui/lists/{LIST_ID}"
FOLDER_ID = "11111111-2222-3333-4444-555555555555"
FOLDER_PAGE = f"{VIDEO}/Panopto/Pages/List.aspx#folderID={FOLDER_ID}"
SESSIONS_ENDPOINT = f"{VIDEO}/Panopto/Services/Data.svc/GetSessions"


def _xlsx_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", "<workbook/>")
    return buffer.getvalue()


def lti_form(action: str, fields: dict[str, str]) -> bytes:
    inputs = "".join(
        f'<input type="hidden" name="{name}" value="{value}"/>' for name, value in fields.items()
    )
    return (
        f'<!doctype html><html><body><form method="post" action="{action}">{inputs}</form>'
        "</body></html>"
    ).encode("utf-8")


def html_page(body: str) -> bytes:
    return f"<!doctype html><html><body>{body}</body></html>".encode("utf-8")


WEBFORMS_PAGE = html_page(
    '<form method="post" action="/Panopto/Pages/Lti/Launch.aspx?ltiSession=1" id="form1">'
    '<input type="hidden" name="__VIEWSTATE" value="vs-1"/>'
    '<input type="hidden" name="__VIEWSTATEGENERATOR" value="Generator-1"/>'
    '<input type="hidden" name="__EVENTVALIDATION" value="ev-1"/>'
    '<input type="hidden" name="__EVENTTARGET" value=""/>'
    '<input type="hidden" name="__EVENTARGUMENT" value=""/>'
    '<input type="hidden" name="checkedLtiPostMessage" id="checkedLtiPostMessage" value="false"/>'
    '<input type="hidden" name="hiddenInIFrame" id="hiddenInIFrame" value="true"/>'
    "</form>"
)


class FakeBrowser:
    """Cookie source double: returns the session's browser cookies, never does I/O."""

    backend = "ego"

    def __init__(self, cookies: list[dict] | None = None) -> None:
        self._cookies = list(cookies or [])
        self.fetches = 0

    def cookies(self, urls):
        self.fetches += 1
        return [dict(cookie) for cookie in self._cookies]


Route = tuple[str, str, Callable[[httpx.Request], httpx.Response]]


class RecordingTransport:
    """``httpx.MockTransport`` recording every dispatched request; routes match ``(method, url prefix)``
    in order and build a fresh response per request (a scripted stream is consumed once)."""

    def __init__(self, routes: list[Route]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for method, prefix, factory in self.routes:
            if request.method == method and url.startswith(prefix):
                return factory(request)
        raise AssertionError(f"unexpected request dispatched: {request.method} {url}")

    def header(self, index: int, name: str) -> str | None:
        return self.requests[index].headers.get(name)


def _static(status: int, **kwargs) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: mock_response(status, **kwargs)


def leganto_routes() -> list[Route]:
    """Blackboard → LTI 1.3 gateway → Leganto: two auto-submit forms, a cookie-minting redirect, the list."""
    return [
        ("GET", LAUNCH, _static(200, body=lti_form(GATEWAY, {"id_token": "jwt-1", "state": "state-1"}), headers={"Content-Type": "text/html"})),
        ("POST", GATEWAY, _static(200, body=lti_form(f"{READING}/leganto/lti/launch", {"id_token": "jwt-2", "state": "state-1"}), headers={"Content-Type": "text/html"})),
        ("POST", f"{READING}/leganto/lti/launch", _static(302, headers={
            "Location": LIST_URL,
            "Set-Cookie": "leg_sid=minted-1; Path=/; Secure; HttpOnly",
        })),
        ("GET", LIST_URL, _static(200, body=html_page("<h1>Reading list</h1>"), headers={"Content-Type": "text/html"})),
        ("GET", f"{READING}/leganto/rl/files/ris/list/{LIST_ID}", _static(200, body=b"TY  - BOOK\nTI  - One\nER  -\nTY  - JOUR\nTI  - Two\nER  -\n")),
        ("GET", f"{READING}/leganto/rl/files/en/excel/list/{LIST_ID}/true", _static(200, body=_xlsx_bytes())),
    ]


def _sessions_page(pages: dict[int, dict]) -> Callable[[httpx.Request], httpx.Response]:
    def factory(request: httpx.Request) -> httpx.Response:
        page = json.loads(request.content)["queryParameters"]["page"]
        return mock_response(200, body=json.dumps(pages[page]).encode("utf-8"), headers={"Content-Type": "application/json"})
    return factory


def panopto_routes(sessions: dict[int, dict] | None = None) -> list[Route]:
    """Blackboard → LTI 1.3 gateway → Panopto launch (cookie + WebForms page) → postback → folder."""
    routes: list[Route] = [
        ("GET", LAUNCH, _static(200, body=lti_form(GATEWAY, {"id_token": "jwt-1", "state": "state-1"}), headers={"Content-Type": "text/html"})),
        ("POST", GATEWAY, _static(200, body=lti_form(f"{VIDEO}/Panopto/LTI/Launch", {"id_token": "jwt-2", "state": "state-1"}), headers={"Content-Type": "text/html"})),
        ("POST", f"{VIDEO}/Panopto/LTI/Launch", _static(200, body=WEBFORMS_PAGE, headers={
            "Content-Type": "text/html",
            "Set-Cookie": ".ASPXAUTH=minted-auth; Path=/; Secure; HttpOnly",
        })),
        ("POST", f"{VIDEO}/Panopto/Pages/Lti/Launch.aspx", _static(302, headers={"Location": FOLDER_PAGE})),
        ("GET", f"{VIDEO}/Panopto/Pages/List.aspx", _static(200, body=html_page("<h1>Recordings</h1>"), headers={"Content-Type": "text/html"})),
    ]
    if sessions is not None:
        routes.append(("POST", SESSIONS_ENDPOINT, _sessions_page(sessions)))
    return routes


def _panopto_tool_page() -> Page:
    return Page(
        "ultra-lti-_1173_1", "Panopto", None, None, 0, ["Panopto"], "", "",
        external_links=[{"text": "Panopto", "href": LAUNCH, "kind": "lti_launch", "handle": "panopto", "placement_id": "_1173_1"}],
    )


def _make_fetcher(site: SiteConfig, store: CookieStore, transport: RecordingTransport) -> HttpFetcher:
    return HttpFetcher(cookie_store=store, auth_origin=site.origin, site_config=site, transport=transport.transport)


class LtiHttpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def store(self, site: SiteConfig) -> CookieStore:
        return CookieStore(FakeBrowser([BB_COOKIE]), domains=site.cookie_origins())  # type: ignore[arg-type]

    def browser_that_must_not_open(self) -> MagicMock:
        """A cookie provider: reading cookies is its whole job, nothing else may be called on it."""
        browser = MagicMock(spec=["cookies", "close", "backend"])
        browser.backend = "ego"
        return browser

    def assert_only_cookie_reads(self, browser: MagicMock) -> None:
        self.assertTrue(all(name in {"cookies", "close"} for name, _args, _kwargs in browser.method_calls), browser.method_calls)


class LegantoHttpHandshakeTests(LtiHttpTestCase):
    def test_leganto_lti_1_3_two_form_handshake_extracts_list_and_mints_cookies(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        transport = RecordingTransport(leganto_routes())
        store = self.store(site)

        result = lti_http.launch_lti_http(
            LAUNCH, site_config=site, target_origin=READING, cookie_store=store, transport=transport.transport,
        )

        self.assertEqual(result.final_url, LIST_URL)
        self.assertIn("Reading list", result.html)
        self.assertEqual(result.cookies, [{
            "name": "leg_sid", "value": "minted-1", "domain": "reading.example.edu",
            "path": "/", "secure": True, "httpOnly": True, "expires": None,
        }])
        # Cookie scoping: Blackboard's session cookie rides only the Blackboard hop; the gateway
        # and the tool launch carry none; the minted cookie rides the client jar to the list page.
        self.assertEqual(transport.header(0, "Cookie"), "session=bb-1")
        self.assertIsNone(transport.header(1, "Cookie"))
        self.assertIsNone(transport.header(2, "Cookie"))
        self.assertEqual(transport.header(3, "Cookie"), "leg_sid=minted-1")
        # The form posts a browser would make: Origin/Referer name the referring page
        # (origin only once the form targets another origin).
        gateway_post = transport.requests[1]
        self.assertEqual((gateway_post.method, str(gateway_post.url)), ("POST", GATEWAY))
        self.assertEqual(gateway_post.headers["Origin"], LEARN)
        self.assertEqual(gateway_post.headers["Referer"], LEARN)
        self.assertEqual(gateway_post.headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(gateway_post.content.decode()), {"id_token": ["jwt-1"], "state": ["state-1"]})
        tool_post = transport.requests[2]
        self.assertEqual(tool_post.headers["Origin"], lti_http.DEVELOPER_GATEWAY_ORIGIN)
        self.assertEqual(tool_post.headers["Referer"], lti_http.DEVELOPER_GATEWAY_ORIGIN)
        # The store keeps the browser's Blackboard cookies and gains the minted one.
        self.assertEqual(store.cookie_header(LIST_URL), "leg_sid=minted-1")
        self.assertEqual(store.cookie_header(f"{LEARN}/webapps/blackboard/execute/blti/other"), "session=bb-1")

    def test_export_reading_list_downloads_ris_and_excel_without_a_browser(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        transport = RecordingTransport(leganto_routes())
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        browser = self.browser_that_must_not_open()
        store._browser = browser  # type: ignore[assignment]
        tool = rl.ReadingListTool(course_root=self.root / "COMP1001_Course", course_id="_123_1", launch_url=LAUNCH)

        result = rl.export_reading_list(fetcher, tool, site_config=site)

        self.assertEqual(result["status"], "downloaded", result)
        self.assertEqual(result["list_id"], LIST_ID)
        self.assertEqual(result["list_url"], LIST_URL)
        self.assertEqual(result["entry_count"], 2)
        self.assertEqual(result["visible_citation_count"], 0)
        self.assertEqual(result["excel"]["status"], "downloaded")
        self.assertTrue(Path(result["path"]).is_file())
        self.assertTrue(Path(result["excel_path"]).is_file())
        self.assertTrue(Path(result["manifest"]).is_file())
        self.assertEqual(json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))["list_id"], LIST_ID)
        # Both downloads carried the minted Leganto cookie; the provider was never asked for more than cookies.
        downloads = [r for r in transport.requests if "/rl/files/" in str(r.url)]
        self.assertEqual(len(downloads), 2)
        self.assertTrue(all(r.headers.get("Cookie") == "leg_sid=minted-1" for r in downloads))
        browser.cookies.assert_called_once()


class PanoptoHttpHandshakeTests(LtiHttpTestCase):
    def test_panopto_lti_1_3_webforms_postback_lists_sessions_without_a_browser(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        sessions = {
            0: {"Results": [{"DeliveryID": f"delivery-{i:03d}", "SessionName": f"Session {i}"} for i in range(100)], "TotalNumber": 150},
            1: {"Results": [{"DeliveryID": f"delivery-{i:03d}", "SessionName": f"Session {i}"} for i in range(100, 149)]
                + [{"DeliveryID": "delivery-007", "SessionName": "duplicate"}], "TotalNumber": 150},
        }
        transport = RecordingTransport(panopto_routes(sessions))
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)

        links = pan.discover_course_menu_panopto_links(
            self.root, fetcher, course_id="_123_1", pages=[_panopto_tool_page()],
            site_config=site, cookie_store=store,
        )

        self.assertEqual(len(links), 149)
        self.assertEqual(links[0].url, f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-000")
        self.assertEqual(links[0].link_title, "Session 0")
        self.assertEqual(links[0].source_type, "panopto-api-sessions")
        self.assertEqual(len({link.url for link in links}), 149)
        self.assertTrue(all(link.course_root == self.root.resolve() for link in links))
        # The WebForms postback: every hidden input plus the iframe check, same-origin Origin/Referer.
        postback = transport.requests[3]
        self.assertEqual((postback.method, str(postback.url)), ("POST", f"{VIDEO}/Panopto/Pages/Lti/Launch.aspx?ltiSession=1"))
        self.assertEqual(parse_qs(postback.content.decode(), keep_blank_values=True), {
            "__VIEWSTATE": ["vs-1"], "__VIEWSTATEGENERATOR": ["Generator-1"], "__EVENTVALIDATION": ["ev-1"],
            "__EVENTTARGET": ["checkedLtiPostMessage"], "__EVENTARGUMENT": [""],
            "checkedLtiPostMessage": ["true"], "hiddenInIFrame": ["false"],
        })
        self.assertEqual(postback.headers["Origin"], VIDEO)
        self.assertEqual(postback.headers["Referer"], f"{VIDEO}/Panopto/LTI/Launch")
        self.assertEqual(postback.headers.get("Cookie"), ".ASPXAUTH=minted-auth")
        # GetSessions: two pages for the extracted folder, carrying the minted cookie only.
        session_calls = [r for r in transport.requests if str(r.url) == SESSIONS_ENDPOINT]
        self.assertEqual([json.loads(r.content)["queryParameters"] for r in session_calls], [
            {"folderID": FOLDER_ID, "maxResults": 100, "page": 0},
            {"folderID": FOLDER_ID, "maxResults": 100, "page": 1},
        ])
        self.assertTrue(all(r.headers.get("Cookie") == ".ASPXAUTH=minted-auth" for r in session_calls))
        # Cookie scoping across the whole handshake.
        self.assertEqual(transport.header(0, "Cookie"), "session=bb-1")
        self.assertIsNone(transport.header(1, "Cookie"))
        self.assertIsNone(transport.header(2, "Cookie"))
        self.assertEqual(transport.header(4, "Cookie"), ".ASPXAUTH=minted-auth")
        self.assertFalse(any(
            "session=bb-1" in (r.headers.get("Cookie") or "") for r in transport.requests if r.url.host != "learn.example.edu"
        ))
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        self.assertEqual(store.cookie_header(f"{LEARN}/ultra/courses/_123_1/outline"), "session=bb-1")

    def test_direct_viewer_landing_resolves_to_that_recording(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        viewer = f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001"
        routes = panopto_routes()[:2] + [
            ("POST", f"{VIDEO}/Panopto/LTI/Launch", _static(302, headers={"Location": viewer})),
            ("GET", viewer, _static(200, body=html_page("<h1>Lecture</h1>"), headers={"Content-Type": "text/html"})),
        ]
        transport = RecordingTransport(routes)
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        browser = self.browser_that_must_not_open()

        links = pan.resolve_panopto_tool_links(fetcher, self.root, LAUNCH, site_config=site, cookie_store=store)

        self.assertEqual([(link.url, link.source_type) for link in links], [(viewer, "course-menu-current-viewer")])
        self.assert_only_cookie_reads(browser)

    def test_bootstrap_auth_mints_cookies_over_http_first(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        transport = RecordingTransport(panopto_routes())
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        browser = self.browser_that_must_not_open()
        session = SimpleNamespace(transport=lambda: (browser, fetcher))
        ctx = providers.FetchContext(
            root=self.root, tree={"course_id": "_123_1"}, pages=[_panopto_tool_page()], site=site,
            request=FetchRequest(), snapshot="snap-1", session_factory=lambda: session,
        )
        link = pan.PanoptoLink(f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001", course_root=self.root)

        providers.PanoptoProvider().bootstrap_auth(ctx, link)

        self.assertTrue(ctx.panopto_bootstrapped)
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        self.assertEqual(store.cookie_header(f"{LEARN}/ultra/courses/_123_1/outline"), "session=bb-1")
        self.assert_only_cookie_reads(browser)
        self.assertEqual([str(r.url) for r in transport.requests][-1], FOLDER_PAGE)
        # A second bootstrap in the same run is a no-op.
        providers.PanoptoProvider().bootstrap_auth(ctx, link)
        self.assertEqual(len(transport.requests), 5)


class LtiHttpSecurityTests(LtiHttpTestCase):
    def test_form_action_outside_the_allowed_origins_is_refused(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        transport = RecordingTransport([
            ("GET", LAUNCH, _static(200, body=lti_form("https://evil.example/steal", {"id_token": "jwt-1"}), headers={"Content-Type": "text/html"})),
        ])
        with self.assertRaisesRegex(lti_http.LtiHttpError, "outside the allowed origins"):
            lti_http.launch_lti_http(
                LAUNCH, site_config=site, target_origin=READING, cookie_store=self.store(site), transport=transport.transport,
            )
        # Only the Blackboard hop was dispatched; nothing was posted to the untrusted action.
        self.assertEqual([str(r.url) for r in transport.requests], [LAUNCH])

    def test_redirect_outside_the_allowed_origins_is_refused(self) -> None:
        routes = [("GET", LAUNCH, _static(302, headers={"Location": "https://evil.example/"}))]
        transport = RecordingTransport(routes)
        with self.assertRaisesRegex(lti_http.LtiHttpError, "outside the allowed origins"):
            lti_http.launch_lti_http(
                LAUNCH, site_config=SiteConfig(origin=LEARN, leganto_origin=READING), target_origin=READING,
                cookie_store=self.store(SiteConfig(origin=LEARN, leganto_origin=READING)), transport=transport.transport,
            )
        self.assertEqual(len(transport.requests), 1)

    def test_blackboard_cookies_never_reach_the_gateway_or_the_target(self) -> None:
        routes = [
            ("GET", LAUNCH, _static(302, headers={"Location": GATEWAY})),
            ("GET", GATEWAY, _static(302, headers={"Location": LIST_URL})),
            ("GET", LIST_URL, _static(200, body=html_page("<h1>List</h1>"), headers={"Content-Type": "text/html"})),
        ]
        transport = RecordingTransport(routes)
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        result = lti_http.launch_lti_http(
            LAUNCH, site_config=site, target_origin=READING, cookie_store=self.store(site), transport=transport.transport,
        )
        self.assertEqual(result.final_url, LIST_URL)
        self.assertEqual(result.cookies, [])
        self.assertEqual(
            [(r.url.host, r.headers.get("Cookie")) for r in transport.requests],
            [("learn.example.edu", "session=bb-1"), ("developer.blackboard.com", None), ("reading.example.edu", None)],
        )

    def test_sign_in_redirect_and_401_raise_session_required_without_browser_fallback(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING, panopto_origin=VIDEO)
        for status, headers in ((302, {"Location": "/webapps/login/?action=relogin"}), (401, {})):
            with self.subTest(status=status):
                transport = RecordingTransport([("GET", LAUNCH, _static(status, headers=headers))])
                store = self.store(site)
                fetcher = _make_fetcher(site, store, transport)
                self.addCleanup(fetcher.close)
                browser = self.browser_that_must_not_open()
                store._browser = browser  # type: ignore[assignment]
                tool = rl.ReadingListTool(course_root=self.root, course_id="_123_1", launch_url=LAUNCH)
                with self.assertRaises(SessionRequired):
                    rl.resolve_leganto_list(fetcher, tool, site_config=site, cookie_store=store)
                with self.assertRaises(SessionRequired):
                    pan.resolve_panopto_tool_links(fetcher, self.root, LAUNCH, site_config=site, cookie_store=store)
                session = SimpleNamespace(transport=lambda browser=browser, fetcher=fetcher: (browser, fetcher))
                ctx = providers.FetchContext(
                    root=self.root, tree={}, pages=[_panopto_tool_page()], site=site, request=FetchRequest(),
                    snapshot="snap-1", session_factory=lambda session=session: session,
                )
                with self.assertRaises(SessionRequired):
                    providers.PanoptoProvider().bootstrap_auth(
                        ctx, pan.PanoptoLink(f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001", course_root=self.root),
                    )
                self.assert_only_cookie_reads(browser)
                # One GET per attempt (Leganto, Panopto, bootstrap), each stopping at the sign-in hop.
                self.assertEqual(len(transport.requests), 3)

    def test_invalid_launch_url_or_non_https_target_is_refused_before_dispatch(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        store = self.store(site)
        transport = RecordingTransport([])
        for launch_url in (
            f"{READING}/leganto/lti/launch",
            f"{LEARN}/ultra/courses/_123_1/outline",
            "https://learn.example.edu.evil.example/webapps/blackboard/execute/blti/launchPlacement",
            "https://user:pw@learn.example.edu/webapps/blackboard/execute/blti/launchPlacement",
        ):
            with self.subTest(launch_url=launch_url), self.assertRaises(lti_http.LtiHttpError):
                lti_http.launch_lti_http(
                    launch_url, site_config=site, target_origin=READING, cookie_store=store, transport=transport.transport,
                )
        for target_origin in ("http://video.example.edu", "https://video.example.edu/path", "https://user:pw@video.example.edu"):
            with self.subTest(target_origin=target_origin), self.assertRaises(lti_http.LtiHttpError):
                lti_http.launch_lti_http(
                    LAUNCH, site_config=site, target_origin=target_origin, cookie_store=store, transport=transport.transport,
                )
        self.assertEqual(transport.requests, [])

    def test_form_submissions_and_html_size_are_bounded(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        # A page whose launch form posts back to itself never ends the handshake: four posts, then refusal.
        looping = [("GET", LAUNCH, _static(200, body=lti_form(LAUNCH, {"id_token": "jwt-1"}), headers={"Content-Type": "text/html"}))]
        looping.append(("POST", LAUNCH, looping[0][2]))
        transport = RecordingTransport(looping)
        with self.assertRaisesRegex(lti_http.LtiHttpError, "Too many LTI form submissions"):
            lti_http.launch_lti_http(
                LAUNCH, site_config=site, target_origin=READING, cookie_store=self.store(site), transport=transport.transport,
            )
        self.assertEqual([r.method for r in transport.requests], ["GET"] + ["POST"] * 4)
        # An HTML body past the 8 MiB cap is cut off and refused.
        oversized = RecordingTransport([("GET", LAUNCH, _static(200, body=b"<html>" + b"x" * lti_http._MAX_HTML_BYTES, headers={"Content-Type": "text/html"}))])
        with self.assertRaisesRegex(lti_http.LtiHttpError, "exceeds"):
            lti_http.launch_lti_http(
                LAUNCH, site_config=site, target_origin=READING, cookie_store=self.store(site), transport=oversized.transport,
            )

    def test_fetcher_double_without_an_http_transport_disables_the_http_path(self) -> None:
        class Plain:
            pass

        class NotATransport:
            transport = object()

        with self.assertRaises(lti_http.LtiHttpError):
            lti_http.transport_for(Plain())
        with self.assertRaises(lti_http.LtiHttpError):
            lti_http.transport_for(NotATransport())
        network_fetcher = HttpFetcher()
        self.addCleanup(network_fetcher.close)
        self.assertIsNone(lti_http.transport_for(network_fetcher))
        mock = httpx.MockTransport(lambda _request: mock_response(200))
        self.assertIs(lti_http.transport_for(HttpFetcher(transport=mock)), mock)


class LtiHttpFailClosedTests(LtiHttpTestCase):
    """With no browser engine left, an unreplayable handshake simply resolves nothing."""

    def test_leganto_resolves_nothing_on_lti_http_error(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        transport = RecordingTransport([("GET", LAUNCH, _static(302, headers={"Location": "https://evil.example/"}))])
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        tool = rl.ReadingListTool(course_root=self.root, course_id="_123_1", launch_url=LAUNCH)

        self.assertIsNone(rl.resolve_leganto_list(fetcher, tool, site_config=site, cookie_store=store))
        self.assertEqual(
            rl.export_reading_list(fetcher, replace(tool, course_root=self.root), site_config=site, formats=("xlsx",))["status"],
            "failed",
        )
        with patch.object(rl, "resolve_leganto_list", return_value=None):
            failed = rl.export_reading_list(fetcher, tool, site_config=site)
        self.assertEqual(failed, {"course_id": "_123_1", "status": "failed", "reason": "leganto-list-not-resolved"})

    def test_leganto_resolves_nothing_on_a_non_lti_page_and_reads_html_list_ids(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        store = self.store(site)
        tool = rl.ReadingListTool(course_root=self.root, course_id="_123_1", launch_url=LAUNCH)
        # A Blackboard page with no LTI form: nothing can be replayed, so nothing resolves.
        transport = RecordingTransport([("GET", LAUNCH, _static(200, body=html_page("<h1>Course</h1>"), headers={"Content-Type": "text/html"}))])
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        self.assertIsNone(rl.resolve_leganto_list(fetcher, tool, site_config=site, cookie_store=store))
        # A tenant that settles on a course route without a list id: the HTML still names the list.
        course_url = f"{READING}/leganto/nui/course/12345678900000001"
        for page in (
            html_page(f'<script>window.__STATE__ = {{"listId":"{LIST_ID}"}};</script>'),
            html_page(f'<a href="/leganto/nui/lists/{LIST_ID}?section=1">List</a>'),
        ):
            with self.subTest(page=page):
                transport = RecordingTransport([
                    ("GET", LAUNCH, _static(200, body=lti_form(GATEWAY, {"id_token": "jwt-1"}), headers={"Content-Type": "text/html"})),
                    ("POST", GATEWAY, _static(302, headers={"Location": course_url})),
                    ("GET", course_url, _static(200, body=page, headers={"Content-Type": "text/html"})),
                ])
                self.assertEqual(
                    rl.resolve_leganto_list(
                        _make_fetcher(site, store, transport), tool, site_config=site, cookie_store=store,
                    ),
                    (LIST_URL, tool.title, 0),
                )

    def test_panopto_resolves_nothing_when_http_lti_fails_or_the_folder_is_missing(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        cases = {
            "redirect-outside-allowed-origins": [("GET", LAUNCH, _static(302, headers={"Location": "https://evil.example/"}))],
            "non-lti-page": [("GET", LAUNCH, _static(200, body=html_page("<h1>Course</h1>"), headers={"Content-Type": "text/html"}))],
            "landing-page-without-folder-id": panopto_routes()[:3] + [
                ("POST", f"{VIDEO}/Panopto/Pages/Lti/Launch.aspx", _static(200, body=html_page("<h1>Panopto</h1>"), headers={"Content-Type": "text/html"})),
            ],
            "sessions-endpoint-error": panopto_routes() + [("POST", SESSIONS_ENDPOINT, _static(404, body=b"Not Found"))],
        }
        for name, routes in cases.items():
            with self.subTest(case=name):
                transport = RecordingTransport(routes)
                store = self.store(site)
                fetcher = _make_fetcher(site, store, transport)
                self.addCleanup(fetcher.close)
                self.assertEqual(pan.resolve_panopto_tool_links(fetcher, self.root, LAUNCH, site_config=site, cookie_store=store), [])

    def test_bootstrap_auth_requires_a_session_when_http_lti_yields_no_cookies(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        routes = panopto_routes()[:2] + [
            ("POST", f"{VIDEO}/Panopto/LTI/Launch", _static(200, body=html_page("<h1>Panopto</h1>"), headers={"Content-Type": "text/html"})),
        ]
        transport = RecordingTransport(routes)
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        browser = self.browser_that_must_not_open()
        session = SimpleNamespace(transport=lambda: (browser, fetcher))
        ctx = providers.FetchContext(
            root=self.root, tree={}, pages=[_panopto_tool_page()], site=site, request=FetchRequest(),
            snapshot="snap-1", session_factory=lambda: session,
        )
        with self.assertRaises(SessionRequired) as raised:
            providers.PanoptoProvider().bootstrap_auth(
                ctx, pan.PanoptoLink(f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001", course_root=self.root),
            )
        self.assertIn("Panopto session expired", str(raised.exception))
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), "")
        self.assert_only_cookie_reads(browser)

    def test_bootstrap_auth_discovers_course_menu_tools_when_none_are_archived(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        classic_menu = f'<a href="{LAUNCH}">Panopto</a>'
        routes = [
            ("GET", f"{LEARN}/webapps/blackboard/content/courseMenu.jsp?course_id=_123_1", _static(200, body=classic_menu.encode(), headers={"Content-Type": "text/html"})),
            ("GET", f"{LEARN}/learn/api/public/v1/lti/placements?courseId=_123_1&type=Application", _static(404, body=b"Not Found")),
            *panopto_routes(),
        ]
        transport = RecordingTransport(routes)
        store = self.store(site)
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)
        session = SimpleNamespace(transport=lambda: (self.browser_that_must_not_open(), fetcher))
        ctx = providers.FetchContext(
            root=self.root, tree={"course_id": "_123_1"}, pages=[], site=site, request=FetchRequest(),
            snapshot="snap-1", session_factory=lambda: session,
        )
        providers.PanoptoProvider().bootstrap_auth(
            ctx, pan.PanoptoLink(f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001", course_root=self.root),
        )
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        self.assertEqual([str(r.url) for r in transport.requests][:2], [
            f"{LEARN}/webapps/blackboard/content/courseMenu.jsp?course_id=_123_1",
            f"{LEARN}/learn/api/public/v1/lti/placements?courseId=_123_1&type=Application",
        ])

    def test_bootstrap_auth_fails_closed_without_a_session_cookie_store(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        fetcher = SimpleNamespace(cookie_store=None, transport=None)
        session = SimpleNamespace(transport=lambda: (self.browser_that_must_not_open(), fetcher))
        ctx = providers.FetchContext(
            root=self.root, tree={}, pages=[_panopto_tool_page()], site=site, request=FetchRequest(),
            snapshot="snap-1", session_factory=lambda: session,
        )
        with self.assertRaises(RuntimeError) as raised:
            providers.PanoptoProvider().bootstrap_auth(
                ctx, pan.PanoptoLink(f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=delivery-001", course_root=self.root),
            )
        self.assertIn("requires the session cookie store", str(raised.exception))


class LtiHttpUnitTests(LtiHttpTestCase):
    def test_extract_folder_id_prefers_url_parameters_then_html(self) -> None:
        guid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx?folderID={guid}", ""), guid)
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx?folderId={guid}", ""), guid)
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx#folderID={guid}", ""), guid)
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx#folderID=%22{guid}%22", ""), guid)
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx", f'var folder = {{folderID: "{guid}"}};'), guid)
        self.assertEqual(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx", f"#folderId={guid}"), guid)
        self.assertIsNone(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx?folderID=", "nothing here"))
        self.assertIsNone(pan.extract_folder_id(f"{VIDEO}/Panopto/Pages/List.aspx?folderID=<script>", ""))

    def test_fetch_folder_sessions_pages_until_total_and_deduplicates(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        calls: list[dict] = []
        pages = {
            0: {"Results": [{"DeliveryID": "a", "SessionName": "A"}, {"DeliveryID": "b"}], "TotalNumber": 3},
            1: {"Results": [{"DeliveryID": "b", "SessionName": "B again"}, {"DeliveryID": "c", "SessionName": "C"}, {"DeliveryID": ""}], "TotalNumber": 3},
        }

        def post_json(url, payload, *, url_policy):
            self.assertEqual(url, SESSIONS_ENDPOINT)
            self.assertTrue(url_policy(url))
            self.assertFalse(url_policy(f"{LEARN}/Panopto/Services/Data.svc/GetSessions"))
            calls.append(payload)
            return pages[payload["queryParameters"]["page"]]

        fetcher = SimpleNamespace(post_json=post_json)
        links = pan.fetch_folder_sessions(fetcher, FOLDER_ID, root=self.root, site_config=site, max_results=2)
        self.assertEqual([call["queryParameters"] for call in calls], [
            {"folderID": FOLDER_ID, "maxResults": 2, "page": 0},
            {"folderID": FOLDER_ID, "maxResults": 2, "page": 1},
        ])
        self.assertEqual([(link.url, link.link_title, link.source_type) for link in links], [
            (f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=a", "A", "panopto-api-sessions"),
            # The first sighting of a delivery wins; the later duplicate is dropped.
            (f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=b", None, "panopto-api-sessions"),
            (f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=c", "C", "panopto-api-sessions"),
        ])
        # An empty or malformed first page ends paging after one call.
        for payload in ({"Results": []}, {"Results": None}, []):
            with self.subTest(payload=payload):
                calls.clear()
                empty = SimpleNamespace(post_json=lambda *_args, _payload=payload, **_kwargs: calls.append(1) or _payload)
                self.assertEqual(pan.fetch_folder_sessions(empty, FOLDER_ID, root=self.root, site_config=site), [])
                self.assertEqual(len(calls), 1)

    def test_http_fetcher_post_json_sends_json_with_cookies(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        store = self.store(site)
        store.merge([{"name": ".ASPXAUTH", "value": "minted-auth", "domain": "video.example.edu", "path": "/", "secure": True}])
        transport = RecordingTransport([("POST", SESSIONS_ENDPOINT, lambda request: mock_response(
            200, body=json.dumps({"echo": json.loads(request.content), "cookie": request.headers.get("Cookie")}).encode("utf-8"),
        ))])
        fetcher = _make_fetcher(site, store, transport)
        self.addCleanup(fetcher.close)

        payload = fetcher.post_json(SESSIONS_ENDPOINT, {"queryParameters": {"folderID": FOLDER_ID}}, url_policy=lambda url: pan.is_panopto_url(url, site_config=site))

        request = transport.requests[0]
        self.assertEqual(request.headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(request.headers.get("Cookie"), ".ASPXAUTH=minted-auth")
        self.assertEqual(payload, {"echo": {"queryParameters": {"folderID": FOLDER_ID}}, "cookie": ".ASPXAUTH=minted-auth"})
        # A non-Panopto target is refused before dispatch, and a non-JSON reply is a non_json FetchError.
        with self.assertRaises(FetchError):
            fetcher.post_json(f"{LEARN}/learn/api/public/v1/x", {}, url_policy=lambda url: pan.is_panopto_url(url, site_config=site))
        self.assertEqual(len(transport.requests), 1)

    def test_cookie_store_merge_overlays_minted_cookies_onto_the_browser_snapshot(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        browser = FakeBrowser([BB_COOKIE])
        store = CookieStore(browser, domains=site.cookie_origins())  # type: ignore[arg-type]
        store.merge([])
        self.assertEqual(browser.fetches, 0)
        store.merge([
            {"name": "session", "value": "rotated", "domain": "learn.example.edu", "path": "/", "secure": True},
            {"name": ".ASPXAUTH", "value": "minted-auth", "domain": "video.example.edu", "path": "/", "secure": True},
        ])
        self.assertEqual(browser.fetches, 1)
        self.assertEqual(store.cookie_header(f"{LEARN}/ultra/courses/_123_1/outline"), "session=rotated")
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        # The 300 s TTL re-reads the browser, but minted cookies are overlaid again on top of it:
        # a long Panopto/Leganto run never loses its minted cookies mid-run.
        store._cache_at -= 301
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        self.assertEqual(browser.fetches, 2)
        self.assertEqual(store.cookie_header(f"{LEARN}/ultra/courses/_123_1/outline"), "session=rotated")
        # An explicit ``update`` with a fresh browser snapshot is authoritative again (minted cookies
        # live only in this process); an expired minted cookie is dropped from the overlay.
        store.merge([{"name": "short", "value": "v", "domain": "video.example.edu", "path": "/", "expires": 1.0}])
        store._cache_at -= 301
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        store.update([BB_COOKIE])
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), "")
        self.assertEqual(store.cookie_header(f"{LEARN}/"), "session=bb-1")
        store.merge([{"name": ".ASPXAUTH", "value": "minted-auth", "domain": "video.example.edu", "path": "/", "secure": True}])
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), ".ASPXAUTH=minted-auth")
        store.refresh()  # explicit reset drops minted cookies
        self.assertEqual(store.cookie_header(pan.delivery_info_url(site)), "")

    def test_oidc_login_initiation_form_replays_over_http(self) -> None:
        site = SiteConfig(origin=LEARN, leganto_origin=READING)
        store = self.store(site)
        login_url = f"{READING}/lti/v3/login/INST/LMS"
        callback_url = f"{LEARN}/webapps/blackboard/execute/blti/launchPlacement?cmd=oidc"
        launch_target = f"{READING}/lti/v3/launch/INST/LMS"
        transport = RecordingTransport([
            ("GET", LAUNCH, lambda _req: mock_response(302, headers={"Location": login_url})),
            ("GET", login_url, lambda _req: mock_response(
                200,
                headers={"Set-Cookie": "JSESSIONID=init-1; Path=/; Secure"},
                body=lti_form(login_url, {
                    "client_id": "cid-1",
                    "iss": LEARN,
                    "login_hint": "hint-1",
                    "target_link_uri": launch_target,
                    "test_initial_arrival": "true",
                }),
            )),
            ("POST", login_url, lambda _req: mock_response(302, headers={"Location": f"{GATEWAY}?state=s1"})),
            ("GET", GATEWAY, lambda _req: mock_response(307, headers={"Location": callback_url})),
            ("GET", callback_url, lambda _req: mock_response(
                200,
                body=lti_form(launch_target, {"id_token": "jwt-1", "state": "s1"}),
            )),
            ("POST", launch_target, lambda _req: mock_response(
                302,
                headers={
                    "Location": LIST_URL,
                    "Set-Cookie": "JSESSIONID=leg-2; Path=/; Secure; HttpOnly",
                },
            )),
            ("GET", LIST_URL, lambda _req: mock_response(200, body=html_page("<h1>Reading List</h1>"))),
        ])
        result = lti_http.launch_lti_http(
            LAUNCH,
            site_config=site,
            target_origin=READING,
            cookie_store=store,
            transport=transport.transport,
        )
        self.assertEqual(result.final_url, LIST_URL)
        self.assertEqual(store.cookie_header(LIST_URL), "JSESSIONID=leg-2")

    def test_lti_handoff_form_wins_over_an_embedded_webforms_postback(self) -> None:
        html = (
            WEBFORMS_PAGE.decode("utf-8")
            .replace("</form>", "<input type=\"hidden\" name=\"id_token\" value=\"jwt-1\"/></form>")
        )
        auto = lti_http._auto_submit_form(html)
        self.assertIsNotNone(auto)
        form, postback = auto  # type: ignore[misc]
        self.assertFalse(postback)
        self.assertEqual(form.inputs["id_token"], "jwt-1")
        # Without the LTI inputs the same page is Panopto's iframe/postMessage postback.
        form, postback = lti_http._auto_submit_form(WEBFORMS_PAGE.decode("utf-8"))  # type: ignore[misc]
        self.assertTrue(postback)

    def test_minted_cookies_never_target_the_blackboard_host(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        with httpx.Client() as client:
            client.cookies.set("session", "bb-1", domain="learn.example.edu")
            client.cookies.set(".ASPXAUTH", "minted", domain="video.example.edu")
            minted = lti_http._minted_cookies(client, VIDEO, site)
            self.assertEqual([cookie["name"] for cookie in minted], [".ASPXAUTH"])
            # Even a misconfigured target on the Blackboard host itself mints nothing.
            self.assertEqual(lti_http._minted_cookies(client, LEARN, site), [])

    def test_fetch_folder_sessions_unwraps_wcf_d_envelope(self) -> None:
        site = SiteConfig(origin=LEARN, panopto_origin=VIDEO)
        pages = {
            0: {"d": {"Results": [{"DeliveryID": "vid-1", "SessionName": "Week 1"}], "TotalNumber": 2}},
            1: {"d": {"Results": [{"DeliveryID": "vid-2", "SessionName": "Week 2"}], "TotalNumber": 2}},
        }
        fetcher = SimpleNamespace(
            post_json=lambda _url, payload, **_kwargs: pages[payload["queryParameters"]["page"]],
        )
        links = pan.fetch_folder_sessions(fetcher, FOLDER_ID, root=self.root, site_config=site, max_results=1)
        self.assertEqual(
            [(link.url, link.link_title) for link in links],
            [
                (f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=vid-1", "Week 1"),
                (f"{VIDEO}/Panopto/Pages/Viewer.aspx?id=vid-2", "Week 2"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
