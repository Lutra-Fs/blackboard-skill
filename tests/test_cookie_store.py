from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# Keep standalone (`python3 tests/test_cookie_store.py`) runs offline: any
# BrowserSession constructed here pins to the kimi transport (no probes, no
# CLIs). Cookie fetches are intercepted at the resolved-session seam — a
# FakeBrowser double or a patched backend impl — so no transport I/O happens.
os.environ.setdefault("BLACKBOARD_BROWSER_BACKEND", "kimi")

from blackboard import browser_backend
from blackboard import course_service as svc
from blackboard.browser_backend import BrowserSession, BrowserUnavailable
from blackboard.cookie_store import CookieStore
from site_fixture import EXAMPLE_SITE
from blackboard.cli_requests import BrowserOptions  # noqa: E402


EXAMPLE_DOMAINS = EXAMPLE_SITE.cookie_origins()


class FakeBrowser:
    """Minimal resolved-session double: records cookie fetches, never does I/O."""

    def __init__(self, cookies=None, error=None, backend="kimi", delay=0.0):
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
        browser = FakeBrowser([{"name": "a", "value": "1"}])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        clock = iter((1000.0, 1100.0, 2000.0))
        with patch("blackboard.cookie_store.time.time", side_effect=lambda: next(clock)):
            first = store.cookie_header(max_age_seconds=300)
            second = store.cookie_header(max_age_seconds=300)
            self.assertEqual(first, "a=1")
            self.assertEqual(first, second)
            self.assertEqual(len(browser.fetched_urls), 1)
            store.cookie_header(max_age_seconds=300)
        self.assertEqual(len(browser.fetched_urls), 2)

    def test_refresh_forces_refetch(self) -> None:
        browser = FakeBrowser([{"name": "a", "value": "1"}])
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        store.cookie_header()
        store.refresh()
        self.assertEqual(len(browser.fetched_urls), 2)

    def test_fetch_includes_httponly_cookies(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "JSESSIONID", "value": "abc", "httpOnly": False, "domain": "x.example"},
            {"name": "BbRouter", "value": "long-value", "httpOnly": True, "domain": "y.example"},
            {"name": "samlCookie", "value": "saml", "httpOnly": True, "domain": "y.example"},
        ]), domains=EXAMPLE_DOMAINS)
        header = store.cookie_header()
        self.assertIn("JSESSIONID=abc", header)
        self.assertIn("BbRouter=long-value", header)
        self.assertIn("samlCookie=saml", header)

    def test_fetch_wraps_backend_failure_with_backend_name(self) -> None:
        browser = FakeBrowser(
            error=RuntimeError("kimi-webbridge daemon unreachable at http://127.0.0.1:10086/command: refused"),
            backend="kimi",
        )
        with self.assertRaises(RuntimeError) as ctx:
            CookieStore(browser, domains=EXAMPLE_DOMAINS).cookie_header()
        self.assertIn("unreachable", str(ctx.exception))
        self.assertIn("cookie fetch via kimi backend failed", str(ctx.exception))

    def test_multi_domain_passes_all_urls_to_backend(self) -> None:
        domains = (
            "https://learn.example.edu/",
            "https://example.leganto.exlibrisgroup.com/",
        )
        browser = FakeBrowser([{"name": "a", "value": "1"}])
        CookieStore(browser, domains=domains).cookie_header()
        self.assertEqual(browser.fetched_urls, [list(domains)])

    def test_skips_cookies_without_value(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "good", "value": "v", "domain": "learn.example.edu"},
            {"name": "empty", "value": ""},
            {"value": "no-name"},
            {},
        ]), domains=EXAMPLE_DOMAINS)
        header = store.cookie_header()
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

    def test_cookie_header_fails_closed_on_hostless_urls(self) -> None:
        store = CookieStore(FakeBrowser([
            {"name": "BbRouter", "value": "secret", "domain": "learn.example.edu", "path": "/"},
            {"name": "other", "value": "x", "domain": "other.example.com", "path": "/"},
        ]), domains=EXAMPLE_DOMAINS)

        self.assertEqual(store.cookie_header("/relative/path"), "")
        self.assertEqual(store.cookie_header("relative/path"), "")
        self.assertEqual(store.cookie_header("https://./learn"), "")
        # Empty string preserves backwards-compatible all-cookies behavior.
        all_header = store.cookie_header("")
        self.assertIn("BbRouter=secret", all_header)
        self.assertIn("other=x", all_header)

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

        self.assertEqual(refreshed, "BbRouter=v2")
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
            store.cookie_header()
        self.assertIsNone(store._cached)

        # Clear the transient error and confirm the next call retries and populates cache.
        browser._error = None
        self.assertEqual(store.cookie_header(), "BbRouter=ok")
        self.assertEqual(len(browser.fetched_urls), 2)

        # Also verify refresh() releases the lock and leaves _cached=None on failure.
        browser._error = RuntimeError("refresh failure")
        with self.assertRaises(BrowserUnavailable):
            store.refresh()
        self.assertIsNone(store._cached)

        browser._error = None
        self.assertEqual(store.cookie_header(), "BbRouter=ok")
        self.assertEqual(len(browser.fetched_urls), 4)


