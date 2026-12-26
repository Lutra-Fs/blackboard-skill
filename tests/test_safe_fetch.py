from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard.safe_fetch import (
    DownloadOutcome,
    FetchError,
    HttpFetcher,
    _LimitedRedirectHandler,
    filename_from_content_disposition,
)


def _deeply_nested_json_bytes() -> bytes:
    """Return a JSON payload deep enough to trigger RecursionError on this runtime.

    Python 3.14 replaced the fixed C recursion limit with C-stack size checking,
    so 10,000 nested arrays fit on an 8 MiB stack while 200,000+ reliably overflow it.
    """
    depth = 200_000
    while depth <= 4_000_000:
        payload = ("[" * depth + "]" * depth).encode("ascii")
        try:
            json.loads(payload)
        except RecursionError:
            return payload
        depth *= 2
    raise AssertionError("json.loads did not raise RecursionError within depth bound")


class _FakeResponse:
    """Minimal stand-in for a urllib HTTPResponse."""

    def __init__(
        self,
        *,
        body: bytes = b"",
        status: int = 200,
        url: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self.status = status
        self._url = url
        self.headers = _HeaderMap(headers or {})

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:n], self._body[n:]
        return data

    def close(self) -> None:
        pass


class _HeaderMap(dict):
    """Case-insensitive header lookup mirroring urllib's http.client.HTTPMessage."""

    def get(self, key: str, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def _fetcher_with_response(response: _FakeResponse, *, cookie_store=None) -> HttpFetcher:
    """Build an HttpFetcher whose opener returns the scripted response."""
    fetcher = HttpFetcher(cookie_store=cookie_store)
    opener = MagicMock()
    opener.open.return_value = response
    fetcher._opener = opener
    return fetcher


class DownloadCookieAndHeaderTests(unittest.TestCase):
    def test_download_streams_in_chunks_and_enforces_max_bytes(self) -> None:
        """A response larger than max_bytes aborts and leaves no target file."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "big.pdf"
            resp = _FakeResponse(body=b"x" * 4096, url="https://cdn.example.com/big")
            fetcher = HttpFetcher(max_bytes=100)
            fetcher._opener = MagicMock()
            fetcher._opener.open.return_value = resp
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/big", dest)
            self.assertFalse(dest.exists())

    def test_download_enforces_per_call_max_bytes(self) -> None:
        """A per-call max_bytes tightens the fetcher limit without weakening self.max_bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "capped.html"
            resp = _FakeResponse(body=b"x" * 200, url="https://cdn.example.com/capped.html")
            fetcher = HttpFetcher(max_bytes=1024)
            fetcher._opener = MagicMock()
            fetcher._opener.open.return_value = resp
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/capped.html", dest, max_bytes=100)
            self.assertFalse(dest.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

            # Per-call max_bytes cannot weaken the instance-level max_bytes cap.
            resp2 = _FakeResponse(body=b"x" * 200, url="https://cdn.example.com/capped2.html")
            fetcher2 = HttpFetcher(max_bytes=100)
            fetcher2._opener = MagicMock()
            fetcher2._opener.open.return_value = resp2
            with self.assertRaises(FetchError):
                fetcher2.download("https://example.com/capped2.html", dest, max_bytes=1024)
            self.assertFalse(dest.exists())

            with self.assertRaises(ValueError):
                fetcher.download("https://example.com/capped.html", dest, max_bytes=0)

    def test_download_rejects_redirect_to_non_public_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.pdf"
            resp = _FakeResponse(body=b"x", url="http://internal.local/x")  # non-public
            fetcher = _fetcher_with_response(resp)
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/start", dest)

    def test_download_injects_cookie_only_when_store_present(self) -> None:
        disposition = "inline; filename*=UTF-8''MATH3015%20Week%201%20Exercises.pdf"
        body = b"%PDF-1.7\nfixture\n%%EOF\n"
        for store in (MagicMock(), None):
            with self.subTest(store=store), tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "out.pdf"
                if store is not None:
                    store.cookie_header.return_value = "JSESSIONID=abc; BbRouter=xyz"
                resp = _FakeResponse(
                    body=body, status=200, url="https://cdn.example.com/x",
                    headers={"Content-Disposition": disposition, "Content-Length": str(len(body))},
                )
                fetcher = _fetcher_with_response(resp, cookie_store=store)
                outcome = fetcher.download("https://learn.example.edu/xid-1", dest)
                self.assertIsInstance(outcome, DownloadOutcome)
                self.assertEqual(outcome.effective_url, "https://cdn.example.com/x")
                self.assertEqual(outcome.content_disposition, disposition)
                self.assertEqual(dest.read_bytes(), body)
                self.assertEqual(
                    filename_from_content_disposition(outcome.content_disposition),
                    "MATH3015 Week 1 Exercises.pdf",
                )
                # The request handed to opener.open carries the Cookie header
                # only when a cookie store was supplied.
                request = fetcher._opener.open.call_args[0][0]
                expected = "JSESSIONID=abc; BbRouter=xyz" if store is not None else None
                self.assertEqual(request.get_header("Cookie"), expected)


class ProbeTests(unittest.TestCase):
    def test_range_probe_uses_content_range_total_not_one_byte_length(self) -> None:
        resp = _FakeResponse(
            body=b"%", status=206, url="https://cdn.example.com/file",
            headers={"Content-Length": "1", "Content-Range": "bytes 0-0/12345"},
        )
        fetcher = _fetcher_with_response(resp)
        result = fetcher.probe("https://example.com/start")
        request = fetcher._opener.open.call_args[0][0]
        self.assertEqual(result["content_length"], 12345)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Range"), "bytes=0-0")

    def test_probe_returns_none_on_http_exception(self) -> None:
        import http.client

        class _TruncatedProbeResponse(_FakeResponse):
            def read(self, n: int = -1) -> bytes:
                raise http.client.IncompleteRead(b"", 1)

        resp = _TruncatedProbeResponse(
            status=206,
            url="https://cdn.example.com/file",
            headers={"Content-Length": "1", "Content-Range": "bytes 0-0/12345"},
        )
        fetcher = _fetcher_with_response(resp)
        self.assertIsNone(fetcher.probe("https://example.com/start"))


class EncodedDownloadTests(unittest.TestCase):
    def test_gzip_transfer_encoding_is_decoded_before_file_validation(self) -> None:
        body = b"%PDF-1.4\nfixture\n%%EOF\n"
        compressed = gzip.compress(body)
        resp = _FakeResponse(
            body=compressed, status=200, url="https://cdn.example.com/file.pdf",
            headers={
                "Content-Encoding": "gzip",
                "Content-Length": str(len(compressed)),
                "Content-Type": "application/pdf",
            },
        )
        fetcher = _fetcher_with_response(resp)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "file.pdf"
            fetcher.download("https://example.com/start", dest)
            self.assertEqual(dest.read_bytes(), body)

    def test_download_corrupt_gzip_raises_fetch_error_and_removes_tmp(self) -> None:
        resp = _FakeResponse(
            body=b"not-valid-gzip-data",
            status=200,
            url="https://cdn.example.com/corrupt.pdf",
            headers={"Content-Encoding": "gzip", "Content-Type": "application/pdf"},
        )
        fetcher = _fetcher_with_response(resp)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "corrupt.pdf"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            with self.assertRaises(FetchError) as ctx:
                fetcher.download("https://example.com/corrupt.pdf", dest)
            self.assertIn("Invalid gzip response", str(ctx.exception))
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

    def test_download_gzip_flush_enforces_per_call_max_bytes_limit(self) -> None:
        from unittest.mock import patch

        class _TailFlushDecompressor:
            def __init__(self, decoded: bytes, tail: bytes) -> None:
                self._decoded = decoded
                self._tail = tail
                self.eof = False
                self.unconsumed_tail = b""

            def decompress(self, data: bytes, max_length: int = 0) -> bytes:
                self.eof = True
                return self._decoded

            def flush(self) -> bytes:
                return self._tail

        with tempfile.TemporaryDirectory() as tmp:
            # Flush tail pushes total decoded bytes past per-call max_bytes (100) while staying under self.max_bytes (1024).
            dest = Path(tmp) / "flush-over.bin"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            resp = _FakeResponse(
                body=b"compressed",
                status=200,
                url="https://cdn.example.com/flush-over.bin",
                headers={"Content-Encoding": "gzip"},
            )
            fetcher = HttpFetcher(max_bytes=1024)
            fetcher._opener = MagicMock()
            fetcher._opener.open.return_value = resp
            with patch(
                "blackboard.safe_fetch.zlib.decompressobj",
                return_value=_TailFlushDecompressor(b"a" * 80, b"b" * 21),
            ):
                with self.assertRaises(FetchError) as ctx:
                    fetcher.download("https://example.com/flush-over.bin", dest, max_bytes=100)
            self.assertEqual(str(ctx.exception), "decoded response exceeds max bytes (100)")
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

            # Flush tail landing exactly on the per-call max_bytes boundary succeeds.
            dest_ok = Path(tmp) / "flush-exact.bin"
            resp_ok = _FakeResponse(
                body=b"compressed",
                status=200,
                url="https://cdn.example.com/flush-exact.bin",
                headers={"Content-Encoding": "gzip"},
            )
            fetcher._opener.open.return_value = resp_ok
            with patch(
                "blackboard.safe_fetch.zlib.decompressobj",
                return_value=_TailFlushDecompressor(b"a" * 80, b"b" * 20),
            ):
                fetcher.download("https://example.com/flush-exact.bin", dest_ok, max_bytes=100)
            self.assertEqual(dest_ok.read_bytes(), b"a" * 80 + b"b" * 20)

    def test_download_incomplete_read_raises_fetch_error_and_removes_tmp(self) -> None:
        import http.client

        class _TruncatedResponse(_FakeResponse):
            def __init__(self) -> None:
                super().__init__(status=200, url="https://cdn.example.com/trunc.pdf")
                self._calls = 0

            def read(self, n: int = -1) -> bytes:
                self._calls += 1
                if self._calls == 1:
                    return b"%PDF-1.4\n"
                raise http.client.IncompleteRead(b"short", 94)

        fetcher = _fetcher_with_response(_TruncatedResponse())
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "trunc.pdf"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            with self.assertRaises(FetchError) as ctx:
                fetcher.download("https://example.com/trunc.pdf", dest)
            self.assertIn("HTTP transfer failed", str(ctx.exception))
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

    def test_download_keyboard_interrupt_removes_tmp_and_reraises(self) -> None:
        class _InterruptedResponse(_FakeResponse):
            def __init__(self) -> None:
                super().__init__(status=200, url="https://cdn.example.com/interrupted.pdf")
                self._calls = 0

            def read(self, n: int = -1) -> bytes:
                self._calls += 1
                if self._calls == 1:
                    return b"%PDF-1.4\n"
                raise KeyboardInterrupt()

        fetcher = _fetcher_with_response(_InterruptedResponse())
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "interrupted.pdf"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            with self.assertRaises(KeyboardInterrupt):
                fetcher.download("https://example.com/interrupted.pdf", dest)
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

    def test_download_stream_errors_over_loopback_fail_cleanly_in_store_acquisition(self) -> None:
        import http.server
        import json
        import threading
        from blackboard.resource_store import Store

        class _MalformedHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                if self.path == "/corrupt-gzip":
                    body = b"not-valid-gzip-data"
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/truncated-chunked":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"64\r\nshort")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if self.path == "/probe-truncated":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"64\r\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MalformedHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{port}"
        fetcher = HttpFetcher(auth_origin=origin)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                course_root = Path(tmp) / "course"
                course_root.mkdir()
                with Store(course_root, create=True) as db:
                    for path, filename in (
                        ("/corrupt-gzip", "corrupt.pdf"),
                        ("/truncated-chunked", "truncated.pdf"),
                    ):
                        url = f"{origin}{path}"
                        key = db.asset("attachments", url, {"destination": filename})
                        with db.acquisition(key, "snap-1") as acq:
                            fetcher.download(
                                url,
                                acq.stage / filename,
                                url_policy=lambda u: u.startswith(origin),
                            )
                            acq.result = {"status": "downloaded"}
                        self.assertEqual(acq.outcome["status"], "failed")

                state_path = course_root / "_blackboard" / "state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                pending = state.get("pending", {})
                running = [row for row in pending.values() if row.get("status") == "running"]
                self.assertEqual(running, [])
                self.assertEqual(list(course_root.rglob("*.tmp")), [])

            # Truncated chunked probe response should return None instead of raising.
            self.assertIsNone(
                fetcher.probe(
                    f"{origin}/probe-truncated",
                    url_policy=lambda u: u.startswith(origin),
                )
            )
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()

    def test_gzip_download_streams_in_bounded_chunks_without_memory_spike(self) -> None:
        """A highly compressible 64 MiB gzip payload must stream with peak memory well below 16 MiB."""
        import http.server
        import threading
        import tracemalloc

        raw_size = 64 * 1024 * 1024
        compressed = gzip.compress(b"\x00" * raw_size, compresslevel=9)
        self.assertLess(len(compressed), 128 * 1024)

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(compressed)))
                self.end_headers()
                self.wfile.write(compressed)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fetcher = HttpFetcher(auth_origin=origin)
        was_tracing = tracemalloc.is_tracing()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "doc.bin"
                if not was_tracing:
                    tracemalloc.start()
                tracemalloc.reset_peak()
                fetcher.download(f"{origin}/doc.bin", dest, url_policy=lambda u: u.startswith(origin))
                _, peak_mem = tracemalloc.get_traced_memory()
                self.assertEqual(dest.stat().st_size, raw_size)
                self.assertLess(peak_mem, 16 * 1024 * 1024)
        finally:
            if not was_tracing:
                tracemalloc.stop()
            fetcher.close()
            server.shutdown()
            server.server_close()

    def test_gzip_download_enforces_exact_max_bytes_boundary(self) -> None:
        """Exactly max_bytes succeeds (including across _CHUNK boundaries), while max_bytes + 1 raises FetchError."""
        for limit in (1024, HttpFetcher._CHUNK, HttpFetcher._CHUNK + 17):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp:
                exact_raw = b"A" * limit
                exact_gz = gzip.compress(exact_raw, compresslevel=9)
                resp_ok = _FakeResponse(
                    body=exact_gz,
                    status=200,
                    url="https://cdn.example.com/exact.bin",
                    headers={"Content-Encoding": "gzip", "Content-Length": str(len(exact_gz))},
                )
                fetcher_ok = HttpFetcher(max_bytes=limit)
                fetcher_ok._opener = MagicMock()
                fetcher_ok._opener.open.return_value = resp_ok
                dest_ok = Path(tmp) / "exact.bin"
                fetcher_ok.download("https://example.com/exact.bin", dest_ok)
                self.assertEqual(dest_ok.read_bytes(), exact_raw)

                over_raw = b"A" * (limit + 1)
                over_gz = gzip.compress(over_raw, compresslevel=9)
                resp_over = _FakeResponse(
                    body=over_gz,
                    status=200,
                    url="https://cdn.example.com/over.bin",
                    headers={"Content-Encoding": "gzip", "Content-Length": str(len(over_gz))},
                )
                fetcher_over = HttpFetcher(max_bytes=limit)
                fetcher_over._opener = MagicMock()
                fetcher_over._opener.open.return_value = resp_over
                dest_over = Path(tmp) / "over.bin"
                with self.assertRaises(FetchError) as ctx:
                    fetcher_over.download("https://example.com/over.bin", dest_over)
                self.assertIn("max bytes", str(ctx.exception))
                self.assertFalse(dest_over.exists())
                self.assertFalse(dest_over.with_name(f".{dest_over.name}.tmp").exists())


