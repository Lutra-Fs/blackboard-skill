from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = REPO_ROOT / ".github" / "scripts" / "check_conventional_commit.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "conventional-commits.yml"


def _load_validator():
    spec = importlib.util.spec_from_file_location("check_conventional_commit", VALIDATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validator = _load_validator()


class ConventionalCommitValidatorTests(unittest.TestCase):
    def test_valid_standard_types(self) -> None:
        for commit_type in validator.ALLOWED_TYPES:
            title = f"{commit_type}: describe change"
            with self.subTest(title=title):
                self.assertTrue(validator.is_valid_conventional_commit(title))

    def test_valid_scopes_and_breaking_markers(self) -> None:
        valid_titles = [
            "feat(auth): add token refresh",
            "fix(cookie-store): handle empty path",
            "refactor(scripts/blackboard): simplify fetcher",
            "docs(SPEC.md): clarify retry behavior",
            "feat(a): single-char scope",
            "feat!: drop legacy option",
            "fix(api)!: change response envelope",
            "revert: revert previous commit",
            'feat: preserve quotes "double" and \'single\' and `backticks` and $(expr)',
        ]
        for title in valid_titles:
            with self.subTest(title=title):
                self.assertTrue(validator.is_valid_conventional_commit(title))

    def test_existing_conforming_commits_from_main(self) -> None:
        conforming_commits = [
            "test: validate markdown links and CLI examples (#18)",
            "docs: prune duplicated runtime prose and redundant glossary rows from SPEC.md (#16)",
            "chore: add GPL-3.0 license field to SKILL.md frontmatter",
            "chore: add Claude Plugin and Magpie marketplace manifests",
            "docs: remove restated CLI help tables from SPEC.md (#15)",
            "fix: enforce origin policy and REST path validation in RestCrawler (#7)",
            "perf: avoid iCloud dataless downloads, cut CLI memory/CPU, add Keep-Alive and concurrent probes",
        ]
        for title in conforming_commits:
            with self.subTest(title=title):
                self.assertTrue(validator.is_valid_conventional_commit(title))

    def test_invalid_titles_are_rejected(self) -> None:
        invalid_titles = [
            # Missing prefix (including historical non-conforming PRs on main)
            "Enforce exact origin matching in request_get (#10)",
            "Add default Accept-Encoding: gzip header to HttpFetcher.post_form_json (#17)",
            "Reuse one closed HttpFetcher for external document downloads (#24)",
            "Update README",
            # Unknown or uppercase types
            "wip: work in progress",
            "feature: add something",
            "bugfix: repair parser",
            "FEAT: uppercase type",
            "Fix: capitalized type",
            "Docs: mixed case type",
            # Empty or malformed scopes
            "feat(): empty scope",
            "feat( ): whitespace scope",
            "feat( auth ): padded scope",
            "feat((auth)): nested parens",
            "feat(auth: unclosed scope",
            # Missing or extra spaces around colon
            "feat:missing space",
            "fix(auth):missing space",
            "feat!:missing space",
            "feat:  double space",
            "feat : space before colon",
            # Empty or whitespace-only descriptions
            "",
            "   ",
            "feat:",
            "feat: ",
            "feat:   ",
            "fix(scope): ",
            # Leading whitespace, duplicate breaking marker, or multiline
            " feat: leading space",
            "feat!!: double bang",
            "feat: first line\nsecond line",
            "feat: trailing newline\n",
        ]
        for title in invalid_titles:
            with self.subTest(title=title):
                self.assertFalse(validator.is_valid_conventional_commit(title))


class ConventionalCommitCliTests(unittest.TestCase):
    def test_main_succeeds_for_valid_env_title(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = validator.main(env={"PR_TITLE": "ci: enforce Conventional Commits on PR titles"})
        self.assertEqual(rc, 0)
        self.assertIn("OK:", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_main_fails_with_format_hint_for_invalid_title(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = validator.main(env={"PR_TITLE": "Add new feature"})
        self.assertEqual(rc, 1)
        self.assertEqual(stdout.getvalue(), "")
        err = stderr.getvalue()
        self.assertIn("Invalid PR title", err)
        self.assertIn("<type>[optional (<scope>)][optional !]: <description>", err)
        self.assertIn("Allowed types:", err)

    def test_main_fails_when_env_var_missing_or_empty(self) -> None:
        for env in ({}, {"PR_TITLE": ""}):
            with self.subTest(env=env):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    rc = validator.main(env=env)
                self.assertEqual(rc, 1)
                self.assertIn("PR_TITLE", stderr.getvalue())

    def test_subprocess_handles_shell_metacharacters_safely(self) -> None:
        title = 'feat(ci): handle $(echo injected) `uname` "quotes" and \'ticks\''
        proc = subprocess.run(
            [sys.executable, str(VALIDATOR_PATH)],
            env={"PR_TITLE": title},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(title, proc.stdout)

    def test_subprocess_returns_nonzero_on_invalid_title(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(VALIDATOR_PATH)],
            env={"PR_TITLE": "Not a conventional commit"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Conventional Commits 1.0.0", proc.stderr)

    def test_workflow_passes_title_via_env_and_triggers_on_edits(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("PR_TITLE: ${{ github.event.pull_request.title }}", content)
        for event_type in ("opened", "edited", "synchronize", "reopened"):
            self.assertIn(event_type, content)
        # Ensure the run command invokes the script without interpolating github.event directly.
        for line in content.splitlines():
            if line.strip().startswith("run:"):
                self.assertNotIn("github.event", line)


if __name__ == "__main__":
    unittest.main()
