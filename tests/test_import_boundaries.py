"""AST import-boundary checks for core Blackboard CLI modules."""

from __future__ import annotations

import ast
import re
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_CLI_ENTRYPOINT = Path("scripts/blackboard_cli.py")
CORE_PACKAGE_DIR = Path("scripts/blackboard")
EXCLUDED_SUBDIRS = frozenset({"ytdlp-plugins", "__pycache__"})
INTERNAL_TOP_LEVEL_MODULES = frozenset({"blackboard"})

# Explicitly declared third-party top-level modules permitted as direct imports
# in core CLI files (scripts/blackboard_cli.py and scripts/blackboard/,
# excluding scripts/blackboard/ytdlp-plugins/).
# Note: yt-dlp is declared in PEP 723 for subprocess execution (`python -m yt_dlp`)
# and `ytdlp-plugins/`, so direct `yt_dlp` imports in core CLI modules stay disallowed.
# If you declare a new runtime dependency here, also update `scripts/blackboard_cli.py`
# (PEP 723 metadata), `requirements-dev.txt`, and `README.md`.
DECLARED_RUNTIME_IMPORTS = frozenset({"filelock", "httpx"})


@dataclass(frozen=True)
class ImportViolation:
    path: Path
    lineno: int
    module: str
    import_name: str

    def format(self, *, root: Path | None = None) -> str:
        display_path = self.path
        if root is not None:
            try:
                display_path = self.path.relative_to(root)
            except ValueError:
                pass
        return (
            f"{display_path.as_posix()}:{self.lineno}: "
            f"undeclared import '{self.module}' ({self.import_name})"
        )


def iter_core_cli_files(root: Path = REPO_ROOT) -> list[Path]:
    """Return core CLI Python files under ``root``, excluding ``ytdlp-plugins/``."""
    files: list[Path] = []
    entrypoint = root / CORE_CLI_ENTRYPOINT
    if entrypoint.is_file():
        files.append(entrypoint)

    package_dir = root / CORE_PACKAGE_DIR
    if package_dir.is_dir():
        for path in sorted(package_dir.rglob("*.py")):
            rel_parts = path.relative_to(package_dir).parts
            if any(part in EXCLUDED_SUBDIRS for part in rel_parts):
                continue
            if path.is_file():
                files.append(path)
    return sorted(files)


