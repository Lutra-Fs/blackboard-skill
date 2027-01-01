from __future__ import annotations

import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# Keep standalone (`python3 tests/test_cookie_store.py`) runs offline: a
# BrowserSession never launches anything at construction, and cookie fetches
# intercepted at the session seam — a FakeBrowser double or a patched
# BrowserSession method — so no transport I/O happens.

from blackboard import panopto_transcripts as pan
from blackboard import course_service as svc
from blackboard.browser_backend import BrowserSession, BrowserUnavailable
from blackboard.cookie_store import CookieStore
from site_fixture import EXAMPLE_SITE
from blackboard.cli_requests import BrowserOptions  # noqa: E402


EXAMPLE_DOMAINS = EXAMPLE_SITE.cookie_origins()
ORIGIN = EXAMPLE_SITE.origin
LEARN_API = f"{ORIGIN}/learn/api"
LEGANTO_RIS = "https://example.leganto.exlibrisgroup.com/leganto/rl/files/ris/list/123"


class FakeBrowser:
    """Minimal resolved-session double: records cookie fetches, never does I/O."""

    def __init__(self, cookies=None, error=None, backend="ego", delay=0.0):
        self.backend = backend
        self.session = "blackboard-sync"
        self.fetched_urls: list[list[str]] = []
        self.fetch_threads: list[int] = []
        self.max_concurrent = 0
        self._active = 0
        self._stats_lock = threading.Lock()
        self._cookies = list(cookies or [])
        self._error = error
        self._delay = delay

    def cookies(self, urls):
        with self._stats_lock:
            self._active += 1
            self.max_concurrent = max(self.max_concurrent, self._active)
            self.fetched_urls.append(list(urls))
            self.fetch_threads.append(threading.get_ident())
        try:
            if self._delay > 0:
                time.sleep(self._delay)
            if self._error is not None:
                raise self._error
            return [dict(cookie) for cookie in self._cookies]
        finally:
            with self._stats_lock:
                self._active -= 1


