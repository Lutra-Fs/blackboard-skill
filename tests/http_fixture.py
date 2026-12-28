"""Offline HTTP helpers for ``HttpFetcher`` tests.

httpx pre-reads and gunzips ``Response(content=...)`` mocks, so scripted wire
bytes must arrive through an explicit raw stream: ``mock_response`` builds one
that httpx neither decodes nor reads ahead of the fetcher.

``local_http_server`` runs a loopback ``ThreadingHTTPServer`` for the tests that
need real sockets (redirects, DNS rebinding, truncation, Keep-Alive). It polls
at 10 ms so shutdown never waits on the default half-second.
"""
from __future__ import annotations

import http.server
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeVar

import httpx


_HandlerT = TypeVar("_HandlerT", bound=http.server.BaseHTTPRequestHandler)


@dataclass(frozen=True)
class LocalHttpServer:
    """A running loopback server handle; ``origin`` is its ``http://127.0.0.1:<port>``."""

    server: http.server.BaseServer
    thread: threading.Thread

    @property
    def port(self) -> int:
        address = self.server.server_address
        return int(address[1])

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self) -> "LocalHttpServer":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def start_local_http_server(
    handler_cls: type[_HandlerT],
    *,
    server_cls: type[http.server.BaseServer] = http.server.ThreadingHTTPServer,
) -> LocalHttpServer:
    """Start ``handler_cls`` on an ephemeral loopback port in a daemon thread."""
    server = server_cls(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    return LocalHttpServer(server, thread)


@contextmanager
def local_http_server(
    handler_cls: type[_HandlerT],
    *,
    server_cls: type[http.server.BaseServer] = http.server.ThreadingHTTPServer,
) -> Iterator[LocalHttpServer]:
    """Run a loopback server for the duration of the ``with`` block."""
    running = start_local_http_server(handler_cls, server_cls=server_cls)
    try:
        yield running
    finally:
        running.stop()


class RawBody(httpx.SyncByteStream):
    """Scripted wire bytes; ``failure`` is raised once ``failure_after`` chunks were yielded."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        chunk_size: int = 64 * 1024,
        failure: BaseException | None = None,
        failure_after: int = 0,
    ) -> None:
        self.body = body
        self.chunk_size = chunk_size
        self.failure = failure
        self.failure_after = failure_after
        self.close_count = 0

    def __iter__(self) -> Iterator[bytes]:
        yielded = 0
        for start in range(0, len(self.body), self.chunk_size):
            yield self.body[start:start + self.chunk_size]
            yielded += 1
        if self.failure is not None and yielded >= self.failure_after:
            raise self.failure

    def close(self) -> None:
        self.close_count += 1


def mock_response(
    status: int = 200,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    stream: httpx.SyncByteStream | None = None,
) -> httpx.Response:
    """A streaming response carrying exactly the scripted headers (no implied Content-Length)."""
    return httpx.Response(
        status, headers=httpx.Headers(headers or {}),
        stream=RawBody(body) if stream is None else stream,
    )


class ScriptedTransport:
    """Answers scripted responses in order (the last one repeats) and records every dispatched request.

    A callable entry computes its response from the dispatched request.
    ``transport`` is the ``httpx.MockTransport`` to hand to ``HttpFetcher(transport=...)`.
    """

    def __init__(self, *responses: httpx.Response | Callable[[httpx.Request], httpx.Response]) -> None:
        self.responses: list[httpx.Response | Callable[[httpx.Request], httpx.Response]] = list(responses)
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request dispatched: {request.method} {request.url}")
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return response(request) if callable(response) else response
