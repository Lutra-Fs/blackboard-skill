---
name: blackboard
description: "Capture Blackboard Learn course pages and files, inspect coverage and gaps, or record reviewed archive changes."
license: GPL-3.0
---

# Blackboard

Run `uv run "<SKILL_ROOT>/scripts/blackboard_cli.py"`; `--help` lists flags and exit codes.

| Goal | Operation |
|---|---|
| Capture pages, then files | `capture`, `sync`, `fetch` |
| Inspect coverage, files, or integrity | `status`, `files`, `validate` |
| Read a raw site JSON path | `request get` |
| Review, decide, or remove a file | `change diff`, `change decide`, `change remove-file` |

`capture` is done when `data.published` and `data.crawl.complete` are `true`.

## Authentication and site configuration

- Protected requests use a signed-in `ego-browser` session; `--browser-session` names the task group.
- On `blackboard.browser_session_required`, repair login in the same profile and run `errors[].solution`.
- Use `--youtube-cookies-browser BROWSER` for gated public captions; `--site-config PATH` holds optional services or trusted hosts (`--help` lists the keys).

## Coverage and captions

- Never report complete while `data.gaps` is non-empty. Report `coverage`, `gaps`, and `excluded` separately: `unavailable` stays in `gaps`, `exclude` moves to `excluded`, and neither counts as acquired.
- `validate` exits `1` for coverage gaps when `metadata_ok` is `true`, and `3` for integrity errors.
- YouTube `no-captions` publishes `video.json` with `caption_probe.reason` (`no-tracks` or `no-requested-language`) and is settled, not in `gaps`.
- Paginate `files` until `data.next_offset` is `null`.

## Reviewed archive changes

- Run `change diff --root DIR` and compare actual file content before deciding; never delete local archive files outside `change remove-file`.
- Preview with `--dry-run`, pass a content-grounded `--reason`, and pass `--exclude-superseded` for a superseded planned resource.
- A stale snapshot or file hash exits `3`; rerun `change diff` and review again.

## Examples

```bash
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" sync \
  https://learn.example.edu/ultra/courses/_123_1/outline --root DIR
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" change decide --root DIR \
  --asset attachments:0123456789abcdef01234567 --decision exclude \
  --reason "v2 covers v1 with worked examples; v1 has no unique annotations" --dry-run
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" change remove-file --root DIR \
  --path Week01/old.pdf --sha256 0000000000000000000000000000000000000000000000000000000000000000 \
  --reason "Superseded by v2" --dry-run
```
