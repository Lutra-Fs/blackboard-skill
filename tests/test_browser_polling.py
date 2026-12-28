"""Tests for single-subprocess browser polling and async course menu discovery."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import browser_backend
from blackboard import panopto_transcripts as pan
from blackboard import providers
from blackboard import reading_lists as rl
from blackboard.browser_backend import BrowserSession, _CliResult, has_browser_method
from blackboard.cli_requests import FetchRequest
from blackboard.cookie_store import CookieStore
from blackboard.safe_fetch import HttpFetcher
from site_fixture import EXAMPLE_SITE

EGO_TOOL = "/fake/ego-browser"
NODE_BIN = shutil.which("node")


def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> _CliResult:
    return _CliResult(returncode, stdout, stderr)


def _marker(payload: dict, *, stderr: bool = True) -> _CliResult:
    line = f"__BB_RESULT__ {json.dumps(payload)}\n"
    return _result(0, "" if stderr else line, line if stderr else "")


def _run_ego_script_in_node(script: str, harness_js: str) -> dict:
    """Execute a generated ego-browser JS body inside real Node.js with a fake taskSpace/page."""
    assert NODE_BIN is not None
    wrapper = (
        "const __trace = { gotos: [], evals: 0, cdpCalls: [], sleeps: [], fetchCalls: [], xhrCalls: 0 };\n"
        f"{harness_js}\n"
        "(async () => {\n"
        f"{script}\n"
        "  process.stdout.write('__TRACE__ ' + JSON.stringify(__trace) + '\\n');\n"
        "})().catch((err) => {\n"
        "  console.error(err && err.stack ? err.stack : String(err));\n"
        "  process.exit(1);\n"
        "});\n"
    )
    proc = subprocess.run(
        [NODE_BIN, "--input-type=commonjs", "-e", wrapper],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node execution failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    found, payload = browser_backend._extract_marker(combined, "__BB_RESULT__ ")
    assert found and isinstance(payload, dict), f"Missing __BB_RESULT__ in:\n{combined}"
    trace_found, trace = browser_backend._extract_marker(combined, "__TRACE__ ")
    assert trace_found and isinstance(trace, dict), f"Missing __TRACE__ in:\n{combined}"
    return {"payload": payload, "trace": trace}


class _NodeBackedEgoCli:
    """Mock for ``browser_backend._run_cli`` that executes generated JS in Node.js."""

    def __init__(self, harness_js: str) -> None:
        self.harness_js = harness_js
        self.calls: list[dict] = []
        self.traces: list[dict] = []

    def __call__(self, cmd: list[str], *, timeout: float, input_text: str | None = None) -> _CliResult:
        self.calls.append({"cmd": cmd, "timeout": timeout, "input_text": input_text})
        assert input_text is not None
        outcome = _run_ego_script_in_node(input_text, self.harness_js)
        self.traces.append(outcome["trace"])
        return _marker(outcome["payload"])


class CookieStoreUpdateTests(unittest.TestCase):
    def test_update_injects_cookies_without_browser_subprocess(self) -> None:
        browser = MagicMock()
        browser.cookies.side_effect = AssertionError("update() must not call browser.cookies()")
        store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())

        self.assertIsNone(store.cached_cookie_header(EXAMPLE_SITE.origin))

        header_all = store.update([
            {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "example.au.panopto.com", "path": "/", "secure": True},
            {"name": "leganto_sid", "value": "fresh-leg", "domain": "example.leganto.exlibrisgroup.com", "path": "/", "secure": True},
            {"name": "empty", "value": ""},
            {"value": "no-name"},
        ])
        self.assertIn(".ASPXAUTH=fresh-panopto", header_all)
        self.assertIn("leganto_sid=fresh-leg", header_all)
        self.assertNotIn("empty=", header_all)

        panopto_url = pan.delivery_info_url(EXAMPLE_SITE)
        self.assertEqual(store.cached_cookie_header(panopto_url), ".ASPXAUTH=fresh-panopto")
        self.assertEqual(store.cookie_header(panopto_url), ".ASPXAUTH=fresh-panopto")
        self.assertEqual(
            store.cookie_header("https://example.leganto.exlibrisgroup.com/leganto/rl/files/ris/list/123"),
            "leganto_sid=fresh-leg",
        )
        browser.cookies.assert_not_called()


class HasBrowserMethodTests(unittest.TestCase):
    def test_detects_real_and_explicit_methods_while_ignoring_magicmock(self) -> None:
        self.assertTrue(has_browser_method(BrowserSession(session="t"), "open_and_poll_json"))
        self.assertTrue(has_browser_method(BrowserSession(session="t"), "open_and_poll_cookies"))
        self.assertFalse(has_browser_method(MagicMock(), "open_and_poll_json"))
        self.assertFalse(has_browser_method(MagicMock(), "open_and_poll_cookies"))
        self.assertFalse(has_browser_method(SimpleNamespace(open=lambda _u: "p1"), "open_and_poll_json"))
        self.assertTrue(has_browser_method(SimpleNamespace(open_and_poll_json=lambda *a, **k: (None, None)), "open_and_poll_json"))


class CompoundPollingUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.launch_url = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        self.leganto_launch_url = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_977_1"
        self.leganto_list_url = f"{EXAMPLE_SITE.leganto_origin}/leganto/nui/lists/75083168910001571"
        self.viewer_url = f"{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=abc-123"

    def test_compound_poll_errors_redact_urls_and_tokens(self) -> None:
        error_payload = _marker({
            "ok": False,
            "error": "goto failed at https://learn.example.edu/launch?token=supersecret&sig=xyz",
        })
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", return_value=error_payload):
            session = BrowserSession(session="t")
            with self.assertRaises(RuntimeError) as ctx:
                session.open_and_poll_json(
                    self.launch_url,
                    "JSON.stringify({})",
                    ready_js="(d) => Boolean(d)",
                    timeout_seconds=2.0,
                )
        msg = str(ctx.exception)
        self.assertIn("ego-browser poll failed", msg)
        self.assertNotIn("supersecret", msg)
        self.assertNotIn("xyz", msg)

        cookie_err = _result(1, "", "cdp failed for https://example.au.panopto.com/x?api_key=leakme")
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", return_value=cookie_err):
            session = BrowserSession(session="t")
            with self.assertRaises(RuntimeError) as ctx:
                session.open_and_poll_cookies(
                    self.viewer_url,
                    list(EXAMPLE_SITE.cookie_origins()),
                    match_url=pan.delivery_info_url(EXAMPLE_SITE),
                    previous_header="",
                    timeout_seconds=2.0,
                )
        self.assertIn("ego-browser cookie poll failed", str(ctx.exception))
        self.assertNotIn("leakme", str(ctx.exception))

    def test_course_menu_script_uses_async_fetch_and_zero_xhr(self) -> None:
        script = pan.blackboard_course_menu_script("_9007_1")
        self.assertNotIn("XMLHttpRequest", script)
        self.assertIn("Promise.all", script)
        self.assertIn("fetch(", script)
        self.assertIn("credentials: 'same-origin'", script)

    def test_export_reading_list_updates_cookie_store_without_extra_refresh_subprocess(self) -> None:
        ris_text = "TY  - BOOK\nTI  - One\nER  -\n"
        captured_cookies = [
            {"name": "leganto_sid", "value": "minted-1", "domain": "example.leganto.exlibrisgroup.com", "path": "/", "secure": True},
        ]
        cli_calls: list[dict] = []

        def fake_run_cli(cmd, *, timeout, input_text=None):
            cli_calls.append({"cmd": cmd, "timeout": timeout, "input_text": input_text})
            return _marker({
                "ok": True,
                "settled": True,
                "value": {"url": self.leganto_list_url, "title": "Course Readings", "citationCount": 1},
                "cookies": captured_cookies,
            })

        browser = BrowserSession(session="t")
        cookie_store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())

        class FakeFetcher:
            def __init__(self, store: CookieStore) -> None:
                self.cookie_store = store
                self.seen_headers: list[str] = []

            def download(self, url, destination, *, url_policy=None, headers=None):
                self.seen_headers.append(self.cookie_store.cookie_header(url))
                Path(destination).parent.mkdir(parents=True, exist_ok=True)
                Path(destination).write_text(ris_text, encoding="utf-8")

        fetcher = FakeFetcher(cookie_store)
        refresh_mock = MagicMock(side_effect=AssertionError("refresh_credentials must not run when compound poll captured cookies"))
        tool = rl.ReadingListTool(
            course_root=self.root / "COMP1001_Course",
            course_id="_9007_1",
            launch_url=self.leganto_launch_url,
        )
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", side_effect=fake_run_cli):
            result = rl.export_reading_list(
                browser,
                fetcher,  # type: ignore[arg-type]
                tool,
                wait_seconds=2,
                retry_count=2,
                formats=("ris",),
                site_config=EXAMPLE_SITE,
                refresh_credentials=refresh_mock,
            )

        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(cli_calls), 1)
        self.assertEqual(fetcher.seen_headers, ["leganto_sid=minted-1"])
        refresh_mock.assert_not_called()

    def test_discover_course_menu_fallback_stops_immediately_on_settled_empty_response(self) -> None:
        browser = SimpleNamespace(
            open=MagicMock(),
            eval_json=MagicMock(return_value={
                "courseId": "_9007_1",
                "panoptoTools": [],
                "classicStatus": 200,
                "ultraStatus": 200,
                "settled": True,
            }),
        )
        with patch.object(pan.time, "sleep", side_effect=AssertionError("must not sleep after HTTP 200 settle")):
            links = pan.discover_course_menu_panopto_links(
                self.root,
                browser,  # type: ignore[arg-type]
                wait_seconds=2,
                retry_count=2,
                course_id="_9007_1",
                pages=[],
                site_config=EXAMPLE_SITE,
            )
        self.assertEqual(links, [])
        browser.open.assert_called_once()
        self.assertEqual(browser.eval_json.call_count, 1)


class SubprocessRegressionBenchmarkTests(unittest.TestCase):
    """Regression guard: every workflow must spawn at most 1 subprocess per wait."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.panopto_launch = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        self.leganto_launch = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_977_1"
        self.leganto_list = f"{EXAMPLE_SITE.leganto_origin}/leganto/nui/lists/75083168910001571"
        self.viewer_url = f"{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-1"

    def test_all_four_workflows_spawn_one_subprocess_across_settle_and_timeout_scenarios(self) -> None:
        scenarios = ("0.0s-settle", "1.0s-settle", "timeout")

        for scenario in scenarios:
            with self.subTest(workflow="resolve_panopto_tool_links", scenario=scenario):
                calls = 0

                def fake_panopto(cmd, *, timeout, input_text=None):
                    nonlocal calls
                    calls += 1
                    if scenario == "timeout":
                        return _marker({"ok": True, "settled": False, "value": None, "cookies": None})
                    return _marker({
                        "ok": True,
                        "settled": True,
                        "value": {"url": self.viewer_url, "title": "Lecture 1", "links": []},
                        "cookies": None,
                    })

                with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
                     patch.object(browser_backend, "_run_cli", side_effect=fake_panopto):
                    links = pan.resolve_panopto_tool_links(
                        BrowserSession(session="bench"),
                        self.root,
                        self.panopto_launch,
                        wait_seconds=2.0,
                        retry_count=2,
                        site_config=EXAMPLE_SITE,
                    )
                self.assertEqual(calls, 1)
                self.assertEqual(len(links), 0 if scenario == "timeout" else 1)

            with self.subTest(workflow="discover_course_menu_panopto_links", scenario=scenario):
                calls = 0

                def fake_menu(cmd, *, timeout, input_text=None):
                    nonlocal calls
                    calls += 1
                    if scenario == "timeout":
                        return _marker({"ok": True, "settled": False, "value": None, "cookies": None})
                    return _marker({
                        "ok": True,
                        "settled": True,
                        "value": {
                            "courseId": "_1_1",
                            "panoptoTools": [],
                            "classicStatus": 200,
                            "ultraStatus": 200,
                            "settled": True,
                        },
                        "cookies": None,
                    })

                with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
                     patch.object(browser_backend, "_run_cli", side_effect=fake_menu):
                    links = pan.discover_course_menu_panopto_links(
                        self.root,
                        BrowserSession(session="bench"),
                        wait_seconds=2.0,
                        retry_count=2,
                        course_id="_1_1",
                        pages=[],
                        site_config=EXAMPLE_SITE,
                    )
                self.assertEqual(calls, 1)
                self.assertEqual(links, [])

            with self.subTest(workflow="resolve_leganto_list", scenario=scenario):
                calls = 0

                def fake_leganto(cmd, *, timeout, input_text=None):
                    nonlocal calls
                    calls += 1
                    if scenario == "timeout":
                        return _marker({"ok": True, "settled": False, "value": None, "cookies": None})
                    return _marker({
                        "ok": True,
                        "settled": True,
                        "value": {"url": self.leganto_list, "title": "Readings", "citationCount": 2},
                        "cookies": [{"name": "leg", "value": "ok", "domain": "example.leganto.exlibrisgroup.com", "path": "/", "secure": True}],
                    })

                browser = BrowserSession(session="bench")
                store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())
                tool = rl.ReadingListTool(self.root, "_1_1", self.leganto_launch)
                with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
                     patch.object(browser_backend, "_run_cli", side_effect=fake_leganto):
                    resolved = rl.resolve_leganto_list(
                        browser,
                        tool,
                        wait_seconds=2.0,
                        retry_count=2,
                        site_config=EXAMPLE_SITE,
                        cookie_store=store,
                    )
                self.assertEqual(calls, 1)
                if scenario == "timeout":
                    self.assertIsNone(resolved)
                else:
                    self.assertEqual(resolved, (self.leganto_list, "Readings", 2))
                    self.assertEqual(store.cached_cookie_header(self.leganto_list), "leg=ok")

            with self.subTest(workflow="PanoptoProvider.bootstrap_auth", scenario=scenario):
                calls = 0

                def fake_bootstrap(cmd, *, timeout, input_text=None):
                    nonlocal calls
                    calls += 1
                    cookie_val = "stale" if scenario == "timeout" else "fresh"
                    return _marker({
                        "ok": True,
                        "cookies": [
                            {"name": ".ASPXAUTH", "value": cookie_val, "domain": "example.au.panopto.com", "path": "/", "secure": True},
                        ],
                    })

                browser = BrowserSession(session="bench")
                store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())
                store.update([
                    {"name": ".ASPXAUTH", "value": "stale", "domain": "example.au.panopto.com", "path": "/", "secure": True},
                ])
                fetcher = HttpFetcher(cookie_store=store, auth_origin=EXAMPLE_SITE.origin, site_config=EXAMPLE_SITE)
                session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=store.refresh)
                ctx = providers.FetchContext(
                    root=self.root,
                    tree={},
                    pages=[],
                    site=EXAMPLE_SITE,
                    request=FetchRequest(),
                    snapshot="snap-1",
                    session_factory=lambda: session,
                )
                try:
                    with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
                         patch.object(browser_backend, "_run_cli", side_effect=fake_bootstrap):
                        providers.PanoptoProvider().bootstrap_auth(
                            ctx, pan.PanoptoLink(self.viewer_url, course_root=self.root),
                        )
                finally:
                    fetcher.close()
                self.assertEqual(calls, 1)
                expected_cookie = ".ASPXAUTH=stale" if scenario == "timeout" else ".ASPXAUTH=fresh"
                self.assertEqual(store.cached_cookie_header(pan.delivery_info_url(EXAMPLE_SITE)), expected_cookie)


