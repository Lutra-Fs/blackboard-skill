---
name: blackboard
description: "Capture Blackboard Learn course pages and linked files, inspect acquisition coverage and gaps, or apply reviewed archive changes."
license: GPL-3.0
---

# Blackboard

Capture Blackboard Learn course evidence and maintain verifiable source mappings via `scripts/blackboard_cli.py`. Run it with `uv run "<SKILL_ROOT>/scripts/blackboard_cli.py"`, which resolves Python 3.11+ and the declared dependencies (`httpx`, `yt-dlp`, `filelock`) on first use. Resolve `<SKILL_ROOT>` to this skill's directory. The caller supplies authentication and interprets course content.

## Requirements language

In this skill and its references, `MUST`, `MUST NOT`, `SHOULD`, `SHOULD NOT`, and `MAY` carry BCP 14 meanings ([RFC 2119](https://www.rfc-editor.org/rfc/rfc2119), [RFC 8174](https://www.rfc-editor.org/rfc/rfc8174)) only when capitalized.

## 1. Select operation

Check existing local archive evidence before requesting fresh captures; maintain one archive directory per course.

| Goal | Operation | Done when |
|---|---|---|
| Read existing material | Read archived pages + `files` | Readable evidence and missing/stale sources identified |
| Capture current pages | `capture` | `data.published == true` and `data.crawl.complete == true` (files optional) |
| Capture pages + linked files | `sync` | Requested resources acquired, or partial coverage reported with `gaps` and `excluded` |
| Fill archive gaps | `fetch` | Selected resources acquired, or remaining failures reported |
| Apply reviewed archive changes | `change diff` → `change apply` | Reviewed resource decisions and file actions recorded |

First capture/sync requires an existing `--root DIR` and a course URL (or course ID + `--site`):

```bash
uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" sync \
  https://learn.example.edu/ultra/courses/_123_1/outline --root DIR

uv run "<SKILL_ROOT>/scripts/blackboard_cli.py" capture \
  _123_1 --site https://learn.example.edu --root DIR
```

Subsequent `fetch --root DIR` and offline commands reuse the archive's stored site context (offline inspection needs no browser or course argument).

## 2. Prepare browser access

Protected requests use a signed-in `ego-browser`, `browser-use`, or `kimi-webbridge` session. Pin the backend with `--browser-backend` on `capture`/`sync`/`fetch`, or with `BLACKBOARD_BROWSER_BACKEND` for any protected command (including `request get`). Read [`references/authentication.md`](references/authentication.md) for profile/login recovery and [`references/site-configuration.md`](references/site-configuration.md) for optional services or trusted hosts.

## 3. Execute and verify coverage

- For a first full archive, inspect `status`, `files`, and `validate`.
- Evaluate completion against the requested scope: full acquisition requires `data.coverage.complete == true`, while unrelated gaps do not block a targeted resource task.
- You MUST NOT report complete acquisition while `data.gaps` is non-empty, or count `data.excluded` or a zero exit code as acquired files, because targeted or partial runs can exit `0` while leaving unacquired items in `data.gaps`. Report `data.coverage`, `data.gaps`, and `data.excluded` separately, and verify registered paths and `present` via `files`.
- Paginate `files` JSON listings until `data.next_offset` is `null`. Page hierarchy and file provenance rules live in [`references/hierarchy-sync.md`](references/hierarchy-sync.md).
- On `blackboard.browser_session_required`, repair login in the same browser profile and run the command in `errors[].solution`. For interrupted runs, damaged state, or caption gaps, read [`references/archive-state.md`](references/archive-state.md).

## 4. Reviewed archive changes

1. Run `change diff --root DIR` to inspect page changes, file hashes, local edits, and gaps; compare actual file content before selecting files to keep.
2. Read [`references/change-plan.md`](references/change-plan.md) before authoring or applying a plan.
3. Preview via `change apply PLAN.json --root DIR --dry-run`, then apply within the user's authorized scope.
4. You MUST NOT delete local files automatically when an upstream source disappears or apply a change plan outside the user's authorized scope, because local files may hold annotations or revisions that cannot be re-acquired; review source withdrawals via `change diff` and remove files only through an authorized `change apply` plan. Run `fetch` only when the task also requires acquiring new files.

## CLI contract

Output schema, exit codes, and preview semantics live in [`SPEC.md#results`](SPEC.md#results); check `--help` for additional flags. Use `request get PATH --root DIR` for raw site-relative JSON reads against a captured archive. Coursework submission, grading, and citation resolution stay with the calling workflow.
