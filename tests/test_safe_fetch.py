from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import threading


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard.browser_backend import SessionRequired
from blackboard.safe_fetch import (
    _MAX_REDIRECT_HOPS,
    DownloadOutcome,
    FetchError,
    HttpFetcher,
    RateLimitedError,
    filename_from_content_disposition,
)
from http_fixture import (
    RawBody,
    ScriptedTransport,
    local_http_server,
    mock_response,
    start_local_http_server,
)


def _idle_keep_alive_connections(fetcher: HttpFetcher) -> int:
    """Idle Keep-Alive connections held by a real (non-mock) transport's pool."""
    pool = fetcher._client._transport._pool
    return sum(1 for connection in pool.connections if connection.is_idle())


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


POST_ENDPOINT = "https://example.au.panopto.com/Panopto/Pages/Viewer/DeliveryInfo.aspx"
POST_PAYLOAD = "deliveryId=rec-1&isEmbed=true&responseType=json"


def _json_call(fetcher: HttpFetcher, method: str, url: str, payload: str = POST_PAYLOAD, **kwargs):
    """Call either JSON API so GET/POST variants share one table."""
    if method == "post":
        kwargs.setdefault("url_policy", lambda u: True)
        return fetcher.post_form_json(url, payload, **kwargs)
    return fetcher.fetch_json(url, **kwargs)


