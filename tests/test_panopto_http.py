from __future__ import annotations

import contextlib
import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import course_service as svc
from blackboard import panopto_transcripts as pan
from blackboard import providers
from blackboard.cli_requests import FetchRequest
from blackboard.cookie_store import CookieStore
from blackboard.safe_fetch import FetchError, HttpFetcher
from blackboard.site_config import SiteConfig
from blackboard.sync_models import Page
from site_fixture import EXAMPLE_SITE


def _fetch_request(**overrides) -> FetchRequest:
    fields = {
        "dry_run": False,
        "kinds": ("panopto",),
        "assets": None,
        "url": None,
        "out": None,
        "refresh": False,
        **overrides,
    }
    return FetchRequest(**fields)


def _sample_delivery(video_id: str, languages: tuple[str, ...] = ("en-AU", "zh-CN")) -> dict:
    return {
        "Delivery": {
            "SessionName": f"Lecture {video_id}",
            "Duration": 120.5,
            "SessionStartTime": "2026-03-01T10:00:00Z",
            "AvailableCaptions": [{"Language": lang} for lang in languages],
        }
    }


def _sample_captions(video_id: str, language: str) -> list[dict]:
    return [
        {"Caption": f"Hello {video_id} ({language})", "Time": 0.0, "CaptionDuration": 2.5},
        {"Caption": f"Topic {video_id} ({language})", "Time": 2.5, "CaptionDuration": 3.0},
    ]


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
        patch.object(time, "sleep", side_effect=sleep) as sleep_mock,
        patch.object(time, "monotonic", side_effect=lambda: now[0]),
    ):
        yield sleep_mock, now