class ContentDispositionParserTests(unittest.TestCase):
    def test_filename_from_content_disposition(self) -> None:
        cases = [
            ("inline; filename*=UTF-8''MATH3015%20Lecture%201%20Sets.pdf", "MATH3015 Lecture 1 Sets.pdf"),
            ('attachment; filename="My File.docx"', "My File.docx"),
            ("attachment; filename=report.pdf", "report.pdf"),
            ('inline; filename="token.pdf"; filename*=UTF-8\'\'Real%20Name.pdf', "Real Name.pdf"),
            ("inline; filename*=UTF-8''Lecture%201%20-%20annotated%20%28draft%29.pdf", "Lecture 1 - annotated (draft).pdf"),
            (None, None),
            ("", None),
            ("inline", None),
        ]
        for header, expected in cases:
            with self.subTest(header=header):
                self.assertEqual(filename_from_content_disposition(header), expected)


class FetchJsonTests(unittest.TestCase):
    def test_fetch_json_raises_on_non_json(self) -> None:
        resp = _FakeResponse(
            body=b"<html>error</html>", status=200,
            url="https://learn.example.edu/api",
        )
        fetcher = _fetcher_with_response(resp)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertIn("non-JSON", str(ctx.exception))

    def test_fetch_json_raises_fetch_error_on_deeply_nested_json(self) -> None:
        nested = _deeply_nested_json_bytes()
        cases = [
            ("identity", nested, {"Content-Type": "application/json"}),
            ("gzip", gzip.compress(nested), {"Content-Encoding": "gzip", "Content-Type": "application/json"}),
        ]
        for label, body, headers in cases:
            with self.subTest(encoding=label):
                resp = _FakeResponse(
                    body=body,
                    status=200,
                    url="https://learn.example.edu/api",
                    headers=headers,
                )
                fetcher = _fetcher_with_response(resp)
                with self.assertRaises(FetchError) as ctx:
                    fetcher.fetch_json("https://learn.example.edu/api")
                self.assertEqual(ctx.exception.http_status, 200)
                self.assertIn("nesting depth", str(ctx.exception))
                self.assertNotIn("non-JSON response", str(ctx.exception))

    def test_fetch_json_raises_on_http_error_with_status(self) -> None:
        from urllib.error import HTTPError
        fetcher = HttpFetcher()
        opener = MagicMock()
        # HTTPError needs url, code, msg, hdrs, fp positional args.
        opener.open.side_effect = HTTPError(
            "https://x", 401, "Unauthorized", {}, None,
        )
        fetcher._opener = opener
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 401)

    def test_fetch_json_includes_cookie_when_store_present(self) -> None:
        store = MagicMock()
        store.cookie_header.return_value = "BbRouter=xyz"
        resp = _FakeResponse(body=b'{"id": "_1_1"}', url="https://learn.example.edu/api")
        fetcher = _fetcher_with_response(resp, cookie_store=store)
        result = fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(result, {"id": "_1_1"})
        request = fetcher._opener.open.call_args[0][0]
        self.assertEqual(request.get_header("Cookie"), "BbRouter=xyz")
        # Accept: application/json and Accept-Encoding: gzip are set by default.
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(request.get_header("Accept-encoding"), "gzip")

    def test_fetch_json_allows_caller_to_override_accept_encoding(self) -> None:
        for header_name in ("Accept-Encoding", "accept-encoding"):
            with self.subTest(header_name=header_name):
                resp = _FakeResponse(body=b'{"ok": true}', url="https://learn.example.edu/api")
                fetcher = _fetcher_with_response(resp)
                result = fetcher.fetch_json(
                    "https://learn.example.edu/api",
                    headers={header_name: "identity"},
                )
                self.assertEqual(result, {"ok": True})
                request = fetcher._opener.open.call_args[0][0]
                self.assertEqual(request.get_header("Accept-encoding"), "identity")

    def test_fetch_json_decodes_gzip_response(self) -> None:
        payload = {"results": [{"id": f"_{i}_1", "title": f"Item {i}"} for i in range(50)]}
        compressed = gzip.compress(b'{"results": [' + b",".join(
            f'{{"id": "_{i}_1", "title": "Item {i}"}}'.encode() for i in range(50)
        ) + b"]}")
        for encoding in ("gzip", "GZIP", " gzip "):
            with self.subTest(encoding=encoding):
                resp = _FakeResponse(
                    body=compressed,
                    status=200,
                    url="https://learn.example.edu/api",
                    headers={"Content-Encoding": encoding, "Content-Type": "application/json"},
                )
                fetcher = _fetcher_with_response(resp)
                result = fetcher.fetch_json("https://learn.example.edu/api")
                self.assertEqual(result, payload)

    def test_fetch_json_decodes_plain_identity_responses(self) -> None:
        for headers in ({}, {"Content-Encoding": ""}, {"Content-Encoding": "   "}, {"Content-Encoding": "identity"}):
            with self.subTest(headers=headers):
                resp = _FakeResponse(
                    body=b'{"plain": 1}',
                    status=200,
                    url="https://learn.example.edu/api",
                    headers=headers,
                )
                fetcher = _fetcher_with_response(resp)
                self.assertEqual(fetcher.fetch_json("https://learn.example.edu/api"), {"plain": 1})

    def test_fetch_json_rejects_oversized_gzip_payload(self) -> None:
        """A small gzip zip bomb that expands past max_bytes must abort with FetchError."""
        bomb_raw = b'{"pad": "' + (b"A" * 100_000) + b'"}'
        bomb_gz = gzip.compress(bomb_raw)
        self.assertLess(len(bomb_gz), 512)
        resp = _FakeResponse(
            body=bomb_gz,
            status=200,
            url="https://learn.example.edu/api",
            headers={"Content-Encoding": "gzip"},
        )
        fetcher = HttpFetcher(max_bytes=512)
        fetcher._opener = MagicMock()
        fetcher._opener.open.return_value = resp
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("size limit", str(ctx.exception))

    def test_fetch_json_gzip_enforces_exact_chunk_boundary(self) -> None:
        """Gzip JSON at exact _CHUNK limit succeeds while _CHUNK + 1 raises FetchError."""
        limit = HttpFetcher._CHUNK
        prefix = b'{"pad":"'
        suffix = b'"}'
        exact_pad_len = limit - len(prefix) - len(suffix)
        exact_raw = prefix + (b"A" * exact_pad_len) + suffix
        self.assertEqual(len(exact_raw), limit)
        exact_gz = gzip.compress(exact_raw, compresslevel=9)
        resp_ok = _FakeResponse(
            body=exact_gz,
            status=200,
            url="https://learn.example.edu/api",
            headers={"Content-Encoding": "gzip"},
        )
        fetcher_ok = HttpFetcher(max_bytes=limit)
        fetcher_ok._opener = MagicMock()
        fetcher_ok._opener.open.return_value = resp_ok
        result = fetcher_ok.fetch_json("https://learn.example.edu/api")
        self.assertEqual(len(result["pad"]), exact_pad_len)

        over_raw = prefix + (b"A" * (exact_pad_len + 1)) + suffix
        self.assertEqual(len(over_raw), limit + 1)
        over_gz = gzip.compress(over_raw, compresslevel=9)
        resp_over = _FakeResponse(
            body=over_gz,
            status=200,
            url="https://learn.example.edu/api",
            headers={"Content-Encoding": "gzip"},
        )
        fetcher_over = HttpFetcher(max_bytes=limit)
        fetcher_over._opener = MagicMock()
        fetcher_over._opener.open.return_value = resp_over
        with self.assertRaises(FetchError) as ctx:
            fetcher_over.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("size limit", str(ctx.exception))

    def test_fetch_json_rejects_truncated_gzip_stream(self) -> None:
        compressed = gzip.compress(b'{"id": "_1_1", "title": "Complete"}')
        truncated = compressed[:-10]
        resp = _FakeResponse(
            body=truncated,
            status=200,
            url="https://learn.example.edu/api",
            headers={"Content-Encoding": "gzip"},
        )
        fetcher = _fetcher_with_response(resp)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("Incomplete gzip", str(ctx.exception))

    def test_fetch_json_rejects_corrupt_gzip_bytes(self) -> None:
        resp = _FakeResponse(
            body=b"\x1f\x8b\x08\x00corrupt-gzip-payload",
            status=200,
            url="https://learn.example.edu/api",
            headers={"Content-Encoding": "gzip"},
        )
        fetcher = _fetcher_with_response(resp)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("Invalid gzip", str(ctx.exception))

    def test_fetch_json_rejects_unsupported_content_encoding(self) -> None:
        for encoding in ("br", "deflate", "zstd"):
            with self.subTest(encoding=encoding):
                resp = _FakeResponse(
                    body=b'{"id": "_1_1"}',
                    status=200,
                    url="https://learn.example.edu/api",
                    headers={"Content-Encoding": encoding},
                )
                fetcher = _fetcher_with_response(resp)
                with self.assertRaises(FetchError) as ctx:
                    fetcher.fetch_json("https://learn.example.edu/api")
                self.assertEqual(ctx.exception.http_status, 200)
                self.assertIn("Unsupported Content-Encoding", str(ctx.exception))

    def test_fetch_json_loopback_negotiates_gzip_and_reuses_keepalive_connection(self) -> None:
        import http.server
        import json
        import threading

        raw = json.dumps({"results": [{"id": i} for i in range(20)]}).encode("utf-8")
        gz = gzip.compress(raw)
        seen_headers: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                ae = self.headers.get("Accept-Encoding", "")
                seen_headers.append(ae)
                body = gz if "gzip" in ae.lower() else raw
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if "gzip" in ae.lower():
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{port}"
        fetcher = HttpFetcher(auth_origin=origin)
        try:
            url = f"{origin}/learn/api/public/v1/courses/_1_1/contents"
            first = fetcher.fetch_json(url, url_policy=lambda u: u.startswith(origin))
            second = fetcher.fetch_json(url, url_policy=lambda u: u.startswith(origin))
            self.assertEqual(len(first["results"]), 20)
            self.assertEqual(first, second)
            self.assertEqual(seen_headers, ["gzip", "gzip"])
            self.assertEqual(sum(len(v) for v in fetcher._pool._idle.values()), 1)
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()


