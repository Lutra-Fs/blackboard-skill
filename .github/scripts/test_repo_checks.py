#!/usr/bin/env python3
"""Regression tests for the repository guard scripts in ``.github/scripts/``.

Standard-library ``unittest`` only, so CI and the pre-commit hook can run them
without the pytest environment. ``check_docs`` imports the real CLI parser, so
the CLI's runtime dependencies must be importable; the other scripts are
stdlib-only. ``check_privacy`` scans this file too, so its offending fixtures
are assembled at runtime rather than written out literally.

Run the file directly (``python3 .github/scripts/test_repo_checks.py``) or via
``python -m unittest discover -s .github/scripts -p test_repo_checks.py``.
``python -m unittest <path>`` cannot load it because ``.github`` is a
dot-directory, which ``unittest`` would turn into an empty module component.
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

import check_conventional_commit as ccc  # the guard scripts live beside this file
import check_docs
import check_imports
import check_privacy


def quiet_main(module, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run ``module.main`` with stdout and stderr captured; return ``(exit_code, output)``."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = module.main(list(argv), env=env)
    return code, stdout.getvalue() + stderr.getvalue()


def commit_message_exit_code(subject: str) -> int:
    """Exit status of the commit-msg validator for a one-line message file."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "COMMIT_EDITMSG"
        path.write_text(subject + "\n", encoding="utf-8")
        return quiet_main(ccc, str(path))[0]


