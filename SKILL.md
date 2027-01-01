---
name: blackboard
description: "Pull Blackboard Learn course pages and files, inspect coverage and gaps, or record reviewed archive changes."
license: GPL-3.0
---

# Blackboard

Run the CLI with `uv run "<SKILL_ROOT>/scripts/blackboard_cli.py"`.
For all flags and exit codes, run `--help` or `<verb> --help`.
When a command returns `errors[].solution`, run that command to recover.

| Goal | Verb |
|---|---|
| Acquire pages and files | `pull` (`--pages-only`, `--files-only`, `--kind grades` for personal grades/feedback) |
| Inspect snapshot, diff, files, or integrity | `status`, `status --diff`, `files`, `validate` |
| Read a site-relative JSON API path | `get` |
| Record a resource decision or remove files | `decide`, `rm` |

## Authentication

Protected requests run over HTTP using cookies read from a signed-in `ego-browser` session.
To name a `pull` task space, pass `--browser-session`.
When a command returns `blackboard.browser_session_required`, repair login in that browser profile and run `errors[].solution`.
For optional services or trusted hosts, pass `--site-config PATH`.
Public YouTube and TED captions run without browser cookies.
If public caption fetch fails, pass `--youtube-cookies-browser BROWSER`.

## Completion and coverage

Report a course archive complete only when `data.coverage.complete` is `true` and `data.gaps` is empty.
A published snapshot alone is metadata, not file acquisition.
An `unavailable` decision keeps the resource in `gaps`.
An `exclude` decision moves the resource to `excluded`.
YouTube `no-captions` is settled and stays out of `gaps`.
`validate` exits `1` for coverage gaps and `3` for integrity errors.
When reading `files`, paginate until `data.next_offset` is `null`.

## Reviewed changes

Before changing the archive, run `status --diff --root DIR` and inspect the actual files.
Preview every write with `--dry-run`.
Remove archived files only through `rm`.
If `rm` reports local edits, review those edits before passing `--force`.
If removed files are the last files of an active resource, pass `--exclude-superseded`.
If `--snapshot` is stale (exit `3`), rerun `status --diff` and review again.

## Examples

```bash
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" pull \
  https://learn.example.edu/ultra/courses/_123_1/outline --root DIR
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" decide --root DIR \
  --resource attachments:0123456789abcdef01234567 --decision exclude \
  --reason "v2 covers v1; v1 has no unique annotations" --dry-run
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" rm --root DIR weeks/week-01/old.pdf \
  --reason "Superseded by v2" --dry-run
```