class CrossOriginCookieIsolationTests(unittest.TestCase):

    def test_redirect_to_same_host_keeps_cookie(self) -> None:
        """A redirect within the same host keeps the cookie (Leganto LTI)."""
        from urllib.request import Request
        handler = _LimitedRedirectHandler()
        origin = Request("https://example.leganto.exlibrisgroup.com/start",
                         headers={"Cookie": "session=abc"})
        same_host = "https://example.leganto.exlibrisgroup.com/export"
        new_req = handler.redirect_request(origin, None, 302, "Found", {}, same_host)
        self.assertIsNotNone(new_req)
        self.assertEqual(new_req.get_header("Cookie"), "session=abc")


class _CountingTcpListener:
    """Minimal 127.0.0.1 TCP listener that counts accepted connections."""

    def __init__(self) -> None:
        import socket
        import threading

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self._sock.settimeout(0.1)
        self.port: int = self._sock.getsockname()[1]
        self.connections: int = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class NonCanonicalIpLiteralTests(unittest.TestCase):
    def test_url_policy_rejects_noncanonical_and_nonpublic_ip_literals(self) -> None:
        from blackboard.external_documents import is_external_document_url
        from blackboard.url_policy import is_public_ip_address, is_safe_public_https_url
        from site_fixture import EXAMPLE_SITE

        blocked_urls = [
            "https://127.1/canary.pdf",
            "https://2130706433/canary.pdf",
            "https://0x7f000001/canary.pdf",
            "https://0177.0.0.1/canary.pdf",
            "https://127.0.1/canary.pdf",
            "https://0x7f.0.0.1/canary.pdf",
            "https://[::ffff:127.0.0.1]/canary.pdf",
            "https://[::ffff:10.0.0.1]/canary.pdf",
            "https://[::ffff:169.254.169.254]/canary.pdf",
            "https://224.0.0.1/canary.pdf",
            "https://[ff02::1]/canary.pdf",
            "https://[ff0e::1]/canary.pdf",
            "https://100.64.0.1/canary.pdf",
            "https://0.0.0.0/canary.pdf",
            "https://[::]/canary.pdf",
            "https://169.254.169.254/canary.pdf",
        ]
        for url in blocked_urls:
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_https_url(url))
                self.assertFalse(is_external_document_url(url, site_config=EXAMPLE_SITE))

        allowed_urls = [
            "https://93.184.216.34/doc.pdf",
            "https://[2606:2800:220:1:248:1893:25c8:1946]/doc.pdf",
            "https://example.com/doc.pdf",
        ]
        for url in allowed_urls:
            with self.subTest(url=url):
                self.assertTrue(is_safe_public_https_url(url))

        self.assertTrue(is_public_ip_address("93.184.216.34"))
        self.assertTrue(is_public_ip_address("2606:2800:220:1:248:1893:25c8:1946"))
        self.assertFalse(is_public_ip_address("::ffff:127.0.0.1"))
        self.assertFalse(is_public_ip_address("224.0.0.1"))
        self.assertFalse(is_public_ip_address("100.64.0.1"))

    def test_shorthand_ipv4_literals_never_open_socket(self) -> None:
        from blackboard import external_documents as ed
        from blackboard import runtime

        listener = _CountingTcpListener()
        fetcher = HttpFetcher()
        try:
            shorthand_urls = [
                f"https://127.1:{listener.port}/canary.pdf",
                f"https://2130706433:{listener.port}/canary.pdf",
                f"https://0x7f000001:{listener.port}/canary.pdf",
                f"https://0177.0.0.1:{listener.port}/canary.pdf",
            ]
            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp)
                for idx, url in enumerate(shorthand_urls):
                    with self.subTest(url=url):
                        with self.assertRaises(FetchError):
                            fetcher.download(url, out_dir / f"s{idx}.pdf")
                        with self.assertRaises(FetchError):
                            fetcher.fetch_json(url)
                        self.assertIsNone(fetcher.probe(url))
                        doc = ed.ExternalDoc(url, course_root=out_dir, normalized_bucket="10_Week_01")
                        res = ed.download_document(doc, runner=runtime.CommandRunner())
                        self.assertEqual(res["status"], "failed")

            self.assertEqual(listener.connections, 0)
        finally:
            fetcher.close()
            listener.close()

    def test_redirects_to_noncanonical_ipv4_literals_are_rejected_before_connect(self) -> None:
        import http.server
        import threading
        from urllib.request import Request

        sink = _CountingTcpListener()
        redirect_status = [302]
        redirect_location = [f"https://127.1:{sink.port}/canary.pdf"]

        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(redirect_status[0])
                self.send_header("Location", redirect_location[0])
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fetcher = HttpFetcher(auth_origin=origin)
        try:
            shorthand_targets = [
                f"https://127.1:{sink.port}/canary.pdf",
                f"https://2130706433:{sink.port}/canary.pdf",
                f"https://0x7f000001:{sink.port}/canary.pdf",
                f"https://0177.0.0.1:{sink.port}/canary.pdf",
            ]
            handler = _LimitedRedirectHandler(auth_origin=origin)
            req = Request(f"{origin}/go")
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "out.pdf"
                for code in (301, 302, 307, 308):
                    redirect_status[0] = code
                    for target in shorthand_targets:
                        redirect_location[0] = target
                        with self.subTest(code=code, target=target):
                            with self.assertRaises(FetchError):
                                fetcher.download(f"{origin}/go", dest)
                            with self.assertRaises(FetchError):
                                fetcher.fetch_json(f"{origin}/go")
                            self.assertIsNone(fetcher.probe(f"{origin}/go"))
                            with self.assertRaises(FetchError):
                                handler.redirect_request(req, None, code, "Redirect", {}, target)

            self.assertEqual(sink.connections, 0)
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()
            sink.close()


