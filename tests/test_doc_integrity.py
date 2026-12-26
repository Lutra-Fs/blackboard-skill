from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from blackboard.cli import build_parser
from blackboard.cli_requests import UsageError

SKIP_DIRS = frozenset({".git", ".venv", "__pycache__"})
SHELL_FENCE_LANGS = frozenset({"bash", "sh", "shell", "zsh"})
IGNORED_SCHEMES = frozenset({"http", "https", "mailto"})
SHELL_STOP_TOKENS = frozenset({"&&", "||", ";", "|"})

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\n]+)\)")
_HEADING_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class LocalLink:
    source: Path
    line: int
    raw_target: str
    path_part: str
    fragment: str


@dataclass(frozen=True)
class CliExample:
    source: Path
    line: int
    command: str
    argv: tuple[str, ...]


def _iter_git_tracked_markdown_files(root: Path) -> list[Path] | None:
    """Return git-tracked markdown files under ``root``, or ``None`` outside a git repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", "*.md"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    results: list[Path] = []
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        rel_path = Path(os.fsdecode(raw_rel))
        if any(part in SKIP_DIRS for part in rel_path.parts):
            continue
        path = root / rel_path
        if path.is_file():
            results.append(path)
    return sorted(results)


def iter_markdown_files(root: Path) -> list[Path]:
    """Return git-tracked markdown files under ``root``, falling back to ``rglob`` outside git."""
    tracked = _iter_git_tracked_markdown_files(root)
    if tracked is not None:
        return tracked
    results: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if path.is_file():
            results.append(path)
    return results


def _iter_non_fenced_lines(text: str):
    """Yield (1-based line number, line text) outside fenced code blocks."""
    in_fence = False
    fence_char = ""
    fence_len = 0
    for lineno, line in enumerate(text.splitlines(), start=1):
        match = _FENCE_RE.match(line)
        if not in_fence:
            if match:
                fence = match.group(1)
                in_fence = True
                fence_char = fence[0]
                fence_len = len(fence)
                continue
            yield lineno, line
        else:
            if match:
                fence = match.group(1)
                trailing = match.group(2).strip()
                if fence[0] == fence_char and len(fence) >= fence_len and not trailing:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0


def _strip_inline_code(line: str) -> str:
    """Replace inline code spans with a non-empty placeholder token."""
    return _INLINE_CODE_RE.sub("CODE", line)


def _github_slug(heading_text: str) -> str:
    """Convert ATX heading text into a GitHub-style anchor slug."""
    cleaned = _HEADING_LINK_RE.sub(r"\1", heading_text)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "")
    cleaned = cleaned.strip().lower()
    chars: list[str] = []
    for ch in cleaned:
        if ch.isalnum() or ch in ("_", "-", " "):
            chars.append(ch)
    return "".join(chars).replace(" ", "-")


def extract_heading_anchors(text: str) -> set[str]:
    """Extract GitHub-style heading anchors from markdown text."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for _, line in _iter_non_fenced_lines(text):
        match = _ATX_HEADING_RE.match(line)
        if not match:
            continue
        base = _github_slug(match.group(1))
        if not base:
            continue
        count = counts.get(base, 0)
        if count == 0 and base not in anchors:
            slug = base
            counts[base] = 1
        else:
            suffix = max(count, 1)
            slug = f"{base}-{suffix}"
            while slug in anchors:
                suffix += 1
                slug = f"{base}-{suffix}"
            counts[base] = suffix + 1
        anchors.add(slug)
    return anchors


def _parse_link_destination(raw_inside_parens: str) -> str:
    """Extract the destination URL/path from inside ``(...)`` of a markdown link."""
    dest = raw_inside_parens.strip()
    if dest.startswith("<"):
        end = dest.find(">")
        if end != -1:
            return dest[1:end].strip()
    parts = dest.split(None, 1)
    return parts[0] if parts else ""


