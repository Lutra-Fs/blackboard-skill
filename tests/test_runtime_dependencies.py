"""The launcher's PEP 723 metadata is the runtime dependency contract."""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Sequence
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = REPO_ROOT / "scripts/blackboard_cli.py"
REQUIREMENTS = REPO_ROOT / "requirements-dev.txt"
BLOCKED_THIRD_PARTY_MODULES = ("httpx", "httpcore", "filelock", "yt_dlp")
DECLARED_RUNTIME_IMPORTS = frozenset({"filelock", "httpx"})

if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from blackboard import course_service as svc
from blackboard.resource_store import Store
from blackboard.sync_models import Attachment, Page
from site_fixture import EXAMPLE_SITE

SAMPLE_URL = EXAMPLE_SITE.origin + "/bbcswebdav/xid-123_1"
SAMPLE_PDF = b"%PDF-1.4\nexample\n%%EOF\n"


def core_cli_files() -> list[Path]:
    """Core CLI modules (``scripts/blackboard_cli.py`` plus ``scripts/blackboard/``), excluding plugins."""
    files = [REPO_ROOT / "scripts/blackboard_cli.py"]
    files.extend(
        path
        for path in sorted((REPO_ROOT / "scripts/blackboard").rglob("*.py"))
        if "ytdlp-plugins" not in path.parts
    )
    return sorted(files)


