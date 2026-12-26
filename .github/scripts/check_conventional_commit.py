#!/usr/bin/env python3
"""Validate pull request titles against Conventional Commits 1.0.0."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping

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


def is_valid_conventional_commit(title: str) -> bool:
    """Return True if ``title`` conforms to Conventional Commits 1.0.0."""
    return bool(CONVENTIONAL_COMMIT_RE.match(title))


def format_error(title: str) -> str:
    """Return an actionable error message describing the expected format."""
    allowed = ", ".join(ALLOWED_TYPES)
    return (
        f"Invalid PR title: {title!r}\n"
        "PR titles must follow Conventional Commits 1.0.0:\n"
        "  <type>[optional (<scope>)][optional !]: <description>\n"
        f"Allowed types: {allowed}\n"
        "Examples:\n"
        "  feat: add course archive export\n"
        "  fix(cookie-store): preserve path matching\n"
        "  refactor(cli)!: remove deprecated flag"
    )


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_var: str = DEFAULT_ENV_VAR,
) -> int:
    """Validate the title from ``env[env_var]`` and return an exit status."""
    del argv  # Title is intentionally read from the environment, not CLI args.
    environ = os.environ if env is None else env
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
