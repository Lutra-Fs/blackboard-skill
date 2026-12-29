"""Typed request objects and shared vocabulary for the CLI → service boundary.

The CLI parses argv into these frozen values at the edge (one construction
site per command) and hands them to :mod:`course_service`; the service reads
only the fields it consumes and never sees argparse names. This module is
deliberately dependency-free data plus the boundary's shared exceptions and
constants, so the CLI and the service can share them without coupling to each
other or pulling in optional runtime dependencies: ``cli`` maps these
exceptions to exit codes with ``isinstance`` while staying importable on a
stdlib-only interpreter.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

CLI_PATH = Path(__file__).resolve().parents[1] / 'blackboard_cli.py'

#: Resource kinds accepted by ``--kind``; the service's provider registry covers exactly these.
KINDS: tuple[str, ...] = ('attachments', 'reading-list', 'panopto', 'youtube', 'external-docs')

#: Exit code for a writer lock held by another process (distinct from failure).
LOCK_CONFLICT_EXIT_CODE = 75


class UsageError(ValueError):
    """Invalid caller input: bad request-field values or combinations.

    Raised by the CLI for argparse-level grammar and by the service for
    request preconditions argparse cannot see; the CLI maps it to exit 2.
    """

    code = "invalid-input"


class LockBusyError(RuntimeError):
    """Raised when another writer currently owns a course archive lock.

    Defined here, beside :data:`LOCK_CONFLICT_EXIT_CODE`, so the CLI can
    recognise it with ``isinstance`` without importing ``filelock`` through
    :mod:`course_lock`. The CLI maps it to exit 75.
    """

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
    """One fetch invocation; root-agnostic — the archive root is the caller's.

    ``url``/``out`` select a single explicit attachment (mutually exclusive
    with ``assets``); ``kinds``/``assets`` narrow scope; the rest steer the
    acquisition providers.
    """

    kinds: tuple[str, ...] | None = None
    assets: tuple[str, ...] | None = None
    url: str | None = None
    out: Path | None = None
    refresh: bool = False
    dry_run: bool = False
    youtube_cookies_browser: str | None = None
    browser_session: str | None = None