class CookieStoreTests(unittest.TestCase):
    def test_cookie_header_refetches_after_expiry(self) -> None:
        browser = FakeBrowser([{"name": "a", "value": "1", "domain": "learn.example.edu"}])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        clock = iter((1000.0, 1100.0, 2000.0))
        with patch("blackboard.cookie_store.time.time", side_effect=lambda: next(clock)):
            first = store.cookie_header(LEARN_API, max_age_seconds=300)
            second = store.cookie_header(LEARN_API, max_age_seconds=300)
            self.assertEqual(first, "a=1")
            self.assertEqual(first, second)
            self.assertEqual(len(browser.fetched_urls), 1)
            store.cookie_header(LEARN_API, max_age_seconds=300)
        self.assertEqual(len(browser.fetched_urls), 2)

    def test_refresh_forces_refetch(self) -> None:
        browser = FakeBrowser([{"name": "a", "value": "1", "domain": "learn.example.edu"}])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        self.assertIsNone(store.warm())
        self.assertIsNone(store.refresh())
        self.assertEqual(len(browser.fetched_urls), 2)

    def test_fetch_includes_httponly_cookies(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "JSESSIONID", "value": "abc", "httpOnly": False, "domain": "learn.example.edu"},
            {"name": "BbRouter", "value": "long-value", "httpOnly": True, "domain": "learn.example.edu"},
            {"name": "samlCookie", "value": "saml", "httpOnly": True, "domain": "learn.example.edu"},
        ]), domains=EXAMPLE_DOMAINS)
        header = store.cookie_header(LEARN_API)
        self.assertIn("JSESSIONID=abc", header)
        self.assertIn("BbRouter=long-value", header)
        self.assertIn("samlCookie=saml", header)

    def test_fetch_wraps_backend_failure_with_backend_name(self) -> None:
        browser = FakeBrowser(
            error=RuntimeError("ego-browser cookie fetch failed: could not launch /fake/ego-browser: refused"),
            backend="ego",
        )
        with self.assertRaises(RuntimeError) as ctx:
            CookieStore(browser, domains=EXAMPLE_DOMAINS).warm()
        self.assertIn("refused", str(ctx.exception))
        self.assertIn("cookie fetch via ego backend failed", str(ctx.exception))

    def test_multi_domain_passes_all_urls_to_backend(self) -> None:
        domains = (
            "https://learn.example.edu/",
            "https://example.leganto.exlibrisgroup.com/",
        )
        browser = FakeBrowser([{"name": "a", "value": "1"}])
        CookieStore(browser, domains=domains).warm()
        self.assertEqual(browser.fetched_urls, [list(domains)])

    def test_skips_cookies_without_value(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "good", "value": "v", "domain": "learn.example.edu"},
            {"name": "empty", "value": ""},
            {"value": "no-name"},
            {},
        ]), domains=EXAMPLE_DOMAINS)
        header = store.cookie_header(LEARN_API)
        self.assertEqual(header, "good=v")

    def test_cookie_header_filters_by_origin(self) -> None:
        """A Blackboard request must not carry Leganto cookies (and vice versa)."""
        store = CookieStore(FakeBrowser([
            {"name": "BbRouter", "value": "bb-val", "domain": "learn.example.edu"},
            {"name": "JSESSIONID", "value": "js-val", "domain": "learn.example.edu"},
            {"name": "institute", "value": "leg-val", "domain": "example.leganto.exlibrisgroup.com"},
            {"name": "XSRF-TOKEN", "value": "xsrf-val", "domain": "example.leganto.exlibrisgroup.com"},
            {"name": "shared", "value": "s", "domain": ".example.edu"},
        ]), domains=EXAMPLE_DOMAINS)
        bb_header = store.cookie_header("https://learn.example.edu/learn/api/v1/courses")
        self.assertIn("BbRouter=bb-val", bb_header)
        self.assertIn("JSESSIONID=js-val", bb_header)
        self.assertIn("shared=s", bb_header)
        self.assertNotIn("institute=", bb_header)
        self.assertNotIn("XSRF-TOKEN=", bb_header)

        store.refresh()
        leg_header = store.cookie_header("https://example.leganto.exlibrisgroup.com/leganto/rl/files/ris/list/123")
        self.assertIn("institute=leg-val", leg_header)
        self.assertIn("XSRF-TOKEN=xsrf-val", leg_header)
        self.assertNotIn("BbRouter=", leg_header)
        self.assertNotIn("shared=", leg_header)

    def test_cookie_header_enforces_rfc6265_path_boundaries(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "trailing_slash", "value": "1", "domain": "learn.example.edu", "path": "/learn/"},
            {"name": "no_slash", "value": "2", "domain": "learn.example.edu", "path": "/learn"},
            {"name": "root_scoped", "value": "3", "domain": "learn.example.edu", "path": "/"},
        ]), domains=EXAMPLE_DOMAINS)

        def pairs(url: str) -> set[str]:
            header = store.cookie_header(url)
            return set(header.split("; ")) if header else set()

        self.assertEqual(
            pairs("https://learn.example.edu/learn/api/status"),
            {"trailing_slash=1", "no_slash=2", "root_scoped=3"},
        )
        self.assertEqual(
            pairs("https://learn.example.edu/learn/"),
            {"trailing_slash=1", "no_slash=2", "root_scoped=3"},
        )
        self.assertEqual(
            pairs("https://learn.example.edu/learn"),
            {"no_slash=2", "root_scoped=3"},
        )
        self.assertEqual(
            pairs("https://learn.example.edu/learning/public"),
            {"root_scoped=3"},
        )
        self.assertEqual(
            pairs("https://learn.example.edu"),
            {"root_scoped=3"},
        )

    def test_cookie_header_rejects_an_empty_url_before_any_fetch(self) -> None:
        """No URL means no origin to match against: never fall back to every cookie."""
        store = CookieStore(FakeBrowser([
            {"name": "BbRouter", "value": "secret", "domain": "learn.example.edu", "path": "/"},
            {"name": "other", "value": "x", "domain": "other.example.com", "path": "/"},
        ]), domains=EXAMPLE_DOMAINS)
        browser = store._source

        with self.assertRaises(ValueError):
            store.cookie_header("")
        with self.assertRaises(ValueError):
            store.cookie_header("")
        self.assertEqual(browser.fetched_urls, [])

    def test_cookie_header_fails_closed_on_hostless_urls(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "BbRouter", "value": "secret", "domain": "learn.example.edu", "path": "/"},
            {"name": "other", "value": "x", "domain": "other.example.com", "path": "/"},
        ]), domains=EXAMPLE_DOMAINS)
        self.assertEqual(store.cookie_header("/relative/path"), "")
        self.assertEqual(store.cookie_header("relative/path"), "")
        self.assertEqual(store.cookie_header("https://./learn"), "")

    def test_cookie_header_normalizes_trailing_dot_hostnames(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "host_plain", "value": "1", "domain": "learn.example.edu", "hostOnly": True},
            {"name": "host_dot", "value": "2", "domain": "learn.example.edu.", "hostOnly": True},
            {"name": "domain_plain", "value": "3", "domain": ".example.edu"},
            {"name": "domain_dot", "value": "4", "domain": ".example.edu."},
            {"name": "other", "value": "5", "domain": "other.example.com"},
        ]), domains=EXAMPLE_DOMAINS)

        header = store.cookie_header("https://learn.example.edu./learn/api")
        self.assertIn("host_plain=1", header)
        self.assertIn("host_dot=2", header)
        self.assertIn("domain_plain=3", header)
        self.assertIn("domain_dot=4", header)
        self.assertNotIn("other=", header)

    def test_cookie_header_keeps_host_only_cookies_off_sibling_hosts(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "host", "value": "1", "domain": "blackboard.example.edu", "hostOnly": True, "path": "/learn"},
            {"name": "domain", "value": "2", "domain": ".example.edu", "hostOnly": False, "path": "/"},
        ]), domains=("https://blackboard.example.edu",))

        self.assertIn("host=1", store.cookie_header("https://blackboard.example.edu/learn/api"))
        self.assertIn("domain=2", store.cookie_header("https://blackboard.example.edu/learn/api"))
        # A host-only cookie never matches a sibling subdomain, nor a path outside its own.
        self.assertNotIn("host=1", store.cookie_header("https://blackboard.example.edu/ultra"))
        self.assertNotIn("host=1", store.cookie_header("https://other.example.edu/learn/api"))
        self.assertIn("domain=2", store.cookie_header("https://other.example.edu/learn/api"))

    def test_cookie_header_skips_expired_and_keeps_session_cookies(self) -> None:
        now = 1_700_000_000.0
        store = CookieStore(FakeBrowser([
            {"name": "expired_old", "value": "1", "domain": "learn.example.edu", "expires": 1},
            {"name": "expired_now", "value": "2", "domain": "learn.example.edu", "expires": now},
            {"name": "valid_future", "value": "3", "domain": "learn.example.edu", "expires": now + 60},
            {"name": "session_minus_one", "value": "4", "domain": "learn.example.edu", "expires": -1},
            {"name": "session_zero", "value": "5", "domain": "learn.example.edu", "expires": 0},
            {"name": "session_none", "value": "6", "domain": "learn.example.edu", "expires": None},
            {"name": "session_absent", "value": "7", "domain": "learn.example.edu"},
            {"name": "malformed_str", "value": "8", "domain": "learn.example.edu", "expires": "not-a-timestamp"},
            {"name": "malformed_bool", "value": "9", "domain": "learn.example.edu", "expires": True},
            {"name": "malformed_nan", "value": "10", "domain": "learn.example.edu", "expires": float("nan")},
        ]), domains=EXAMPLE_DOMAINS)

        with patch("blackboard.cookie_store.time.time", return_value=now):
            header = store.cookie_header("https://learn.example.edu/learn/api")

        self.assertNotIn("expired_old=", header)
        self.assertNotIn("expired_now=", header)
        self.assertIn("valid_future=3", header)
        self.assertIn("session_minus_one=4", header)
        self.assertIn("session_zero=5", header)
        self.assertIn("session_none=6", header)
        self.assertIn("session_absent=7", header)
        self.assertIn("malformed_str=8", header)
        self.assertIn("malformed_bool=9", header)
        self.assertIn("malformed_nan=10", header)

    def test_concurrent_cookie_header_fetches_once(self) -> None:
        """Six concurrent cold callers must share a single browser.cookies() call."""
        browser = FakeBrowser(
            [{"name": "BbRouter", "value": "bb-val", "domain": "learn.example.edu"}],
            delay=0.05,
        )
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        url = "https://learn.example.edu/bbcswebdav/file.pdf"
        barrier = threading.Barrier(6, timeout=5)

        def worker() -> str:
            barrier.wait()
            return store.cookie_header(url)

        with ThreadPoolExecutor(max_workers=6) as pool:
            headers = list(pool.map(lambda _: worker(), range(6)))

        self.assertEqual(headers, ["BbRouter=bb-val"] * 6)
        self.assertEqual(len(browser.fetched_urls), 1)
        self.assertEqual(browser.max_concurrent, 1)

    def test_concurrent_refresh_and_cookie_header_do_not_deadlock(self) -> None:
        """Concurrent refresh() and cookie_header() serialize cleanly without deadlock."""
        entered_refresh_fetch = threading.Event()
        release_refresh_fetch = threading.Event()
        call_count = 0

        class ControlledBrowser(FakeBrowser):
            def cookies(self, urls):
                nonlocal call_count
                call_count += 1
                current = call_count
                if current == 2:
                    entered_refresh_fetch.set()
                    release_refresh_fetch.wait(timeout=5)
                return super().cookies(urls)

        browser = ControlledBrowser(
            [{"name": "BbRouter", "value": "v1", "domain": "learn.example.edu"}]
        )
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        url = "https://learn.example.edu/learn/api/v1/courses"
        self.assertEqual(store.cookie_header(url), "BbRouter=v1")

        # Update cookies for the refresh fetch, then start refresh in a worker thread.
        browser._cookies = [{"name": "BbRouter", "value": "v2", "domain": "learn.example.edu"}]
        with ThreadPoolExecutor(max_workers=5) as pool:
            refresh_future = pool.submit(store.refresh)
            self.assertTrue(entered_refresh_fetch.wait(timeout=5))
            # While refresh holds the lock with _cached=None, concurrent readers block
            # and then share the refreshed snapshot without issuing extra fetches.
            reader_futures = [pool.submit(store.cookie_header, url) for _ in range(4)]
            time.sleep(0.02)
            release_refresh_fetch.set()

            refreshed = refresh_future.result(timeout=5)
            reader_headers = [f.result(timeout=5) for f in reader_futures]

        self.assertIsNone(refreshed)
        self.assertEqual(reader_headers, ["BbRouter=v2"] * 4)
        self.assertEqual(len(browser.fetched_urls), 2)
        self.assertEqual(browser.max_concurrent, 1)

    def test_retry_succeeds_after_fetch_raw_failure(self) -> None:
        """A failed _fetch_raw() must leave _cached empty and release the lock for retries."""
        browser = FakeBrowser(
            [{"name": "BbRouter", "value": "ok", "domain": "learn.example.edu"}],
            error=RuntimeError("transient daemon failure"),
        )
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)

        with self.assertRaises(BrowserUnavailable):
            store.warm()
        self.assertIsNone(store._cached)

        # Clear the transient error and confirm the next call retries and populates cache.
        browser._error = None
        self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=ok")
        self.assertEqual(len(browser.fetched_urls), 2)

        # Also verify refresh() releases the lock and leaves _cached=None on failure.
        browser._error = RuntimeError("refresh failure")
        with self.assertRaises(BrowserUnavailable):
            store.refresh()
        self.assertIsNone(store._cached)

        browser._error = None
        self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=ok")
        self.assertEqual(len(browser.fetched_urls), 4)


