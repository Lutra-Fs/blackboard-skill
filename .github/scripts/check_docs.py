#!/usr/bin/env python3
"""Repository documentation checks: Markdown links/anchors, documented CLI examples, and ``uv run`` launchers.

These checks guard the repository rather than the CLI's runtime behaviour, so
they run in CI and through the ``pre-commit`` hook (see
``.pre-commit-config.yaml``) instead of the pytest suite. Exit status is 0
when every check passes and 1 with a list of failures otherwise.
"""
from __future__ import annotations

import contextlib
import io
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from blackboard.cli import build_parser
from blackboard.cli_requests import UsageError

FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\n]+)\)")
INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
IGNORED_SCHEMES = frozenset({"http", "https", "mailto"})
SHELL_LANGS = frozenset({"bash", "sh", "shell", "zsh"})
STOP_TOKENS = frozenset({"&&", "||", ";", "|"})
REQUIRED_DOCUMENTS = ("README.md", "SKILL.md", "SPEC.md", "CONTRIBUTING.md")
REQUIRED_EXAMPLE_SOURCES = ("README.md", "SKILL.md", "references/change-plan.md")


def markdown_files(root: Path) -> list[Path]:
    """Git-tracked Markdown files under ``root``, falling back to ``rglob`` outside git."""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.md"],
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        # A tracked file can be deleted (or renamed) in the working tree before
        # it is staged; skip it rather than crash on read_text() below.
        tracked = (root / Path(part) for part in proc.stdout.decode().split("\0") if part)
        return sorted(path for path in tracked if path.is_file())
    return sorted(root.rglob("*.md"))


def walk_markdown(text: str):
    """Yield ``(lang, start_line, lines)`` per fenced block, plus prose as ``(None, 1, lines)``."""
    lines = text.splitlines()
    prose: list[str] = []
    prose_start = 1
    index = 0
    while index < len(lines):
        match = FENCE_RE.match(lines[index])
        if match is None:
            if not prose:
                prose_start = index + 1
            prose.append(lines[index])
            index += 1
            continue
        if prose:
            yield None, prose_start, prose
            prose = []
        fence, info = match.group(1), match.group(2).strip().split()
        lang = info[0].lower() if info else ""
        block_start = index + 2
        block: list[str] = []
        index += 1
        while index < len(lines):
            closing = FENCE_RE.match(lines[index])
            if (
                closing
                and closing.group(1)[0] == fence[0]
                and len(closing.group(1)) >= len(fence)
                and not closing.group(2).strip()
            ):
                break
            block.append(lines[index])
            index += 1
        yield lang, block_start, block
        index += 1
    if prose:
        yield None, prose_start, prose


def _github_slug(heading: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "").strip().lower()
    return "".join(ch for ch in text if ch.isalnum() or ch in "_- ").replace(" ", "-")


