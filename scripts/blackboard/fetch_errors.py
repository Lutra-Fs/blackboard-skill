"""Dependency-free exception shared by the HTTP fetcher and its callers.

Keeping it out of :mod:`safe_fetch` lets offline modules import the error type
without loading `httpx`.
"""
from __future__ import annotations


class FetchError(RuntimeError):
    """Raised when a bounded HTTP(S) transfer cannot be validated."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after


class RateLimitedError(FetchError):
    """Raised when the remote server rate-limits requests (HTTP 429) past retry bounds."""

    def __init__(
        self,
        message: str = "HTTP 429 Too Many Requests",
        *,
        http_status: int = 429,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, http_status=http_status, retry_after=retry_after)