class CookieStoreUpdateTests(unittest.TestCase):
    def test_update_injects_cookies_without_browser_subprocess(self) -> None:
        browser = MagicMock()
        browser.cookies.side_effect = AssertionError("update() must not call browser.cookies()")
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)

        panopto_url = pan.delivery_info_url(EXAMPLE_SITE)
        self.assertIsNone(store._cached)  # cold: no read has happened yet

        self.assertIsNone(store.update([
            {"name": ".ASPXAUTH", "value": "fresh-panopto", "domain": "example.au.panopto.com", "path": "/", "secure": True},
            {"name": "leganto_sid", "value": "fresh-leg", "domain": "example.leganto.exlibrisgroup.com", "path": "/", "secure": True},
            {"name": "empty", "value": ""},
            {"value": "no-name"},
        ]))

        # The snapshot is injected whole, yet each origin still reads only its own cookies.
        self.assertEqual(store.cookie_header(panopto_url), ".ASPXAUTH=fresh-panopto")
        self.assertEqual(store.cookie_header(LEGANTO_RIS), "leganto_sid=fresh-leg")
        self.assertEqual(store.cookie_header(LEARN_API), "")
        self.assertEqual(store.cookie_header(panopto_url), ".ASPXAUTH=fresh-panopto")
        self.assertEqual(store.cookie_header(LEGANTO_RIS), "leganto_sid=fresh-leg")
        browser.cookies.assert_not_called()

    def test_no_read_path_concatenates_cookies_across_origins(self) -> None:
        """Every read is origin-scoped: no API returns a merged all-origins header."""
        browser = FakeBrowser([
            {"name": "BbRouter", "value": "bb", "domain": "learn.example.edu"},
            {"name": "leganto_sid", "value": "leg", "domain": "example.leganto.exlibrisgroup.com"},
            {"name": ".ASPXAUTH", "value": "pan", "domain": "example.au.panopto.com"},
        ])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        panopto_url = pan.delivery_info_url(EXAMPLE_SITE)

        self.assertIsNone(store.warm())
        self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=bb")
        self.assertEqual(store.cookie_header(LEGANTO_RIS), "leganto_sid=leg")
        self.assertEqual(store.cookie_header(panopto_url), ".ASPXAUTH=pan")
        self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=bb")
        self.assertIsNone(store.refresh())
        self.assertEqual(store.cookie_header(LEGANTO_RIS), "leganto_sid=leg")
        self.assertEqual(store.cookie_header(panopto_url), ".ASPXAUTH=pan")
        self.assertEqual(len(browser.fetched_urls), 2)


