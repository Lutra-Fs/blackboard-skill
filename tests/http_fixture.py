"""Offline ``httpx.MockTransport`` helpers for ``HttpFetcher`` tests.

httpx pre-reads and gunzips ``Response(content=...)`` mocks, so scripted wire
bytes must arrive through an explicit raw stream: ``mock_response`` builds one
that httpx neither decodes nor reads ahead of the fetcher.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx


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