class PanoptoFormBodyAndArtifactTests(unittest.TestCase):
    def test_delivery_form_body_matches_delivery_script_for_id_and_tid(self) -> None:
        # Delivery metadata bodies
        self.assertEqual(
            pan.delivery_form_body("abc-123/45", is_tid=False),
            "deliveryId=abc-123%2F45&isEmbed=true&responseType=json",
        )
        self.assertEqual(
            pan.delivery_form_body("tid-123/45", is_tid=True),
            "&tid=tid-123%2F45&isLiveNotes=false&refreshAuthCookie=true"
            "&isActiveBroadcast=false&isEditing=false&isKollectiveAgentInstalled=false"
            "&isEmbed=false&responseType=json",
        )
        # Caption bodies
        self.assertEqual(
            pan.delivery_form_body("abc-123", is_tid=False, language="en-AU"),
            "deliveryId=abc-123&getCaptions=true&language=en-AU&responseType=json",
        )
        self.assertEqual(
            pan.delivery_form_body("tid-123", is_tid=True, language="English (UK)"),
            "tid=tid-123&getCaptions=true&language=English%20(UK)&responseType=json",
        )

    def test_fetch_delivery_info_produces_byte_identical_save_transcripts_artifacts(self) -> None:
        fixed_now = "2026-04-01T00:00:00+00:00"
        for case_name, languages in (("multi-language", ("en-AU", "es-ES")), ("captionless", ())):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root_a = Path(tmp) / "a"
                root_b = Path(tmp) / "b"
                url = "https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=rec-42"
                link_a = pan.PanoptoLink(url, course_root=root_a, link_title="Week 1")
                link_b = pan.PanoptoLink(url, course_root=root_b, link_title="Week 1")

                delivery = _sample_delivery("rec-42", languages=languages)
                legacy_payload = {
                    "ok": True,
                    "delivery": delivery,
                    "captions": [
                        {"language": lang, "content": _sample_captions("rec-42", lang)}
                        for lang in languages
                    ],
                }

                def fake_post(endpoint: str, body: str, **kwargs):
                    self.assertEqual(
                        endpoint,
                        "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx",
                    )
                    qs = parse_qs(body)
                    if qs.get("getCaptions") == ["true"]:
                        return _sample_captions("rec-42", qs["language"][0])
                    return delivery

                fetcher = SimpleNamespace(post_form_json=fake_post)
                http_payload = pan.fetch_delivery_info(fetcher, link_b, site_config=EXAMPLE_SITE)
                self.assertEqual(http_payload, legacy_payload)

                with patch.object(pan, "utc_now_iso", return_value=fixed_now), \
                     patch("blackboard.archive_io.utc_now_iso", return_value=fixed_now):
                    res_a = pan.save_transcripts(link_a, legacy_payload, site_config=EXAMPLE_SITE)
                    res_b = pan.save_transcripts(link_b, http_payload, site_config=EXAMPLE_SITE)

                self.assertEqual(res_a["status"], "downloaded" if languages else "no-captions")
                self.assertEqual(res_b["status"], res_a["status"])

                files_a = sorted(p.relative_to(root_a) for p in root_a.rglob("*") if p.is_file())
                files_b = sorted(p.relative_to(root_b) for p in root_b.rglob("*") if p.is_file())
                self.assertEqual(files_a, files_b)
                for rel in files_a:
                    bytes_a = (root_a / rel).read_bytes().replace(str(root_a).encode(), b"<ROOT>")
                    bytes_b = (root_b / rel).read_bytes().replace(str(root_b).encode(), b"<ROOT>")
                    self.assertEqual(bytes_a, bytes_b, f"Mismatch in {rel}")

    def test_malformed_delivery_and_available_captions_do_not_crash_acquisition(self) -> None:
        from blackboard.resource_store import Store

        malformed_payloads: list[tuple[str, dict]] = [
            ("delivery-null", {"Delivery": None}),
            ("delivery-list", {"Delivery": ["unexpected"]}),
            ("delivery-str", {"Delivery": "unexpected"}),
            ("delivery-int", {"Delivery": 42}),
            ("captions-int", {"Delivery": {"AvailableCaptions": 1}}),
            ("captions-bool", {"Delivery": {"AvailableCaptions": True}}),
            ("captions-str", {"Delivery": {"AvailableCaptions": "en-AU"}}),
            ("captions-dict", {"Delivery": {"AvailableCaptions": {"Language": "en-AU"}}}),
        ]

        for case_name, payload in malformed_payloads:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                url = f"{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id={case_name}"
                link = pan.PanoptoLink(url, course_root=root, link_title="Week 2", page_title="Lectures")
                calls: list[str] = []

                def fake_post(endpoint: str, body: str, **kwargs):
                    calls.append(body)
                    return payload

                fetcher = SimpleNamespace(post_form_json=fake_post)

                with Store(root, create=True) as store:
                    key = store.asset("panopto", url)
                    with store.acquisition(key, "snap-1") as acq:
                        stage_link = pan.PanoptoLink(
                            url,
                            course_root=acq.stage,
                            link_title=link.link_title,
                            page_title=link.page_title,
                        )
                        data = pan.fetch_delivery_info(fetcher, link, site_config=EXAMPLE_SITE)
                        acq.result = pan.save_transcripts(stage_link, data, site_config=EXAMPLE_SITE)

                    self.assertIsNotNone(acq.outcome)
                    assert acq.outcome is not None
                    self.assertEqual(acq.outcome["status"], "no-captions")
                    # Malformed AvailableCaptions must never trigger caption POST requests.
                    self.assertEqual(len(calls), 1)
                    # Attempt must be settled, never left stuck in 'running'.
                    self.assertEqual(store.pending_ids(), [])
                    state = json.loads((root / "_blackboard" / "state.json").read_text(encoding="utf-8"))
                    self.assertNotIn("pending", state["resources"][key])

                summary = pan.safe_delivery_summary(payload)
                self.assertEqual(summary["caption_languages"], [])

    def test_save_transcripts_handles_non_dict_delivery_non_list_captions_and_title_fallbacks(self) -> None:
        url = f"{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-fallback"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = pan.PanoptoLink(url, course_root=root, link_title="", page_title="Page Title")
            res = pan.save_transcripts(
                link,
                {"ok": True, "delivery": ["not-a-dict"], "captions": "not-a-list"},
                site_config=EXAMPLE_SITE,
            )
            self.assertEqual(res["status"], "no-captions")
            self.assertIn("Page Title", Path(res["out_dir"]).name)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = pan.PanoptoLink(url, course_root=root, link_title="", page_title="")
            res = pan.save_transcripts(
                link,
                {
                    "ok": True,
                    "delivery": {"Delivery": {"SessionName": 123, "Title": "   "}},
                    "captions": ["not-a-dict", None],
                },
                site_config=EXAMPLE_SITE,
            )
            self.assertEqual(res["status"], "no-captions")
            self.assertIn("rec-fallback", Path(res["out_dir"]).name)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = pan.PanoptoLink(url, course_root=root, link_title="Link Title")
            res = pan.save_transcripts(
                link,
                {"ok": False, "delivery": "not-a-dict", "captions": []},
                site_config=EXAMPLE_SITE,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["reason"], "delivery-error")


class PanoptoBatchAndBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _capture_course(
        self,
        site: SiteConfig,
        links: list[str],
        *,
        include_lti_tool: bool = False,
        cache_discovery: bool = False,
    ) -> None:
        ext_links = [{"href": u, "text": f"Recording {i}"} for i, u in enumerate(links, 1)]
        if include_lti_tool:
            ext_links.append({
                "text": "Panopto",
                "href": f"{site.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1",
                "kind": "lti_launch",
                "handle": "panopto",
                "placement_id": "_1173_1",
            })
        page = Page(
            "_1_1",
            "Lectures",
            None,
            None,
            0,
            ["Lectures"],
            f"{site.origin}/ultra/courses/_1_1/outline",
            "Course lectures",
            [],
            [],
            ext_links,
            [],
        )
        captured = svc.capture(
            self.root,
            "_1_1",
            None,
            pages=[page],
            source_status={"rest": {"errors": []}},
            site_config=site,
        )
        if cache_discovery:
            from blackboard.resource_store import Store
            from blackboard.ultra_content import canonical_ultra_course_url

            with Store(self.root, create=True) as db:
                dkey = db.asset("panopto-discovery", canonical_ultra_course_url("_1_1", site_config=site))
                attempt = db.start(dkey, captured["snapshot"])
                db.finish(attempt, "complete", {"links": []})

    def _start_panopto_server(self, *, auth_mode: str = "valid"):
        """Start a local HTTP/1.1 Keep-Alive server mimicking DeliveryInfo.aspx."""
        state = {
            "auth_mode": auth_mode,
            "requests": 0,
            "cookies_seen": [],
            "lock": threading.Lock(),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                cookie = self.headers.get("Cookie") or ""
                with state["lock"]:
                    state["requests"] += 1
                    state["cookies_seen"].append(cookie)
                    mode = state["auth_mode"]

                if mode == "401" and "fresh-panopto" not in cookie:
                    body = b"Unauthorized"
                    self.send_response(401)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if mode == "redirect" and "fresh-panopto" not in cookie:
                    self.send_response(302)
                    self.send_header("Location", "https://sso.example.edu/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode == "html-login" and "fresh-panopto" not in cookie:
                    body = b"<!doctype html><html><body>Sign in</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if mode == "error-code" and "fresh-panopto" not in cookie:
                    body = json.dumps({"ErrorCode": 2, "ErrorMessage": "User is not logged in"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                qs = parse_qs(raw)
                vid = (qs.get("deliveryId") or qs.get("tid") or [""])[0]
                if vid == "http-403-rec":
                    body = b"Forbidden"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if vid == "missing-rec":
                    payload = {"ErrorCode": 1, "ErrorMessage": "Delivery not found"}
                elif vid == "forbidden-msg-rec":
                    payload = {"ErrorCode": 403, "ErrorMessage": "Forbidden: viewer permission required"}
                elif vid == "access-denied-rec":
                    payload = {"ErrorCode": 2, "ErrorMessage": "Access denied for this recording"}
                elif vid == "no-access-rec":
                    payload = {"ErrorCode": 2, "ErrorMessage": "You do not have access to this video"}
                elif qs.get("getCaptions") == ["true"]:
                    payload = _sample_captions(vid, qs["language"][0])
                else:
                    payload = _sample_delivery(vid, languages=("en-AU", "zh-CN"))
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port, state

    def test_warm_cookies_12_recordings_zero_browser_calls_and_zero_sleep(self) -> None:
        """Regression test: 12 recordings with warm cookies make 0 browser/sleep calls."""
        server, port, state = self._start_panopto_server(auth_mode="valid")
        try:
            site = SiteConfig(
                origin="https://learn.example.edu",
                panopto_origin=f"http://127.0.0.1:{port}",
            )
            links = [
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-{i:02d}"
                for i in range(1, 13)
            ]
            self._capture_course(site, links)

            browser = MagicMock()
            browser.open.side_effect = AssertionError("browser.open must not be called on warm cookies")
            browser.eval_json.side_effect = AssertionError("browser.eval_json must not be called")
            browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": "warm-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            cookies = CookieStore(browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
            session = SimpleNamespace(
                transport=lambda: (browser, fetcher),
                refresh_credentials=MagicMock(),
            )
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                     patch.object(providers.time, "sleep", side_effect=AssertionError("time.sleep must not be called")):
                    result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
            finally:
                fetcher.close()

            self.assertTrue(result["complete"], result)
            self.assertEqual(len(result["results"]), 12)
            self.assertTrue(all(r["status"] == "downloaded" for r in result["results"]))
            # 12 metadata POSTs + 24 caption POSTs = 36 HTTP POSTs over Keep-Alive.
            self.assertEqual(state["requests"], 36)
            browser.open.assert_not_called()
            browser.eval_json.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()

    def test_expand_refreshes_credentials_after_live_discovery(self) -> None:
        site = EXAMPLE_SITE
        self._capture_course(site, [])
        discovered = [
            pan.PanoptoLink(
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=live-1",
                course_root=self.root,
                link_title="Live Lecture",
            )
        ]
        events: list[str] = []
        browser = MagicMock()
        fetcher = SimpleNamespace(
            cookie_store=None,
            post_form_json=MagicMock(side_effect=[
                _sample_delivery("live-1", languages=("en-AU",)),
                _sample_captions("live-1", "en-AU"),
            ]),
        )

        def discover(*args, **kwargs):
            events.append("discover")
            return discovered

        def refresh():
            events.append("refresh")

        session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=refresh)
        with patch.object(pan, "discover_course_menu_panopto_links", side_effect=discover):
            result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
        self.assertTrue(result["complete"], result)
        self.assertEqual(events, ["discover", "refresh"])

    def test_missing_cookies_bootstraps_once_across_12_recordings(self) -> None:
        server, port, state = self._start_panopto_server(auth_mode="401")
        try:
            site = SiteConfig(
                origin="https://learn.example.edu",
                panopto_origin=f"http://127.0.0.1:{port}",
            )
            links = [
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-{i:02d}"
                for i in range(1, 13)
            ]
            self._capture_course(site, links, cache_discovery=True)

            cookie_jar = {"items": []}  # No Panopto cookies initially.
            browser = MagicMock()
            browser.cookies.side_effect = lambda urls: list(cookie_jar["items"])

            def fake_open(url: str):
                cookie_jar["items"] = [
                    {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
                ]

            browser.open.side_effect = fake_open
            cookies = CookieStore(browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
            refresh_calls = 0

            def refresh():
                nonlocal refresh_calls
                refresh_calls += 1
                cookies.refresh()

            session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=refresh)
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                     patch.object(providers.time, "sleep") as sleep_mock:
                    result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
            finally:
                fetcher.close()

            self.assertTrue(result["complete"], result)
            self.assertEqual(len(result["results"]), 12)
            self.assertEqual(browser.open.call_count, 1)
            self.assertEqual(refresh_calls, 1)
            # The navigation minted the cookies: the first read ends the bootstrap.
            self.assertEqual(sleep_mock.call_count, 0)
            self.assertEqual(state["requests"], 36)
        finally:
            server.shutdown()
            server.server_close()

    def test_expired_cookies_bootstrap_once_for_all_auth_failure_modes(self) -> None:
        for mode in ("401", "redirect", "html-login", "error-code"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp)
                server, port, state = self._start_panopto_server(auth_mode=mode)
                try:
                    site = SiteConfig(
                        origin="https://learn.example.edu",
                        panopto_origin=f"http://127.0.0.1:{port}",
                    )
                    links = [
                        f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-{i:02d}"
                        for i in range(1, 13)
                    ]
                    self._capture_course(site, links, include_lti_tool=True, cache_discovery=True)

                    # Start with stale/expired Panopto cookies.
                    cookie_jar = {
                        "items": [
                            {"name": ".ASPXAUTH", "value": "stale-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
                        ]
                    }
                    browser = MagicMock()
                    browser.cookies.side_effect = lambda urls: list(cookie_jar["items"])

                    def fake_open(url: str):
                        cookie_jar["items"] = [
                            {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
                        ]

                    browser.open.side_effect = fake_open
                    cookies = CookieStore(browser, domains=site.cookie_origins())
                    fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
                    refresh_mock = MagicMock(side_effect=cookies.refresh)
                    session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=refresh_mock)
                    try:
                        with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                             patch.object(providers.time, "sleep"):
                            result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
                    finally:
                        fetcher.close()

                    self.assertTrue(result["complete"], result)
                    self.assertEqual(len(result["results"]), 12)
                    self.assertEqual(browser.open.call_count, 1)
                    self.assertEqual(refresh_mock.call_count, 1)
                finally:
                    server.shutdown()
                    server.server_close()

    def test_unrecoverable_session_expiry_raises_session_required_and_halts_batch(self) -> None:
        server, port, state = self._start_panopto_server(auth_mode="401")
        try:
            site = SiteConfig(
                origin="https://learn.example.edu",
                panopto_origin=f"http://127.0.0.1:{port}",
            )
            links = [
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-{i:02d}"
                for i in range(1, 5)
            ]
            self._capture_course(site, links)

            browser = MagicMock()
            # Bootstrap never mints a valid cookie.
            browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": "still-expired", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            cookies = CookieStore(browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
            session = SimpleNamespace(
                transport=lambda: (browser, fetcher),
                refresh_credentials=cookies.refresh,
            )
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                     virtual_clock() as (sleep_mock, clock):
                    result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
            finally:
                fetcher.close()

            self.assertFalse(result["complete"])
            self.assertEqual(result["outcome"], "needs-action")
            self.assertEqual(len(result["results"]), 1)
            self.assertTrue(result["results"][0]["needs_action"])
            self.assertEqual(browser.open.call_count, 1)
            # Bootstrap polled the unchanged cookies for at most 2 s, then handed the failure back.
            self.assertEqual(clock[0], 2.0)
            self.assertEqual(sleep_mock.call_count, 8)
            # Only 2 HTTP requests (initial attempt + post-bootstrap retry) for rec-01; none for rec-02..04.
            self.assertEqual(state["requests"], 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_recording_level_delivery_error_reports_reason_without_needs_action(self) -> None:
        server, port, _ = self._start_panopto_server(auth_mode="valid")
        try:
            site = SiteConfig(
                origin="https://learn.example.edu",
                panopto_origin=f"http://127.0.0.1:{port}",
            )
            links = [
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=missing-rec",
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=good-rec",
            ]
            self._capture_course(site, links)

            browser = MagicMock()
            browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": "warm-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            cookies = CookieStore(browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
            session = SimpleNamespace(
                transport=lambda: (browser, fetcher),
                refresh_credentials=cookies.refresh,
            )
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                     patch.object(providers.time, "sleep"):
                    result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
            finally:
                fetcher.close()

            self.assertFalse(result["complete"])
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(len(result["results"]), 2)
            self.assertEqual(result["results"][0]["status"], "failed")
            self.assertFalse(result["results"][0].get("needs_action", False))
            self.assertEqual(result["results"][0]["result"]["reason"], "Delivery not found")
            self.assertEqual(result["results"][1]["status"], "downloaded")
            browser.open.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()

    def test_permission_denied_403_and_messages_do_not_halt_batch(self) -> None:
        server, port, _ = self._start_panopto_server(auth_mode="valid")
        try:
            site = SiteConfig(
                origin="https://learn.example.edu",
                panopto_origin=f"http://127.0.0.1:{port}",
            )
            links = [
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=http-403-rec",
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=forbidden-msg-rec",
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=access-denied-rec",
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=no-access-rec",
                f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=good-rec",
            ]
            self._capture_course(site, links, cache_discovery=True)

            browser = MagicMock()
            browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": "warm-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            cookies = CookieStore(browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
            session = SimpleNamespace(
                transport=lambda: (browser, fetcher),
                refresh_credentials=cookies.refresh,
            )
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]), \
                     patch.object(providers.time, "sleep"):
                    result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
            finally:
                fetcher.close()

            self.assertFalse(result["complete"])
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(len(result["results"]), 5)
            expected_reasons = (
                "Forbidden",
                "Forbidden: viewer permission required",
                "Access denied for this recording",
                "You do not have access to this video",
            )
            for idx, expected_reason in enumerate(expected_reasons):
                row = result["results"][idx]
                self.assertEqual(row["status"], "failed", row)
                self.assertFalse(row.get("needs_action", False), row)
                self.assertIn(expected_reason, row["result"]["reason"])
            self.assertEqual(result["results"][4]["status"], "downloaded")
            browser.open.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()

    def test_auth_error_classification_distinguishes_401_from_403_and_permission_denials(self) -> None:
        self.assertTrue(pan._is_auth_fetch_error(FetchError("Unauthorized", http_status=401)))
        self.assertTrue(pan._is_auth_fetch_error(FetchError("Redirect target rejected by site policy")))
        self.assertTrue(pan._is_auth_fetch_error(FetchError("non-JSON response from Panopto")))
        self.assertFalse(pan._is_auth_fetch_error(FetchError("Forbidden", http_status=403)))

        self.assertTrue(pan._is_auth_delivery_error({"ErrorCode": 401, "ErrorMessage": "Unauthorized"}))
        self.assertTrue(pan._is_auth_delivery_error({"ErrorCode": 2, "ErrorMessage": "Session expired, please sign in"}))
        self.assertTrue(pan._is_auth_delivery_error({"ErrorCode": 2, "ErrorMessage": "Authentication required"}))
        self.assertFalse(pan._is_auth_delivery_error({"ErrorCode": 403, "ErrorMessage": "Forbidden"}))
        self.assertFalse(pan._is_auth_delivery_error({"ErrorCode": 2, "ErrorMessage": "Access denied"}))
        self.assertFalse(pan._is_auth_delivery_error({"ErrorCode": 2, "ErrorMessage": "You do not have access"}))


class PanoptoPollingTests(unittest.TestCase):
    """Page reads and the auth bootstrap poll at short intervals; none sleeps blind."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.site = EXAMPLE_SITE
        self.launch_url = f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        self.iframe_url = f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1&from=lti"
        self.viewer_url = f"{self.site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=abc-123"
        self.recording_url = f"{self.site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-1"

    @staticmethod
    def _browser(*reads: dict) -> SimpleNamespace:
        """A browser whose page reads come from ``reads``; one more read fails the test."""
        return SimpleNamespace(open=MagicMock(), goto=MagicMock(), eval_json=MagicMock(side_effect=list(reads)))

    def _launch_page(self) -> dict:
        return {"url": self.launch_url, "title": "Panopto", "links": [], "iframes": [self.iframe_url]}

    def _resolve(self, browser: SimpleNamespace) -> list[pan.PanoptoLink]:
        return pan.resolve_panopto_tool_links(
            browser, self.root, self.launch_url, wait_seconds=2, retry_count=2, site_config=self.site,
        )

    def _discover(self, browser: SimpleNamespace, pages: list[Page] | None = None) -> list[pan.PanoptoLink]:
        return pan.discover_course_menu_panopto_links(
            self.root, browser, wait_seconds=2, retry_count=2, course_id="_1_1",
            pages=pages or [], site_config=self.site,
        )

    def test_tool_link_first_read_answers_without_sleep_or_second_read(self) -> None:
        browser = self._browser({"url": self.viewer_url, "title": "Lecture 1", "links": []})
        with virtual_clock() as (sleep, _clock):
            links = self._resolve(browser)
        self.assertEqual([(link.url, link.source_type) for link in links],
                         [(self.viewer_url, "course-menu-current-viewer")])
        self.assertEqual(browser.eval_json.call_count, 1)
        browser.goto.assert_not_called()
        sleep.assert_not_called()

    def test_tool_link_enters_lti_iframe_then_polls_at_short_intervals(self) -> None:
        pending = {"url": self.iframe_url, "title": "", "links": []}
        settled = {"url": self.iframe_url, "title": "Recordings",
                   "links": [{"text": "Lecture 1", "href": self.recording_url}]}
        browser = self._browser(self._launch_page(), pending, settled)
        with virtual_clock() as (sleep, _clock):
            links = self._resolve(browser)
        browser.goto.assert_called_once_with(self.iframe_url)
        self.assertEqual(browser.eval_json.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [pan.POLL_INTERVAL_SECONDS])
        self.assertEqual([(link.url, link.link_title, link.source_type) for link in links],
                         [(self.recording_url, "Lecture 1", "course-menu-recordings")])

    def test_tool_link_unsettled_page_stops_at_budget_without_trailing_sleep(self) -> None:
        launch = self._launch_page()
        launch["iframes"] = []  # nothing to navigate into; the launch page never settles
        browser = self._browser(*[launch] * 40)
        with virtual_clock() as (sleep, clock):
            links = self._resolve(browser)
        self.assertEqual(links, [])
        # One read per 0.25 s inside the 4 s budget (2 s x 2 retries), then the first read; no sleep after the last.
        self.assertEqual(clock[0], 4.0)
        self.assertEqual(browser.eval_json.call_count, 18)
        self.assertEqual(sleep.call_count, 16)

    def test_menu_tools_are_polled_within_the_former_single_wait(self) -> None:
        menu = {"courseId": "_1_1", "panoptoTools": [{"text": "Panopto", "href": self.launch_url}]}
        browser = self._browser({"courseId": "_1_1", "panoptoTools": []}, menu)
        with (
            virtual_clock() as (sleep, _clock),
            patch.object(pan, "resolve_panopto_tool_links",
                         return_value=[pan.PanoptoLink(self.recording_url, course_root=self.root)]) as resolve,
        ):
            links = self._discover(browser)
        browser.open.assert_called_once_with(f"{self.site.origin}/ultra/courses/_1_1/outline")
        self.assertEqual(browser.eval_json.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [pan.POLL_INTERVAL_SECONDS])
        resolve.assert_called_once()
        self.assertEqual([link.url for link in links], [self.recording_url])

    def test_menu_without_panopto_tool_costs_only_the_former_single_wait(self) -> None:
        browser = self._browser(*[{"courseId": "_1_1", "panoptoTools": []}] * 20)
        with virtual_clock() as (sleep, clock):
            links = self._discover(browser)
        self.assertEqual(links, [])
        self.assertEqual(clock[0], 2.0)
        self.assertEqual(browser.eval_json.call_count, 9)
        self.assertEqual(sleep.call_count, 8)

    def test_archived_tools_skip_the_menu_poll(self) -> None:
        page = Page(
            "ultra-lti-_1173_1", "Panopto", None, None, 0, ["Panopto"], "", "",
            external_links=[{"text": "Panopto", "href": self.launch_url,
                             "kind": "lti_launch", "handle": "panopto", "placement_id": "_1173_1"}],
        )
        browser = self._browser()  # any page read would fail the test
        with patch.object(pan, "resolve_panopto_tool_links", return_value=[]) as resolve:
            links = self._discover(browser, pages=[page])
        self.assertEqual(links, [])
        browser.open.assert_not_called()
        browser.eval_json.assert_not_called()
        resolve.assert_called_once()

    def _bootstrap(
        self, before: str, *, minted: str | None = None, cookie_store: bool = True,
    ) -> tuple[SimpleNamespace, MagicMock, MagicMock, list[float]]:
        """Run one bootstrap whose cookies read as ``before`` and turn into ``minted`` on navigation."""
        jar = {"value": before}

        def open_recording(url: str) -> None:
            self.assertEqual(url, self.viewer_url)
            if minted is not None:
                jar["value"] = minted

        browser = SimpleNamespace(open=MagicMock(side_effect=open_recording))
        store = SimpleNamespace(cookie_header=MagicMock(side_effect=lambda _url: jar["value"]))
        fetcher = SimpleNamespace(cookie_store=store if cookie_store else None)
        refresh = MagicMock()
        session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=refresh)
        ctx = providers.FetchContext(root=self.root, tree={}, pages=[], site=self.site, request=FetchRequest(),
                                     snapshot="snap-1", session_factory=lambda: session)
        with virtual_clock() as (sleep, clock):
            providers.PanoptoProvider().bootstrap_auth(ctx, pan.PanoptoLink(self.viewer_url, course_root=self.root))
        return browser, refresh, sleep, clock

    def test_bootstrap_leaves_once_the_navigation_mints_cookies(self) -> None:
        # Cookies absent before, or stale before: the first read after the navigation ends the wait.
        for before in ("", ".ASPXAUTH=stale"):
            with self.subTest(before=before):
                _browser, refresh, sleep, _clock = self._bootstrap(before, minted=".ASPXAUTH=fresh")
                refresh.assert_called_once()
                sleep.assert_not_called()

    def test_bootstrap_gives_up_after_two_seconds_when_cookies_do_not_turn_over(self) -> None:
        _browser, refresh, sleep, clock = self._bootstrap(".ASPXAUTH=still-expired")
        # One cookie read per 0.25 s up to the 2 s cap; no sleep after the last read.
        self.assertEqual(refresh.call_count, 9)
        self.assertEqual(clock[0], 2.0)
        self.assertEqual(sleep.call_count, 8)

    def test_bootstrap_without_cookie_store_does_not_wait(self) -> None:
        _browser, refresh, sleep, _clock = self._bootstrap("", cookie_store=False)
        refresh.assert_called_once()
        sleep.assert_not_called()


class PanoptoCaptionTimestampSafetyTests(unittest.TestCase):
    MALFORMED_ROWS: list[dict[str, object]] = [
        {"Caption": "NaN time", "Time": "NaN", "CaptionDuration": 1.0},
        {"Caption": "NaN duration", "Time": 1.0, "CaptionDuration": "NaN"},
        {"Caption": "Inf time", "Time": "Infinity", "CaptionDuration": 1.0},
        {"Caption": "NegInf time", "Time": "-Infinity", "CaptionDuration": 1.0},
        {"Caption": "Inf duration", "Time": 1.0, "CaptionDuration": "Infinity"},
        {"Caption": "NegInf duration", "Time": 1.0, "CaptionDuration": "-Infinity"},
        {"Caption": "Negative start", "Time": -1.5, "CaptionDuration": 2.0},
        {"Caption": "Negative duration", "Time": 1.5, "CaptionDuration": -0.5},
        {"Caption": "Overflow sum", "Time": 1e308, "CaptionDuration": 1e308},
    ]

    def test_safe_caption_items_rejects_non_finite_negative_and_overflowing_rows(self) -> None:
        from blackboard.captions import safe_caption_items

        valid = {"Caption": "Valid line", "Time": 1.25, "CaptionDuration": 2.5}
        for bad in self.MALFORMED_ROWS:
            with self.subTest(bad=bad):
                self.assertEqual(safe_caption_items([bad]), [])
                self.assertEqual(safe_caption_items([bad, valid]), [valid])

    def test_caption_formatters_drop_malformed_rows_for_direct_callers(self) -> None:
        from blackboard.captions import captions_to_markdown, captions_to_srt

        valid = {"Caption": "Valid line", "Time": 1.25, "CaptionDuration": 2.5}
        url = "https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=rec-99"

        self.assertEqual(captions_to_srt(self.MALFORMED_ROWS), "\n")
        srt = captions_to_srt([*self.MALFORMED_ROWS, valid])
        self.assertIn("00:00:01,250 --> 00:00:03,750", srt)
        self.assertIn("Valid line", srt)
        for bad in self.MALFORMED_ROWS:
            self.assertNotIn(str(bad["Caption"]), srt)

        md_empty = captions_to_markdown("Lecture 1", url, "en-AU", self.MALFORMED_ROWS)
        self.assertNotIn("- `", md_empty)
        md_mixed = captions_to_markdown("Lecture 1", url, "en-AU", [*self.MALFORMED_ROWS, valid])
        self.assertIn("- `00:00:01.250` Valid line", md_mixed)
        for bad in self.MALFORMED_ROWS:
            self.assertNotIn(str(bad["Caption"]), md_mixed)

    def test_caption_timestamp_guards_non_finite_negative_and_millis_rollover(self) -> None:
        from blackboard.captions import caption_timestamp

        for bad in (float("nan"), float("inf"), float("-inf"), -0.001, -42.0, 0.0):
            with self.subTest(seconds=bad):
                self.assertEqual(caption_timestamp(bad), "00:00:00,000")

        self.assertEqual(caption_timestamp(59.9999), "00:01:00,000")
        self.assertEqual(caption_timestamp(3599.9999), "01:00:00,000")
        self.assertEqual(caption_timestamp(3661.25), "01:01:01,250")

    def test_save_transcripts_in_store_acquisition_handles_malformed_captions(self) -> None:
        import math
        from blackboard.resource_store import Store

        url = "https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=rec-bad-ts"
        delivery = _sample_delivery("rec-bad-ts", languages=("en-AU",))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with Store(root, create=True) as db:
                key = db.asset("panopto", url)
                payload = {
                    "ok": True,
                    "delivery": delivery,
                    "captions": [{"language": "en-AU", "content": list(self.MALFORMED_ROWS)}],
                }
                with db.acquisition(key, "snap-1") as acq:
                    link = pan.PanoptoLink(url, course_root=acq.stage, link_title="Lecture 1")
                    acq.result = pan.save_transcripts(link, payload, site_config=EXAMPLE_SITE)
                assert acq.outcome is not None
                self.assertEqual(acq.outcome["status"], "no-captions")
                self.assertEqual(db.attempt(acq.attempt)[1]["status"], "no-captions")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = {"Caption": "Kept cue", "Time": 2.5, "CaptionDuration": 1.5}
            with Store(root, create=True) as db:
                key = db.asset("panopto", url)
                payload = {
                    "ok": True,
                    "delivery": delivery,
                    "captions": [{"language": "en-AU", "content": [*self.MALFORMED_ROWS, valid]}],
                }
                with db.acquisition(key, "snap-2") as acq:
                    link = pan.PanoptoLink(url, course_root=acq.stage, link_title="Lecture 1")
                    acq.result = pan.save_transcripts(link, payload, site_config=EXAMPLE_SITE)
                assert acq.outcome is not None
                self.assertEqual(acq.outcome["status"], "downloaded")
                self.assertEqual(db.attempt(acq.attempt)[1]["status"], "complete")

            json_files = list(root.rglob("captions_en-AU.json"))
            self.assertEqual(len(json_files), 1)
            persisted = json.loads(json_files[0].read_text(encoding="utf-8"))
            self.assertEqual(persisted, [valid])
            for row in persisted:
                self.assertTrue(math.isfinite(row["Time"]))
                self.assertTrue(math.isfinite(row["CaptionDuration"]))


if __name__ == "__main__":
    unittest.main()