class CookieStoreWarmTests(unittest.TestCase):
    def test_warm_fills_the_cache_once_within_the_max_age(self) -> None:
        browser = FakeBrowser([{"name": "BbRouter", "value": "v", "domain": "learn.example.edu"}])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        clock = {"now": 1000.0}
        with patch("blackboard.cookie_store.time.time", side_effect=lambda: clock["now"]):
            self.assertIsNone(store.warm())
            self.assertIsNone(store.warm())  # fresh cache: no second browser read
            self.assertEqual(len(browser.fetched_urls), 1)
            self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=v")
            self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=v")
            self.assertEqual(len(browser.fetched_urls), 1)
            clock["now"] = 1400.0  # older than max_age_seconds: the next warm re-reads
            self.assertIsNone(store.warm())
        self.assertEqual(len(browser.fetched_urls), 2)


class PrefetchProbesPrewarmTests(unittest.TestCase):
    """AttachmentsProvider.prefetch pre-warms CookieStore on the main thread before fanning out."""

    def _make_prefetch_inputs(self, session, count=6):
        from blackboard import providers
        from blackboard.cli_requests import FetchRequest

        urls = [f"{EXAMPLE_SITE.origin}/bbcswebdav/file_{i}.pdf" for i in range(count)]
        items = [providers.WorkItem("attachments", u, {}, lambda _s: {"status": "downloaded"}) for u in urls]
        db = SimpleNamespace(
            decision_info=lambda _key: None,
            reusable=lambda _key, _snapshot=None: True,
            revision=lambda _key: {"checked_snapshot": "old-snap"},
        )
        ctx = providers.FetchContext(
            root=Path.cwd(), tree={}, pages=[], site=EXAMPLE_SITE, request=FetchRequest(), snapshot="new-snap",
            session_factory=lambda: session,
        )
        probe_threads: set[int] = set()
        barrier = threading.Barrier(min(providers._PROBE_WORKERS, count), timeout=5)

        def make_probe(_ctx, url):
            def _probe():
                probe_threads.add(threading.get_ident())
                if len(probe_threads) <= barrier.parties:
                    try:
                        barrier.wait()
                    except threading.BrokenBarrierError:
                        pass
                hdr = session.cookies.cookie_header(url)
                return {"effective_url": url, "cookie": hdr}
            return _probe

        provider = providers.AttachmentsProvider()
        provider.probe = make_probe
        return db, ctx, items, provider, probe_threads

    def test_prefetch_probes_prewarms_cookies_on_main_thread(self) -> None:
        browser = FakeBrowser(
            [{"name": "BbRouter", "value": "warm", "domain": "learn.example.edu"}],
            delay=0.03,
        )
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        session = SimpleNamespace(cookies=store)
        db, ctx, items, provider, _probe_threads = self._make_prefetch_inputs(session, count=6)

        main_tid = threading.get_ident()
        provider.prefetch(db, ctx, items)

        self.assertEqual(len(ctx.attachment_probes), 6)
        self.assertTrue(all(tag == "ok" and payload["cookie"] == "BbRouter=warm"
                            for tag, payload in ctx.attachment_probes.values()))
        self.assertEqual(len(browser.fetched_urls), 1)
        self.assertEqual(browser.max_concurrent, 1)
        self.assertEqual(browser.fetch_threads, [main_tid])

    def test_prefetch_probes_falls_back_to_empty_on_prewarm_acquisition_error(self) -> None:
        browser = FakeBrowser(error=RuntimeError("browser daemon unreachable"))
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        session = SimpleNamespace(cookies=store)
        probe_called = False

        def unexpected_probe(_ctx, _url):
            def _probe():
                nonlocal probe_called
                probe_called = True
                return {}
            return _probe

        db, ctx, items, _provider, _ = self._make_prefetch_inputs(session, count=4)
        from blackboard import providers
        provider = providers.AttachmentsProvider()
        provider.probe = unexpected_probe

        provider.prefetch(db, ctx, items)

        self.assertEqual(ctx.attachment_probes, {})
        self.assertFalse(probe_called)
        self.assertEqual(len(browser.fetched_urls), 1)
        self.assertIsNone(store._cached)

