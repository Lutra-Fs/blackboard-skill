"""Dependency-free exception shared by the HTTP fetcher and its callers.

Keeping it out of :mod:`safe_fetch` lets offline modules import the error type
without loading `httpx`.
"""
from __future__ import annotations


class FetchError(RuntimeError):
    """Raised when a bounded HTTP(S) transfer cannot be validated."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status
