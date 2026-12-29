#!/usr/bin/env python3
"""Keep the CLI's imports inside its declared runtime boundary.

``scripts/blackboard_cli.py`` declares its runtime dependencies in a PEP 723
``# dependencies = [...]`` block, and ``uv run`` installs exactly those. Every
import under ``scripts/`` therefore has to be one of:

* the Python standard library (``sys.stdlib_module_names``),
* the internal ``blackboard`` package or a relative import, or
* a distribution named in that ``dependencies`` block.

``yt_dlp`` is rejected even though ``yt-dlp`` is declared: captions run
``yt-dlp`` behind the subprocess boundary (``youtube_transcripts.py``), and the
plugins under ``scripts/blackboard/ytdlp-plugins/`` load inside that
subprocess, so they are outside this scan.

Exit status is 0 when every import is allowed and 1 with ``file:line`` errors
otherwise.
"""
from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = Path("scripts/blackboard_cli.py")
PACKAGE_DIR = Path("scripts/blackboard")
EXCLUDED_PARTS = frozenset({"ytdlp-plugins"})
INTERNAL_ROOT = "blackboard"
FORBIDDEN_MODULES = frozenset({"yt_dlp"})

SCRIPT_BLOCK_RE = re.compile(r"^# /// [\w-]+\n(?P<body>.*?)^# ///[ \t]*$", re.MULTILINE | re.DOTALL)
DEPENDENCIES_RE = re.compile(r"^#\s*dependencies\s*=\s*\[(?P<items>.*?)\]", re.MULTILINE | re.DOTALL)
QUOTED_RE = re.compile(r"""["']([^"']*)["']""")
NAME_PREFIX_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def normalize(name: str) -> str:
    """PEP 503 normalisation so ``yt-dlp``/``yt_dlp`` and ``FileLock``/``filelock`` compare equal."""
    return re.sub(r"[-_.]+", "-", name).lower()


def declared_dependencies(cli_source: str) -> set[str]:
    """Normalised distribution names from the PEP 723 ``dependencies`` array in ``cli_source``."""
    block = SCRIPT_BLOCK_RE.search(cli_source)
    if block is None:
        return set()
    match = DEPENDENCIES_RE.search(block.group("body"))
    if match is None:
        return set()
    names = set()
    for item in QUOTED_RE.findall(match.group("items")):
        prefix = NAME_PREFIX_RE.match(item)
        if prefix is not None:
            names.add(normalize(prefix.group(0)))
    return names


def module_imports(path: Path) -> Iterator[tuple[int, str]]:
    """Yield ``(line, top_level_module)`` for every import statement in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module.split(".")[0]


def scanned_files(root: Path) -> list[Path]:
    """The CLI entry point plus every package module below ``scripts/blackboard/``.

    ``ytdlp-plugins/`` is excluded: those files run inside the ``yt-dlp`` subprocess
    and must import ``yt_dlp``.
    """
    cli = root / CLI_PATH
    files = [cli] if cli.is_file() else []
    files.extend(
        path
        for path in sorted((root / PACKAGE_DIR).rglob("*.py"))
        if not EXCLUDED_PARTS.intersection(path.parts)
    )
    return files


def scan(root: Path) -> list[str]:
    """Return ``file:line: message`` for every import outside the declared boundary."""
    errors: list[str] = []
    cli_path = root / CLI_PATH
    if cli_path.is_file():
        declared = declared_dependencies(cli_path.read_text(encoding="utf-8"))
    else:
        errors.append(f"{CLI_PATH.as_posix()}: missing CLI entry point with the PEP 723 dependency block")
        declared = set()
    for path in scanned_files(root):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        for lineno, module in module_imports(path):
            if module in FORBIDDEN_MODULES:
                errors.append(f"{rel}:{lineno}: '{module}' must stay behind the yt-dlp subprocess boundary")
            elif module == INTERNAL_ROOT or module in sys.stdlib_module_names:
                continue
            elif normalize(module) not in declared:
                errors.append(
                    f"{rel}:{lineno}: '{module}' is not stdlib, internal, or declared in {CLI_PATH.as_posix()}"
                )
    return errors


def main() -> int:
    errors = scan(REPO_ROOT)
    if errors:
        print("Import boundary check failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    files = len(scanned_files(REPO_ROOT))
    print(f"OK: {files} files under scripts/ import only stdlib, blackboard, or the declared dependencies")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