def heading_anchors(text: str) -> set[str]:
    """GitHub-style heading anchors, including ``-1``/``-2`` duplicate suffixes."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for lang, _, lines in walk_markdown(text):
        if lang is not None:
            continue
        for line in lines:
            match = HEADING_RE.match(line)
            if not match:
                continue
            base = _github_slug(match.group(1))
            if not base:
                continue
            count = counts.get(base, 0)
            slug = base if count == 0 else f"{base}-{count}"
            while slug in anchors:
                count += 1
                slug = f"{base}-{count}"
            counts[base] = count + 1
            anchors.add(slug)
    return anchors


def _local_links(text: str):
    """Yield ``(line_number, raw_target)`` for local Markdown links outside fenced code."""
    for lang, start, lines in walk_markdown(text):
        if lang is not None:
            continue
        for offset, line in enumerate(lines):
            sanitized = INLINE_CODE_RE.sub("CODE", line)
            for match in LINK_RE.finditer(sanitized):
                target = match.group(1).strip()
                if target.startswith("<"):
                    end = target.find(">")
                    if end != -1:
                        target = target[1:end]
                target = target.split(None, 1)[0] if target.split(None, 1) else ""
                parsed = urlsplit(target)
                if not target or parsed.scheme.lower() in IGNORED_SCHEMES or (parsed.scheme and parsed.netloc):
                    continue
                yield start + offset, target


def validate_links(root: Path) -> list[str]:
    errors: list[str] = []
    anchors: dict[Path, set[str]] = {}
    for source in markdown_files(root):
        text = source.read_text(encoding="utf-8")
        rel = source.relative_to(root)
        for lineno, raw in _local_links(text):
            parsed = urlsplit(raw)
            target = (source.parent / unquote(parsed.path)).resolve() if parsed.path else source.resolve()
            if not target.exists():
                errors.append(f"broken local link '{raw}' (target not found) at {rel}:{lineno}")
            elif parsed.fragment and not target.is_file():
                # A fragment can only address a heading inside a file; a bare
                # directory such as ``references/#missing`` hides a typo.
                errors.append(f"broken heading anchor '{raw}' (target is not a file) at {rel}:{lineno}")
            elif parsed.fragment:
                anchors.setdefault(target, heading_anchors(target.read_text(encoding="utf-8")))
                if unquote(parsed.fragment).lower() not in anchors[target]:
                    errors.append(f"broken heading anchor '{raw}' at {rel}:{lineno}")
    return errors


def _cli_argv(tokens: list[str]) -> tuple[str, ...] | None:
    """Arguments after a ``blackboard_cli.py`` token, up to the next shell control operator."""
    for index, token in enumerate(tokens):
        normalized = token.replace("\\", "/")
        if normalized == "blackboard_cli.py" or normalized.endswith("/blackboard_cli.py"):
            argv: list[str] = []
            for arg in tokens[index + 1 :]:
                if arg in STOP_TOKENS:
                    break
                argv.append(arg)
            return tuple(argv)
    return None


def cli_examples(root: Path) -> list[tuple[Path, int, str, tuple[str, ...]]]:
    """Extract ``(source, line, command, argv)`` for every documented CLI invocation."""
    examples: list[tuple[Path, int, str, tuple[str, ...]]] = []

    def flush(source: Path, line: int, parts: list[str]) -> None:
        """Join the accumulated continuation lines into one command and record it if it names the CLI."""
        command = " ".join(part for part in parts if part)
        if not command:
            return
        argv = _cli_argv(shlex.split(command, comments=True))
        if argv is not None:
            examples.append((source, line, command, argv))

    for source in markdown_files(root):
        for lang, start, lines in walk_markdown(source.read_text(encoding="utf-8")):
            if lang not in SHELL_LANGS:
                continue
            command_start, parts = start, []
            for offset, raw in enumerate(lines):
                stripped = raw.rstrip()
                if not parts and (not stripped.strip() or stripped.lstrip().startswith("#")):
                    continue
                if not parts:
                    command_start = start + offset
                if stripped.endswith("\\") and not stripped.endswith("\\\\"):
                    parts.append(stripped[:-1].strip())
                    continue
                parts.append(stripped.strip())
                flush(source, command_start, parts)
                parts = []
            flush(source, command_start, parts)
    return examples


def validate_cli_examples(
    root: Path,
) -> tuple[list[tuple[Path, int, str, tuple[str, ...]]], list[str]]:
    """Extract and parse every documented CLI invocation against ``build_parser()``.

    Returns ``(examples, errors)``. Every example is parsed even after one
    fails, so the report names every bad command in a single run and the caller
    can still distinguish "no examples" from "examples that do not parse".
    """
    parser = build_parser()
    examples = cli_examples(root)
    errors: list[str] = []
    for source, line, _command, argv in examples:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                parser.parse_args(list(argv))
        except UsageError as exc:
            errors.append(f"{source.relative_to(root)}:{line}: {exc}")
        except SystemExit as exc:
            if exc.code != 0:
                errors.append(f"{source.relative_to(root)}:{line}: CLI exited with code {exc.code}")
    return examples, errors


def stale_launchers(root: Path) -> list[str]:
    """Documented invocations that bypass ``uv run``, which resolves the PEP 723 dependencies."""
    return [
        f"{source.relative_to(root)}:{lineno}: {line.strip()}"
        for source in markdown_files(root)
        for lineno, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"python3?[^\n]*blackboard_cli\.py", line)
    ]


def main() -> int:
    errors: list[str] = []
    md_files = markdown_files(REPO_ROOT)
    rel_paths = {path.relative_to(REPO_ROOT).as_posix() for path in md_files}
    errors.extend(f"missing documented file: {required}" for required in REQUIRED_DOCUMENTS if required not in rel_paths)
    if not any(path.startswith("references/") for path in rel_paths):
        errors.append("no references/*.md documents found")
    link_count = sum(len(list(_local_links(path.read_text(encoding="utf-8")))) for path in md_files)
    if link_count == 0:
        errors.append("no local Markdown links found to validate")
    errors.extend(validate_links(REPO_ROOT))

    examples, cli_errors = validate_cli_examples(REPO_ROOT)
    errors.extend(cli_errors)
    if not examples:
        errors.append("no documented blackboard_cli.py examples found")
    else:
        sources = {source.relative_to(REPO_ROOT).as_posix() for source, *_ in examples}
        errors.extend(
            f"no CLI example documented in {required}" for required in REQUIRED_EXAMPLE_SOURCES if required not in sources
        )
        if not any(command.startswith("uv run ") for _source, _line, command, _argv in examples):
            errors.append("no documented CLI example starts with 'uv run '")
    errors.extend(stale_launchers(REPO_ROOT))

    if errors:
        print("Documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"OK: {len(md_files)} Markdown files, {link_count} local links and {len(examples)} CLI examples validated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