def undeclared_core_cli_imports() -> list[str]:
    """Report imports that are neither stdlib, internal ``blackboard``, nor declared runtime dependencies."""
    allowed = set(sys.stdlib_module_names) | {"blackboard"} | DECLARED_RUNTIME_IMPORTS
    violations: list[str] = []
    for path in core_cli_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [(alias.name, alias.name) for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [(node.module, node.module)]
            else:
                continue
            violations.extend(
                f"{rel}:{node.lineno}: undeclared import '{module}' ({import_name})"
                for module, import_name in names
                if module.split(".", 1)[0] not in allowed
            )
    return violations


def script_metadata(text: str) -> dict:
    """Parse the leading PEP 723 block: TOML lines commented between ``# /// script`` and ``# ///``."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "# /// script")
    end = next(index for index in range(start + 1, len(lines)) if lines[index].strip() == "# ///")
    return tomllib.loads("\n".join(line[1:].lstrip() for line in lines[start + 1:end]))


def _run_with_blocked_modules(
    code: str,
    *,
    blocked: Sequence[str] = BLOCKED_THIRD_PARTY_MODULES,
    args: Sequence[str] = (),
    cwd: Path = REPO_ROOT,
) -> subprocess.CompletedProcess[str]:
    """Run ``code`` in a fresh Python subprocess with third-party modules blocked."""
    preamble = (
        "import sys; "
        f"sys.path.insert(0, {str(REPO_ROOT / 'scripts')!r}); "
        f"[sys.modules.__setitem__(name, None) for name in {tuple(blocked)!r}]; "
    )
    return subprocess.run(
        [sys.executable, "-c", preamble + code, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _run_cli_blocked(
    argv: Sequence[str],
    *,
    blocked: Sequence[str] = BLOCKED_THIRD_PARTY_MODULES,
) -> subprocess.CompletedProcess[str]:
    """Execute ``scripts/blackboard_cli.py`` in a fresh subprocess with blocked modules."""
    runner = (
        "import runpy, sys; "
        f"sys.argv = [{str(LAUNCHER)!r}, *sys.argv[1:]]; "
        f"runpy.run_path({str(LAUNCHER)!r}, run_name='__main__')"
    )
    return _run_with_blocked_modules(runner, blocked=blocked, args=argv)


def _populate_archive(base_dir: Path) -> tuple[Path, str, Path, Path]:
    """Create a minimal populated archive with one snapshot, one published file, and a change plan."""
    root = base_dir / "course"
    root.mkdir(parents=True, exist_ok=True)
    page = Page(
        "_1_1",
        "Week 1",
        None,
        None,
        0,
        ["Week 1"],
        EXAMPLE_SITE.origin + "/ultra/courses/_1_1/outline",
        "Body",
        [Attachment("reading.pdf", SAMPLE_URL, original_filename="reading.pdf")],
        [],
        [],
        [],
    )
    capture_result = svc.capture(
        root,
        "_1_1",
        None,
        pages=[page],
        source_status={"rest": {"errors": []}},
        site_config=EXAMPLE_SITE,
    )
    snapshot = str(capture_result["snapshot"])
    with Store(root, create=True) as db:
        key = db.asset("attachments", SAMPLE_URL)
        attempt = db.start(key, snapshot)
        staged = root / "stage-reading.pdf"
        staged.write_bytes(SAMPLE_PDF)
        db.prepare(attempt, [(staged, Path("reading.pdf"))])
        db.publish(attempt)
    registered_file = (root / "reading.pdf").resolve()
    plan_path = base_dir / "plan.json"
    plan_path.write_text(
        json.dumps({"version": 1, "base_snapshot": snapshot}),
        encoding="utf-8",
    )
    return root, snapshot, registered_file, plan_path


class Pep723MetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.metadata = script_metadata(LAUNCHER.read_text(encoding="utf-8"))

    def test_requires_python_matches_the_launcher_version_guard(self) -> None:
        self.assertEqual(self.metadata["requires-python"], ">=3.11")
        self.assertIn("sys.version_info < (3, 11)", LAUNCHER.read_text(encoding="utf-8"))

    def test_runtime_dependencies_are_mirrored_verbatim_in_requirements_dev(self) -> None:
        requirements = {
            line.strip()
            for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }
        self.assertEqual(self.metadata["dependencies"], ["httpx>=0.28,<1", "yt-dlp", "filelock>=3.16,<4"])
        for dependency in self.metadata["dependencies"]:
            self.assertIn(dependency, requirements)

    def test_declared_modules_are_importable_in_this_interpreter(self) -> None:
        names = [re.split(r"[<>=!~\[]", dependency, maxsplit=1)[0] for dependency in self.metadata["dependencies"]]
        for distribution, module in (("httpx", "httpx"), ("yt-dlp", "yt_dlp"), ("filelock", "filelock")):
            with self.subTest(distribution=distribution):
                self.assertIn(distribution, names)
                self.assertIsNotNone(importlib.util.find_spec(module))

    def test_missing_dependency_names_the_uv_run_launcher(self) -> None:
        """A dependency-less interpreter fails with the fix, not a bare ModuleNotFoundError."""
        probe = (
            "import sys; sys.modules['httpx'] = None; "
            "import blackboard.safe_fetch"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(REPO_ROOT / "scripts"),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ModuleNotFoundError", result.stderr)
        self.assertIn("uv run scripts/blackboard_cli.py", result.stderr)


class OfflineStdlibAndMissingDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root, self.snapshot, self.registered_file, self.plan_path = _populate_archive(Path(self.temp.name))

    def test_offline_cli_help_runs_with_third_party_modules_blocked(self) -> None:
        result = _run_cli_blocked(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())
        self.assertIn("status", result.stdout)
        self.assertIn("validate", result.stdout)

    def test_offline_status_runs_with_third_party_modules_blocked(self) -> None:
        default_result = _run_cli_blocked(["status", "--root", str(self.root)])
        self.assertEqual(default_result.returncode, 0, default_result.stderr)
        envelope = json.loads(default_result.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["command"], "status")
        self.assertEqual(envelope["data"]["snapshot"], self.snapshot)

        data_result = _run_cli_blocked(["status", "--root", str(self.root), "--format", "data"])
        self.assertEqual(data_result.returncode, 0, data_result.stderr)
        data = json.loads(data_result.stdout)
        self.assertEqual(data["snapshot"], self.snapshot)
        self.assertNotIn("schema_version", data)

    def test_offline_files_runs_with_third_party_modules_blocked(self) -> None:
        default_result = _run_cli_blocked(["files", "--root", str(self.root)])
        self.assertEqual(default_result.returncode, 0, default_result.stderr)
        envelope = json.loads(default_result.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["command"], "files")
        self.assertEqual(envelope["data"]["total"], 1)
        self.assertEqual(len(envelope["data"]["files"]), 1)

        data_result = _run_cli_blocked(["files", "--root", str(self.root), "--format", "data"])
        self.assertEqual(data_result.returncode, 0, data_result.stderr)
        data = json.loads(data_result.stdout)
        self.assertEqual(data["total"], 1)
        self.assertEqual(len(data["files"]), 1)

        paths_result = _run_cli_blocked(["files", "--root", str(self.root), "--format", "paths"])
        self.assertEqual(paths_result.returncode, 0, paths_result.stderr)
        lines = [line for line in paths_result.stdout.splitlines() if line.strip()]
        self.assertEqual([Path(line).resolve() for line in lines], [self.registered_file])
        self.assertTrue(Path(lines[0]).is_file())

    def test_offline_validate_runs_with_third_party_modules_blocked(self) -> None:
        for extra_args in ([], ["--deep"]):
            with self.subTest(extra_args=extra_args):
                result = _run_cli_blocked(["validate", "--root", str(self.root), *extra_args])
                self.assertEqual(result.returncode, 0, result.stderr)
                envelope = json.loads(result.stdout)
                self.assertTrue(envelope["ok"])
                self.assertEqual(envelope["command"], "validate")
                self.assertTrue(envelope["data"]["ok"])

    def test_offline_change_diff_runs_with_third_party_modules_blocked(self) -> None:
        default_result = _run_cli_blocked(["change", "diff", "--root", str(self.root)])
        self.assertEqual(default_result.returncode, 0, default_result.stderr)
        envelope = json.loads(default_result.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["command"], "change diff")
        self.assertEqual(envelope["data"]["base_snapshot"], self.snapshot)

        data_result = _run_cli_blocked(["change", "diff", "--root", str(self.root), "--format", "data"])
        self.assertEqual(data_result.returncode, 0, data_result.stderr)
        data = json.loads(data_result.stdout)
        self.assertEqual(data["base_snapshot"], self.snapshot)
        self.assertNotIn("schema_version", data)

    def test_missing_filelock_on_course_lock_import_names_uv_run_launcher(self) -> None:
        result = _run_with_blocked_modules(
            "import blackboard.course_lock",
            blocked=("filelock",),
            cwd=REPO_ROOT / "scripts",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ModuleNotFoundError", result.stderr)
        self.assertIn("filelock", result.stderr)
        self.assertIn("uv run scripts/blackboard_cli.py", result.stderr)

    def test_write_and_lock_cli_commands_report_missing_filelock(self) -> None:
        cases = (
            ("change apply", ["change", "apply", str(self.plan_path), "--root", str(self.root)]),
            ("fetch", ["fetch", "--root", str(self.root)]),
        )
        for label, argv in cases:
            with self.subTest(command=label):
                result = _run_cli_blocked(argv, blocked=("filelock",))
                self.assertEqual(result.returncode, 1, result.stderr)
                envelope = json.loads(result.stdout)
                self.assertFalse(envelope["ok"])
                self.assertTrue(envelope["errors"])
                error = envelope["errors"][0]
                self.assertEqual(error["code"], "ModuleNotFoundError")
                self.assertIn("filelock", error["message"])
                self.assertIn("uv run scripts/blackboard_cli.py", error["message"])

    def test_capture_dry_run_reports_missing_httpx(self) -> None:
        result = _run_cli_blocked(
            ["capture", "_1_1", "--root", str(self.root), "--dry-run"],
            blocked=("httpx",),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertTrue(envelope["errors"])
        error = envelope["errors"][0]
        self.assertEqual(error["code"], "ModuleNotFoundError")
        self.assertIn("httpx", error["message"])
        self.assertIn("uv run scripts/blackboard_cli.py", error["message"])

    def test_blocker_harness_rejects_eager_blocked_imports(self) -> None:
        """Self-check: an eager import of any blocked module must fail so the guard cannot pass vacuously."""
        for module_name in BLOCKED_THIRD_PARTY_MODULES:
            with self.subTest(module=module_name):
                result = _run_with_blocked_modules(f"import {module_name}")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ModuleNotFoundError", result.stderr)
                self.assertIn(module_name, result.stderr)


class CoreCliImportBoundaryTests(unittest.TestCase):
    def test_core_cli_files_only_use_stdlib_internal_or_declared_imports(self) -> None:
        scanned = core_cli_files()
        rel_paths = {path.relative_to(REPO_ROOT).as_posix() for path in scanned}
        self.assertIn("scripts/blackboard_cli.py", rel_paths)
        self.assertIn("scripts/blackboard/cli.py", rel_paths)
        self.assertIn("scripts/blackboard/bbml.py", rel_paths)
        self.assertFalse(
            any("ytdlp-plugins" in path.parts for path in scanned),
            "ytdlp-plugins/ should be excluded from the core CLI import scan",
        )
        self.assertEqual(undeclared_core_cli_imports(), [])

    def test_declared_runtime_imports_are_backed_by_pep723_metadata(self) -> None:
        metadata = script_metadata(LAUNCHER.read_text(encoding="utf-8"))
        pep723_names = {
            re.split(r"[<>=!~\[\s]", dependency, maxsplit=1)[0].lower().replace("-", "_")
            for dependency in metadata.get("dependencies", [])
        }
        for module_name in DECLARED_RUNTIME_IMPORTS:
            with self.subTest(module=module_name):
                self.assertIn(module_name.lower(), pep723_names)


if __name__ == "__main__":
    unittest.main()
