# Archive state and recovery

## Continue or retry

Read this section after an interrupted operation or a resource failure.

Use current command output first, inspect `status` when facts are missing or stale, and run the command in `errors[].solution` when recovery instructions are given.

| Need | Action |
|---|---|
| Get missing or failed resources in the default scope | Run `fetch --root DIR`. Completed files stay reusable. |
| Retry selected resources | Add `--asset ID` (repeatable). |
| Recheck a completed resource | Add `--refresh`. Earlier versions stay available. |
| Retry an unavailable or excluded resource | Apply a `fetch` decision first. Read [change plans](change-plan.md). |
| Restore protected access | Read [authentication](authentication.md). |

- A new acquisition failure can leave partial coverage and a nonzero exit code while preserving completed files; unfinished runs recover on the next `fetch`.
- When a non-authentication attachment revision probe fails, `fetch` reuses the local file and sets `revision_check_skipped: true` on the result row.
- Confirmed `unavailable` resources remain in `data.gaps`, whereas `exclude` decisions appear separately in `data.excluded`.
- Read commands and `--dry-run` previews never run recovery actions.
- Gap entries report `asset_id`, `decision`, `reason`, `source_pages`, and `last_error` (`error_code` and `message` when available) to guide a retry, replacement, or `unavailable` decision.

## State ownership

Read this section when archive identity or registered state is missing or damaged.

- Keep each archive bound to its original site and course; if identity or `_blackboard/state.json` is damaged, restore a complete archive or capture into a new course directory.
- Maintain file registrations and resource decisions through the CLI. Incomplete capture preserves the previous published snapshot, and a withdrawn upstream source leaves local files intact (see [change plans](change-plan.md) for reviewed deletion).
- `validate` checks both archive integrity and acquisition coverage: `metadata_ok` can be `true` with empty `issues` while missing acquisitions still fail validation (exit `1`). Missing registered files, pending attempts, and damaged identity remain integrity errors (exit `3`).

## Caption gaps

Read this section when YouTube or TED captions are missing.

Acquisition requests source-provided English captions via `yt-dlp`. Check the resource's `status` first, then inspect `video.json` (located via `files`) when `no-captions` was recorded; its `caption_probe` holds `checked_at`, available language tags, and `reason`.

| Field and value | Meaning and next action |
|---|---|
| `status: "no-captions"` | Check completed without a transcript and published `video.json`; counts as settled in `coverage` (not in `data.gaps`). Inspect `caption_probe.reason` below. |
| `caption_probe.reason: "no-tracks"` | The source advertised no caption tracks at `checked_at`. |
| `caption_probe.reason: "no-requested-language"` | The source advertised tracks, but none matched English (`en` / regional variants). |
| `status: "failed"` | Acquisition or advertised-track download failed (`video.json` is not published and the item stays in `data.gaps`). Inspect the returned error or `last_error`, fix the cause (pass `--youtube-cookies-browser BROWSER` for gated/bot-checked videos; re-run with `uv run --upgrade` when the error points at an outdated `yt-dlp`), then retry. |

After fixing a failure, retry with `fetch --root DIR --asset ID`. A new snapshot rechecks `no-captions` items automatically; to recheck within the same snapshot, run `fetch --root DIR --asset ID --refresh`.