class PrefetchProbesPrewarmTests(unittest.TestCase):
    """_prefetch_probes pre-warms CookieStore on the main thread before fanning out."""

    def _make_prefetch_inputs(self, session, count=6):
        urls = [f"{EXAMPLE_SITE.origin}/bbcswebdav/file_{i}.pdf" for i in range(count)]
        work = [("attachments", u, {}, lambda _s: {"status": "downloaded"}) for u in urls]
        db = SimpleNamespace(
            decision_info=lambda _key: None,
            reusable=lambda _key, _snap, _verified_dirs=None: True,
            revision=lambda _key: {"checked_snapshot": "old-snap"},
        )
        ctx = SimpleNamespace(
            request=SimpleNamespace(refresh=False),
            snapshot="new-snap",
            session_factory=lambda: session,
        )
        probe_threads: set[int] = set()
        barrier = threading.Barrier(min(svc._PROBE_WORKERS, count), timeout=5)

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

        registry = {"attachments": SimpleNamespace(probe=make_probe)}
        return db, ctx, work, registry, probe_threads

    def test_prefetch_probes_prewarms_cookies_on_main_thread(self) -> None:
        browser = FakeBrowser(
            [{"name": "BbRouter", "value": "warm", "domain": "learn.example.edu"}],
            delay=0.03,
        )
        store = CookieStore(browser, domains=EXAMPLE_DOMAINS)
        session = SimpleNamespace(cookies=store)
        db, ctx, work, registry, _probe_threads = self._make_prefetch_inputs(session, count=6)

        main_tid = threading.get_ident()
        prefetched = svc._prefetch_probes(db, ctx, work, registry)

        self.assertEqual(len(prefetched), 6)
        self.assertTrue(all(tag == "ok" and payload["cookie"] == "BbRouter=warm"
                            for tag, payload in prefetched.values()))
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

        db, ctx, work, _registry, _ = self._make_prefetch_inputs(session, count=4)
        registry = {"attachments": SimpleNamespace(probe=unexpected_probe)}

        prefetched = svc._prefetch_probes(db, ctx, work, registry)

        self.assertEqual(prefetched, {})
        self.assertFalse(probe_called)
        self.assertEqual(len(browser.fetched_urls), 1)
        self.assertIsNone(store._cached)

class SameBackendInvariantTests(unittest.TestCase):
    """Cookies always come from the browser the session resolved — never another one."""

    def test_service_session_store_reads_through_the_session_browser(self) -> None:
        session = svc.Session("_1_", BrowserOptions(browser_backend="kimi"), site_config=EXAMPLE_SITE)
        self.assertIs(session.cookies._browser, session.browser)
        self.assertEqual(session.browser.backend, "kimi")
        with patch.object(browser_backend._KimiImpl, "cookies",
                          return_value=[{"name": "BbRouter", "value": "x"}]) as kimi_cookies, \
                patch.object(browser_backend._EgoImpl, "cookies",
                             side_effect=AssertionError("ego must not be asked for cookies")):
            header = session.cookies.cookie_header()
        self.assertIn("BbRouter=x", header)
        kimi_cookies.assert_called_once()


if __name__ == "__main__":
    unittest.main()