@unittest.skipIf(NODE_BIN is None, "node is required to execute generated ego-browser scripts")
class NodeJsScriptExecutionTests(unittest.TestCase):
    """Execute generated ego-browser JS scripts in real Node.js against mocked page/fetch/CDP."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.panopto_launch = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1"
        self.iframe_url = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1173_1&from=lti"
        self.recording_url = f"{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=rec-99"
        self.leganto_launch = f"{EXAMPLE_SITE.origin}/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_977_1"
        self.leganto_list = f"{EXAMPLE_SITE.leganto_origin}/leganto/nui/lists/75083168910001571"

    def test_panopto_tool_links_follows_iframe_and_polls_in_single_script(self) -> None:
        harness = f"""
        let virtualNow = 1000;
        Date.now = () => virtualNow;
        global.setTimeout = (fn, ms) => {{ __trace.sleeps.push(ms); virtualNow += ms; fn(); }};
        const reads = [
          {{ url: {json.dumps(self.panopto_launch)}, title: "Launch", links: [], iframes: ["https://evil.example/x", {json.dumps(self.iframe_url)}] }},
          {{ url: {json.dumps(self.iframe_url)}, title: "", links: [], iframes: [] }},
          {{ url: {json.dumps(self.iframe_url)}, title: "Recordings", links: [{{ text: "Lecture 1", href: {json.dumps(self.recording_url)} }}], iframes: [] }},
        ];
        global.taskSpace = async () => ({{
          page: () => ({{
            goto: async (u) => {{ __trace.gotos.push(u); }},
            evaluate: async () => {{ __trace.evals += 1; return JSON.stringify(reads.shift()); }},
            cdp: async () => ({{ cookies: [] }}),
          }}),
        }});
        """
        cli = _NodeBackedEgoCli(harness)
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", side_effect=cli):
            links = pan.resolve_panopto_tool_links(
                BrowserSession(session="t"),
                self.root,
                self.panopto_launch,
                wait_seconds=2.0,
                retry_count=2,
                site_config=EXAMPLE_SITE,
            )
        self.assertEqual(len(cli.calls), 1)
        self.assertEqual(cli.traces[0]["gotos"], [self.panopto_launch, self.iframe_url])
        self.assertEqual(cli.traces[0]["evals"], 3)
        self.assertEqual(cli.traces[0]["sleeps"], [250])
        self.assertEqual([(l.url, l.link_title) for l in links], [(self.recording_url, "Lecture 1")])

    def test_course_menu_script_runs_two_async_fetches_and_stops_on_empty_200(self) -> None:
        harness = f"""
        let virtualNow = 1000;
        Date.now = () => virtualNow;
        global.setTimeout = (fn, ms) => {{ __trace.sleeps.push(ms); virtualNow += ms; fn(); }};
        global.location = {{ origin: {json.dumps(EXAMPLE_SITE.origin)} }};
        global.XMLHttpRequest = function() {{ __trace.xhrCalls += 1; throw new Error("XHR forbidden"); }};
        global.DOMParser = class {{
          parseFromString() {{ return {{ querySelectorAll: () => [] }}; }}
        }};
        global.fetch = async (url, opts) => {{
          __trace.fetchCalls.push({{ url, credentials: opts && opts.credentials }});
          if (url.includes('courseMenu.jsp')) {{
            return {{ ok: true, status: 200, text: async () => '<html><body><a href="/home">Home</a></body></html>' }};
          }}
          return {{ ok: true, status: 200, text: async () => JSON.stringify({{ results: [] }}) }};
        }};
        global.taskSpace = async () => ({{
          page: () => ({{
            goto: async (u) => {{ __trace.gotos.push(u); }},
            evaluate: async (script) => {{ __trace.evals += 1; return await eval(script); }},
            cdp: async () => ({{ cookies: [] }}),
          }}),
        }});
        """
        cli = _NodeBackedEgoCli(harness)
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", side_effect=cli):
            links = pan.discover_course_menu_panopto_links(
                self.root,
                BrowserSession(session="t"),
                wait_seconds=2.0,
                retry_count=2,
                course_id="_9007_1",
                pages=[],
                site_config=EXAMPLE_SITE,
            )
        self.assertEqual(links, [])
        self.assertEqual(len(cli.calls), 1)
        trace = cli.traces[0]
        self.assertEqual(trace["xhrCalls"], 0)
        self.assertEqual(trace["evals"], 1)
        self.assertEqual(trace["sleeps"], [])
        self.assertEqual(len(trace["fetchCalls"]), 2)
        self.assertTrue(all(call["credentials"] == "same-origin" for call in trace["fetchCalls"]))

    def test_leganto_poll_captures_cookies_in_same_script_and_timeout_has_no_trailing_sleep(self) -> None:
        harness_settle = f"""
        let virtualNow = 1000;
        Date.now = () => virtualNow;
        global.setTimeout = (fn, ms) => {{ __trace.sleeps.push(ms); virtualNow += ms; fn(); }};
        const reads = [
          {{ url: {json.dumps(self.leganto_launch)}, title: "", citationCount: 0 }},
          {{ url: {json.dumps(self.leganto_list)}, title: "Week 1", citationCount: 4 }},
        ];
        global.taskSpace = async () => ({{
          page: () => ({{
            goto: async (u) => {{ __trace.gotos.push(u); }},
            evaluate: async () => {{ __trace.evals += 1; return JSON.stringify(reads.shift()); }},
            cdp: async (method, params) => {{
              __trace.cdpCalls.push({{ method, urls: params.urls }});
              return {{ cookies: [{{ name: "leg_sid", value: "v1", domain: "example.leganto.exlibrisgroup.com", path: "/", secure: true }}] }};
            }},
          }}),
        }});
        """
        cli = _NodeBackedEgoCli(harness_settle)
        browser = BrowserSession(session="t")
        store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())
        tool = rl.ReadingListTool(self.root, "_1_1", self.leganto_launch)
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", side_effect=cli):
            resolved = rl.resolve_leganto_list(
                browser, tool, wait_seconds=2.0, retry_count=2, site_config=EXAMPLE_SITE, cookie_store=store,
            )
        self.assertEqual(len(cli.calls), 1)
        self.assertEqual(resolved, (self.leganto_list, "Week 1", 4))
        self.assertEqual(cli.traces[0]["sleeps"], [250])
        self.assertEqual(len(cli.traces[0]["cdpCalls"]), 1)
        self.assertEqual(store.cached_cookie_header(self.leganto_list), "leg_sid=v1")

        # Timeout case: 1.0s budget -> 5 reads, 4 sleeps of 250ms, no trailing sleep, no cookie fetch.
        harness_timeout = f"""
        let virtualNow = 1000;
        Date.now = () => virtualNow;
        global.setTimeout = (fn, ms) => {{ __trace.sleeps.push(ms); virtualNow += ms; fn(); }};
        global.taskSpace = async () => ({{
          page: () => ({{
            goto: async (u) => {{ __trace.gotos.push(u); }},
            evaluate: async () => {{ __trace.evals += 1; return JSON.stringify({{ url: {json.dumps(self.leganto_launch)}, title: "", citationCount: 0 }}); }},
            cdp: async (method, params) => {{ __trace.cdpCalls.push({{ method }}); return {{ cookies: [] }}; }},
          }}),
        }});
        """
        cli_timeout = _NodeBackedEgoCli(harness_timeout)
        with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
             patch.object(browser_backend, "_run_cli", side_effect=cli_timeout):
            resolved_timeout = rl.resolve_leganto_list(
                browser, tool, wait_seconds=1.0, retry_count=1, site_config=EXAMPLE_SITE, cookie_store=store,
            )
        self.assertIsNone(resolved_timeout)
        self.assertEqual(len(cli_timeout.calls), 1)
        self.assertEqual(cli_timeout.traces[0]["evals"], 5)
        self.assertEqual(cli_timeout.traces[0]["sleeps"], [250, 250, 250, 250])
        self.assertEqual(cli_timeout.traces[0]["cdpCalls"], [])

    def test_bootstrap_auth_polls_cookies_in_single_script_until_panopto_cookie_changes(self) -> None:
        harness = """
        let virtualNow = 1000;
        Date.now = () => virtualNow;
        global.setTimeout = (fn, ms) => { __trace.sleeps.push(ms); virtualNow += ms; fn(); };
        const snapshots = [
          [{ name: ".ASPXAUTH", value: "stale", domain: "example.au.panopto.com", path: "/", secure: true }],
          [{ name: ".ASPXAUTH", value: "stale", domain: "example.au.panopto.com", path: "/", secure: true }],
          [{ name: ".ASPXAUTH", value: "fresh", domain: "example.au.panopto.com", path: "/", secure: true }],
        ];
        global.taskSpace = async () => ({
          page: () => ({
            goto: async (u) => { __trace.gotos.push(u); },
            cdp: async (method, params) => {
              __trace.cdpCalls.push({ method, urls: params.urls });
              return { cookies: snapshots.shift() || [] };
            },
          }),
        });
        """
        cli = _NodeBackedEgoCli(harness)
        browser = BrowserSession(session="t")
        store = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())
        store.update([
            {"name": ".ASPXAUTH", "value": "stale", "domain": "example.au.panopto.com", "path": "/", "secure": True},
        ])
        fetcher = HttpFetcher(cookie_store=store, auth_origin=EXAMPLE_SITE.origin, site_config=EXAMPLE_SITE)
        session = SimpleNamespace(transport=lambda: (browser, fetcher), refresh_credentials=store.refresh)
        ctx = providers.FetchContext(
            root=self.root,
            tree={},
            pages=[],
            site=EXAMPLE_SITE,
            request=FetchRequest(),
            snapshot="snap-1",
            session_factory=lambda: session,
        )
        try:
            with patch.object(browser_backend, "_resolve_tool", return_value=EGO_TOOL), \
                 patch.object(browser_backend, "_run_cli", side_effect=cli):
                providers.PanoptoProvider().bootstrap_auth(
                    ctx, pan.PanoptoLink(self.recording_url, course_root=self.root),
                )
        finally:
            fetcher.close()
        self.assertEqual(len(cli.calls), 1)
        self.assertEqual(cli.traces[0]["gotos"], [self.recording_url])
        self.assertEqual(len(cli.traces[0]["cdpCalls"]), 3)
        self.assertEqual(cli.traces[0]["sleeps"], [250, 250])
        self.assertEqual(store.cached_cookie_header(pan.delivery_info_url(EXAMPLE_SITE)), ".ASPXAUTH=fresh")


if __name__ == "__main__":
    unittest.main()
