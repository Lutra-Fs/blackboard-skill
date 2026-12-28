"""Conventional Commits validator and its workflow wiring."""
from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = REPO_ROOT / ".github/scripts/check_conventional_commit.py"
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/conventional-commits.yml"


def _load_validator():
    spec = importlib.util.spec_from_file_location("check_conventional_commit", VALIDATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validator = _load_validator()

VALID_TITLES = [
    "feat(auth): add token refresh",
    "docs(SPEC.md): clarify retry behavior",
    "feat(a): single-char scope",
    "feat!: drop legacy option",
    "fix(api)!: change response envelope",
    "revert: revert previous commit",
    'feat: preserve quotes "double" and \'single\' and `backticks` and $(expr)',
]

INVALID_TITLES = [
    "Update README",                       # missing type prefix
    "wip: work in progress",              # unknown type
    "FEAT: uppercase type",               # case-sensitive type
    "feat(): empty scope",                # malformed scope
    "feat(auth: unclosed scope",
    "feat:missing space",                  # spacing after colon
    "feat:  double space",
    "feat: ",                              # empty description
    " feat: leading space",
    "feat!!: double bang",
    "feat: first line\nsecond line",       # multiline
]


class ConventionalCommitValidatorTests(unittest.TestCase):
    def test_valid_titles_are_accepted(self) -> None:
        titles = [*VALID_TITLES, *(f"{commit_type}: describe change" for commit_type in validator.ALLOWED_TYPES)]
        for title in titles:
            with self.subTest(title=title):
                self.assertTrue(validator.is_valid_conventional_commit(title))

    def test_invalid_titles_are_rejected(self) -> None:
        for title in INVALID_TITLES:
            with self.subTest(title=title):
                self.assertFalse(validator.is_valid_conventional_commit(title))

    def test_main_succeeds_for_valid_env_title(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = validator.main(env={"PR_TITLE": "ci: enforce Conventional Commits on PR titles"})
        self.assertEqual(rc, 0)
        self.assertIn("OK:", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_main_fails_with_format_hint_for_invalid_title(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = validator.main(env={"PR_TITLE": "Add new feature"})
        self.assertEqual(rc, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Invalid PR title", stderr.getvalue())
        self.assertIn("<type>[optional (<scope>)][optional !]: <description>", stderr.getvalue())
        self.assertIn("Allowed types:", stderr.getvalue())

    def test_main_fails_when_env_var_missing_or_empty(self) -> None:
        for env in ({}, {"PR_TITLE": ""}):
            with self.subTest(env=env), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(validator.main(env=env), 1)
            self.assertIn("PR_TITLE", stderr.getvalue())

    def test_workflow_passes_title_via_env_and_triggers_on_edits(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("PR_TITLE: ${{ github.event.pull_request.title }}", content)
        for event_type in ("opened", "edited", "synchronize", "reopened"):
            self.assertIn(event_type, content)
        for line in content.splitlines():
            if line.strip().startswith("run:"):
                self.assertNotIn("github.event", line)


if __name__ == "__main__":
    unittest.main()