class DownloadCookieAndHeaderTests(unittest.TestCase):
    def test_download_streams_in_chunks_and_enforces_max_bytes(self) -> None:
        """A response larger than max_bytes aborts and leaves no target file."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "big.pdf"
            mock = ScriptedTransport(mock_response(200, body=b"x" * 4096))
            fetcher = HttpFetcher(max_bytes=100, transport=mock.transport)
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/big", dest)
            self.assertFalse(dest.exists())

    def test_download_enforces_per_call_max_bytes(self) -> None:
        """A per-call max_bytes tightens the fetcher limit without weakening self.max_bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "capped.html"
            mock = ScriptedTransport(mock_response(200, body=b"x" * 200))
            fetcher = HttpFetcher(max_bytes=1024, transport=mock.transport)
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/capped.html", dest, max_bytes=100)
            self.assertFalse(dest.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

            # Per-call max_bytes cannot weaken the instance-level max_bytes cap.
            mock2 = ScriptedTransport(mock_response(200, body=b"x" * 200))
            fetcher2 = HttpFetcher(max_bytes=100, transport=mock2.transport)
            with self.assertRaises(FetchError):
                fetcher2.download("https://example.com/capped2.html", dest, max_bytes=1024)
            self.assertFalse(dest.exists())

            with self.assertRaises(ValueError):
                fetcher.download("https://example.com/capped.html", dest, max_bytes=0)

    def test_download_rejects_redirect_to_non_public_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.pdf"
            mock = ScriptedTransport(mock_response(302, headers={"Location": "http://internal.local/x"}))
            fetcher = HttpFetcher(transport=mock.transport)
            with self.assertRaises(FetchError):
                fetcher.download("https://example.com/start", dest)
            # The non-public redirect target is rejected before it is dispatched.
            self.assertEqual([str(request.url) for request in mock.requests], ["https://example.com/start"])

    def test_download_injects_cookie_only_when_store_present(self) -> None:
        disposition = "inline; filename*=UTF-8''COURSE101%20Week%201%20Exercises.pdf"
        body = b"%PDF-1.7\nfixture\n%%EOF\n"
        for store in (MagicMock(), None):
            with self.subTest(store=store), tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "out.pdf"
                if store is not None:
                    store.cookie_header.return_value = "JSESSIONID=abc; BbRouter=xyz"
                mock = ScriptedTransport(
                    mock_response(302, headers={"Location": "https://cdn.example.com/x"}),
                    mock_response(
                        200, body=body,
                        headers={"Content-Disposition": disposition, "Content-Length": str(len(body))},
                    ),
                )
                fetcher = HttpFetcher(cookie_store=store, transport=mock.transport)
                outcome = fetcher.download("https://learn.example.edu/xid-1", dest)
                self.assertIsInstance(outcome, DownloadOutcome)
                self.assertEqual(outcome.effective_url, "https://cdn.example.com/x")
                self.assertEqual(outcome.content_disposition, disposition)
                self.assertEqual(dest.read_bytes(), body)
                self.assertEqual(
                    filename_from_content_disposition(outcome.content_disposition),
                    "COURSE101 Week 1 Exercises.pdf",
                )
                # The request handed to the transport carries the Cookie header
                # only when a cookie store was supplied.
                self.assertEqual(len(mock.requests), 2)
                request = mock.requests[0]
                expected = "JSESSIONID=abc; BbRouter=xyz" if store is not None else None
                self.assertEqual(request.headers.get("Cookie"), expected)


class ProbeTests(unittest.TestCase):
    def test_range_probe_uses_content_range_total_not_one_byte_length(self) -> None:
        mock = ScriptedTransport(
            mock_response(206, body=b"%", headers={"Content-Length": "1", "Content-Range": "bytes 0-0/12345"}),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        result = fetcher.probe("https://example.com/start")
        request = mock.requests[0]
        self.assertEqual(result["content_length"], 12345)
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers.get("Range"), "bytes=0-0")

    def test_probe_returns_none_on_http_exception(self) -> None:
        truncated = RawBody(failure=httpx.RemoteProtocolError("incomplete chunked read"))
        mock = ScriptedTransport(mock_response(
            206,
            headers={"Content-Length": "1", "Content-Range": "bytes 0-0/12345"},
            stream=truncated,
        )
        )
        fetcher = HttpFetcher(transport=mock.transport)
        self.assertIsNone(fetcher.probe("https://example.com/start"))


class EncodedDownloadTests(unittest.TestCase):
    def test_gzip_transfer_encoding_is_decoded_before_file_validation(self) -> None:
        body = b"%PDF-1.4\nfixture\n%%EOF\n"
        compressed = gzip.compress(body)
        mock = ScriptedTransport(
            mock_response(
                200, body=compressed,
                headers={
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(compressed)),
                    "Content-Type": "application/pdf",
                },
            ),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "file.pdf"
            fetcher.download("https://example.com/start", dest)
            self.assertEqual(dest.read_bytes(), body)

    def test_download_corrupt_gzip_raises_fetch_error_and_removes_tmp(self) -> None:
        mock = ScriptedTransport(
            mock_response(
                200, body=b"not-valid-gzip-data",
                headers={"Content-Encoding": "gzip", "Content-Type": "application/pdf"},
            ),
        )
        fetcher = HttpFetcher(transport=mock.transport)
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
            mock = ScriptedTransport(
                mock_response(200, body=b"compressed", headers={"Content-Encoding": "gzip"}),
            )
            fetcher = HttpFetcher(max_bytes=1024, transport=mock.transport)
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
            mock.responses = [
                mock_response(200, body=b"compressed", headers={"Content-Encoding": "gzip"}),
            ]
            with patch(
                "blackboard.safe_fetch.zlib.decompressobj",
                return_value=_TailFlushDecompressor(b"a" * 80, b"b" * 20),
            ):
                fetcher.download("https://example.com/flush-exact.bin", dest_ok, max_bytes=100)
            self.assertEqual(dest_ok.read_bytes(), b"a" * 80 + b"b" * 20)

    def test_download_incomplete_read_raises_fetch_error_and_removes_tmp(self) -> None:
        truncated = RawBody(
            b"%PDF-1.4\n",
            failure=httpx.RemoteProtocolError("peer closed connection without sending complete message body"),
            failure_after=1,
        )
        mock = ScriptedTransport(mock_response(200, stream=truncated))
        fetcher = HttpFetcher(transport=mock.transport)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "trunc.pdf"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            with self.assertRaises(FetchError) as ctx:
                fetcher.download("https://example.com/trunc.pdf", dest)
            self.assertIn("HTTP transfer failed", str(ctx.exception))
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

    def test_download_keyboard_interrupt_removes_tmp_and_reraises(self) -> None:
        interrupted = RawBody(b"%PDF-1.4\n", failure=KeyboardInterrupt(), failure_after=1)
        mock = ScriptedTransport(mock_response(200, stream=interrupted))
        fetcher = HttpFetcher(transport=mock.transport)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "interrupted.pdf"
            tmp_file = dest.with_name(f".{dest.name}.tmp")
            with self.assertRaises(KeyboardInterrupt):
                fetcher.download("https://example.com/interrupted.pdf", dest)
            self.assertFalse(dest.exists())
            self.assertFalse(tmp_file.exists())

    def test_download_stream_errors_over_loopback_fail_cleanly_in_store_acquisition(self) -> None:
        import http.server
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

        with local_http_server(_MalformedHandler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            with tempfile.TemporaryDirectory() as tmp:
                course_root = Path(tmp) / "course"
                course_root.mkdir()
                with Store(course_root, create=True) as db:
                    for path, filename in (
                        ("/corrupt-gzip", "corrupt.pdf"),
                        ("/truncated-chunked", "truncated.pdf"),
                    ):
                        url = f"{origin}{path}"
                        key = db.resource("attachments", url, {"destination": filename})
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
    def test_gzip_download_streams_in_bounded_chunks_without_memory_spike(self) -> None:
        """A highly compressible 64 MiB gzip payload must stream with peak memory well below 16 MiB."""
        import http.server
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

        with local_http_server(_Handler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            was_tracing = tracemalloc.is_tracing()
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "doc.bin"
                if not was_tracing:
                    tracemalloc.start()
                tracemalloc.reset_peak()
                fetcher.download(f"{origin}/doc.bin", dest, url_policy=lambda u: u.startswith(origin))
                _, peak_mem = tracemalloc.get_traced_memory()
                self.assertEqual(dest.stat().st_size, raw_size)
                self.assertLess(peak_mem, 16 * 1024 * 1024)
            if not was_tracing:
                tracemalloc.stop()

    def test_gzip_download_enforces_exact_max_bytes_boundary(self) -> None:
        """Exactly max_bytes succeeds (including across _CHUNK boundaries), while max_bytes + 1 raises FetchError."""
        for limit in (1024, HttpFetcher._CHUNK, HttpFetcher._CHUNK + 17):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp:
                exact_raw = b"A" * limit
                exact_gz = gzip.compress(exact_raw, compresslevel=9)
                mock_ok = ScriptedTransport(
                    mock_response(
                        200, body=exact_gz,
                        headers={"Content-Encoding": "gzip", "Content-Length": str(len(exact_gz))},
                    ),
                )
                fetcher_ok = HttpFetcher(max_bytes=limit, transport=mock_ok.transport)
                dest_ok = Path(tmp) / "exact.bin"
                fetcher_ok.download("https://example.com/exact.bin", dest_ok)
                self.assertEqual(dest_ok.read_bytes(), exact_raw)

                over_raw = b"A" * (limit + 1)
                over_gz = gzip.compress(over_raw, compresslevel=9)
                mock_over = ScriptedTransport(
                    mock_response(
                        200, body=over_gz,
                        headers={"Content-Encoding": "gzip", "Content-Length": str(len(over_gz))},
                    ),
                )
                fetcher_over = HttpFetcher(max_bytes=limit, transport=mock_over.transport)
                dest_over = Path(tmp) / "over.bin"
                with self.assertRaises(FetchError) as ctx:
                    fetcher_over.download("https://example.com/over.bin", dest_over)
                self.assertIn("max bytes", str(ctx.exception))
                self.assertFalse(dest_over.exists())
                self.assertFalse(dest_over.with_name(f".{dest_over.name}.tmp").exists())


class ContentDispositionParserTests(unittest.TestCase):
    def test_filename_from_content_disposition(self) -> None:
        cases = [
            ("inline; filename*=UTF-8''COURSE101%20Lecture%201%20Sets.pdf", "COURSE101 Lecture 1 Sets.pdf"),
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
        mock = ScriptedTransport(mock_response(200, body=b"<html>error</html>"))
        fetcher = HttpFetcher(transport=mock.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertIn("non-JSON", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "non_json")
        self.assertEqual(ctx.exception.http_status, 200)

    def test_fetch_error_code_is_none_unless_a_structured_reason_applies(self) -> None:
        self.assertIsNone(FetchError("HTTP transfer failed").code)
        self.assertIsNone(FetchError("HTTP 404", http_status=404).code)
        self.assertIsNone(RateLimitedError().code)

    def test_rate_limit_is_not_a_fetch_error_so_fetch_handlers_cannot_swallow_it(self) -> None:
        from blackboard.archive_io import AcquisitionError
        self.assertTrue(issubclass(RateLimitedError, AcquisitionError))
        self.assertFalse(issubclass(RateLimitedError, FetchError))

    def test_json_raises_fetch_error_on_deeply_nested_json(self) -> None:
        from blackboard.panopto_transcripts import _is_auth_fetch_error

        nested = _deeply_nested_json_bytes()
        cases = [
            ("identity", nested, {"Content-Type": "application/json"}),
            ("gzip", gzip.compress(nested), {"Content-Encoding": "gzip", "Content-Type": "application/json"}),
        ]
        for method, url in (("get", "https://learn.example.edu/api"), ("post", POST_ENDPOINT)):
            for label, body, headers in cases:
                with self.subTest(method=method, encoding=label):
                    mock = ScriptedTransport(mock_response(200, body=body, headers=headers))
                    fetcher = HttpFetcher(transport=mock.transport)
                    with self.assertRaises(FetchError) as ctx:
                        _json_call(fetcher, method, url)
                    self.assertEqual(ctx.exception.http_status, 200)
                    self.assertIn("nesting depth", str(ctx.exception))
                    self.assertNotIn("non-JSON response", str(ctx.exception))
                    self.assertFalse(_is_auth_fetch_error(ctx.exception))

    def test_fetch_json_raises_on_http_error_with_status(self) -> None:
        mock = ScriptedTransport(mock_response(401))
        fetcher = HttpFetcher(transport=mock.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 401)

    def test_fetch_json_includes_cookie_when_store_present(self) -> None:
        store = MagicMock()
        store.cookie_header.return_value = "BbRouter=xyz"
        mock = ScriptedTransport(mock_response(200, body=b'{"id": "_1_1"}'))
        fetcher = HttpFetcher(cookie_store=store, transport=mock.transport)
        result = fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(result, {"id": "_1_1"})
        self.assertEqual(len(mock.requests), 1)
        request = mock.requests[0]
        self.assertEqual(request.headers.get("Cookie"), "BbRouter=xyz")
        # Accept: application/json and Accept-Encoding: gzip are set by default.
        self.assertEqual(request.headers.get("Accept"), "application/json")
        self.assertEqual(request.headers.get("Accept-encoding"), "gzip")

    def test_json_allows_caller_to_override_accept_encoding(self) -> None:
        for header_name in ("Accept-Encoding", "accept-encoding"):
            for method in ("get", "post"):
                with self.subTest(method=method, header_name=header_name):
                    mock = ScriptedTransport(mock_response(200, body=b'{"ok": true}'))
                    fetcher = HttpFetcher(transport=mock.transport)
                    result = _json_call(
                        fetcher, method, "https://learn.example.edu/api",
                        headers={header_name: "identity"},
                    )
                    self.assertEqual(result, {"ok": True})
                    request = mock.requests[0]
                    self.assertEqual(request.headers.get("Accept-encoding"), "identity")
                    ae_items = [
                        (key, value)
                        for key, value in request.headers.multi_items()
                        if key.lower() == "accept-encoding"
                    ]
                    self.assertEqual(len(ae_items), 1)

    def test_json_decodes_gzip_response(self) -> None:
        payloads = {
            "get": {"results": [{"id": f"_{i}_1", "title": f"Item {i}"} for i in range(50)]},
            "post": {"Delivery": {"SessionName": "Week 1", "Timestamps": [{"Caption": f"Cue {i}"} for i in range(50)]}},
        }
        compressed = {method: gzip.compress(json.dumps(payload).encode()) for method, payload in payloads.items()}
        for method, payload in payloads.items():
            for encoding in ("gzip", "GZIP", " gzip "):
                with self.subTest(method=method, encoding=encoding):
                    mock = ScriptedTransport(mock_response(
                        200, body=compressed[method],
                        headers={"Content-Encoding": encoding, "Content-Type": "application/json"},
                    ))
                    fetcher = HttpFetcher(transport=mock.transport)
                    self.assertEqual(_json_call(fetcher, method, "https://example.au.panopto.com/api"), payload)

    def test_json_decodes_plain_identity_responses(self) -> None:
        for headers in ({}, {"Content-Encoding": ""}, {"Content-Encoding": "   "}, {"Content-Encoding": "identity"}):
            for method in ("get", "post"):
                with self.subTest(method=method, headers=headers):
                    mock = ScriptedTransport(mock_response(200, body=b'{"plain": 1}', headers=headers))
                    fetcher = HttpFetcher(transport=mock.transport)
                    self.assertEqual(_json_call(fetcher, method, POST_ENDPOINT), {"plain": 1})

    def test_json_rejects_oversized_gzip_payload(self) -> None:
        """A small gzip zip bomb that expands past max_bytes must abort with FetchError."""
        bomb_raw = b'{"pad": "' + (b"A" * 100_000) + b'"}'
        bomb_gz = gzip.compress(bomb_raw)
        self.assertLess(len(bomb_gz), 512)
        for method in ("get", "post"):
            with self.subTest(method=method):
                mock = ScriptedTransport(
                    mock_response(200, body=bomb_gz, headers={"Content-Encoding": "gzip"}),
                )
                fetcher = HttpFetcher(max_bytes=512, transport=mock.transport)
                with self.assertRaises(FetchError) as ctx:
                    _json_call(fetcher, method, POST_ENDPOINT)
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
        mock_ok = ScriptedTransport(
            mock_response(200, body=exact_gz, headers={"Content-Encoding": "gzip"}),
        )
        fetcher_ok = HttpFetcher(max_bytes=limit, transport=mock_ok.transport)
        result = fetcher_ok.fetch_json("https://learn.example.edu/api")
        self.assertEqual(len(result["pad"]), exact_pad_len)

        over_raw = prefix + (b"A" * (exact_pad_len + 1)) + suffix
        self.assertEqual(len(over_raw), limit + 1)
        over_gz = gzip.compress(over_raw, compresslevel=9)
        mock_over = ScriptedTransport(
            mock_response(200, body=over_gz, headers={"Content-Encoding": "gzip"}),
        )
        fetcher_over = HttpFetcher(max_bytes=limit, transport=mock_over.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher_over.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("size limit", str(ctx.exception))

    def test_fetch_json_rejects_truncated_gzip_stream(self) -> None:
        compressed = gzip.compress(b'{"id": "_1_1", "title": "Complete"}')
        truncated = compressed[:-10]
        mock = ScriptedTransport(mock_response(200, body=truncated, headers={"Content-Encoding": "gzip"}))
        fetcher = HttpFetcher(transport=mock.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("Incomplete gzip", str(ctx.exception))

    def test_fetch_json_rejects_corrupt_gzip_bytes(self) -> None:
        mock = ScriptedTransport(
            mock_response(200, body=b"\x1f\x8b\x08\x00corrupt-gzip-payload", headers={"Content-Encoding": "gzip"}),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://learn.example.edu/api")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertIn("Invalid gzip", str(ctx.exception))

    def test_fetch_json_rejects_unsupported_content_encoding(self) -> None:
        for encoding in ("br", "deflate", "zstd"):
            with self.subTest(encoding=encoding):
                mock = ScriptedTransport(
                    mock_response(200, body=b'{"id": "_1_1"}', headers={"Content-Encoding": encoding}),
                )
                fetcher = HttpFetcher(transport=mock.transport)
                with self.assertRaises(FetchError) as ctx:
                    fetcher.fetch_json("https://learn.example.edu/api")
                self.assertEqual(ctx.exception.http_status, 200)
                self.assertIn("Unsupported Content-Encoding", str(ctx.exception))

    def test_json_loopback_negotiates_gzip_and_reuses_keepalive_connection(self) -> None:
        import http.server

        raw = {
            "get": json.dumps({"results": [{"id": i} for i in range(20)]}).encode("utf-8"),
            "post": json.dumps({"Delivery": {"Timestamps": [{"Caption": f"Cue {i}"} for i in range(40)]}}).encode("utf-8"),
        }
        gz = {method: gzip.compress(body) for method, body in raw.items()}
        seen_headers: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _respond(self, body: bytes) -> None:
                ae = self.headers.get("Accept-Encoding", "")
                seen_headers.append(ae)
                payload = gz["post" if self.command == "POST" else "get"] if "gzip" in ae.lower() else body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if "gzip" in ae.lower():
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._respond(raw["get"])

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                self._respond(raw["post"])

            def log_message(self, format: str, *args: object) -> None:
                pass

        with local_http_server(_Handler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            url = f"{origin}/Panopto/Pages/Viewer/DeliveryInfo.aspx"
            for method in ("get", "post"):
                with self.subTest(method=method):
                    first = _json_call(fetcher, method, url, url_policy=lambda u: u.startswith(origin))
                    second = _json_call(fetcher, method, url, url_policy=lambda u: u.startswith(origin))
                    self.assertEqual(first, second)
                    self.assertEqual(_idle_keep_alive_connections(fetcher), 1)
                    if method == "get":
                        self.assertEqual(len(first["results"]), 20)
                    else:
                        self.assertEqual(len(first["Delivery"]["Timestamps"]), 40)
            self.assertEqual(seen_headers, ["gzip", "gzip", "gzip", "gzip"])


class CrossOriginCookieIsolationTests(unittest.TestCase):

    def test_redirect_to_same_host_keeps_cookie(self) -> None:
        """A redirect within the same host keeps the cookie (Leganto LTI)."""
        same_host = "https://example.leganto.exlibrisgroup.com/export"
        mock = ScriptedTransport(
            mock_response(302, headers={"Location": same_host}),
            mock_response(200, body=b"{}"),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        result = fetcher.fetch_json(
            "https://example.leganto.exlibrisgroup.com/start", headers={"Cookie": "session=abc"},
        )
        self.assertEqual(result, {})
        self.assertEqual(len(mock.requests), 2)
        new_req = mock.requests[1]
        self.assertEqual(str(new_req.url), same_host)
        self.assertEqual(new_req.headers.get("Cookie"), "session=abc")


class _CountingTcpListener:
    """Minimal 127.0.0.1 TCP listener that counts accepted connections."""

    def __init__(self) -> None:
        import socket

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
                        doc = ed.ExternalDoc(url, course_root=out_dir, normalized_bucket="weeks/week-01")
                        res = ed.download_document(doc)
                        self.assertEqual(res["status"], "failed")

            self.assertEqual(listener.connections, 0)
        finally:
            fetcher.close()
            listener.close()

    def test_redirects_to_noncanonical_ipv4_literals_are_rejected_before_connect(self) -> None:
        import http.server

        sink = _CountingTcpListener()
        self.addCleanup(sink.close)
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

        with local_http_server(_RedirectHandler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            shorthand_targets = [
                f"https://127.1:{sink.port}/canary.pdf",
                f"https://2130706433:{sink.port}/canary.pdf",
                f"https://0x7f000001:{sink.port}/canary.pdf",
                f"https://0177.0.0.1:{sink.port}/canary.pdf",
            ]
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
                            # The redirect hop is refused outright, so no request for the target is produced.
                            mock = ScriptedTransport(mock_response(code, headers={"Location": target}))
                            with self.assertRaises(FetchError):
                                HttpFetcher(auth_origin=origin, transport=mock.transport).fetch_json(f"{origin}/go")
                            self.assertEqual([str(request.url) for request in mock.requests], [f"{origin}/go"])

            self.assertEqual(sink.connections, 0)


class DnsRebindingTests(unittest.TestCase):
    """A public-looking hostname whose DNS answers are not public is refused before any socket opens.

    The redirect chain (bbcswebdav → CDN) is where an attacker-controlled host
    would appear; the resolver seam is patched so no real DNS is consulted.
    """

    REBINDING_HOST = "cdn.rebind.example.edu"
    NON_PUBLIC_ANSWERS = ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1")

    def _resolves_to(self, answer: str):
        import ipaddress
        return patch("blackboard.url_policy._resolve_host_ips", return_value={ipaddress.ip_address(answer)})

    def test_download_probe_and_json_to_rebinding_hostname_are_rejected_before_connect(self) -> None:
        sink = _CountingTcpListener()
        fetcher = HttpFetcher()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for answer in self.NON_PUBLIC_ANSWERS:
                    url = f"https://{self.REBINDING_HOST}:{sink.port}/canary.pdf"
                    with self.subTest(answer=answer), self._resolves_to(answer):
                        with self.assertRaises(FetchError) as ctx:
                            fetcher.download(url, Path(tmp) / "canary.pdf")
                        self.assertIn("rejected by HTTPS origin policy", str(ctx.exception))
                        with self.assertRaises(FetchError) as ctx:
                            fetcher.fetch_json(url)
                        self.assertIn("rejected by HTTPS origin policy", str(ctx.exception))
                        with self.assertRaises(FetchError) as ctx:
                            fetcher.post_form_json(url, "a=1")
                        self.assertIn("rejected by HTTPS origin policy", str(ctx.exception))
                        self.assertIsNone(fetcher.probe(url))
                self.assertEqual(list(Path(tmp).iterdir()), [])
            self.assertEqual(sink.connections, 0)
        finally:
            fetcher.close()
            sink.close()

    def test_redirect_hop_to_rebinding_hostname_is_rejected_before_connect(self) -> None:
        import http.server

        sink = _CountingTcpListener()
        self.addCleanup(sink.close)
        redirect_location = [f"https://{self.REBINDING_HOST}:{sink.port}/canary.pdf"]

        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(302)
                self.send_header("Location", redirect_location[0])
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        with local_http_server(_RedirectHandler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            for answer in self.NON_PUBLIC_ANSWERS:
                with self.subTest(answer=answer), self._resolves_to(answer):
                    with tempfile.TemporaryDirectory() as tmp, self.assertRaises(FetchError) as ctx:
                        fetcher.download(f"{origin}/go", Path(tmp) / "out.pdf")
                    self.assertIn("Redirect target rejected before dispatch", str(ctx.exception))
                    self.assertEqual(ctx.exception.code, "redirect_rejected")
                    with self.assertRaises(FetchError) as ctx:
                        fetcher.fetch_json(f"{origin}/go")
                    self.assertIn("Redirect target rejected before dispatch", str(ctx.exception))
                    self.assertEqual(ctx.exception.code, "redirect_rejected")
                    self.assertIsNone(fetcher.probe(f"{origin}/go"))
                    # Offline variant: the hop is refused outright, so no request for the target is produced.
                    mock = ScriptedTransport(mock_response(302, headers={"Location": redirect_location[0]}))
                    with self.assertRaises(FetchError):
                        HttpFetcher(auth_origin=origin, transport=mock.transport).fetch_json(f"{origin}/go")
                    self.assertEqual([str(request.url) for request in mock.requests], [f"{origin}/go"])
            self.assertEqual(sink.connections, 0)

    def test_public_answers_allow_the_hop_and_resolve_once_per_hop(self) -> None:
        import ipaddress

        redirect = ScriptedTransport(
            mock_response(302, headers={"Location": f"https://{self.REBINDING_HOST}/final.pdf"}),
            mock_response(200, body=b"x", headers={"Content-Length": "1"}),
        )
        fetcher = HttpFetcher(transport=redirect.transport)
        resolver = patch("blackboard.url_policy._resolve_host_ips",
                         return_value={ipaddress.ip_address("93.184.216.34")})
        with tempfile.TemporaryDirectory() as tmp, resolver as resolve:
            outcome = fetcher.download("https://origin.example.edu/go", Path(tmp) / "final.pdf")
        self.assertEqual(outcome.effective_url, f"https://{self.REBINDING_HOST}/final.pdf")
        # download() validates the initial origin once and then validates each
        # redirect hop once: one resolution of the origin, one of the hop.
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual(resolve.call_args_list[0].args, ("origin.example.edu", 443))
        self.assertEqual(resolve.call_args_list[1].args, (self.REBINDING_HOST, 443))

    def test_explicit_site_configuration_is_the_trust_anchor_and_is_never_resolved(self) -> None:
        # An operator's SiteConfig (origin, integration origins, trusted hosts) may
        # legitimately name an internal or plain-HTTP host; those targets bypass the
        # public-DNS check entirely so internal deployments keep working.
        from blackboard.site_config import SiteConfig

        site = SiteConfig(
            origin="https://blackboard.example.edu",
            trusted_hosts=("files.example.edu",),
            leganto_origin="http://leganto.example.edu:8080",
        )
        targets = [
            "https://blackboard.example.edu/ultra/courses/_1_1",
            "https://blackboard.example.edu/bbcswebdav/xid-1",
            "https://files.example.edu/course/guide.pdf",
            "http://leganto.example.edu:8080/leganto/nui/lists/1",
        ]
        for url in targets:
            with self.subTest(url=url), \
                    patch("blackboard.url_policy._resolve_host_ips",
                          side_effect=AssertionError("explicitly configured hosts must not be resolved")):
                mock = ScriptedTransport(mock_response(200, body=b"{}", headers={"Content-Length": "2"}))
                fetcher = HttpFetcher(site_config=site, transport=mock.transport)
                self.assertEqual(fetcher.fetch_json(url), {})
                self.assertEqual([str(request.url) for request in mock.requests], [url])

    def test_unconfigured_hostname_on_the_same_site_still_needs_public_dns(self) -> None:
        # The SiteConfig above does not list this host: it is an external target and
        # must pass the resolver check even though a site is configured.
        from blackboard.site_config import SiteConfig

        site = SiteConfig(origin="https://blackboard.example.edu", trusted_hosts=("files.example.edu",))
        mock = ScriptedTransport(mock_response(200, body=b"{}", headers={"Content-Length": "2"}))
        fetcher = HttpFetcher(site_config=site, transport=mock.transport)
        with self._resolves_to("10.0.0.1"), self.assertRaises(FetchError):
            fetcher.fetch_json(f"https://{self.REBINDING_HOST}/doc.pdf")
        self.assertEqual(mock.requests, [])
        with tempfile.TemporaryDirectory() as tmp, self._resolves_to("169.254.169.254"), \
                self.assertRaises(FetchError):
            fetcher.download(f"https://{self.REBINDING_HOST}/doc.pdf", Path(tmp) / "doc.pdf")
        self.assertEqual(mock.requests, [])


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
        mock = ScriptedTransport(mock_response(200, body=b'{"Delivery":{"SessionName":"Week 1"}}'))
        fetcher = HttpFetcher(
            cookie_store=store, auth_origin=site.origin, site_config=site, transport=mock.transport,
        )

        payload = "deliveryId=rec-1&isEmbed=true&responseType=json"
        result = fetcher.post_form_json(
            endpoint,
            payload,
            url_policy=lambda u: is_panopto_url(u, site_config=site),
        )
        self.assertEqual(result, {"Delivery": {"SessionName": "Week 1"}})
        self.assertEqual(len(mock.requests), 1)
        req = mock.requests[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(req.content, payload.encode("utf-8"))
        self.assertEqual(req.headers.get("Accept"), "application/json, text/javascript, */*; q=0.01")
        self.assertEqual(req.headers.get("Accept-encoding"), "gzip")
        self.assertEqual(req.headers.get("Content-type"), "application/x-www-form-urlencoded;charset=UTF-8")
        self.assertEqual(req.headers.get("Cookie"), ".ASPXAUTH=panopto-secret")
        self.assertNotIn("BbRouter", req.headers.get("Cookie") or "")
        self.assertNotIn("institute", req.headers.get("Cookie") or "")

    def test_post_form_json_rejects_disallowed_url_before_dispatch(self) -> None:
        from blackboard.site_config import SiteConfig
        from blackboard.url_policy import is_panopto_url

        site = SiteConfig(
            origin="https://learn.example.edu",
            panopto_origin="https://example.au.panopto.com",
        )
        mock = ScriptedTransport()
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)
        with self.assertRaises(FetchError):
            fetcher.post_form_json(
                "https://evil.example.com/Panopto/Pages/Viewer/DeliveryInfo.aspx",
                "deliveryId=rec-1&isEmbed=true&responseType=json",
                url_policy=lambda u: is_panopto_url(u, site_config=site),
            )
        self.assertEqual(mock.requests, [])

    def test_post_form_json_strips_cookies_on_cross_origin_redirect_and_reuses_keepalive(self) -> None:
        import http.server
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

        target_server = start_local_http_server(_TargetHandler)
        self.addCleanup(target_server.stop)
        target_port = target_server.port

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

        with local_http_server(_OriginHandler) as origin_server:
            origin_port = origin_server.port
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

    def test_deeply_nested_json_loopback_and_store_acquisition_isolation(self) -> None:
        import http.server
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

        with local_http_server(_NestedHandler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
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
                    key = db.resource("panopto", delivery_url)
                    with db.acquisition(key, "snapshot") as acq:
                        fetcher.post_form_json(delivery_url, "deliveryId=test", url_policy=allow_origin)
                    self.assertIsNotNone(acq.outcome)
                    assert acq.outcome is not None
                    self.assertEqual(acq.outcome["status"], "failed")
                    self.assertIn("nesting depth", acq.outcome["error"])
                    self.assertEqual(db.attempts()[0]["status"], "failed")
class RedirectAndTransportInvariantTests(unittest.TestCase):
    """Hop-by-hop guarantees that httpx's own redirect handling would not give us."""

    def test_ten_redirect_hops_are_followed_and_the_eleventh_is_refused(self) -> None:
        def redirect_forever(request: httpx.Request) -> httpx.Response:
            return mock_response(302, headers={"Location": f"/hop-{len(mock.requests)}"})

        def ten_hops_then_ok(request: httpx.Request) -> httpx.Response:
            if len(mock.requests) <= _MAX_REDIRECT_HOPS:
                return mock_response(302, headers={"Location": "/next"})
            return mock_response(200, body=b'{"ok": true}')

        mock = ScriptedTransport(ten_hops_then_ok)
        self.assertEqual(
            HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start"), {"ok": True},
        )
        self.assertEqual(len(mock.requests), _MAX_REDIRECT_HOPS + 1)

        mock = ScriptedTransport(redirect_forever)
        with self.assertRaises(FetchError) as ctx:
            HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start")
        self.assertEqual(str(ctx.exception), "Too many HTTP redirects")
        self.assertIsNone(ctx.exception.code)
        # The initial request plus ten followed hops; the eleventh target is never dispatched.
        self.assertEqual(len(mock.requests), _MAX_REDIRECT_HOPS + 1)
        self.assertEqual(_MAX_REDIRECT_HOPS, 10)

    def test_method_and_body_follow_the_redirect_status(self) -> None:
        payload = "deliveryId=a"
        for status in (301, 302, 303):
            with self.subTest(status=status):
                mock = ScriptedTransport(
                    mock_response(status, headers={"Location": "https://example.com/landed"}),
                    mock_response(200, body=b"{}"),
                )
                HttpFetcher(transport=mock.transport).post_form_json("https://example.com/start", payload)
                redirected = mock.requests[1]
                self.assertEqual((redirected.method, redirected.content), ("GET", b""))
                self.assertNotIn("content-type", redirected.headers)
                self.assertNotIn("content-length", redirected.headers)
        for status in (307, 308):
            with self.subTest(status=status):
                mock = ScriptedTransport(
                    mock_response(status, headers={"Location": "https://example.com/landed"}),
                    mock_response(200, body=b"{}"),
                )
                HttpFetcher(transport=mock.transport).post_form_json("https://example.com/start", payload)
                redirected = mock.requests[1]
                self.assertEqual((redirected.method, redirected.content), ("POST", payload.encode()))
                self.assertEqual(
                    redirected.headers.get("content-type"), "application/x-www-form-urlencoded;charset=UTF-8",
                )

    def test_cookie_store_rescopes_the_cookie_header_on_every_hop(self) -> None:
        store = MagicMock()
        store.cookie_header.side_effect = lambda url: "session=learn" if url.startswith("https://learn.example.edu/") else ""
        mock = ScriptedTransport(
            mock_response(302, headers={"Location": "https://cdn.example.com/file"}),
            mock_response(200, body=b"payload"),
        )
        fetcher = HttpFetcher(cookie_store=store, transport=mock.transport)
        with tempfile.TemporaryDirectory() as tmp:
            fetcher.download("https://learn.example.edu/xid-1", Path(tmp) / "file.bin")
        first, second = mock.requests
        self.assertEqual(first.headers.get("Cookie"), "session=learn")
        # The store has no cookie for the CDN origin, so none is forwarded to it.
        self.assertEqual(str(second.url), "https://cdn.example.com/file")
        self.assertIsNone(second.headers.get("Cookie"))

    def test_explicit_cookie_survives_only_same_origin_redirects(self) -> None:
        credentials = {"Cookie": "session=abc", "Authorization": "Bearer token"}
        for target, host in (
            ("https://example.com/next", "example.com"),
            ("https://cdn.example.com/next", "cdn.example.com"),
        ):
            with self.subTest(target=target):
                mock = ScriptedTransport(
                    mock_response(302, headers={"Location": target}), mock_response(200, body=b"{}"),
                )
                HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start", headers=credentials)
                redirected = mock.requests[1]
                same_origin = host == "example.com"
                self.assertEqual(redirected.headers.get("Cookie"), "session=abc" if same_origin else None)
                self.assertIsNone(redirected.headers.get("Authorization"))
                # The Host header is rebuilt for the new target, never forwarded.
                self.assertEqual(redirected.headers.get("Host"), host)

    def test_server_cookies_are_never_replayed(self) -> None:
        """httpx's client cookie jar is bypassed: only cookie_store values are ever sent."""
        mock = ScriptedTransport(
            mock_response(200, body=b"{}", headers={"Set-Cookie": "tracker=1; Domain=example.com; Path=/"}),
            mock_response(200, body=b"{}"),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        fetcher.fetch_json("https://example.com/first")
        fetcher.fetch_json("https://example.com/second")
        self.assertEqual(len(mock.requests), 2)
        for request in mock.requests:
            self.assertIsNone(request.headers.get("Cookie"))

    def test_only_the_validated_origin_is_dispatched(self) -> None:
        """httpx normalises URLs; a wire origin that differs from the approved one is refused."""
        mock = ScriptedTransport(lambda request: mock_response(200, body=b"{}"))
        fetcher = HttpFetcher(transport=mock.transport)
        # Host case, a default port, and IPv6 literals normalise back to the approved origin.
        for url in ("https://EXAMPLE.com:443/file", "https://example.com/file", "https://[2606:2800::1]:8443/file"):
            with self.subTest(url=url):
                self.assertEqual(fetcher.fetch_json(url), {})
        self.assertEqual(
            [str(request.url) for request in mock.requests],
            ["https://example.com/file", "https://example.com/file", "https://[2606:2800::1]:8443/file"],
        )
        dispatched = len(mock.requests)
        # An IDNA host resolves to a different wire hostname than the policy approved.
        with self.assertRaises(FetchError) as ctx:
            fetcher.fetch_json("https://bücher.example/file")
        self.assertIn("rejected before dispatch", str(ctx.exception))
        with self.assertRaises(FetchError):
            fetcher.fetch_json("https://example.com/a\tb")
        self.assertEqual(len(mock.requests), dispatched)

    def test_http_errors_carry_their_status_and_release_the_response(self) -> None:
        for status, reason in (
            (403, "Forbidden"), (404, "Not Found"), (500, "Internal Server Error"), (503, "Service Unavailable"),
        ):
            with self.subTest(status=status):
                body = RawBody(b"detail")
                mock = ScriptedTransport(mock_response(status, stream=body))
                with self.assertRaises(FetchError) as ctx:
                    HttpFetcher(transport=mock.transport).fetch_json("https://example.com/api")
                self.assertEqual((str(ctx.exception), ctx.exception.http_status), (reason, status))
                self.assertEqual(body.close_count, 1)

    def test_redirect_responses_are_released_before_the_next_hop(self) -> None:
        body = RawBody(b"<html>moved</html>")
        mock = ScriptedTransport(
            mock_response(302, headers={"Location": "/next"}, stream=body), mock_response(200, body=b"{}"),
        )
        self.assertEqual(HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start"), {})
        self.assertEqual(body.close_count, 1)

    def test_stale_keep_alive_connection_is_retried_once(self) -> None:
        attempts: list[int] = []

        def closed_once(request: httpx.Request) -> httpx.Response:
            attempts.append(len(attempts))
            if len(attempts) == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return mock_response(200, body=b"{}")

        mock = ScriptedTransport(closed_once)
        self.assertEqual(HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start"), {})
        self.assertEqual(len(mock.requests), 2)
        self.assertEqual(mock.requests[1].headers.get("Accept"), "application/json")

        def always_closed(request: httpx.Request) -> httpx.Response:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

        mock = ScriptedTransport(always_closed)
        with self.assertRaises(FetchError) as ctx:
            HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start")
        self.assertIn("HTTP transfer failed", str(ctx.exception))
        self.assertEqual(len(mock.requests), 2)

        # Other transport failures are never retried.
        def refused(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        mock = ScriptedTransport(refused)
        with self.assertRaises(FetchError):
            HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start")
        self.assertEqual(len(mock.requests), 1)

    def test_unparseable_location_is_a_rejected_redirect_target(self) -> None:
        # httpx cannot build a request for this Location; it must surface as our
        # own structured redirect rejection (which Panopto auth detection keys on).
        mock = ScriptedTransport(mock_response(302, headers={"Location": "https://0177.0.0.1/x"}))
        with self.assertRaises(FetchError) as ctx:
            HttpFetcher(transport=mock.transport).fetch_json("https://example.com/start")
        self.assertEqual(str(ctx.exception), "Redirect target rejected before dispatch")
        self.assertEqual(ctx.exception.code, "redirect_rejected")
        self.assertEqual(len(mock.requests), 1)

    def test_download_validates_content_length_and_content_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "file.bin"
            mock = ScriptedTransport(mock_response(200, body=b"short", headers={"Content-Length": "10"}))
            with self.assertRaises(FetchError) as ctx:
                HttpFetcher(transport=mock.transport).download("https://example.com/file.bin", dest)
            self.assertEqual(str(ctx.exception), "Response body does not match Content-Length")
            mock = ScriptedTransport(mock_response(200, body=b"br", headers={"Content-Encoding": "br"}))
            with self.assertRaises(FetchError) as ctx:
                HttpFetcher(transport=mock.transport).download("https://example.com/file.bin", dest)
            self.assertIn("Unsupported Content-Encoding", str(ctx.exception))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_probe_propagates_session_required_but_swallows_other_failures(self) -> None:
        origin = "https://learn.example.edu"
        api = origin + "/learn/api/public/v1/courses/_1_1"
        for reply in (
            mock_response(302, headers={"Location": origin + "/webapps/login/"}),
            mock_response(401),
        ):
            with self.subTest(status=reply.status_code):
                fetcher = HttpFetcher(auth_origin=origin, transport=ScriptedTransport(reply).transport)
                with self.assertRaises(SessionRequired):
                    fetcher.probe(api)
        truncated = RawBody(failure=httpx.RemoteProtocolError("truncated"))
        for reply in (
            mock_response(302, headers={"Location": "http://127.0.0.1/x"}),
            mock_response(403),
            mock_response(500),
            mock_response(200, stream=truncated),
        ):
            with self.subTest(status=reply.status_code):
                fetcher = HttpFetcher(auth_origin=origin, transport=ScriptedTransport(reply).transport)
                self.assertIsNone(fetcher.probe(api))


class RateLimitKeepAliveAndDnsCacheTests(unittest.TestCase):
    def test_probe_drains_206_body_and_reuses_keep_alive_connection(self) -> None:
        import http.server

        accepted_peers: list[tuple[str, int]] = []

        class _KeepAliveProbeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                accepted_peers.append(self.client_address)
                self.send_response(206)
                self.send_header("Content-Range", "bytes 0-0/1024")
                self.send_header("Content-Length", "1")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(b"%")

            def log_message(self, format: str, *args: object) -> None:
                pass

        with local_http_server(_KeepAliveProbeHandler) as server, closing(
            HttpFetcher(auth_origin=server.origin)
        ) as fetcher:
            origin = server.origin
            r1 = fetcher.probe(f"{origin}/a")
            r2 = fetcher.probe(f"{origin}/b")
            self.assertIsNotNone(r1)
            self.assertIsNotNone(r2)
            assert r1 is not None and r2 is not None
            self.assertEqual(r1["content_length"], 1024)
            self.assertEqual(r2["content_length"], 1024)
            # Both probes reused the exact same client TCP socket (Keep-Alive).
            self.assertEqual(len(accepted_peers), 2)
            self.assertEqual(accepted_peers[0], accepted_peers[1])
    def test_dns_validation_is_deduplicated_and_cached_per_fetcher(self) -> None:
        import ipaddress

        mock = ScriptedTransport(
            mock_response(200, body=b'{"ok": 1}'),
            mock_response(200, body=b'{"ok": 2}'),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        with patch(
            "blackboard.url_policy._resolve_host_ips",
            return_value={ipaddress.ip_address("93.184.216.34")},
        ) as resolve:
            self.assertEqual(fetcher.fetch_json("https://cdn.example.edu/1"), {"ok": 1})
            self.assertEqual(fetcher.fetch_json("https://cdn.example.edu/2"), {"ok": 2})
        # Two requests to the same host resolve DNS once (not 4 times).
        self.assertEqual(resolve.call_count, 1)

    def test_http_429_honors_retry_after_and_succeeds(self) -> None:
        mock = ScriptedTransport(
            mock_response(429, headers={"Retry-After": "3"}),
            mock_response(200, body=b'{"ok": true}'),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        sleeps: list[float] = []
        with patch("blackboard.safe_fetch.time.sleep", side_effect=sleeps.append):
            data = fetcher.fetch_json("https://example.com/api")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(len(mock.requests), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 0.0)
        self.assertLessEqual(sleeps[0], 3.1)

    def test_sustained_429_trips_circuit_breaker_and_stops_subsequent_calls(self) -> None:
        mock = ScriptedTransport(
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(429, headers={"Retry-After": "0"}),
            mock_response(200, body=b'{"never": true}'),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        with patch("blackboard.safe_fetch.time.sleep"):
            with self.assertRaises(RateLimitedError):
                fetcher.fetch_json("https://example.com/1")
            with self.assertRaises(RateLimitedError):
                fetcher.fetch_json("https://example.com/2")
            sent_before_tripped = len(mock.requests)
            # Circuit breaker is now open: third call fails fast without hitting transport.
            with self.assertRaises(RateLimitedError):
                fetcher.fetch_json("https://example.com/3")
            self.assertIsNone(fetcher.probe("https://example.com/4"))
        self.assertEqual(len(mock.requests), sent_before_tripped)

    def test_oversized_retry_after_fails_fast_and_trips_immediately(self) -> None:
        mock = ScriptedTransport(
            mock_response(429, headers={"Retry-After": "300"}),
            mock_response(200, body=b'{"never": true}'),
        )
        fetcher = HttpFetcher(transport=mock.transport)
        with patch("blackboard.safe_fetch.time.sleep") as mock_sleep:
            with self.assertRaises(RateLimitedError) as ctx:
                fetcher.fetch_json("https://example.com/1")
            self.assertEqual(ctx.exception.retry_after, 300.0)
            self.assertEqual(ctx.exception.origin, "https://example.com")
            with self.assertRaises(RateLimitedError) as ctx2:
                fetcher.fetch_json("https://example.com/2")
            self.assertEqual(ctx2.exception.origin, "https://example.com")
        mock_sleep.assert_not_called()
        self.assertEqual(len(mock.requests), 1)

    def test_429_retry_after_on_one_origin_does_not_block_unrelated_origin(self) -> None:
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            if request.url.host == "93.184.216.34" and (request.url.port or 443) == 443:
                return mock_response(429, headers={"Retry-After": "31"})
            return mock_response(200, body=b"%PDF-1.4\nok\n%%EOF\n")

        fetcher = HttpFetcher(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp, patch("blackboard.safe_fetch.time.sleep") as mock_sleep:
            with self.assertRaises(RateLimitedError) as ctx:
                fetcher.download("https://93.184.216.34/doc.pdf", Path(tmp) / "a.pdf")
            self.assertEqual(ctx.exception.retry_after, 31.0)
            self.assertEqual(ctx.exception.origin, "https://93.184.216.34")

            # Same origin (including explicit default port) fails fast without hitting transport.
            for same_origin_url in ("https://93.184.216.34/other.pdf", "https://93.184.216.34:443/other.pdf"):
                with self.assertRaises(RateLimitedError) as tripped_ctx:
                    fetcher.download(same_origin_url, Path(tmp) / "a2.pdf")
                self.assertEqual(tripped_ctx.exception.origin, "https://93.184.216.34")

            # Unrelated origin and distinct port on the same host still succeed.
            dest_b = Path(tmp) / "b.pdf"
            fetcher.download("https://93.184.216.35/lecture.pdf", dest_b)
            self.assertEqual(dest_b.read_bytes(), b"%PDF-1.4\nok\n%%EOF\n")

            dest_port = Path(tmp) / "port.pdf"
            fetcher.download("https://93.184.216.34:8443/doc.pdf", dest_port)
            self.assertEqual(dest_port.read_bytes(), b"%PDF-1.4\nok\n%%EOF\n")

        mock_sleep.assert_not_called()
        self.assertEqual(
            seen_urls,
            [
                "https://93.184.216.34/doc.pdf",
                "https://93.184.216.35/lecture.pdf",
                "https://93.184.216.34:8443/doc.pdf",
            ],
        )

    def test_redirect_hop_429_trips_only_redirect_target_origin(self) -> None:
        from site_fixture import EXAMPLE_SITE

        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            if str(request.url) == "https://learn.example.edu/bbcswebdav/xid-1":
                return mock_response(302, headers={"Location": "https://93.184.216.34/redirected.pdf"})
            if request.url.host == "93.184.216.34":
                return mock_response(429, headers={"Retry-After": "31"})
            return mock_response(200, body=b"%PDF-1.4\nok\n%%EOF\n")

        fetcher = HttpFetcher(
            auth_origin=EXAMPLE_SITE.origin,
            site_config=EXAMPLE_SITE,
            transport=httpx.MockTransport(handler),
        )
        with tempfile.TemporaryDirectory() as tmp, patch("blackboard.safe_fetch.time.sleep"):
            with self.assertRaises(RateLimitedError) as ctx:
                fetcher.download("https://learn.example.edu/bbcswebdav/xid-1", Path(tmp) / "a.pdf")
            self.assertEqual(ctx.exception.origin, "https://93.184.216.34")

            # Blackboard origin was not tripped and still succeeds.
            dest_bb = Path(tmp) / "b.pdf"
            fetcher.download("https://learn.example.edu/bbcswebdav/xid-2", dest_bb)
            self.assertEqual(dest_bb.read_bytes(), b"%PDF-1.4\nok\n%%EOF\n")

            # Redirect target origin remains tripped and fails fast.
            with self.assertRaises(RateLimitedError) as ctx2:
                fetcher.download("https://93.184.216.34/another.pdf", Path(tmp) / "c.pdf")
            self.assertEqual(ctx2.exception.origin, "https://93.184.216.34")

        self.assertEqual(
            seen_urls,
            [
                "https://learn.example.edu/bbcswebdav/xid-1",
                "https://93.184.216.34/redirected.pdf",
                "https://learn.example.edu/bbcswebdav/xid-2",
            ],
        )

    def test_per_origin_rate_limit_map_is_bounded_and_preserves_auth_origin(self) -> None:
        from blackboard.safe_fetch import _RATE_LIMIT_MAX_ORIGINS

        def handler(request: httpx.Request) -> httpx.Response:
            return mock_response(429, headers={"Retry-After": "31"})

        auth_origin = "https://learn.example.edu"
        fetcher = HttpFetcher(auth_origin=auth_origin, transport=httpx.MockTransport(handler))
        with patch("blackboard.safe_fetch.time.sleep"):
            with self.assertRaises(RateLimitedError):
                fetcher.fetch_json(f"{auth_origin}/api")
            for idx in range(_RATE_LIMIT_MAX_ORIGINS + 10):
                octet_c = idx // 250
                octet_d = (idx % 250) + 1
                with self.assertRaises(RateLimitedError):
                    fetcher.fetch_json(f"https://93.184.{octet_c}.{octet_d}/doc.json")
            self.assertLessEqual(len(fetcher._rate_limit_states), _RATE_LIMIT_MAX_ORIGINS)
            # Auth origin breaker was preserved across external host eviction.
            with self.assertRaises(RateLimitedError) as ctx:
                fetcher.fetch_json(f"{auth_origin}/api2")
            self.assertIn("circuit breaker open", str(ctx.exception))
            self.assertEqual(ctx.exception.origin, auth_origin)


class FetchTextTests(unittest.TestCase):
    def test_fetch_text_enforces_url_policy_on_initial_and_redirect_targets(self) -> None:
        mock = ScriptedTransport(mock_response(200, body=b"<html>ok</html>"))
        fetcher = HttpFetcher(auth_origin="https://learn.example.edu", transport=mock.transport)
        with self.assertRaises(FetchError):
            fetcher.fetch_text(
                "https://evil.example/courseMenu.jsp",
                url_policy=lambda u: u.startswith("https://learn.example.edu/"),
            )
        self.assertEqual(mock.requests, [])

        redirect_mock = ScriptedTransport(
            mock_response(302, headers={"Location": "https://evil.example/redirect"}),
        )
        redirect_fetcher = HttpFetcher(auth_origin="https://learn.example.edu", transport=redirect_mock.transport)
        with self.assertRaises(FetchError) as ctx:
            redirect_fetcher.fetch_text(
                "https://learn.example.edu/webapps/blackboard/content/courseMenu.jsp?course_id=_1_1",
                url_policy=lambda u: u.startswith("https://learn.example.edu/"),
            )
        self.assertEqual(ctx.exception.code, "redirect_rejected")
        self.assertEqual(len(redirect_mock.requests), 1)

    def test_fetch_text_enforces_byte_limits_and_decodes_gzip(self) -> None:
        html = "<html><body><a href='/webapps/blackboard/execute/blti/launchPlacement'>Panopto — café</a></body></html>"
        compressed = gzip.compress(html.encode("utf-8"))
        mock = ScriptedTransport(
            mock_response(
                200,
                body=compressed,
                headers={"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"},
            ),
        )
        fetcher = HttpFetcher(auth_origin="https://learn.example.edu", transport=mock.transport)
        self.assertEqual(
            fetcher.fetch_text(
                "https://learn.example.edu/webapps/blackboard/content/courseMenu.jsp?course_id=_1_1",
                url_policy=lambda u: u.startswith("https://learn.example.edu/"),
            ),
            html,
        )
        self.assertEqual(mock.requests[0].headers.get("Accept-Encoding"), "gzip")

        # Decoded gzip size exceeding max_bytes raises FetchError.
        bomb = gzip.compress(b"A" * 4096)
        mock_overflow = ScriptedTransport(
            mock_response(200, body=bomb, headers={"Content-Encoding": "gzip"}),
        )
        fetcher_overflow = HttpFetcher(auth_origin="https://learn.example.edu", transport=mock_overflow.transport)
        with self.assertRaises(FetchError) as ctx:
            fetcher_overflow.fetch_text(
                "https://learn.example.edu/webapps/blackboard/content/courseMenu.jsp",
                url_policy=lambda u: True,
                max_bytes=256,
            )
        self.assertIn("size limit", str(ctx.exception))

        # Per-call max_bytes cannot weaken instance max_bytes and must be positive.
        mock_cap = ScriptedTransport(mock_response(200, body=b"x" * 200))
        fetcher_cap = HttpFetcher(max_bytes=100, auth_origin="https://learn.example.edu", transport=mock_cap.transport)
        with self.assertRaises(FetchError):
            fetcher_cap.fetch_text(
                "https://learn.example.edu/webapps/blackboard/content/courseMenu.jsp",
                url_policy=lambda u: True,
                max_bytes=1024,
            )
        with self.assertRaises(ValueError):
            fetcher_cap.fetch_text("https://learn.example.edu/page", url_policy=lambda u: True, max_bytes=0)

    def test_fetch_text_raises_session_required_on_401_login_redirect_and_missing_cookies(self) -> None:
        origin = "https://learn.example.edu"
        menu_url = f"{origin}/webapps/blackboard/content/courseMenu.jsp?course_id=_1_1"
        for reply in (
            mock_response(401),
            mock_response(302, headers={"Location": f"{origin}/webapps/login/"}),
            mock_response(302, headers={"Location": f"{origin}/ultra?new_loc=/webapps/blackboard/content/courseMenu.jsp"}),
        ):
            with self.subTest(status=reply.status_code, loc=reply.headers.get("Location")):
                fetcher = HttpFetcher(auth_origin=origin, transport=ScriptedTransport(reply).transport)
                with self.assertRaises(SessionRequired):
                    fetcher.fetch_text(menu_url, url_policy=lambda u: u.startswith(origin))

        empty_store = MagicMock()
        empty_store.cookie_header.return_value = ""
        mock = ScriptedTransport(mock_response(200, body=b"never"))
        fetcher = HttpFetcher(cookie_store=empty_store, auth_origin=origin, transport=mock.transport)
        with self.assertRaises(SessionRequired):
            fetcher.fetch_text(menu_url, url_policy=lambda u: u.startswith(origin))
        self.assertEqual(mock.requests, [])


if __name__ == "__main__":
    unittest.main()
