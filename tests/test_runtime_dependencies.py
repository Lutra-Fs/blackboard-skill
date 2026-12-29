"""The launcher's PEP 723 metadata is the runtime dependency contract."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = REPO_ROOT / "scripts/blackboard_cli.py"
REQUIREMENTS = REPO_ROOT / "requirements-dev.txt"
RUNTIME_DEPENDENCIES = ("httpx>=0.28,<1", "yt-dlp", "filelock>=3.16,<4")

if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))


def script_metadata(text: str) -> dict:
    """Parse the leading PEP 723 block: TOML lines commented between ``# /// script`` and ``# ///``."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "# /// script")
    end = next(index for index in range(start + 1, len(lines)) if lines[index].strip() == "# ///")
    return tomllib.loads("\n".join(line[1:].lstrip() for line in lines[start + 1:end]))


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
        self.assertEqual(self.metadata["dependencies"], list(RUNTIME_DEPENDENCIES))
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
        cases = (
            ("httpx", "import blackboard.safe_fetch"),
            ("filelock", "import blackboard.course_lock"),
        )
        for module_name, import_target in cases:
            with self.subTest(module=module_name):
                probe = f"import sys; sys.modules[{module_name!r}] = None; {import_target}"
                result = subprocess.run(
                    [sys.executable, "-c", probe],
                    cwd=str(REPO_ROOT / "scripts"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ModuleNotFoundError", result.stderr)
                self.assertIn(module_name, result.stderr)
                self.assertIn("uv run scripts/blackboard_cli.py", result.stderr)


if __name__ == "__main__":
    unittest.main()
