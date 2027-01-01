from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, overload


class AcquisitionError(RuntimeError):
    """Recoverable acquisition, transport, or integrity failure.

    Failures ``Store.acquisition`` turns into a failed attempt rather than propagating.
    ``requires_user_action`` marks the subset only the user can clear (e.g. signing in).
    ``code``, ``solution`` and ``data`` are the optional CLI recovery context: a short
    taxonomy token, the hinted next step and the structured payload to report with it.
    """

    code: str | None = None

    def __init__(self, message: str, *, solution: str | None = None,
                 data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.solution = solution
        self.data = data

    @property
    def requires_user_action(self) -> bool:
        return False


ACQUISITION_ERRORS: tuple[type[BaseException], ...] = (AcquisitionError, OSError)


def needs_action(exc: BaseException) -> bool:
    """Whether clearing *exc* needs the user rather than another run."""
    return isinstance(exc, AcquisitionError) and exc.requires_user_action


class ArchiveIntegrityError(AcquisitionError):
    """Raised when persisted archive state cannot be trusted safely."""


# C0 controls, DEL and Unicode BiDi controls: NUL breaks ``open()`` and BiDi controls
# let a server-supplied name disguise its extension.
_UNSAFE_FILENAME_CHARS = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
MAX_PATH_COMPONENT_BYTES = 255


def strip_unsafe_filename_chars(text: str | None) -> str:
    """Remove control and BiDi characters from a server-supplied name (shared by all path-component builders)."""
    return _UNSAFE_FILENAME_CHARS.sub("", text or "")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fsync_directory(path: Path) -> None:
    """Durably flush one directory entry to disk.

    Needs ``O_DIRECTORY`` on POSIX and has no portable Windows equivalent (no-op
    there). Any other failure propagates: an unflushed rename is never accepted on a platform that supports it.
    """
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if os.name == "nt" or not directory_flag:
        return
    descriptor = os.open(path, os.O_RDONLY | directory_flag)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def safe_artifact_name(text: str, *, fallback: str = "artifact") -> str:
    value = strip_unsafe_filename_chars(text or "")
    value = re.sub(r"[\\/:*?\"<>|]+", " - ", value)
    value = re.sub(r"\s+", " ", value).strip().strip(".")
    return value or fallback


def atomic_write_text(path: Path, content: str) -> None:
    """Durably replace one text file without exposing a partial target."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write_json(path: Path, data: Any) -> None:
    """Stream-serialize JSON atomically without holding a full duplicate string in RAM."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_json_value(path: Path, *, required: bool = False) -> Any:
    """Load JSON once, failing closed when persisted state exists but is invalid."""
    path = Path(path)
    if not path.exists():
        if required:
            raise ArchiveIntegrityError(f"Required archive state is missing: {path}")
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ArchiveIntegrityError(f"Archive state is unreadable; preserved without overwrite: {path}: {exc}") from exc
    if value is None:
        raise ArchiveIntegrityError(f"Archive state must not contain JSON null: {path}")
    return value


@overload
def load_json_object(path: Path, *, required: Literal[True]) -> dict[str, Any]: ...
@overload
def load_json_object(path: Path, *, required: bool = False) -> dict[str, Any] | None: ...


def load_json_object(path: Path, *, required: bool = False) -> dict[str, Any] | None:
    value = load_json_value(path, required=required)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ArchiveIntegrityError(f"Archive state must contain a JSON object: {path}")
    return value


@overload
def load_course_tree(path: Path, *, required: Literal[True]) -> dict[str, Any]: ...
@overload
def load_course_tree(path: Path, *, required: bool = False) -> dict[str, Any] | None: ...


def load_course_tree(path: Path, *, required: bool = False) -> dict[str, Any] | None:
    tree = load_json_object(path, required=required)
    if tree is None:
        return None
    nodes = tree.get("nodes")
    if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
        raise ArchiveIntegrityError(f"Published course tree has no valid nodes array: {path}")
    return tree


def safe_archive_path(
    root: Path,
    relative: str | Path,
    *,
    label: str = "archive path",
    root_resolved: bool = False,
    verified_dirs: set[str] | None = None,
) -> Path:
    """Resolve an archive-relative path while rejecting traversal and symlink escapes."""
    root_path = root if (root_resolved and isinstance(root, Path)) else Path(root).expanduser().resolve()
    raw = relative if isinstance(relative, Path) else Path(relative)
    if _UNSAFE_FILENAME_CHARS.search(os.fspath(raw)):
        raise ArchiveIntegrityError(f"Invalid {label}: control characters are not allowed: {relative!s}")
    parts = raw.parts
    if raw.is_absolute() or not parts or raw == Path("."):
        raise ArchiveIntegrityError(f"Invalid {label}: {relative!s}")
    if ".." in parts:
        raise ArchiveIntegrityError(f"{label} escapes archive root: {relative!s}")
    cur = os.fspath(root_path)
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        if part == ".":
            continue
        if len(part.encode("utf-8")) > MAX_PATH_COMPONENT_BYTES:
            raise ArchiveIntegrityError(
                f"Invalid {label}: path component exceeds {MAX_PATH_COMPONENT_BYTES} bytes: {part!r}"
            )
        cur = os.path.join(cur, part)
        if idx < last_idx and verified_dirs is not None:
            if cur in verified_dirs:
                continue
            if os.path.islink(cur):
                raise ArchiveIntegrityError(f"{label} traverses a symlink: {relative!s}")
            verified_dirs.add(cur)
        elif os.path.islink(cur):
            raise ArchiveIntegrityError(f"{label} traverses a symlink: {relative!s}")
    return Path(cur)


SF_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


def is_dataless(path: Path) -> bool:
    """Return True when *path* is a cloud-evicted (macOS APFS SF_DATALESS) file.

    Uses ``os.lstat`` only so checking never triggers iCloud Drive download.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(info, "st_flags", 0) & SF_DATALESS)


def safe_path_component(value: str, *, label: str) -> str:
    value = (value or "").strip()
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or len(value.encode("utf-8")) > MAX_PATH_COMPONENT_BYTES
    ):
        raise ArchiveIntegrityError(f"Invalid {label}: {value!r}")
    return value