class SameBackendInvariantTests(unittest.TestCase):
    """Cookies always come from the one provider the session owns — there is no other one."""

    def test_service_session_store_reads_through_the_session_cookie_provider(self) -> None:
        session = svc.Session("_1_", BrowserOptions(), site_config=EXAMPLE_SITE)
        self.assertIs(session.cookies._source, session.cookie_provider)
        self.assertEqual(session.cookie_provider.backend, "ego")
        with patch.object(BrowserSession, "cookies",
                          return_value=[{"name": "BbRouter", "value": "x", "domain": "learn.example.edu"}]) as ego_cookies:
            header = session.cookies.cookie_header(LEARN_API)
        self.assertIn("BbRouter=x", header)
        ego_cookies.assert_called_once()
        # The browser backend is a CookieProvider: reading cookies is its entire surface.
        for name in ("open_and_poll_json", "open_and_poll_cookies"):
            self.assertFalse(hasattr(session.cookie_provider, name))
        session.close()


class _StaticCookieProvider:
    """A non-browser ``CookieProvider``: an in-memory jar with the protocol's three members."""

    backend = "memory"

    def __init__(self, cookies: list[dict]) -> None:
        self._cookies = cookies
        self.reads: list[list[str] | None] = []
        self.closed = 0

    def cookies(self, urls: list[str] | None = None) -> list[dict]:
        self.reads.append(urls)
        return list(self._cookies)

    def close(self) -> None:
        self.closed += 1


