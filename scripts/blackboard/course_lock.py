from __future__ import annotations

import json
import os
import socket
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from . import RUNTIME_DEPENDENCIES_HINT

try:
    import filelock
except ModuleNotFoundError as exc:  # offline read-only commands never load this module
    raise ModuleNotFoundError(f"Archive writer locks need filelock. {RUNTIME_DEPENDENCIES_HINT}") from exc

from .archive_io import atomic_write_json, safe_archive_path, utc_now_iso


LOCK_CONFLICT_EXIT_CODE = 75


class LockBusyError(RuntimeError):
    """Raised when another writer currently owns a course archive lock."""

    def __init__(self, root: Path, owner: dict[str, Any] | None = None) -> None:
        self.root = Path(root)
        self.owner = owner or {}
        operation = self.owner.get("operation") or "another operation"
        pid = self.owner.get("pid")
        holder = f" (pid {pid})" if isinstance(pid, int) else ""
        super().__init__(f"Course archive is locked by {operation}{holder}: {self.root}")


class CourseLock(AbstractContextManager["CourseLock"]):
    """Advisory, process-scoped writer lease for one course archive.

    The stable ``writer.lock`` inode is the only source of truth. ``owner.json``
    is diagnostic metadata and may safely remain after an unclean process exit.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        operation: str,
        course_id: str | None = None,
        run_id: str | None = None,
        timeout: float = 0.0,
        poll_interval: float = 0.05,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.operation = str(operation or "write")
        self.course_id = str(course_id or "") or None
        self.run_id = str(run_id or "") or None
        self.timeout = max(0.0, float(timeout))
        self.poll_interval = max(0.01, float(poll_interval))
        self._lock: filelock.BaseFileLock | None = None
        self._owner_path: Path | None = None
        self._started_at: str | None = None

    @property
    def acquired(self) -> bool:
        return self._lock is not None and self._lock.is_locked

    def acquire(self) -> CourseLock:
        if self.acquired:
            return self
        if not self.root.is_dir():
            raise RuntimeError(f"Course archive root is not a directory: {self.root}")

        sync_dir = safe_archive_path(self.root, "_blackboard/.sync", label="course lock directory")
        sync_dir.mkdir(parents=True, exist_ok=True)
        lock_path = safe_archive_path(self.root, "_blackboard/.sync/writer.lock", label="course lock file")
        owner_path = safe_archive_path(self.root, "_blackboard/.sync/owner.json", label="course lock owner")

        # filelock never unlinks the lock file, so every contender (including
        # an older stdlib-flock build) keeps contending on this one stable inode.
        # timeout=0 fails fast; a positive timeout polls until the deadline.
        lock = filelock.FileLock(str(lock_path), timeout=self.timeout, mode=0o600)
        try:
            lock.acquire(poll_interval=self.poll_interval)
        except filelock.Timeout as exc:
            raise LockBusyError(self.root, self._read_owner(owner_path)) from exc

        self._lock = lock
        self._owner_path = owner_path
        self._started_at = utc_now_iso()
        try:
            atomic_write_json(owner_path, self._owner_payload())
        except BaseException:
            self.release()
            raise
        return self

    def release(self) -> None:
        lock = self._lock
        if lock is None:
            return
        self._lock = None
        try:
            if self._owner_path is not None:
                self._owner_path.unlink(missing_ok=True)
        finally:
            lock.release()

    def __enter__(self) -> CourseLock:
        return self.acquire()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    def _owner_payload(self) -> dict[str, Any]:
        timestamp = utc_now_iso()
        return {
            "schema_version": 1,
            "run_id": self.run_id,
            "course_id": self.course_id,
            "operation": self.operation,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": self._started_at or timestamp,
            "heartbeat_at": timestamp,
        }

    @staticmethod
    def _read_owner(path: Path) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(value, dict):
            return None
        allowed = {"schema_version", "run_id", "course_id", "operation", "pid", "host", "started_at", "heartbeat_at"}
        return {key: value[key] for key in allowed if key in value}