def find_undeclared_imports_in_source(
    source: str,
    path: Path,
    *,
    allowed_runtime_imports: Collection[str] = DECLARED_RUNTIME_IMPORTS,
    internal_modules: Collection[str] = INTERNAL_TOP_LEVEL_MODULES,
) -> list[ImportViolation]:
    """Parse ``source`` with ``ast.parse`` and report any undeclared imports."""
    tree = ast.parse(source, filename=str(path))
    allowed = set(sys.stdlib_module_names) | set(internal_modules) | set(allowed_runtime_imports)
    violations: list[ImportViolation] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".", 1)[0]
                if top_level not in allowed:
                    violations.append(
                        ImportViolation(
                            path=path,
                            lineno=node.lineno,
                            module=top_level,
                            import_name=alias.name,
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or not node.module:
                continue
            top_level = node.module.split(".", 1)[0]
            if top_level not in allowed:
                violations.append(
                    ImportViolation(
                        path=path,
                        lineno=node.lineno,
                        module=top_level,
                        import_name=node.module,
                    )
                )

    return sorted(violations, key=lambda item: (item.lineno, item.module, item.import_name))


def scan_core_cli_imports(
    root: Path = REPO_ROOT,
    *,
    allowed_runtime_imports: Collection[str] = DECLARED_RUNTIME_IMPORTS,
) -> list[ImportViolation]:
    """Scan all core CLI Python files under ``root`` for undeclared imports."""
    violations: list[ImportViolation] = []
    for path in iter_core_cli_files(root):
        source = path.read_text(encoding="utf-8")
        violations.extend(
            find_undeclared_imports_in_source(
                source,
                path,
                allowed_runtime_imports=allowed_runtime_imports,
            )
        )
    return violations


def format_violations(violations: Sequence[ImportViolation], *, root: Path | None = None) -> str:
    """Format import-boundary violations with guidance for declaring runtime dependencies."""
    lines = [violation.format(root=root) for violation in violations]
    lines.append(
        "Core CLI modules may only import Python stdlib modules, internal 'blackboard' "
        "modules, or explicitly declared runtime dependencies. If a third-party dependency "
        "is genuinely warranted, declare it in scripts/blackboard_cli.py (PEP 723 metadata), "
        "requirements-dev.txt, README.md, and DECLARED_RUNTIME_IMPORTS in "
        "tests/test_import_boundaries.py."
    )
    return "\n".join(lines)


def _read_pep723_dependency_names(launcher_path: Path) -> set[str]:
    """Extract normalized dependency distribution names from the PEP 723 metadata block."""
    lines = launcher_path.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "# /// script")
    end = next(index for index in range(start + 1, len(lines)) if lines[index].strip() == "# ///")
    metadata = tomllib.loads("\n".join(line[1:].lstrip() for line in lines[start + 1 : end]))
    names: set[str] = set()
    for dep in metadata.get("dependencies", []):
        dist_name = re.split(r"[<>=!~\[\s]", dep, maxsplit=1)[0]
        names.add(dist_name.lower().replace("-", "_"))
    return names


class RepositoryImportBoundaryTests(unittest.TestCase):
    def test_core_cli_files_only_use_stdlib_internal_or_declared_imports(self) -> None:
        scanned_files = iter_core_cli_files(REPO_ROOT)
        rel_paths = {path.relative_to(REPO_ROOT).as_posix() for path in scanned_files}

        self.assertIn("scripts/blackboard_cli.py", rel_paths)
        self.assertIn("scripts/blackboard/cli.py", rel_paths)
        self.assertIn("scripts/blackboard/bbml.py", rel_paths)
        self.assertFalse(
            any("ytdlp-plugins" in path.parts for path in scanned_files),
            "ytdlp-plugins/ should be excluded from the core CLI import scan",
        )

        violations = scan_core_cli_imports(REPO_ROOT)
        self.assertEqual(violations, [], format_violations(violations, root=REPO_ROOT))

    def test_declared_runtime_imports_are_backed_by_pep723_metadata(self) -> None:
        pep723_names = _read_pep723_dependency_names(REPO_ROOT / CORE_CLI_ENTRYPOINT)
        for module_name in DECLARED_RUNTIME_IMPORTS:
            with self.subTest(module=module_name):
                self.assertIn(
                    module_name.lower(),
                    pep723_names,
                    f"DECLARED_RUNTIME_IMPORTS entry '{module_name}' must also be declared "
                    f"in {CORE_CLI_ENTRYPOINT} PEP 723 metadata.",
                )


class ImportBoundaryCheckerUnitTests(unittest.TestCase):
    def test_allows_stdlib_relative_internal_and_declared_imports(self) -> None:
        snippet = """
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import archive_io
from ..url_policy import is_valid_http_url
import blackboard.cli
from blackboard.sync_models import Page

import httpx
from allowed_third_party.client import Session
"""
        violations = find_undeclared_imports_in_source(
            snippet,
            Path("scripts/blackboard/example.py"),
            allowed_runtime_imports={"httpx", "allowed_third_party"},
        )
        self.assertEqual(violations, [])

    def test_rejects_undeclared_top_level_imports(self) -> None:
        snippet = """import json
import pytest
from yt_dlp import YoutubeDL
import requests.adapters
"""
        path = Path("scripts/blackboard/bad_imports.py")
        violations = find_undeclared_imports_in_source(
            snippet,
            path,
            allowed_runtime_imports=frozenset(),
        )
        self.assertEqual(
            violations,
            [
                ImportViolation(path=path, lineno=2, module="pytest", import_name="pytest"),
                ImportViolation(path=path, lineno=3, module="yt_dlp", import_name="yt_dlp"),
                ImportViolation(
                    path=path,
                    lineno=4,
                    module="requests",
                    import_name="requests.adapters",
                ),
            ],
        )
        message = format_violations(violations)
        self.assertIn("scripts/blackboard/bad_imports.py:2: undeclared import 'pytest'", message)
        self.assertIn("scripts/blackboard/bad_imports.py:3: undeclared import 'yt_dlp'", message)
        self.assertIn("scripts/blackboard/bad_imports.py:4: undeclared import 'requests'", message)
        self.assertIn("DECLARED_RUNTIME_IMPORTS", message)

    def test_rejects_lazy_imports_inside_functions_and_try_blocks(self) -> None:
        snippet = """from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pyrefly

def helper() -> None:
    import pytest
    try:
        from yt_dlp.extractor import common
    except ImportError:
        pass
"""
        path = Path("scripts/blackboard/lazy_imports.py")
        violations = find_undeclared_imports_in_source(
            snippet,
            path,
            allowed_runtime_imports=frozenset(),
        )
        self.assertEqual(
            [(v.lineno, v.module, v.import_name) for v in violations],
            [
                (4, "pyrefly", "pyrefly"),
                (7, "pytest", "pytest"),
                (9, "yt_dlp", "yt_dlp.extractor"),
            ],
        )

    def test_ytdlp_plugins_directory_is_excluded_from_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "scripts" / "blackboard_cli.py"
            core = root / "scripts" / "blackboard" / "core.py"
            plugin = (
                root
                / "scripts"
                / "blackboard"
                / "ytdlp-plugins"
                / "ted-schema"
                / "yt_dlp_plugins"
                / "extractor"
                / "ted.py"
            )
            cli.parent.mkdir(parents=True, exist_ok=True)
            core.parent.mkdir(parents=True, exist_ok=True)
            plugin.parent.mkdir(parents=True, exist_ok=True)

            cli.write_text("import sys\nfrom blackboard.core import run\n", encoding="utf-8")
            core.write_text("import json\nimport httpx\n", encoding="utf-8")
            plugin.write_text("from yt_dlp.extractor.common import InfoExtractor\n", encoding="utf-8")

            scanned = iter_core_cli_files(root)
            self.assertEqual(scanned, sorted([cli, core]))
            self.assertEqual(scan_core_cli_imports(root), [])


if __name__ == "__main__":
    unittest.main()