def extract_local_links(source: Path, text: str) -> list[LocalLink]:
    """Extract local markdown links outside fenced code blocks and inline code."""
    links: list[LocalLink] = []
    for lineno, line in _iter_non_fenced_lines(text):
        sanitized = _strip_inline_code(line)
        for match in _MARKDOWN_LINK_RE.finditer(sanitized):
            raw_target = _parse_link_destination(match.group(1))
            if not raw_target:
                continue
            parsed = urlsplit(raw_target)
            if parsed.scheme.lower() in IGNORED_SCHEMES or (parsed.scheme and parsed.netloc):
                continue
            path_part = unquote(parsed.path)
            fragment = unquote(parsed.fragment)
            links.append(
                LocalLink(
                    source=source,
                    line=lineno,
                    raw_target=raw_target,
                    path_part=path_part,
                    fragment=fragment,
                )
            )
    return links


def validate_markdown_links(root: Path) -> list[str]:
    """Validate all local markdown links and heading anchors under ``root``."""
    errors: list[str] = []
    anchor_cache: dict[Path, set[str]] = {}
    for md_file in iter_markdown_files(root):
        text = md_file.read_text(encoding="utf-8")
        rel_source = md_file.relative_to(root)
        for link in extract_local_links(md_file, text):
            target = (md_file.parent / link.path_part).resolve() if link.path_part else md_file.resolve()
            if not target.exists():
                errors.append(
                    f"{rel_source}:{link.line}: broken local link '{link.raw_target}' (target not found)"
                )
                continue
            if link.fragment:
                if not target.is_file():
                    errors.append(
                        f"{rel_source}:{link.line}: anchor '#{link.fragment}' targets non-file '{link.raw_target}'"
                    )
                    continue
                if target not in anchor_cache:
                    anchor_cache[target] = extract_heading_anchors(target.read_text(encoding="utf-8"))
                if link.fragment.lower() not in anchor_cache[target]:
                    errors.append(
                        f"{rel_source}:{link.line}: broken heading anchor '{link.raw_target}'"
                    )
    return errors


def _iter_shell_fenced_blocks(text: str):
    """Yield (start_line, list of lines) for fenced shell code blocks."""
    in_fence = False
    fence_char = ""
    fence_len = 0
    is_shell = False
    block_start = 0
    block_lines: list[str] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        match = _FENCE_RE.match(line)
        if not in_fence:
            if match:
                fence = match.group(1)
                info = match.group(2).strip().split()
                lang = info[0].lower() if info else ""
                in_fence = True
                fence_char = fence[0]
                fence_len = len(fence)
                is_shell = lang in SHELL_FENCE_LANGS
                block_start = lineno + 1
                block_lines = []
        else:
            if match:
                fence = match.group(1)
                trailing = match.group(2).strip()
                if fence[0] == fence_char and len(fence) >= fence_len and not trailing:
                    if is_shell:
                        yield block_start, block_lines
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                    is_shell = False
                    block_lines = []
                    continue
            if is_shell:
                block_lines.append(line)


def _join_shell_continuations(start_line: int, lines: list[str]) -> list[tuple[int, str]]:
    """Join backslash line continuations in a fenced shell block."""
    joined: list[tuple[int, str]] = []
    current_parts: list[str] = []
    current_start = start_line

    for offset, raw_line in enumerate(lines):
        lineno = start_line + offset
        stripped = raw_line.rstrip()
        if not current_parts:
            if not stripped.strip() or stripped.lstrip().startswith("#"):
                continue
            current_start = lineno
        if stripped.endswith("\\") and not stripped.endswith("\\\\"):
            current_parts.append(stripped[:-1].strip())
        else:
            current_parts.append(stripped.strip())
            command = " ".join(part for part in current_parts if part)
            if command:
                joined.append((current_start, command))
            current_parts = []

    if current_parts:
        command = " ".join(part for part in current_parts if part)
        if command:
            joined.append((current_start, command))
    return joined


def _extract_cli_argv(tokens: list[str]) -> tuple[str, ...] | None:
    """Return CLI arguments following a ``blackboard_cli.py`` token, if present.

    The launcher before the script path is not inspected, so ``uv run ... blackboard_cli.py``
    and ``python3 ... blackboard_cli.py`` examples extract identically.
    """
    for idx, token in enumerate(tokens):
        normalized = token.replace("\\", "/")
        if normalized == "blackboard_cli.py" or normalized.endswith("/blackboard_cli.py"):
            argv: list[str] = []
            for arg in tokens[idx + 1 :]:
                if arg in SHELL_STOP_TOKENS:
                    break
                argv.append(arg)
            return tuple(argv)
    return None


