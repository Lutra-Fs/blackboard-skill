"""Typed request objects and shared vocabulary for the CLI → service boundary.

Frozen values built at the CLI edge from argv and read by ``course_service`` (which
never sees argparse names). Deliberately dependency-free (stdlib plus data classes)
so ``cli`` can map these exceptions with ``isinstance`` on a stdlib-only interpreter.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

CLI_PATH = Path(__file__).resolve().parents[1] / 'blackboard_cli.py'

#: Resource kinds accepted by ``--kind``; the service's provider registry covers exactly these.
KINDS: tuple[str, ...] = ('attachments', 'reading-list', 'panopto', 'youtube', 'external-docs', 'grades')

#: Exit code for a writer lock held by another process (distinct from failure).
LOCK_CONFLICT_EXIT_CODE = 75


class UsageError(ValueError):
    """Invalid caller input (CLI grammar or service preconditions); mapped to exit code 2."""

    code = "invalid-input"


class LockBusyError(RuntimeError):
    """Another writer holds the archive lock (exit code 75). Defined beside ``LOCK_CONFLICT_EXIT_CODE``
    so the CLI recognises it via ``isinstance`` without importing ``filelock``."""

    def __init__(self, root: Path, owner: dict[str, Any] | None = None) -> None:
        self.root = Path(root)
        self.owner = owner or {}
        operation = self.owner.get("operation") or "another operation"
        pid = self.owner.get("pid")
        holder = f" (pid {pid})" if isinstance(pid, int) else ""
        super().__init__(f"Course archive is locked by {operation}{holder}: {self.root}")


def attach_error_context(
    exc: BaseException,
    *,
    solution: str | None = None,
    data: dict[str, Any] | None = None,
) -> None:
    """Attach optional CLI recovery metadata to an exception before re-raising."""
    # pyrefly rejects ad-hoc attributes on BaseException, so these stay setattr (B010).
    if solution is not None:
        setattr(exc, 'solution', solution)  # noqa: B010
    if data is not None:
        setattr(exc, 'data', data)  # noqa: B010


@dataclass(frozen=True)
class BrowserOptions:
    """Browser-session options shared by session/capture/sync/fetch."""

    browser_session: str | None = None


@dataclass(frozen=True)
class FetchRequest:
    """One fetch invocation. ``url``/``out`` select one explicit attachment (mutually exclusive
    with ``resources``); ``kinds``/``resources`` narrow scope; the rest steer providers."""

    kinds: tuple[str, ...] | None = None
    resources: tuple[str, ...] | None = None
    url: str | None = None
    out: Path | None = None
    refresh: bool = False
    dry_run: bool = False
    youtube_cookies_browser: str | None = None
    browser_session: str | None = None
