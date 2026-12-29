---
name: blackboard
description: "Pull Blackboard Learn course pages and files, inspect coverage and gaps, or record reviewed archive changes."
license: GPL-3.0
---

# Blackboard

Run `uv run "<SKILL_ROOT>/scripts/blackboard_cli.py"`; `--help` lists the seven verbs and exit codes. `pull` is done when `data.outcome` is `complete`; a snapshot alone is not file acquisition. `errors[].solution` names the verb and flags to rerun.

| Goal | Verb |
|---|---|
| Acquire pages, then files | `pull` (`--pages-only`, `--files-only`) |
| Inspect coverage, changes, files, integrity | `status`, `status --diff`, `files`, `validate` |
| Read a raw site JSON path | `get` |
| Decide a resource or remove reviewed files | `decide`, `rm` |

## Authentication and site configuration

- Protected requests use a signed-in `ego-browser` session; `--browser-session` names it.
- On `blackboard.browser_session_required`, repair login in that profile and run `errors[].solution`.
- `--site-config PATH` holds optional services or trusted hosts; `--youtube-cookies-browser BROWSER` gates captions.

## Coverage and captions

- Never report complete while `data.gaps` is non-empty. `unavailable` stays in `gaps`, `exclude` moves to `excluded`, and neither counts as acquired.
- `validate` exits `1` for coverage gaps and `3` for integrity errors; YouTube `no-captions` is settled, not in `gaps`. Paginate `files` until `data.next_offset` is `null`.

## Reviewed archive changes

- Run `status --diff --root DIR` and compare actual content first; never delete archive files outside `rm`.
- `rm` refuses a file whose local content or dataless size differs from its registered digest; pass `--force` only after reviewing that edit, and `--exclude-superseded` when the files are the last of an active resource.
- Preview writes with `--dry-run`; a stale `--snapshot` exits `3` and asks for `status --diff` again.

## Examples

```bash
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" pull \
  https://learn.example.edu/ultra/courses/_123_1/outline --root DIR
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" decide --root DIR \
  --asset attachments:0123456789abcdef01234567 --decision exclude \
  --reason "v2 covers v1; v1 has no unique annotations" --dry-run
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" rm --root DIR Week01/old.pdf \
  --reason "Superseded by v2" --dry-run
```