def extract_cli_examples(source: Path, text: str) -> list[CliExample]:
    """Extract fenced shell ``blackboard_cli.py`` invocations from markdown text."""
    examples: list[CliExample] = []
    for block_start, block_lines in _iter_shell_fenced_blocks(text):
        for lineno, command in _join_shell_continuations(block_start, block_lines):
            tokens = shlex.split(command, comments=True)
            argv = _extract_cli_argv(tokens)
            if argv is not None:
                examples.append(
                    CliExample(source=source, line=lineno, command=command, argv=argv)
                )
    return examples


def parse_cli_example(example: CliExample) -> None:
    """Parse a documented ``blackboard_cli.py`` example against ``build_parser()``."""
    parser = build_parser()
    try:
        parser.parse_args(list(example.argv))
    except UsageError as exc:
        raise UsageError(f"{example.source}:{example.line}: {exc}") from exc
    except SystemExit as exc:
        if exc.code != 0:
            raise UsageError(
                f"{example.source}:{example.line}: CLI exited with code {exc.code}"
            ) from exc


def validate_cli_examples(root: Path) -> list[CliExample]:
    """Extract and parse all fenced ``blackboard_cli.py`` examples under ``root``."""
    all_examples: list[CliExample] = []
    for md_file in iter_markdown_files(root):
        text = md_file.read_text(encoding="utf-8")
        for example in extract_cli_examples(md_file, text):
            parse_cli_example(example)
            all_examples.append(example)
    return all_examples


