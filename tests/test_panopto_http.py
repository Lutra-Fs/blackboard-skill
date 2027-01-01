from __future__ import annotations

import http.server
import json
import sys
import tempfile
import threading
import unittest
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
from blackboard.browser_backend import SessionRequired
from blackboard.cli_requests import FetchRequest
from blackboard.cookie_store import CookieStore
from blackboard.safe_fetch import FetchError, HttpFetcher, RateLimitedError
from blackboard.site_config import SiteConfig
from blackboard.sync_models import Page
from http_fixture import start_local_http_server
from site_fixture import EXAMPLE_SITE


def _fetch_request(**overrides) -> FetchRequest:
    fields = {
        "dry_run": False,
        "kinds": ("panopto",),
        "resources": None,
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


class PanoptoFormBodyAndArtifactTests(unittest.TestCase):
    def test_delivery_form_body_for_id_tid_and_caption_languages(self) -> None:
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

                def fake_post(endpoint: str, body: str, *, delivery=delivery, **kwargs):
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

                def fake_post(endpoint: str, body: str, *, calls=calls, payload=payload, **kwargs):
                    calls.append(body)
                    return payload

                fetcher = SimpleNamespace(post_form_json=fake_post)

                with Store(root, create=True) as store:
                    key = store.resource("panopto", url)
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
            from blackboard.url_policy import canonical_ultra_course_url

            with Store(self.root, create=True) as db:
                dkey = db.resource("panopto-discovery", canonical_ultra_course_url("_1_1", site_config=site))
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
                if mode in ("error-code", "error-code-401") and "fresh-panopto" not in cookie:
                    code = 2 if mode == "error-code" else 401
                    body = json.dumps({"ErrorCode": code, "ErrorMessage": "User is not logged in"}).encode("utf-8")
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

        running = start_local_http_server(_Handler)
        self.addCleanup(running.stop)
        return running.server, running.port, state

    def _batch_setup(
        self,
        *,
        auth_mode: str = "valid",
        link_ids: list[str] | None = None,
        cookie_value: str = "warm-panopto",
        cookie_jar: dict | None = None,
        include_lti_tool: bool = False,
        cache_discovery: bool = False,
    ) -> SimpleNamespace:
        """Start the local Panopto server and build the site, browser, cookies, fetcher and session."""
        server, port, state = self._start_panopto_server(auth_mode=auth_mode)
        site = SiteConfig(
            origin="https://learn.example.edu",
            panopto_origin=f"http://127.0.0.1:{port}",
        )
        if link_ids is None:
            link_ids = [f"rec-{i:02d}" for i in range(1, 13)]
        links = [f"{site.panopto_origin}/Panopto/Pages/Viewer.aspx?id={recording}" for recording in link_ids]
        self._capture_course(
            site, links, include_lti_tool=include_lti_tool, cache_discovery=cache_discovery
        )
        browser = MagicMock(spec=["cookies", "close", "backend"])
        browser.backend = "ego"
        if cookie_jar is not None:
            browser.cookies.side_effect = lambda urls: list(cookie_jar["items"])
        else:
            browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": cookie_value, "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
        cookies = CookieStore(browser, domains=site.cookie_origins())
        fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin, site_config=site)
        session = SimpleNamespace(transport=lambda: (browser, fetcher))
        return SimpleNamespace(
            server=server, state=state, site=site, browser=browser,
            cookies=cookies, fetcher=fetcher, session=session,
        )

    def test_warm_cookies_12_recordings_make_no_browser_calls(self) -> None:
        """Regression test: 12 recordings with warm cookies make 0 browser calls."""
        batch = self._batch_setup()
        with patch.object(pan, "bootstrap_cookies_http", side_effect=AssertionError("warm cookies need no bootstrap")):
            with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
        batch.fetcher.close()

        self.assertTrue(result["complete"], result)
        self.assertEqual(len(result["results"]), 12)
        self.assertTrue(all(r["status"] == "downloaded" for r in result["results"]))
        # 12 metadata POSTs + 24 caption POSTs = 36 HTTP POSTs over Keep-Alive.
        self.assertEqual(batch.state["requests"], 36)
        # The cookie provider is asked for cookies and nothing else.
        self.assertEqual({name for name, _a, _k in batch.browser.method_calls}, {"cookies"})

    def test_expand_lists_discovered_recordings_without_any_session_refresh(self) -> None:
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
        browser = MagicMock(spec=["cookies", "close", "backend"])
        fetcher = SimpleNamespace(
            cookie_store=None,
            post_form_json=MagicMock(side_effect=[
                _sample_delivery("live-1", languages=("en-AU",)),
                _sample_captions("live-1", "en-AU"),
            ]),
        )

        def discover(fetcher_arg, root_arg, *, course_id, pages, site_config):
            events.append("discover")
            return discovered

        session = SimpleNamespace(transport=lambda: (browser, fetcher))
        with patch.object(pan, "discover_course_menu_panopto_links", side_effect=discover):
            result = svc.fetch(self.root, _fetch_request(), session, site_config=site)
        self.assertTrue(result["complete"], result)
        self.assertEqual(events, ["discover"])
        self.assertEqual({name for name, _a, _k in browser.method_calls}, set())

    def test_missing_cookies_bootstraps_once_across_12_recordings(self) -> None:
        cookie_jar = {"items": []}  # No Panopto cookies initially.
        batch = self._batch_setup(auth_mode="401", cookie_jar=cookie_jar, include_lti_tool=True, cache_discovery=True)
        archived_tool = (f"{batch.site.origin}/webapps/blackboard/execute/blti/launchPlacement"
                         "?blti_placement_id=_1173_1")

        def fake_bootstrap(tool_urls, *, fetcher, site_config, cookie_store):
            cookie_jar["items"] = [
                {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            minted = list(cookie_jar["items"])
            cookie_store.update(minted)
            return minted

        with patch.object(pan, "bootstrap_cookies_http", side_effect=fake_bootstrap) as bootstrap:
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                    result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
            finally:
                batch.fetcher.close()

        self.assertTrue(result["complete"], result)
        self.assertEqual(len(result["results"]), 12)
        # One HTTP LTI bootstrap over the archived tool mints cookies for the whole batch.
        self.assertEqual(bootstrap.call_count, 1)
        self.assertEqual(bootstrap.call_args.args[0], [archived_tool])
        self.assertIs(bootstrap.call_args.kwargs["cookie_store"], batch.cookies)
        self.assertEqual(batch.cookies.cookie_header(pan.delivery_info_url(batch.site)), ".ASPXAUTH=fresh-panopto")
        self.assertEqual(batch.state["requests"], 36)

    def test_expired_cookies_bootstrap_once_for_all_auth_failure_modes(self) -> None:
        for mode in ("401", "redirect", "html-login", "error-code", "error-code-401"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self.root = Path(tmp)
                # Start with stale/expired Panopto cookies.
                cookie_jar = {
                    "items": [
                        {"name": ".ASPXAUTH", "value": "stale-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
                    ]
                }
                batch = self._batch_setup(
                    auth_mode=mode, cookie_jar=cookie_jar, include_lti_tool=True, cache_discovery=True
                )

                def fake_bootstrap(tool_urls, *, fetcher, site_config, cookie_store, cookie_jar=cookie_jar, batch=batch):
                    # The launch starts from the stale cookie the store already holds and mints a fresh one.
                    self.assertIn("stale-panopto", cookie_store.cookie_header(pan.delivery_info_url(batch.site)))
                    cookie_jar["items"] = [
                        {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "127.0.0.1", "path": "/", "secure": False},
                    ]
                    minted = list(cookie_jar["items"])
                    cookie_store.update(minted)
                    return minted

                with patch.object(pan, "bootstrap_cookies_http", side_effect=fake_bootstrap) as bootstrap:
                    try:
                        with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                            result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
                    finally:
                        batch.fetcher.close()

                self.assertTrue(result["complete"], result)
                self.assertEqual(len(result["results"]), 12)
                self.assertEqual(bootstrap.call_count, 1)
                self.assertEqual(batch.cookies.cookie_header(pan.delivery_info_url(batch.site)), ".ASPXAUTH=fresh-panopto")

    def test_unrecoverable_session_expiry_raises_session_required_and_halts_batch(self) -> None:
        batch = self._batch_setup(
            auth_mode="401",
            link_ids=[f"rec-{i:02d}" for i in range(1, 5)],
            cookie_value="still-expired",
            include_lti_tool=True,
        )
        # The HTTP LTI launch never mints a Panopto cookie, so the session is reported expired.
        with patch.object(pan, "bootstrap_cookies_http", return_value=[]) as bootstrap:
            try:
                with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                    result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
            finally:
                batch.fetcher.close()

        self.assertFalse(result["complete"])
        self.assertEqual(result["outcome"], "needs-action")
        self.assertEqual(len(result["results"]), 1)
        self.assertTrue(result["results"][0]["needs_action"])
        # One bootstrap attempt; its empty result hands the failure back before any retry.
        self.assertEqual(bootstrap.call_count, 1)
        # Only the initial request for rec-01 is made; no retry and nothing for rec-02..04.
        self.assertEqual(batch.state["requests"], 1)

    def test_recording_level_delivery_error_reports_reason_without_needs_action(self) -> None:
        batch = self._batch_setup(
            link_ids=["missing-rec", "good-rec"],
        )
        try:
            with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
        finally:
            batch.fetcher.close()

        self.assertFalse(result["complete"])
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["results"][0]["status"], "failed")
        self.assertFalse(result["results"][0].get("needs_action", False))
        self.assertEqual(result["results"][0]["result"]["reason"], "Delivery not found")
        self.assertEqual(result["results"][1]["status"], "downloaded")

    def test_permission_denied_403_and_messages_do_not_halt_batch(self) -> None:
        batch = self._batch_setup(
            link_ids=["http-403-rec", "forbidden-msg-rec", "access-denied-rec", "no-access-rec", "good-rec"],
            cache_discovery=True,
        )
        try:
            with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                result = svc.fetch(self.root, _fetch_request(), batch.session, site_config=batch.site)
        finally:
            batch.fetcher.close()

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

class PanoptoResolutionTests(unittest.TestCase):
    """Tool links resolve purely over HTTP: no browser is ever involved."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.site = EXAMPLE_SITE
        self.launch_url = f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        self.viewer_url = f"{self.site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=abc-123"
        self.recording_url = f"{self.site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-1"
        self.browser = MagicMock(spec=["cookies", "close", "backend"])
        self.browser.backend = "ego"
        self.store = CookieStore(self.browser, domains=self.site.cookie_origins())
        self.fetcher = SimpleNamespace(cookie_store=self.store, transport=None)

    def _resolve(self, fetcher=None) -> list[pan.PanoptoLink]:
        return pan.resolve_panopto_tool_links(
            fetcher or self.fetcher, self.root, self.launch_url, site_config=self.site, cookie_store=self.store,
        )

    def _discover(self, pages: list[Page] | None = None) -> list[pan.PanoptoLink]:
        return pan.discover_course_menu_panopto_links(
            self.root, self.fetcher, course_id="_1_1", pages=pages or [], site_config=self.site,
        )

    def test_direct_viewer_landing_resolves_to_that_recording_over_http(self) -> None:
        landing = SimpleNamespace(final_url=self.viewer_url, html="", cookies=[])
        with patch.object(pan.lti_http, "launch_lti_http", return_value=landing) as launch:
            links = self._resolve()
        self.assertEqual([(link.url, link.source_type) for link in links],
                         [(self.viewer_url, "course-menu-current-viewer")])
        self.assertEqual(launch.call_args.args[0], self.launch_url)
        self.assertEqual({name for name, _a, _k in self.browser.method_calls}, set())

    def test_unreplayable_handshake_resolves_no_links(self) -> None:
        for outcome in (pan.lti_http.LtiHttpError("no form"), FetchError("boom", http_status=500)):
            with self.subTest(outcome=outcome), patch.object(pan.lti_http, "launch_lti_http", side_effect=outcome):
                self.assertEqual(self._resolve(), [])

    def test_non_blackboard_or_unconfigured_launch_resolves_nothing_before_dispatch(self) -> None:
        with patch.object(pan.lti_http, "launch_lti_http", side_effect=AssertionError("must not launch")):
            self.assertEqual(pan.resolve_panopto_tool_links(
                self.fetcher, self.root, "https://evil.example.edu/launch", site_config=self.site), [])
            self.assertEqual(pan.resolve_panopto_tool_links(
                self.fetcher, self.root, self.launch_url, site_config=SiteConfig(origin=self.site.origin)), [])

    def test_store_on_the_fetcher_is_used_when_none_is_passed(self) -> None:
        landing = SimpleNamespace(final_url=self.viewer_url, html="", cookies=[])
        with patch.object(pan.lti_http, "launch_lti_http", return_value=landing) as launch:
            pan.resolve_panopto_tool_links(self.fetcher, self.root, self.launch_url, site_config=self.site)
        self.assertIs(launch.call_args.kwargs["cookie_store"], self.store)

    def test_archived_tools_skip_the_live_menu_query(self) -> None:
        page = Page(
            "ultra-lti-_1173_1", "Panopto", None, None, 0, ["Panopto"], "", "",
            external_links=[{"text": "Panopto", "href": self.launch_url,
                             "kind": "lti_launch", "handle": "panopto", "placement_id": "_1173_1"}],
        )
        with patch.object(pan, "discover_course_menu_panopto_tools_http",
                          side_effect=AssertionError("archived tools need no menu query")) as menu_query, \
                patch.object(pan, "resolve_panopto_tool_links", return_value=[]) as resolve:
            self.assertEqual(self._discover(pages=[page]), [])
        menu_query.assert_not_called()
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[2], self.launch_url)

    def test_no_archived_tools_queries_the_live_menu_and_resolves_its_tools(self) -> None:
        tool = {"text": "Panopto", "href": self.launch_url}
        discovered = [pan.PanoptoLink(self.recording_url, course_root=self.root, link_title="Lecture 1")]
        with patch.object(pan, "discover_course_menu_panopto_tools_http", return_value=[tool]) as menu_query, \
                patch.object(pan, "resolve_panopto_tool_links", return_value=discovered) as resolve:
            self.assertEqual(self._discover(), discovered)
        self.assertEqual(menu_query.call_args.kwargs["course_id"], "_1_1")
        self.assertIs(resolve.call_args.args[0], self.fetcher)
        self.assertEqual(resolve.call_args.args[2], self.launch_url)

    def _bootstrap(self, minted: list[dict], *, cookie_store: bool = True, pages=None, tree=None):
        """Run one bootstrap whose HTTP LTI launch hands back ``minted``."""
        store = self.store if cookie_store else None
        fetcher = SimpleNamespace(cookie_store=store, transport=None)
        if cookie_store:
            store.update([{"name": ".ASPXAUTH", "value": "stale", "domain": "example.au.panopto.com",
                           "path": "/", "secure": True}])
        session = SimpleNamespace(transport=lambda: (self.browser, fetcher))
        ctx = providers.FetchContext(root=self.root, tree=tree or {}, pages=pages or [], site=self.site,
                                     request=FetchRequest(), snapshot="snap-1", session_factory=lambda: session)
        with patch.object(pan, "bootstrap_cookies_http", return_value=minted) as http_bootstrap:
            providers.PanoptoProvider().bootstrap_auth(
                ctx, pan.PanoptoLink(self.viewer_url, course_root=self.root))
        return http_bootstrap, store, ctx

    def test_bootstrap_replays_the_archived_tool_over_http_and_returns_its_cookies(self) -> None:
        fresh = [{"name": ".ASPXAUTH", "value": "fresh", "domain": "example.au.panopto.com", "path": "/", "secure": True}]
        page = Page(
            "ultra-lti-_1173_1", "Panopto", None, None, 0, ["Panopto"], "", "",
            external_links=[{"text": "Panopto", "href": self.launch_url,
                             "kind": "lti_launch", "handle": "panopto", "placement_id": "_1173_1"}],
        )
        bootstrap, store, ctx = self._bootstrap(fresh, pages=[page], tree={"course_id": "_1_1"})
        self.assertEqual(bootstrap.call_args.args[0], [self.launch_url])
        self.assertIs(bootstrap.call_args.kwargs["cookie_store"], store)
        self.assertTrue(ctx.panopto_bootstrapped)
        # A second bootstrap in the same run is a no-op.
        providers.PanoptoProvider().bootstrap_auth(ctx, pan.PanoptoLink(self.viewer_url, course_root=self.root))
        self.assertEqual(bootstrap.call_count, 1)

    def test_bootstrap_without_archived_tools_discovers_the_course_menu_first(self) -> None:
        tool = {"text": "Panopto", "href": self.launch_url}
        minted = [{"name": ".ASPXAUTH", "value": "fresh", "domain": "example.au.panopto.com", "path": "/", "secure": True}]
        with patch.object(pan, "discover_course_menu_panopto_tools_http", return_value=[tool]) as menu_query:
            bootstrap, _store, _ctx = self._bootstrap(minted, tree={"course_id": "_1_1"})
        self.assertEqual(menu_query.call_args.kwargs["course_id"], "_1_1")
        self.assertEqual(bootstrap.call_args.args[0], [self.launch_url])

    def test_bootstrap_without_cookies_raises_session_required(self) -> None:
        with self.assertRaises(SessionRequired) as raised:
            self._bootstrap([])
        self.assertIn("Panopto session expired; sign in to Blackboard and re-run", str(raised.exception))

    def _bootstrap_failing(self, exc: BaseException) -> None:
        fetcher = SimpleNamespace(cookie_store=self.store, transport=None)
        session = SimpleNamespace(transport=lambda: (self.browser, fetcher))
        ctx = providers.FetchContext(root=self.root, tree={}, pages=[], site=self.site, request=FetchRequest(),
                                     snapshot="snap-1", session_factory=lambda: session)
        with patch.object(pan, "bootstrap_cookies_http", side_effect=exc):
            providers.PanoptoProvider().bootstrap_auth(ctx, pan.PanoptoLink(self.viewer_url, course_root=self.root))

    def test_bootstrap_rate_limit_propagates_instead_of_reporting_an_expired_session(self) -> None:
        with self.assertRaises(RateLimitedError):
            self._bootstrap_failing(RateLimitedError("HTTP 429 Too Many Requests"))

    def test_bootstrap_reports_the_redacted_lti_error_rather_than_masking_it(self) -> None:
        with self.assertRaises(SessionRequired) as raised:
            self._bootstrap_failing(pan.lti_http.LtiHttpError(
                "LTI redirect target outside the allowed origins https://evil.example.org/hop?token=secret"))
        self.assertIn("Panopto session expired", str(raised.exception))
        self.assertIn("outside the allowed origins", str(raised.exception))
        self.assertNotIn("secret", str(raised.exception))

    def test_rate_limit_during_launch_or_menu_query_propagates(self) -> None:
        rate_limited = RateLimitedError("HTTP 429 Too Many Requests")
        with patch.object(pan.lti_http, "launch_lti_http", side_effect=rate_limited):
            with self.assertRaises(RateLimitedError):
                self._resolve()
            with self.assertRaises(RateLimitedError):
                pan.bootstrap_cookies_http([self.launch_url], fetcher=self.fetcher, site_config=self.site,
                                           cookie_store=self.store)

        def _raise(*_args: object, **_kwargs: object) -> object:
            raise rate_limited

        fetcher = SimpleNamespace(cookie_store=self.store, transport=None, fetch_text=_raise, fetch_json=_raise)
        with self.assertRaises(RateLimitedError):
            pan.discover_course_menu_panopto_tools_http(fetcher, course_id="_1_1", site_config=self.site)
        with self.assertRaises(RateLimitedError):
            pan.discover_course_menu_panopto_links(
                self.root, fetcher, course_id="_1_1", pages=[], site_config=self.site)

    def test_bootstrap_without_a_cookie_store_fails_closed(self) -> None:
        """A fetcher without the session store could not carry minted cookies: a wiring error, not a sign-in."""
        with self.assertRaises(RuntimeError) as ctx:
            self._bootstrap([], cookie_store=False)
        self.assertIn("requires the session cookie store", str(ctx.exception))

    def test_bootstrap_mints_nothing_when_the_course_menu_has_no_panopto_tool(self) -> None:
        with patch.object(pan, "discover_course_menu_panopto_tools_http", return_value=[]) as menu_query:
            with self.assertRaises(SessionRequired):
                self._bootstrap([], tree={"course_id": "_1_1"})
        menu_query.assert_called_once()

    def test_bootstrap_without_an_archived_tool_and_without_a_course_id_mints_nothing(self) -> None:
        with patch.object(pan, "discover_course_menu_panopto_tools_http",
                          side_effect=AssertionError("no course id: no menu query")) as menu_query:
            with self.assertRaises(SessionRequired):
                self._bootstrap([])
        menu_query.assert_not_called()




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
                key = db.resource("panopto", url)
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
                key = db.resource("panopto", url)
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


class PanoptoProviderBuildTests(unittest.TestCase):
    def _make_context(self, root: Path) -> providers.FetchContext:
        return providers.FetchContext(
            root=root,
            tree={},
            pages=[],
            site=EXAMPLE_SITE,
            request=FetchRequest(),
            snapshot="snap-1",
            session_factory=lambda: self.fail("session_factory should not be called"),
        )

    def test_build_exposes_panopto_link_and_uses_prefetched_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=abc-123",
                course_root=root,
            )
            key = "panopto:https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=abc-123"
            ctx = self._make_context(root)
            ctx.panopto_prefetched[key] = ("ok", {"Delivery": {"SessionName": "Lecture 1"}})

            provider = providers.PanoptoProvider()
            callback = provider.build(ctx, {"resource_id": key, "source": link})

            self.assertTrue(callable(callback))
            self.assertEqual(getattr(callback, "_panopto_link", None), link)

            with (
                patch.object(provider, "fetch_with_bootstrap", side_effect=AssertionError("should use prefetch")),
                patch.object(pan, "save_transcripts", return_value={"status": "downloaded"}) as save_mock,
            ):
                result = callback(stage)

            self.assertEqual(result, {"status": "downloaded"})
            self.assertNotIn(key, ctx.panopto_prefetched)
            saved_link, saved_data = save_mock.call_args.args
            self.assertEqual(saved_link.course_root, stage)
            self.assertEqual(saved_link.url, link.url)
            self.assertEqual(saved_data, {"Delivery": {"SessionName": "Lecture 1"}})
            self.assertEqual(save_mock.call_args.kwargs, {"site_config": EXAMPLE_SITE})

    def test_build_reraises_prefetched_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=err-1",
                course_root=root,
            )
            key = "panopto:err-1"
            ctx = self._make_context(root)
            prefetched_err = SessionRequired("Panopto session expired")
            ctx.panopto_prefetched[key] = ("err", prefetched_err)

            provider = providers.PanoptoProvider()
            callback = provider.build(ctx, {"resource_id": key, "source": link})

            with (
                patch.object(pan, "save_transcripts", side_effect=AssertionError("should not save on error")),
                self.assertRaises(SessionRequired) as raised,
            ):
                callback(root / "stage")

            self.assertIs(raised.exception, prefetched_err)

    def test_build_falls_back_to_fetch_with_bootstrap_when_not_prefetched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=miss-1",
                course_root=root,
            )
            key = "panopto:miss-1"
            ctx = self._make_context(root)

            provider = providers.PanoptoProvider()
            callback = provider.build(ctx, {"resource_id": key, "source": link})

            with (
                patch.object(provider, "fetch_with_bootstrap", return_value={"Delivery": {"ok": True}}) as fetch_mock,
                patch.object(pan, "save_transcripts", return_value={"status": "downloaded"}) as save_mock,
            ):
                result = callback(stage)

            self.assertEqual(result, {"status": "downloaded"})
            fetch_mock.assert_called_once_with(ctx, link)
            saved_link, saved_data = save_mock.call_args.args
            self.assertEqual(saved_link.course_root, stage)
            self.assertEqual(saved_data, {"Delivery": {"ok": True}})


class PanoptoHttpMenuDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.site = EXAMPLE_SITE
        self.classic_launch = (
            f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement"
            "?blti_placement_id=_1173_1&course_id=_9007_1"
        )
        self.tool_id_launch = (
            f"{self.site.origin}/webapps/blackboard/content/launchLink.jsp"
            "?course_id=_9007_1&tool_id=_8082_1"
        )
        self.ultra_launch = (
            f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement"
            "?blti_placement_id=_2200_1&course_id=_9007_1&from_ultra=true"
        )
        self.recording_url = f"{self.site.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-menu-1"

    def test_python_menu_parsers_match_course_menu_rules_and_deduplicate_order(self) -> None:
        classic_html = """
        <html><body>
          <ul id="courseMenuPalette_contents">
            <li><a href="/webapps/blackboard/content/listContent.jsp?course_id=_9007_1">Course Content</a></li>
            <li><a href="/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1&amp;course_id=_9007_1">
              <span>Panopto</span>  Video
            </a></li>
            <li><a href="webapps/blackboard/content/launchLink.jsp?course_id=_9007_1&amp;tool_id=_8082_1">Lecture Recordings</a></li>
            <li><a href="http://[::1">Panopto Broken</a></li>
            <li><a href="">Panopto Empty</a></li>
            <li><a href="javascript:void(0)">Panopto JS</a></li>
          </ul>
        </body></html>
        """
        ultra_payload = {
            "results": [
                {
                    "id": "_1173_1",
                    "name": "Panopto Duplicate",
                    "handle": "panopto",
                    "allowStudents": True,
                    "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1",
                },
                {
                    "id": "_9999_1",
                    "name": "Panopto Staff Only",
                    "handle": "panopto",
                    "allowStudents": False,
                    "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_9999_1",
                },
                {
                    "id": "_2200_1",
                    "name": "Lecture Capture",
                    "handle": "panopto_lti",
                    "allowStudents": True,
                    "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_2200_1",
                },
                {
                    "id": "_3300_1",
                    "name": "Reading List",
                    "handle": "leganto_reading_list",
                    "allowStudents": True,
                    "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_3300_1",
                },
            ]
        }
        classic_tools = pan.parse_classic_course_menu_panopto_tools(classic_html, site_config=self.site)
        self.assertEqual(
            [(t["text"], t["href"], t["source"]) for t in classic_tools],
            [
                ("Panopto Video", self.classic_launch, "classic-course-menu"),
                ("Lecture Recordings", self.tool_id_launch, "classic-course-menu"),
                ("Panopto Broken", "", "classic-course-menu"),
                ("Panopto Empty", "", "classic-course-menu"),
                ("Panopto JS", "javascript:void(0)", "classic-course-menu"),
            ],
        )

        ultra_tools = pan.parse_ultra_lti_panopto_tools(ultra_payload, course_id="_9007_1", site_config=self.site)
        self.assertEqual(
            [(t["text"], t["href"], t["placementId"], t["source"]) for t in ultra_tools],
            [
                (
                    "Panopto Duplicate",
                    f"{self.site.origin}/webapps/blackboard/execute/blti/launchPlacement"
                    "?blti_placement_id=_1173_1&course_id=_9007_1&from_ultra=true",
                    "_1173_1",
                    "ultra-books-and-tools",
                ),
                ("Lecture Capture", self.ultra_launch, "_2200_1", "ultra-books-and-tools"),
            ],
        )

        # Deduplication preserves classic-before-ultra order and drops empty hrefs.
        fetcher = SimpleNamespace(
            fetch_text=MagicMock(return_value=classic_html),
            fetch_json=MagicMock(return_value={
                "results": [
                    {
                        "id": "_1173_1",
                        "name": "Panopto",
                        "handle": "panopto",
                        "allowStudents": True,
                        "launchLink": f"{self.classic_launch}",
                    },
                    {
                        "id": "_2200_1",
                        "name": "Lecture Capture",
                        "handle": "panopto_lti",
                        "allowStudents": True,
                        "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_2200_1",
                    },
                ]
            }),
        )
        combined = pan.discover_course_menu_panopto_tools_http(fetcher, course_id="_9007_1", site_config=self.site)
        self.assertEqual(
            [t["href"] for t in combined],
            [
                self.classic_launch,
                self.tool_id_launch,
                "javascript:void(0)",
                f"{self.classic_launch}&from_ultra=true",
                self.ultra_launch,
            ],
        )
        # Origin policy must be passed to both HTTP requests.
        self.assertEqual(fetcher.fetch_text.call_args.kwargs["url_policy"], self.site.matches_origin)
        self.assertEqual(fetcher.fetch_json.call_args.kwargs["url_policy"], self.site.matches_origin)

    def test_http_menu_discovery_degrades_gracefully_on_404_and_propagates_session_required(self) -> None:
        from blackboard.safe_fetch import FetchError

        fetcher_404_classic = SimpleNamespace(
            fetch_text=MagicMock(side_effect=FetchError("Not Found", http_status=404)),
            fetch_json=MagicMock(return_value={
                "results": [
                    {
                        "id": "_2200_1",
                        "name": "Panopto",
                        "handle": "panopto",
                        "allowStudents": True,
                        "launchLink": "/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_2200_1",
                    }
                ]
            }),
        )
        tools = pan.discover_course_menu_panopto_tools_http(
            fetcher_404_classic, course_id="_9007_1", site_config=self.site
        )
        self.assertEqual([t["href"] for t in tools], [self.ultra_launch])

        fetcher_404_ultra = SimpleNamespace(
            fetch_text=MagicMock(return_value=f'<a href="{self.classic_launch}">Panopto</a>'),
            fetch_json=MagicMock(side_effect=FetchError("Not Found", http_status=404)),
        )
        tools2 = pan.discover_course_menu_panopto_tools_http(
            fetcher_404_ultra, course_id="_9007_1", site_config=self.site
        )
        self.assertEqual([t["href"] for t in tools2], [self.classic_launch])

        fetcher_auth_err = SimpleNamespace(
            fetch_text=MagicMock(return_value="<html></html>"),
            fetch_json=MagicMock(side_effect=SessionRequired("Blackboard session expired")),
        )
        with self.assertRaises(SessionRequired):
            pan.discover_course_menu_panopto_tools_http(
                fetcher_auth_err, course_id="_9007_1", site_config=self.site
            )

    def test_expand_lists_discovered_links_and_passes_the_session_fetcher(self) -> None:
        discovered = [pan.PanoptoLink(self.recording_url, course_root=self.root, link_title="Lecture 1")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = CookieStore(SimpleNamespace(), domains=self.site.cookie_origins())
            fetcher = SimpleNamespace(cookie_store=store, transport=None)
            session = SimpleNamespace(transport=lambda: (SimpleNamespace(), fetcher))
            ctx = providers.FetchContext(
                root=root,
                tree={"course_id": "_9007_1"},
                pages=[],
                site=self.site,
                request=_fetch_request(),
                snapshot="snap-1",
                session_factory=lambda: session,
            )
            with patch.object(pan, "discover_course_menu_panopto_links", return_value=discovered) as disc:
                items, results = providers.PanoptoProvider().expand(ctx, [], catalog={}, decisions={})
            self.assertEqual(len(items), 1)
            self.assertEqual(results, [])
            self.assertEqual(disc.call_args.args[0], root)
            self.assertIs(disc.call_args.args[1], fetcher)
            self.assertEqual(disc.call_args.kwargs["course_id"], "_9007_1")
            self.assertNotIn("cookie_store", disc.call_args.kwargs)

    def test_expand_records_a_failed_discovery_without_a_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = SimpleNamespace(transport=lambda: (None, SimpleNamespace(cookie_store=None)))
            ctx = providers.FetchContext(
                root=root,
                tree={"course_id": "_9007_1"},
                pages=[],
                site=self.site,
                request=_fetch_request(),
                snapshot="snap-1",
                session_factory=lambda: session,
            )
            with patch.object(pan, "discover_course_menu_panopto_links", return_value=[]):
                _items, results = providers.PanoptoProvider().expand(ctx, [], catalog={}, decisions={})
            self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main()
