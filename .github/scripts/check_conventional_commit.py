#!/usr/bin/env python3
"""Validate a PR title or a commit message against Conventional Commits 1.0.0.

Two entry points share one rule set: the PR-title workflow sets ``PR_TITLE``
(``.github/workflows/conventional-commits.yml``), while a git ``commit-msg``
hook passes the message file as the first positional argument (or, for runners
that pass nothing, leaves it at ``$GIT_DIR/COMMIT_EDITMSG``). Merge, revert,
fixup, squash and amend commits are accepted as git generates them.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

ALLOWED_TYPES: tuple[str, ...] = (
    "feat",
    "fix",
    "docs",
    "style",
    "refactor",
    "perf",
    "test",
    "build",
    "ci",
    "chore",
    "revert",
)

CONVENTIONAL_COMMIT_RE = re.compile(
    r"\A(?P<type>"
    + "|".join(ALLOWED_TYPES)
    + r")"
    r"(?:\((?P<scope>[^\s()](?:[^()\r\n]*[^\s()])?)\))?"
    r"(?P<breaking>!)?"
    r": (?P<description>\S[^\r\n]*)\Z"
)

DEFAULT_ENV_VAR = "PR_TITLE"
# Subjects git writes itself for merges, reverts and autosquash; they are not
# authored by the contributor, so the hook must not reject them. The match is
# case-sensitive and follows git's exact wording so a human subject such as
# ``Merge my branch`` or ``revert foo`` is still validated like any other.
GIT_GENERATED_SUBJECT_RE = re.compile(
    r"\A(?:"
    r"Merge (?:remote-tracking )?branch(?:es)?\b"
    r"|Merge (?:pull request|tag|commit|made by)\b"
    r'|Revert "'
    r"|(?:fixup|squash|amend)! "
    r")"
)
# ``git commit -v`` appends the diff below this scissor line; nothing after it
# is part of the message, even when the subject itself is still empty.
SCISSOR_LINE_RE = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")
# Hook runners (pre-commit and prek) export one of these while a hook runs; CI
# does not, so the commit-message fallback below can never shadow ``PR_TITLE``.
HOOK_RUNNER_ENV_VARS = ("PRE_COMMIT", "PREK")


def is_valid_conventional_commit(title: str) -> bool:
    """Return True if ``title`` conforms to Conventional Commits 1.0.0."""
    return bool(CONVENTIONAL_COMMIT_RE.match(title))


def format_error(subject: str, *, label: str = "PR title") -> str:
    """Return an actionable error message describing the expected format."""
    allowed = ", ".join(ALLOWED_TYPES)
    return (
        f"Invalid {label}: {subject!r}\n"
        f"{label}s must follow Conventional Commits 1.0.0:\n"
        "  <type>[optional (<scope>)][optional !]: <description>\n"
        f"Allowed types: {allowed}\n"
        "Examples:\n"
        "  feat: add course archive export\n"
        "  fix(cookie-store): preserve path matching\n"
        "  refactor(cli)!: remove deprecated flag"
    )


def read_commit_subject(path: Path) -> str:
    """Return the first non-comment, non-blank line of a git commit-message file.

    Stops at git's scissor line, so the diff ``git commit -v`` appends is never
    mistaken for a subject.
    """
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if SCISSOR_LINE_RE.match(line):
            break
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def _validate_commit_message_file(path: Path) -> int:
    try:
        subject = read_commit_subject(path)
    except OSError as exc:
        print(f"Error: cannot read commit message file {path}: {exc}", file=sys.stderr)
        return 1
    if not subject:
        print(f"Error: commit message file {path} has no subject line.", file=sys.stderr)
        return 1
    if GIT_GENERATED_SUBJECT_RE.match(subject):
        print(f"OK: git-generated commit subject, skipped: {subject}")
        return 0
    if not is_valid_conventional_commit(subject):
        print(format_error(subject, label="commit message"), file=sys.stderr)
        return 1
    print(f"OK: commit message follows Conventional Commits: {subject}")
    return 0


def _git_path(name: str, environ: Mapping[str, str]) -> Path:
    """Resolve ``name`` inside the git directory that owns the current work tree.

    ``git rev-parse --git-path`` follows ``$GIT_DIR`` and linked work trees, where
    ``.git`` is a file rather than a directory. When git cannot answer, fall back
    to ``$GIT_DIR`` (exported to hooks) or the plain ``.git`` directory.
    """
    git_env = {key: value for key, value in environ.items() if key.startswith("GIT_") and value}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", name],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **git_env},
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    return Path(environ.get("GIT_DIR") or ".git") / name


def _hook_commit_message_file(environ: Mapping[str, str]) -> Path | None:
    """The message git is about to commit, when a hook runner invoked us without a path."""
    if not any(environ.get(name) for name in HOOK_RUNNER_ENV_VARS):
        return None
    editmsg = _git_path("COMMIT_EDITMSG", environ)
    return editmsg if editmsg.is_file() else None


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_var: str = DEFAULT_ENV_VAR,
) -> int:
    """Validate a commit-message file (``argv[0]``) or ``env[env_var]``; return an exit status."""
    args = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env
    if args:
        return _validate_commit_message_file(Path(args[0]))
    editmsg = _hook_commit_message_file(environ)
    if editmsg is not None:
        return _validate_commit_message_file(editmsg)
    title = environ.get(env_var, "")

    if not title:
        print(
            f"Error: environment variable {env_var} is missing or empty.\n"
            + format_error(title),
            file=sys.stderr,
        )
        return 1

    if not is_valid_conventional_commit(title):
        print(format_error(title), file=sys.stderr)
        return 1

    print(f"OK: PR title follows Conventional Commits: {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