class CustomCookieProviderTests(unittest.TestCase):
    def test_store_reads_through_any_cookie_provider(self) -> None:
        provider = _StaticCookieProvider([
            {"name": "BbRouter", "value": "jar-1", "domain": "learn.example.edu", "path": "/", "secure": True},
        ])
        store = CookieStore(provider, domains=EXAMPLE_SITE.cookie_origins())
        self.assertEqual(store.cookie_header(LEARN_API), "BbRouter=jar-1")
        self.assertEqual(provider.reads, [list(EXAMPLE_SITE.cookie_origins())])
        store.refresh()
        self.assertEqual(len(provider.reads), 2)
        self.assertEqual(store.cookie_header("https://cdn.example.com/file"), "")

    def test_provider_read_failure_is_browser_unavailable(self) -> None:
        class _Broken(_StaticCookieProvider):
            def cookies(self, urls=None):
                raise RuntimeError("fixture transport failure")

        store = CookieStore(_Broken([]), domains=EXAMPLE_SITE.cookie_origins())
        with self.assertRaises(BrowserUnavailable) as ctx:
            store.cookie_header(LEARN_API)
        self.assertIn("memory backend failed", str(ctx.exception))

    def test_session_accepts_a_custom_cookie_provider_and_closes_it(self) -> None:
        from blackboard.safe_fetch import HttpFetcher
        from http_fixture import ScriptedTransport, mock_response

        provider = _StaticCookieProvider([
            {"name": "session", "value": "jar-2", "domain": "learn.example.edu", "path": "/", "secure": True},
        ])
        mock = ScriptedTransport(lambda _request: mock_response(200, body=b'{}'))
        with patch.object(svc, "BrowserSession", side_effect=AssertionError("default backend must not be built")), \
                patch.object(svc, "HttpFetcher", partial(HttpFetcher, transport=mock.transport)):
            session = svc.Session("_1_", BrowserOptions(), site_config=EXAMPLE_SITE, cookie_provider=provider)
            fetcher = session.fetcher
            self.assertIs(session.cookie_provider, provider)
            self.assertIs(session.cookies._source, provider)
            self.assertEqual(fetcher.fetch_json(ORIGIN + "/learn/api/public/v1/courses/_1_1/contents"), {})
            session.close()
        request, = mock.requests
        self.assertEqual(request.headers.get('Cookie'), "session=jar-2")
        self.assertEqual(provider.closed, 1)


if __name__ == "__main__":
    unittest.main()