class PostFormJsonTests(unittest.TestCase):
    def test_post_form_json_sends_body_headers_and_only_panopto_cookies(self) -> None:
        from blackboard.cookie_store import CookieStore
        from blackboard.site_config import SiteConfig
        from blackboard.url_policy import is_panopto_url

        site = SiteConfig(
            origin="https://learn.example.edu",
            panopto_origin="https://example.au.panopto.com",
            leganto_origin="https://example.leganto.exlibrisgroup.com",
        )
        fake_browser = MagicMock()
        fake_browser.cookies.return_value = [
            {"name": "BbRouter", "value": "bb-secret", "domain": "learn.example.edu", "path": "/", "secure": True},
            {"name": ".ASPXAUTH", "value": "panopto-secret", "domain": "example.au.panopto.com", "path": "/", "secure": True},
            {"name": "institute", "value": "leganto-secret", "domain": "example.leganto.exlibrisgroup.com", "path": "/", "secure": True},
        ]
        store = CookieStore(fake_browser, domains=site.cookie_origins())
        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        resp = _FakeResponse(body=b'{"Delivery":{"SessionName":"Week 1"}}', url=endpoint)
        fetcher = HttpFetcher(cookie_store=store, auth_origin=site.origin, site_config=site)
        opener = MagicMock()
        opener.open.return_value = resp
        fetcher._opener = opener

        payload = "deliveryId=rec-1&isEmbed=true&responseType=json"
        result = fetcher.post_form_json(
            endpoint,
            payload,
            url_policy=lambda u: is_panopto_url(u, site_config=site),
        )
        self.assertEqual(result, {"Delivery": {"SessionName": "Week 1"}})
        req = opener.open.call_args[0][0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, payload.encode("utf-8"))
        self.assertEqual(req.get_header("Accept"), "application/json, text/javascript, */*; q=0.01")
        self.assertEqual(req.get_header("Accept-encoding"), "gzip")
        self.assertEqual(req.get_header("Content-type"), "application/x-www-form-urlencoded;charset=UTF-8")
        self.assertEqual(req.get_header("Cookie"), ".ASPXAUTH=panopto-secret")
        self.assertNotIn("BbRouter", req.get_header("Cookie") or "")
        self.assertNotIn("institute", req.get_header("Cookie") or "")

    def test_post_form_json_rejects_disallowed_url_before_dispatch(self) -> None:
        from blackboard.site_config import SiteConfig
        from blackboard.url_policy import is_panopto_url

        site = SiteConfig(
            origin="https://learn.example.edu",
            panopto_origin="https://example.au.panopto.com",
        )
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site)
        opener = MagicMock()
        fetcher._opener = opener
        with self.assertRaises(FetchError):
            fetcher.post_form_json(
                "https://evil.example.com/Panopto/Pages/Viewer/DeliveryInfo.aspx",
                "deliveryId=rec-1&isEmbed=true&responseType=json",
                url_policy=lambda u: is_panopto_url(u, site_config=site),
            )
        opener.open.assert_not_called()

    def test_post_form_json_strips_cookies_on_cross_origin_redirect_and_reuses_keepalive(self) -> None:
        import http.server
        import threading
        from blackboard.cookie_store import CookieStore
        from blackboard.site_config import SiteConfig

        seen: list[dict[str, object]] = []

        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                seen.append({"host": "target", "method": "GET", "cookie": self.headers.get("Cookie")})
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        target_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
        target_port = target_server.server_address[1]

        class _OriginHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8")
                seen.append({
                    "host": "origin",
                    "method": "POST",
                    "path": self.path,
                    "body": body,
                    "cookie": self.headers.get("Cookie"),
                    "content_type": self.headers.get("Content-Type"),
                    "accept": self.headers.get("Accept"),
                })
                if self.path == "/redirect-cross":
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{target_port}/landed")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                resp = b'{"echo": "' + body.encode("utf-8") + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        origin_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OriginHandler)
        origin_port = origin_server.server_address[1]
        t1 = threading.Thread(target=origin_server.serve_forever, daemon=True)
        t2 = threading.Thread(target=target_server.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            site = SiteConfig(
                origin=f"http://127.0.0.1:{origin_port}",
                panopto_origin=f"http://127.0.0.1:{origin_port}",
                leganto_origin=f"http://localhost:{target_port}",
            )
            fake_browser = MagicMock()
            fake_browser.cookies.return_value = [
                {"name": ".ASPXAUTH", "value": "panopto-tok", "domain": "127.0.0.1", "path": "/", "secure": False},
            ]
            store = CookieStore(fake_browser, domains=site.cookie_origins())
            fetcher = HttpFetcher(cookie_store=store, auth_origin=site.origin, site_config=site)
            try:
                # 1. Direct POST succeeds and sends form body + cookie.
                r1 = fetcher.post_form_json(
                    f"http://127.0.0.1:{origin_port}/Panopto/Pages/Viewer/DeliveryInfo.aspx",
                    "deliveryId=a&isEmbed=true&responseType=json",
                    url_policy=lambda u: True,
                )
                self.assertEqual(r1, {"echo": "deliveryId=a&isEmbed=true&responseType=json"})
                self.assertEqual(seen[0]["cookie"], ".ASPXAUTH=panopto-tok")
                self.assertEqual(seen[0]["content_type"], "application/x-www-form-urlencoded;charset=UTF-8")
                self.assertEqual(seen[0]["accept"], "application/json, text/javascript, */*; q=0.01")

                # 2. Cross-origin redirect strips the 127.0.0.1 cookie before hitting localhost.
                r2 = fetcher.post_form_json(
                    f"http://127.0.0.1:{origin_port}/redirect-cross",
                    "deliveryId=b&isEmbed=true&responseType=json",
                    url_policy=lambda u: True,
                )
                self.assertEqual(r2, {"ok": True})
                target_hits = [row for row in seen if row["host"] == "target"]
                self.assertEqual(len(target_hits), 1)
                self.assertIsNone(target_hits[0]["cookie"])

                # 3. Redirect to disallowed host is rejected before dispatch.
                with self.assertRaises(FetchError):
                    fetcher.post_form_json(
                        f"http://127.0.0.1:{origin_port}/redirect-cross",
                        "deliveryId=c&isEmbed=true&responseType=json",
                        url_policy=lambda u: u.startswith(f"http://127.0.0.1:{origin_port}/"),
                    )
            finally:
                fetcher.close()
        finally:
            origin_server.shutdown()
            target_server.shutdown()
            origin_server.server_close()
            target_server.server_close()

    def test_post_form_json_allows_caller_to_override_accept_encoding(self) -> None:
        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        for header_name in ("Accept-Encoding", "accept-encoding"):
            with self.subTest(header_name=header_name):
                resp = _FakeResponse(body=b'{"ok": true}', url=endpoint)
                fetcher = _fetcher_with_response(resp)
                result = fetcher.post_form_json(
                    endpoint,
                    "deliveryId=rec-1&isEmbed=true&responseType=json",
                    url_policy=lambda u: True,
                    headers={header_name: "identity"},
                )
                self.assertEqual(result, {"ok": True})
                request = fetcher._opener.open.call_args[0][0]
                self.assertEqual(request.get_header("Accept-encoding"), "identity")
                ae_items = [
                    (k, v)
                    for k, v in request.header_items()
                    if k.lower() == "accept-encoding"
                ]
                self.assertEqual(len(ae_items), 1)

    def test_post_form_json_decodes_gzip_response(self) -> None:
        import json

        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        payload = {"Delivery": {"SessionName": "Week 1", "Timestamps": [{"Caption": f"Cue {i}"} for i in range(50)]}}
        compressed = gzip.compress(json.dumps(payload).encode("utf-8"))
        for encoding in ("gzip", "GZIP", " gzip "):
            with self.subTest(encoding=encoding):
                resp = _FakeResponse(
                    body=compressed,
                    status=200,
                    url=endpoint,
                    headers={"Content-Encoding": encoding, "Content-Type": "application/json"},
                )
                fetcher = _fetcher_with_response(resp)
                result = fetcher.post_form_json(
                    endpoint,
                    "deliveryId=rec-1&isEmbed=true&responseType=json",
                    url_policy=lambda u: True,
                )
                self.assertEqual(result, payload)

    def test_post_form_json_decodes_plain_identity_responses(self) -> None:
        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        for headers in ({}, {"Content-Encoding": ""}, {"Content-Encoding": "   "}, {"Content-Encoding": "identity"}):
            with self.subTest(headers=headers):
                resp = _FakeResponse(
                    body=b'{"plain": 1}',
                    status=200,
                    url=endpoint,
                    headers=headers,
                )
                fetcher = _fetcher_with_response(resp)
                result = fetcher.post_form_json(
                    endpoint,
                    "deliveryId=rec-1&isEmbed=true&responseType=json",
                    url_policy=lambda u: True,
                )
                self.assertEqual(result, {"plain": 1})

    def test_post_form_json_rejects_oversized_gzip_payload(self) -> None:
        """A small gzip zip bomb that expands past max_bytes must abort with FetchError."""
        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        bomb_raw = b'{"pad": "' + (b"A" * 100_000) + b'"}'
        bomb_gz = gzip.compress(bomb_raw)
        self.assertLess(len(bomb_gz), 512)
        resp = _FakeResponse(
            body=bomb_gz,
            status=200,
            url=endpoint,
            headers={"Content-Encoding": "gzip"},
        )
        fetcher = HttpFetcher(max_bytes=512)
        fetcher._opener = MagicMock()
        fetcher._opener.open.return_value = resp
        with self.assertRaises(FetchError) as ctx:
            fetcher.post_form_json(
                endpoint,
                "deliveryId=rec-1&isEmbed=true&responseType=json",
                url_policy=lambda u: True,
            )
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("size limit", str(ctx.exception))

    def test_post_form_json_loopback_negotiates_gzip_and_reuses_keepalive_connection(self) -> None:
        import http.server
        import json
        import threading

        raw = json.dumps({"Delivery": {"Timestamps": [{"Caption": f"Cue {i}"} for i in range(40)]}}).encode("utf-8")
        gz = gzip.compress(raw)
        seen_headers: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                ae = self.headers.get("Accept-Encoding", "")
                seen_headers.append(ae)
                body = gz if "gzip" in ae.lower() else raw
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if "gzip" in ae.lower():
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{port}"
        fetcher = HttpFetcher(auth_origin=origin)
        try:
            url = f"{origin}/Panopto/Pages/Viewer/DeliveryInfo.aspx"
            payload = "deliveryId=rec-1&isEmbed=true&responseType=json"
            first = fetcher.post_form_json(url, payload, url_policy=lambda u: u.startswith(origin))
            second = fetcher.post_form_json(url, payload, url_policy=lambda u: u.startswith(origin))
            self.assertEqual(len(first["Delivery"]["Timestamps"]), 40)
            self.assertEqual(first, second)
            self.assertEqual(seen_headers, ["gzip", "gzip"])
            self.assertEqual(sum(len(v) for v in fetcher._pool._idle.values()), 1)
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()

    def test_post_form_json_raises_fetch_error_on_deeply_nested_json_without_auth_retry(self) -> None:
        from blackboard.panopto_transcripts import _is_auth_fetch_error

        endpoint = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
        nested = _deeply_nested_json_bytes()
        cases = [
            ("identity", nested, {"Content-Type": "application/json"}),
            ("gzip", gzip.compress(nested), {"Content-Encoding": "gzip", "Content-Type": "application/json"}),
        ]
        for label, body, headers in cases:
            with self.subTest(encoding=label):
                resp = _FakeResponse(
                    body=body,
                    status=200,
                    url=endpoint,
                    headers=headers,
                )
                fetcher = _fetcher_with_response(resp)
                with self.assertRaises(FetchError) as ctx:
                    fetcher.post_form_json(
                        endpoint,
                        "deliveryId=test",
                        url_policy=lambda u: True,
                    )
                self.assertEqual(ctx.exception.http_status, 200)
                self.assertIn("nesting depth", str(ctx.exception))
                self.assertFalse(_is_auth_fetch_error(ctx.exception))

    def test_deeply_nested_json_loopback_and_store_acquisition_isolation(self) -> None:
        import http.server
        import threading
        from blackboard.resource_store import Store

        nested = _deeply_nested_json_bytes()

        class _NestedHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send_nested(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(nested)))
                self.end_headers()
                self.wfile.write(nested)

            def do_GET(self) -> None:
                self._send_nested()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    _ = self.rfile.read(length)
                self._send_nested()

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NestedHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{port}"
        fetcher = HttpFetcher(auth_origin=origin)
        try:
            courses_url = f"{origin}/learn/api/public/v1/courses"
            delivery_url = f"{origin}/Panopto/Pages/Viewer/DeliveryInfo.aspx"
            allow_origin = lambda u: u.startswith(origin)

            with self.assertRaises(FetchError) as get_ctx:
                fetcher.fetch_json(courses_url, url_policy=allow_origin)
            self.assertEqual(get_ctx.exception.http_status, 200)
            self.assertIn("nesting depth", str(get_ctx.exception))

            with self.assertRaises(FetchError) as post_ctx:
                fetcher.post_form_json(delivery_url, "deliveryId=test", url_policy=allow_origin)
            self.assertEqual(post_ctx.exception.http_status, 200)
            self.assertIn("nesting depth", str(post_ctx.exception))

            with tempfile.TemporaryDirectory() as tmp:
                with Store(Path(tmp), create=True) as db:
                    key = db.asset("panopto", delivery_url)
                    with db.acquisition(key, "snapshot") as acq:
                        fetcher.post_form_json(delivery_url, "deliveryId=test", url_policy=allow_origin)
                    self.assertIsNotNone(acq.outcome)
                    assert acq.outcome is not None
                    self.assertEqual(acq.outcome["status"], "failed")
                    self.assertIn("nesting depth", acq.outcome["error"])
                    self.assertEqual(db.attempts()[0]["status"], "failed")
        finally:
            fetcher.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