class DocIntegrityRepositoryTests(unittest.TestCase):
    def test_repository_markdown_links_and_anchors_resolve(self) -> None:
        md_files = iter_markdown_files(REPO_ROOT)
        rel_paths = {p.relative_to(REPO_ROOT).as_posix() for p in md_files}
        self.assertIn("README.md", rel_paths)
        self.assertIn("SKILL.md", rel_paths)
        self.assertIn("SPEC.md", rel_paths)
        self.assertIn("CONTRIBUTING.md", rel_paths)
        self.assertTrue(any(p.startswith("references/") for p in rel_paths))

        link_count = sum(
            len(extract_local_links(path, path.read_text(encoding="utf-8")))
            for path in md_files
        )
        self.assertGreater(link_count, 0)

        errors = validate_markdown_links(REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_repository_fenced_cli_examples_parse(self) -> None:
        examples = validate_cli_examples(REPO_ROOT)
        self.assertGreater(len(examples), 0)
        sources = {example.source.relative_to(REPO_ROOT).as_posix() for example in examples}
        for documented in ("README.md", "SKILL.md", "references/change-plan.md"):
            self.assertIn(documented, sources)
        commands = [example.command for example in examples]
        self.assertTrue(any(command.startswith("uv run ") for command in commands))

    def test_repository_cli_launchers_use_uv_run(self) -> None:
        """Every documented invocation goes through ``uv run``, which resolves the PEP 723 dependencies."""
        stale: list[str] = []
        for md_file in iter_markdown_files(REPO_ROOT):
            for lineno, line in enumerate(md_file.read_text(encoding="utf-8").splitlines(), start=1):
                if re.search(r"python3?[^\n]*blackboard_cli\.py", line):
                    stale.append(f"{md_file.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
        self.assertEqual(stale, [])


class DocIntegrityUnitTests(unittest.TestCase):
    def test_uv_run_examples_extract_like_python_examples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "SKILL.md"
            doc.write_text(
                "```bash\n"
                'uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" sync \\\n'
                "  https://learn.example.edu/ultra/courses/_123_1/outline --root DIR\n"
                "uv run --upgrade scripts/blackboard_cli.py fetch --root DIR\n"
                "uv run --script scripts/blackboard_cli.py validate --root DIR\n"
                "python3 scripts/blackboard_cli.py status --root DIR\n"
                "uv run --help\n"
                "```\n",
                encoding="utf-8",
            )
            examples = validate_cli_examples(root)
            self.assertEqual(
                [example.argv for example in examples],
                [
                    ("sync", "https://learn.example.edu/ultra/courses/_123_1/outline", "--root", "DIR"),
                    ("fetch", "--root", "DIR"),
                    ("validate", "--root", "DIR"),
                    ("status", "--root", "DIR"),
                ],
            )

    def test_broken_file_link_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("See [missing](does-not-exist.md).\n", encoding="utf-8")
            errors = validate_markdown_links(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("does-not-exist.md", errors[0])

    def test_broken_heading_anchor_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "GUIDE.md").write_text("# Setup & Config!\n\n## Details\n\n## Details\n", encoding="utf-8")
            (root / "README.md").write_text(
                "[ok-punct](GUIDE.md#setup--config)\n"
                "[ok-dup](GUIDE.md#details-1)\n"
                "[bad](GUIDE.md#nonexistent-heading)\n",
                encoding="utf-8",
            )
            errors = validate_markdown_links(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("nonexistent-heading", errors[0])

    def test_non_markdown_link_and_ignored_external_and_code_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "LICENSE").write_text("GPL-3.0-only\n", encoding="utf-8")
            (root / "README.md").write_text(
                "See [LICENSE](LICENSE).\n"
                "External [web](https://example.com/missing.md), [http](http://example.com), [mail](mailto:user@example.com).\n"
                "Inline code `[ignored](nope.md)` is skipped.\n"
                "```markdown\n"
                "[fenced-ignored](also-missing.md#bad)\n"
                "```\n",
                encoding="utf-8",
            )
            self.assertEqual(validate_markdown_links(root), [])

    def test_invalid_cli_flag_raises_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "README.md"
            doc.write_text(
                "```bash\n"
                "python3 scripts/blackboard_cli.py status --root ../archive --unknown-flag\n"
                "```\n",
                encoding="utf-8",
            )
            examples = extract_cli_examples(doc, doc.read_text(encoding="utf-8"))
            self.assertEqual(len(examples), 1)
            with self.assertRaises(UsageError) as ctx:
                parse_cli_example(examples[0])
            self.assertIn(f"{doc}:2", str(ctx.exception))

    def test_inline_shell_comments_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "README.md"
            doc.write_text(
                "```bash\n"
                "python3 scripts/blackboard_cli.py status --root ../archive  # inspect current state\n"
                "```\n",
                encoding="utf-8",
            )
            examples = validate_cli_examples(root)
            self.assertEqual(len(examples), 1)
            self.assertEqual(examples[0].argv, ("status", "--root", "../archive"))

    def test_untracked_markdown_files_are_ignored_in_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            tracked = root / "README.md"
            tracked.write_text("# Overview\n\nSee [Overview](#overview).\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)

            untracked = root / "NOTES.local.md"
            untracked.write_text(
                "See [broken](does-not-exist.md).\n\n"
                "```bash\n"
                "python3 scripts/blackboard_cli.py status --unknown-flag\n"
                "```\n",
                encoding="utf-8",
            )

            self.assertEqual(iter_markdown_files(root), [tracked])
            self.assertEqual(validate_markdown_links(root), [])
            self.assertEqual(validate_cli_examples(root), [])

    def test_multiline_backslash_continuations_and_mixed_shell_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "SKILL.md"
            doc.write_text(
                "```bash\n"
                "# Setup directory\n"
                "mkdir -p ../course-archive\n"
                'python3 "<SKILL_ROOT>/scripts/blackboard_cli.py" capture \\\n'
                "  https://learn.example.edu/ultra/courses/_123_1/outline \\\n"
                "  --root ../course-archive --browser-session shared\n"
                "gitleaks dir . --redact=100\n"
                "```\n",
                encoding="utf-8",
            )
            examples = validate_cli_examples(root)
            self.assertEqual(len(examples), 1)
            self.assertEqual(
                examples[0].argv,
                (
                    "capture",
                    "https://learn.example.edu/ultra/courses/_123_1/outline",
                    "--root",
                    "../course-archive",
                    "--browser-session",
                    "shared",
                ),
            )


if __name__ == "__main__":
    unittest.main()