def git(*args: str) -> str:
    """Run git in the current directory without inherited ``GIT_*`` overrides; return stdout."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    proc = subprocess.run(["git", *args], capture_output=True, text=True, check=True, env=env)
    return proc.stdout


def run_blocks(workflow: str) -> list[str]:
    """The inline value plus the indented body of every ``run:`` key in a workflow file."""
    blocks: list[str] = []
    lines = workflow.splitlines()
    index = 0
    while index < len(lines):
        match = re.match(r"^(?P<indent>\s*)run:\s*(?P<inline>.*)$", lines[index])
        if match is None:
            index += 1
            continue
        indent, body = len(match.group("indent")), [match.group("inline")]
        index += 1
        while index < len(lines):
            line = lines[index]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
            index += 1
        blocks.append("\n".join(body))
    return blocks


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class ConventionalCommitTitleTests(unittest.TestCase):
    def test_valid_pr_titles_pass(self) -> None:
        for title in (
            "feat: add course archive export",
            "fix(cookie-store): preserve path matching",
            "refactor(cli)!: remove deprecated flag",
            "revert: drop the legacy cookie seam",
        ):
            with self.subTest(title=title):
                self.assertEqual(quiet_main(ccc, env={"PR_TITLE": title})[0], 0)

    def test_invalid_pr_titles_are_rejected(self) -> None:
        for title in ("Add course archive export", "feature: no such type", "feat:missing space", "feat: "):
            with self.subTest(title=title):
                code, output = quiet_main(ccc, env={"PR_TITLE": title})
                self.assertEqual(code, 1)
                self.assertIn("Invalid PR title", output)
                self.assertIn("Conventional Commits", output)

    def test_missing_pr_title_is_rejected(self) -> None:
        code, output = quiet_main(ccc, env={})
        self.assertEqual(code, 1)
        self.assertIn("PR_TITLE is missing or empty", output)

    def test_pr_titles_never_get_the_git_generated_exemption(self) -> None:
        self.assertEqual(quiet_main(ccc, env={"PR_TITLE": "Merge branch 'x' into main"})[0], 1)


class CommitMessageFileTests(TempDirTestCase):
    COMMIT_V_DIFF = (
        "# ------------------------ >8 ------------------------\n"
        "# Do not modify or remove the line above.\n"
        "# Everything below it will be removed.\n"
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
    )

    def test_valid_subject_with_body_passes(self) -> None:
        path = self.write("COMMIT_EDITMSG", "fix(docs): correct the offline command note\n\nLonger body.\n")
        code, output = quiet_main(ccc, str(path))
        self.assertEqual(code, 0, output)
        self.assertIn("OK: commit message follows Conventional Commits", output)

    def test_invalid_subject_is_rejected(self) -> None:
        path = self.write("COMMIT_EDITMSG", "updated the docs\n")
        code, output = quiet_main(ccc, str(path))
        self.assertEqual(code, 1)
        self.assertIn("Invalid commit message: 'updated the docs'", output)

    def test_comment_lines_are_skipped(self) -> None:
        path = self.write("COMMIT_EDITMSG", "# Please enter the commit message\n\n# On branch main\nchore: bump deps\n")
        self.assertEqual(ccc.read_commit_subject(path), "chore: bump deps")
        self.assertEqual(quiet_main(ccc, str(path))[0], 0)

    def test_only_comments_is_reported_as_missing_subject(self) -> None:
        path = self.write("COMMIT_EDITMSG", "\n# nothing but a comment\n")
        code, output = quiet_main(ccc, str(path))
        self.assertEqual(code, 1)
        self.assertIn("has no subject line", output)

    def test_unreadable_file_is_rejected(self) -> None:
        code, output = quiet_main(ccc, str(self.root / "absent"))
        self.assertEqual(code, 1)
        self.assertIn("cannot read commit message file", output)

    def test_commit_v_diff_after_an_empty_message_is_not_a_subject(self) -> None:
        # `git commit -v` with an empty message: everything above the scissors is a
        # comment, so there is no subject even though a diff follows.
        path = self.write(
            "COMMIT_EDITMSG",
            "\n# Please enter the commit message for your changes.\n#\n# On branch main\n" + self.COMMIT_V_DIFF,
        )
        self.assertEqual(ccc.read_commit_subject(path), "")
        code, output = quiet_main(ccc, str(path))
        self.assertEqual(code, 1)
        self.assertIn("has no subject line", output)

    def test_commit_v_diff_keeps_the_real_subject(self) -> None:
        path = self.write("COMMIT_EDITMSG", "docs: fix a link\n\n" + self.COMMIT_V_DIFF)
        self.assertEqual(ccc.read_commit_subject(path), "docs: fix a link")
        self.assertEqual(quiet_main(ccc, str(path))[0], 0)


class GitGeneratedSubjectTests(unittest.TestCase):
    GENERATED = (
        "Merge branch 'feat/clip' into main",
        "Merge branches 'a' and 'b' into main",
        "Merge remote-tracking branch 'origin/main' into feat/clip",
        "Merge remote-tracking branches 'origin/a' and 'origin/b'",
        "Merge pull request #12 from Lutra-Fs/feat/clip",
        "Merge tag 'v1.2.0'",
        "Merge commit '0beec7b5ea3f0fdbc95d0dd47f3c5bc275da8a33'",
        "Merge made by the 'ort' strategy.",
        'Revert "feat: add course archive export"',
        "fixup! feat: add course archive export",
        "squash! feat: add course archive export",
        "amend! feat: add course archive export",
    )
    HUMAN = (
        "Merge my branch",
        "revert foo",
        "Merge Branch 'x' into y",
        "Fixup! feat: add course archive export",
        "merge branch 'x' into y",
        "Reverted the earlier change",
    )

    def test_git_generated_subjects_are_accepted(self) -> None:
        for subject in self.GENERATED:
            with self.subTest(subject=subject):
                self.assertEqual(commit_message_exit_code(subject), 0)

    def test_human_subjects_that_merely_look_generated_are_rejected(self) -> None:
        for subject in self.HUMAN:
            with self.subTest(subject=subject):
                self.assertEqual(commit_message_exit_code(subject), 1)


class HookFallbackTests(TempDirTestCase):
    def editmsg(self, git_dir: Path, subject: str) -> Path:
        git_dir.mkdir(parents=True, exist_ok=True)
        path = git_dir / "COMMIT_EDITMSG"
        path.write_text(subject + "\n", encoding="utf-8")
        return path

    def test_git_dir_is_used_when_git_cannot_resolve_the_path(self) -> None:
        git_dir = self.root / "gitdir"
        self.editmsg(git_dir, "chore: hook fallback")
        failed = SimpleNamespace(returncode=128, stdout="", stderr="fatal: not a git repository")
        with mock.patch.object(ccc.subprocess, "run", return_value=failed) as run:
            code = quiet_main(ccc, env={"PRE_COMMIT": "1", "GIT_DIR": str(git_dir)})[0]
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["git", "rev-parse", "--git-path", "COMMIT_EDITMSG"])
        self.assertEqual(run.call_args.kwargs["env"].get("GIT_DIR"), str(git_dir))

    def test_relative_git_dir_is_used_when_git_is_unavailable(self) -> None:
        self.editmsg(self.root / ".git", "fix: relative fallback")
        with contextlib.chdir(self.root), mock.patch.object(ccc.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(quiet_main(ccc, env={"PREK": "1"})[0], 0)

    def test_missing_editmsg_falls_through_to_pr_title(self) -> None:
        with contextlib.chdir(self.root), mock.patch.object(ccc.subprocess, "run", side_effect=OSError("no git")):
            self.assertIsNone(ccc._hook_commit_message_file({"PRE_COMMIT": "1"}))
            self.assertEqual(quiet_main(ccc, env={"PRE_COMMIT": "1", "PR_TITLE": "feat: x"})[0], 0)

    def test_without_a_hook_runner_variable_the_editmsg_is_ignored(self) -> None:
        self.editmsg(self.root / ".git", "not a conventional subject")
        with contextlib.chdir(self.root):
            self.assertIsNone(ccc._hook_commit_message_file({"GIT_DIR": str(self.root / ".git")}))
            self.assertEqual(quiet_main(ccc, env={"PR_TITLE": "feat: x"})[0], 0)

    def test_linked_worktree_resolves_the_editmsg_through_git(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        repo, worktree = self.root / "repo", self.root / "worktree"
        with mock.patch.dict(os.environ), contextlib.chdir(self.root):
            # A hook runner may export GIT_DIR for the repository under test; keep
            # this fixture self-contained.
            for key in [key for key in os.environ if key.startswith("GIT_")]:
                del os.environ[key]
            git("-c", "init.defaultBranch=main", "init", "-q", str(repo))
            with contextlib.chdir(repo):
                git(
                    "-c", "commit.gpgsign=false",
                    "-c", f"core.hooksPath={self.root / 'no-hooks'}",
                    "-c", "user.name=test",
                    "-c", "user.email=test@example.com",
                    "commit", "-q", "--allow-empty", "-m", "chore: init",
                )
                git("worktree", "add", "-q", str(worktree), "-b", "topic")
            with contextlib.chdir(worktree):
                self.assertTrue((worktree / ".git").is_file(), "a linked worktree keeps a .git file")
                editmsg = Path(git("rev-parse", "--git-path", "COMMIT_EDITMSG").strip())
                editmsg.write_text("feat: from the worktree\n", encoding="utf-8")
                self.assertFalse((worktree / ".git" / "COMMIT_EDITMSG").exists())
                resolved = ccc._hook_commit_message_file({"PREK": "1"})
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved.resolve(), editmsg.resolve())
                self.assertEqual(quiet_main(ccc, env={"PREK": "1"})[0], 0)


class WorkflowWiringTests(unittest.TestCase):
    def test_pr_title_reaches_the_validator_through_env_not_run_interpolation(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "conventional-commits.yml").read_text(encoding="utf-8")
        self.assertIn("PR_TITLE: ${{ github.event.pull_request.title }}", workflow)
        self.assertRegex(workflow, r"(?m)^\s*env:\s*$")
        self.assertIn("python .github/scripts/check_conventional_commit.py", workflow)
        blocks = run_blocks(workflow)
        self.assertTrue(blocks, "the workflow must run the validator")
        for block in blocks:
            self.assertNotIn("github.event.pull_request.title", block)


class CheckDocsTests(TempDirTestCase):
    VALID_EXAMPLE = "```bash\nuv run scripts/blackboard_cli.py --help\n```\n"

    @staticmethod
    def no_git():
        """Make ``markdown_files`` take its ``rglob`` fallback regardless of the ambient repository."""
        return mock.patch.object(check_docs.subprocess, "run", return_value=SimpleNamespace(returncode=128, stdout=b""))

    @staticmethod
    def tracked(*names: str):
        return mock.patch.object(
            check_docs.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="\0".join(names).encode() + b"\0")
        )

    def write_complete_repository(self, readme: str) -> None:
        self.write("README.md", readme)
        for name in ("SKILL.md", "SPEC.md", "CONTRIBUTING.md"):
            self.write(name, f"# {name}\n\n{self.VALID_EXAMPLE}")

    def test_tracked_but_deleted_markdown_is_skipped(self) -> None:
        self.write("keep.md", "# Keep\n")
        with self.tracked("keep.md", "deleted.md"):
            self.assertEqual([path.name for path in check_docs.markdown_files(self.root)], ["keep.md"])
            self.assertEqual(check_docs.validate_links(self.root), [])

    def test_broken_link_is_reported(self) -> None:
        self.write("README.md", "# Title\n\n[missing](missing.md)\n")
        with self.no_git():
            errors = check_docs.validate_links(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("broken local link 'missing.md' (target not found) at README.md:3", errors[0])

    def test_broken_anchor_on_a_file_is_reported(self) -> None:
        self.write("README.md", "# Title\n\n[other](other.md#nope)\n")
        self.write("other.md", "# Other\n")
        with self.no_git():
            errors = check_docs.validate_links(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("broken heading anchor 'other.md#nope' at README.md:3", errors[0])

    def test_valid_anchor_on_a_file_passes(self) -> None:
        self.write("README.md", "# Title\n\n[other](other.md#other)\n")
        self.write("other.md", "## Other\n")
        with self.no_git():
            self.assertEqual(check_docs.validate_links(self.root), [])

    def test_anchor_on_a_directory_is_reported(self) -> None:
        (self.root / "docs").mkdir()
        self.write("README.md", "# Title\n\n[refs](docs/#missing)\n\n[plain](docs/)\n")
        with self.no_git():
            errors = check_docs.validate_links(self.root)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("broken heading anchor 'docs/#missing' (target is not a file) at README.md:3", errors[0])

    def test_unclosed_angle_target_keeps_its_last_character(self) -> None:
        text = "# Title\n\n[weird](<a.md)\n\n[closed](<other.md>)\n"
        self.write("README.md", text)
        self.assertEqual([raw for _, raw in check_docs._local_links(text)], ["<a.md", "other.md"])
        self.write("other.md", "# Other\n")
        with self.no_git():
            errors = check_docs.validate_links(self.root)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("broken local link '<a.md' (target not found) at README.md:3", errors[0])

    def test_every_bad_cli_example_is_reported(self) -> None:
        readme = (
            "# Title\n\n[contributing](CONTRIBUTING.md)\n\n```bash\n"
            "uv run scripts/blackboard_cli.py bogus-command\n"
            "uv run scripts/blackboard_cli.py status --root ../archive --no-such-flag\n"
            "uv run scripts/blackboard_cli.py --help\n"
            "```\n"
        )
        self.write_complete_repository(readme)
        examples, errors = check_docs.validate_cli_examples(self.root)
        self.assertEqual(len(examples), 6)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(all(error.startswith("README.md:") for error in errors), errors)
        with self.no_git(), mock.patch.object(check_docs, "REPO_ROOT", self.root):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = check_docs.main()
        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(code, 1)
        self.assertNotIn("no documented blackboard_cli.py examples found", output)
        self.assertIn("bogus-command", output)
        self.assertIn("--no-such-flag", output)
        self.assertEqual(output.count("  - "), 2, output)

    def test_complete_repository_passes(self) -> None:
        readme = f"# Title\n\n[contributing](CONTRIBUTING.md)\n\n{self.VALID_EXAMPLE}"
        self.write_complete_repository(readme)
        with self.no_git(), mock.patch.object(check_docs, "REPO_ROOT", self.root):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = check_docs.main()
        self.assertEqual(code, 0, stdout.getvalue() + stderr.getvalue())
        self.assertIn("OK: 4 Markdown files", stdout.getvalue())


class CheckImportsTests(TempDirTestCase):
    CLI = (
        "#!/usr/bin/env python3\n"
        "# /// script\n"
        '# requires-python = ">=3.11"\n'
        "# dependencies = [\n"
        '#   "httpx>=0.28,<1",\n'
        '#   "yt-dlp",\n'
        '#   "filelock>=3.16,<4",\n'
        "# ]\n"
        "# ///\n"
        "import sys\n\nfrom blackboard.cli import main\n"
    )

    def build_repository(self) -> Path:
        self.write("scripts/blackboard_cli.py", self.CLI)
        self.write("scripts/blackboard/__init__.py", "")
        self.write(
            "scripts/blackboard/good.py",
            "import os\nfrom pathlib import Path\nimport httpx\nimport filelock\n"
            "from blackboard import archive_io\nfrom . import cli\n",
        )
        self.write("scripts/blackboard/ytdlp-plugins/ted/yt_dlp_plugins/extractor/ted.py", "import yt_dlp\n")
        return self.root

    def test_declared_dependencies_come_from_the_pep723_block(self) -> None:
        self.assertEqual(check_imports.declared_dependencies(self.CLI), {"httpx", "yt-dlp", "filelock"})
        self.assertEqual(check_imports.declared_dependencies("# dependencies = [\"requests\"]\n"), set())

    def test_stdlib_internal_and_declared_imports_pass(self) -> None:
        self.assertEqual(check_imports.scan(self.build_repository()), [])

    def test_undeclared_third_party_import_is_rejected(self) -> None:
        root = self.build_repository()
        self.write("scripts/blackboard/bad.py", "import os\nimport requests\n")
        errors = check_imports.scan(root)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("scripts/blackboard/bad.py:2: 'requests'"), errors)

    def test_direct_yt_dlp_import_is_rejected_even_though_declared(self) -> None:
        root = self.build_repository()
        self.write("scripts/blackboard/captions.py", "import yt_dlp\nfrom yt_dlp.utils import classproperty\n")
        errors = check_imports.scan(root)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(all("scripts/blackboard/captions.py:" in error and "yt_dlp" in error for error in errors))

    def test_main_reports_file_and_line_then_fails(self) -> None:
        root = self.build_repository()
        self.write("scripts/blackboard/bad.py", "import requests\n")
        stderr = io.StringIO()
        with mock.patch.object(check_imports, "REPO_ROOT", root), contextlib.redirect_stderr(stderr):
            self.assertEqual(check_imports.main(), 1)
        self.assertIn("scripts/blackboard/bad.py:1: 'requests'", stderr.getvalue())

    def test_real_repository_passes(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_imports.main(), 0)


class CheckPrivacyTests(TempDirTestCase):
    """Offending strings are built by concatenation so the scanner never sees them here."""

    @staticmethod
    def no_git():
        """Make ``tracked_files`` take its ``rglob`` fallback regardless of the ambient repository."""
        return mock.patch.object(check_privacy.subprocess, "run", return_value=SimpleNamespace(returncode=128, stdout=b""))

    def scan_text(self, relative: str, text: str) -> list[str]:
        self.write(relative, text)
        errors, _ = check_privacy.scan(self.root)
        return [error.split(": ", 1)[1].split(":")[0] for error in errors]

    def test_rule_patterns(self) -> None:
        bad = {
            "home-path": [
                "/Us" + "ers/alice/docs",
                "/ho" + "me/bob/archive",
                "C:\\Us" + "ers\\carol\\docs",
                "d:\\US" + "ERS\\dave\\archive",
            ],
            "academic-domain": ["campus.fakeuni." + "edu.au", "https://www.olduni." + "ac.uk/x.pdf"],
            "course-code": ["AB" + "CD1234", "TE" + "AC7116"],
            "leganto-list-id": [
                "/leganto/nui/lists/" + "98765432109876543",
                "/leganto/rl/files/ris/lists/" + "98765432101234567",
                '"listId": ' + "98765432109876543",
                '"listId"   :   "' + "98765432101234567\"",
            ],
        }
        for rule, samples in bad.items():
            for sample in samples:
                with self.subTest(rule=rule, sample=sample):
                    self.assertEqual(self.scan_text("tests/leak.py", f'x = "{sample}"\n'), [rule])

    def test_synthetic_equivalents_pass(self) -> None:
        clean = "\n".join(
            (
                'home = "/Users/user/docs"',
                'ci = "/home/runner/work"',
                'origin = "https://learn.example.edu"',
                'site = SiteConfig(origin="https://blackboard.example.edu:8443", trusted_hosts=("files.example.edu",))',
                'other = "https://leganto.example.edu/leganto/nui/lists/1"',
                'text = "see TEST1234 and UNIT0001 plus UTF-8, JSON and DOCX files"',
                'course_root = tmp / "COURSE101"',
                'list_url = "https://reading.example.edu/leganto/nui/lists/' + check_privacy.SYNTHETIC_LIST_ID + '"',
                'stub = "https://example.leganto.exlibrisgroup.com/leganto/nui/lists/11111111111111111"',
                'home_win = "C:\\\\Users\\\\user\\\\docs"',
                'list_id = {"listId": "' + check_privacy.SYNTHETIC_LIST_ID + '"}',
                'short = {"listId": "123456"}',
                'doc = "https://docs.example.org/guides/getting-started.pdf"',
                'mode = ("campus", "CAMPUS")',
            )
        )
        self.assertEqual(self.scan_text("tests/fixtures.py", clean + "\n"), [])

    def test_untracked_files_are_scanned(self) -> None:
        """A new, never-staged file with a violation is caught by a local pre-stage run."""
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.write(".gitignore", ".venv/\n")
        leak = 'origin = "https://www.olduni.' + 'ac.uk/x.pdf"\n'
        self.write("tests/leak.py", leak)
        self.write(".venv/leak.py", leak)
        errors, files_checked = check_privacy.scan(self.root)
        self.assertEqual([error.split(": ", 1)[1].split(":")[0] for error in errors], ["academic-domain"])
        self.assertEqual(files_checked, 1)

    def test_synthetic_list_ids(self) -> None:
        for list_id in (check_privacy.SYNTHETIC_LIST_ID, "99999999999999999", "0000123456789"):
            with self.subTest(list_id=list_id):
                self.assertTrue(check_privacy.is_synthetic_list_id(list_id))
        self.assertFalse(check_privacy.is_synthetic_list_id("12345678901234567"))

    def test_domain_rule_uses_the_registrable_domain(self) -> None:
        for host in ("example.edu", "learn.example.edu", "leganto.example.edu"):
            with self.subTest(host=host):
                self.assertTrue(check_privacy.is_synthetic_domain(host))
        for host in ("fakeuni." + "edu", "campus.fakeuni." + "edu.au", "www.olduni." + "ac.uk"):
            with self.subTest(host=host):
                self.assertFalse(check_privacy.is_synthetic_domain(host))

    def test_only_tracked_text_files_in_scoped_paths_are_checked(self) -> None:
        self.write("scripts/blackboard/clean.py", 'origin = "https://learn.example.edu"\n')
        self.write("tests/.gitkeep", "")
        (self.root / "tests/binary.bin").write_bytes(b"ab\0cd")
        self.write("tests/.venv/lib/leak.py", 'x = "/Us' + 'ers/alice/"\n')
        self.write("tests/__pycache__/leak.py", 'x = "/Us' + 'ers/alice/"\n')
        self.write("assets/leak.txt", 'x = "/Us' + 'ers/alice/"\n')
        self.write("README.md", "# Public\n")
        self.write("NOTES.txt", 'x = "/Us' + 'ers/alice/"\n')
        with self.no_git():
            errors, files = check_privacy.scan(self.root)
        self.assertEqual(errors, [])
        self.assertEqual(files, 3)

    def test_main_reports_file_line_rule_and_fails(self) -> None:
        self.write("docs/leak.md", "# Guide\n\nSee TE" + "AC7116 for details.\n")
        stderr = io.StringIO()
        with self.no_git(), mock.patch.object(check_privacy, "REPO_ROOT", self.root), contextlib.redirect_stderr(stderr):
            self.assertEqual(check_privacy.main(), 1)
        self.assertIn("docs/leak.md:3: course-code: real-looking course code", stderr.getvalue())

    def test_real_repository_passes(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_privacy.main(), 0)


def pre_commit_hooks(config_text: str) -> dict[str, str]:
    """Map hook ``id`` to its ``entry`` string in ``.pre-commit-config.yaml``."""
    hooks: dict[str, str] = {}
    current_id: str | None = None
    for line in config_text.splitlines():
        id_match = re.match(r"^\s*-\s+id:\s*(?P<id>\S+)\s*$", line)
        if id_match is not None:
            current_id = id_match.group("id")
            continue
        entry_match = re.match(r"^\s*entry:\s*(?P<entry>.+?)\s*$", line)
        if entry_match is not None and current_id is not None:
            hooks[current_id] = entry_match.group("entry")
    return hooks


class RunToolTests(TempDirTestCase):
    RUN_TOOL = SCRIPTS_DIR / "run_tool.sh"

    def make_stub(self, relative: str, label: str, *, exit_code: int = 0, executable: bool = True) -> Path:
        script = (
            "#!/bin/sh\n"
            f"printf '%s\\n' '{label}'\n"
            "for arg in \"$@\"; do\n"
            "    printf '%s\\n' \"$arg\"\n"
            "done\n"
            f"exit {exit_code}\n"
        )
        path = self.write(relative, script)
        path.chmod(0o755 if executable else 0o644)
        return path

    def invoke(self, *args: str, bin_dir: Path) -> subprocess.CompletedProcess[str]:
        if shutil.which("sh") is None:
            self.skipTest("sh is not installed")
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        return subprocess.run(
            [str(self.RUN_TOOL), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_prefers_executable_venv_tool_with_all_arguments(self) -> None:
        stub_bin = self.root / "bin"
        self.make_stub(".venv/bin/mytool", "venv-mytool")
        self.make_stub("bin/uv", "uv-fallback")
        proc = self.invoke("mytool", "--flag", "arg with spaces", bin_dir=stub_bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["venv-mytool", "--flag", "arg with spaces"])

    def test_falls_back_to_uv_run_when_venv_is_absent(self) -> None:
        stub_bin = self.root / "bin"
        self.make_stub("bin/uv", "uv-fallback")
        proc = self.invoke("mytool", "--flag", "arg with spaces", bin_dir=stub_bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "uv-fallback",
                "run",
                "--no-project",
                "--with-requirements",
                "requirements-dev.txt",
                "mytool",
                "--flag",
                "arg with spaces",
            ],
        )

    def test_falls_back_to_uv_run_when_venv_tool_is_not_executable(self) -> None:
        stub_bin = self.root / "bin"
        self.make_stub(".venv/bin/mytool", "venv-mytool", executable=False)
        self.make_stub("bin/uv", "uv-fallback")
        proc = self.invoke("mytool", "check", bin_dir=stub_bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "uv-fallback",
                "run",
                "--no-project",
                "--with-requirements",
                "requirements-dev.txt",
                "mytool",
                "check",
            ],
        )

    def test_propagates_nonzero_exit_code_from_venv_tool(self) -> None:
        stub_bin = self.root / "bin"
        self.make_stub(".venv/bin/mytool", "venv-mytool", exit_code=7)
        self.make_stub("bin/uv", "uv-fallback", exit_code=0)
        proc = self.invoke("mytool", "check", bin_dir=stub_bin)
        self.assertEqual(proc.returncode, 7)

    def test_propagates_nonzero_exit_code_from_uv_fallback(self) -> None:
        stub_bin = self.root / "bin"
        self.make_stub("bin/uv", "uv-fallback", exit_code=9)
        proc = self.invoke("mytool", "check", bin_dir=stub_bin)
        self.assertEqual(proc.returncode, 9)


class PreCommitConfigTests(unittest.TestCase):
    def test_privacy_check_runs_in_ci_before_the_guard_tests(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        blocks = run_blocks(workflow)
        self.assertIn("python .github/scripts/check_privacy.py", blocks)
        self.assertLess(blocks.index("python .github/scripts/check_privacy.py"), blocks.index("python .github/scripts/test_repo_checks.py"))
        self.assertIn("Check repository privacy hygiene", workflow)

    def test_hooks_wire_to_github_scripts_entrypoints(self) -> None:
        config_text = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        hooks = pre_commit_hooks(config_text)
        expected_prefixes = {
            "check-docs": "python3 .github/scripts/check_docs.py",
            "check-imports": "python3 .github/scripts/check_imports.py",
            "check-privacy": "python3 .github/scripts/check_privacy.py",
            "test-repo-checks": "python3 .github/scripts/test_repo_checks.py",
            "pyrefly": ".github/scripts/run_tool.sh pyrefly ",
            "ruff": ".github/scripts/run_tool.sh ruff ",
            "vulture": ".github/scripts/run_tool.sh vulture ",
            "conventional-commit": "python3 .github/scripts/check_conventional_commit.py",
        }
        for hook_id, prefix in expected_prefixes.items():
            with self.subTest(hook=hook_id):
                self.assertIn(hook_id, hooks)
                entry = hooks[hook_id]
                if prefix.endswith(" "):
                    self.assertTrue(entry.startswith(prefix), f"{hook_id} entry {entry!r} does not start with {prefix!r}")
                else:
                    self.assertEqual(entry, prefix)
                script_match = re.search(r"\.github/scripts/\S+", entry)
                self.assertIsNotNone(script_match, f"{hook_id} entry {entry!r} missing .github/scripts/ path")
                assert script_match is not None
                self.assertTrue((REPO_ROOT / script_match.group(0)).is_file())


if __name__ == "__main__":
    unittest.main()
