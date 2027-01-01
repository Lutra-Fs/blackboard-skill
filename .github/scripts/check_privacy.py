#!/usr/bin/env python3
"""Keep institutional and personal identifiers out of this public repository.

Every fixture in ``tests/``, ``docs/`` and the Markdown files must be synthetic.
Because the repository itself is public, this script never names a real
university, domain, course code or list ID: it only enforces generic structural
rules, so a leak is caught without the blocklist becoming a second leak.

Scanned: git-tracked text files under ``scripts/``, ``tests/``, ``docs/``,
``.github/`` and the root ``*.md`` (binary files, ``.venv`` and
``__pycache__`` are skipped). Rules:

* ``home-path``: no local home directories (``/Users/<name>/``,
  ``/home/<name>/`` or the Windows ``C:\\Users\\<name>\\``) other than the
  generic placeholders ``user``, ``runner`` and ``example``.
* ``academic-domain``: no ``.edu``, ``.edu.<cc>`` or ``.ac.<cc>`` hostnames
  unless the registrable domain is ``example.edu`` (or a subdomain of it).
* ``course-code``: no four-capital-letter + four-digit course codes (such as
  ``SUBJ1234`` with a real department prefix) unless the letter prefix is a
  generic token such as ``TEST`` or ``UNIT``.
* ``leganto-list-id``: no 15-19 digit Leganto list ID in a
  ``/leganto/.../lists/<digits>`` URL or as a bare ``"listId"`` JSON value
  unless it is obviously synthetic.

Exit status is 0 when every rule passes and 1 with ``file:line: rule: detail``
lines otherwise.
"""
from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_DIRS = ("scripts", "tests", "docs", ".github")
SKIPPED_PARTS = frozenset({".git", ".venv", "__pycache__"})

GENERIC_HOME_NAMES = frozenset({"user", "runner", "example"})
HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9_.-]+)/")
# Windows paths are case-insensitive, so ``Users`` matches in any case.
WINDOWS_HOME_PATH_RE = re.compile(r"\b[A-Za-z]:\\[Uu][Ss][Ee][Rr][Ss]\\([A-Za-z0-9_.-]+)\\")

ACADEMIC_DOMAIN_RE = re.compile(r"\b((?:[a-z0-9-]+\.)+?(?:edu(?:\.[a-z]{2})?|ac\.[a-z]{2}))(?![a-z0-9-])", re.IGNORECASE)
SYNTHETIC_DOMAIN_LABEL = "example"

COURSE_CODE_RE = re.compile(r"\b([A-Z]{4})(\d{4})\b")
GENERIC_CODE_PREFIXES = frozenset(
    {
        "UNIT", "SUBJ", "TEST", "DEMO", "MOCK", "FAKE", "EXAM", "WEEK", "MODL",
        "HTML", "HTTP", "JSON", "YAML", "IEEE", "GDPR", "CCPA", "FERP", "WCAG",
        "XLSX", "DOCX", "PPTX", "UUID",
    }
)

LEGANTO_LIST_ID_RE = re.compile(r"/leganto/\S*?/lists/(\d{15,19})(?!\d)")
LEGANTO_JSON_LIST_ID_RE = re.compile(r'"listId"\s*:\s*"?(\d{15,19})"?(?!\d)')
SYNTHETIC_LIST_ID = "12345678900000001"


def is_synthetic_list_id(list_id: str) -> bool:
    """The canonical placeholder, a single repeated digit, or a zero-padded stub."""
    return list_id == SYNTHETIC_LIST_ID or len(set(list_id)) == 1 or list_id.startswith("0000")


def is_synthetic_domain(host: str) -> bool:
    """True when the registrable domain is ``example.edu`` or a subdomain of it."""
    labels = host.lower().rstrip(".").split(".")
    return labels[-2] == SYNTHETIC_DOMAIN_LABEL if len(labels) >= 2 else False


def tracked_files(root: Path) -> list[Path]:
    """Git-tracked and untracked (non-ignored) files below the scanned directories plus the root ``*.md``,
    so a pre-stage run sees newly created files; falls back to ``rglob``."""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        candidates = (root / Path(part) for part in proc.stdout.decode().split("\0") if part)
    else:
        candidates = root.rglob("*")
    files: list[Path] = []
    for path in candidates:
        if not path.is_file() or SKIPPED_PARTS.intersection(path.parts):
            continue
        rel = path.relative_to(root)
        if rel.parts[0] in SCANNED_DIRS or (len(rel.parts) == 1 and path.suffix == ".md"):
            files.append(path)
    return sorted(files)


def is_text_file(path: Path) -> bool:
    """False for binaries: a NUL byte in the first chunk, or an undecodable file."""
    try:
        chunk = path.read_bytes()[:65536]
        return b"\0" not in chunk
    except OSError:
        return False


def line_violations(line: str) -> Iterator[tuple[str, str]]:
    """Yield ``(rule, detail)`` for every rule this line breaks."""
    for match in HOME_PATH_RE.finditer(line):
        if match.group(1) not in GENERIC_HOME_NAMES:
            yield "home-path", f"local home path '{match.group(0)}'"
    for match in WINDOWS_HOME_PATH_RE.finditer(line):
        if match.group(1) not in GENERIC_HOME_NAMES:
            yield "home-path", f"local home path '{match.group(0)}'"
    for match in ACADEMIC_DOMAIN_RE.finditer(line):
        if not is_synthetic_domain(match.group(1)):
            yield "academic-domain", f"non-synthetic academic domain '{match.group(1)}'"
    for match in COURSE_CODE_RE.finditer(line):
        if match.group(1) not in GENERIC_CODE_PREFIXES:
            yield "course-code", f"real-looking course code '{match.group(0)}'"
    for match in LEGANTO_LIST_ID_RE.finditer(line):
        if not is_synthetic_list_id(match.group(1)):
            yield "leganto-list-id", f"non-synthetic Leganto list ID '{match.group(1)}'"
    for match in LEGANTO_JSON_LIST_ID_RE.finditer(line):
        if not is_synthetic_list_id(match.group(1)):
            yield "leganto-list-id", f"non-synthetic Leganto list ID '{match.group(1)}'"


def scan(root: Path) -> tuple[list[str], int]:
    """Return ``(errors, files_checked)``; errors are ``file:line: rule: detail``."""
    errors: list[str] = []
    files = [path for path in tracked_files(root) if is_text_file(path)]
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(lines, start=1):
            for rule, detail in line_violations(line):
                errors.append(f"{rel}:{lineno}: {rule}: {detail}")
    return errors, len(files)


def main() -> int:
    errors, files = scan(REPO_ROOT)
    if errors:
        print("Privacy hygiene check failed:", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        return 1
    print(f"OK: {files} files checked for privacy hygiene")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
