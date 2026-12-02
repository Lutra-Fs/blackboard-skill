# Change plans

Read this document before authoring or applying resource decisions and file actions.

## Examine the evidence

Run `change diff --root DIR` to inspect:

- `base_snapshot` and `pages` changes from `before_snapshot`.
- `source_pages` paths and attachment URLs.
- All kept registered file versions, with original `sha256`, `current_sha256`, and `locally_modified` flags.
- Resource `gaps`, `excluded`, and `pending_file_cleanup`.

For a legacy archive without snapshot history, `before_snapshot` and `pages` are `null`. For a known first capture, the baseline is empty and its nodes appear as additions. Read actual page and file content to decide whether a revision replaces or complements an earlier version.

## Write the plan

Replace every placeholder below with reviewed values and actual `current_sha256` hashes from `change diff`:

```json
{
  "version": 1,
  "base_snapshot": "value from change diff",
  "resources": [
    {
      "asset_id": "known resource ID",
      "decision": "unavailable",
      "reason": "The source link is broken. No usable alternative exists."
    }
  ],
  "files": [
    {
      "old": {"path": "Week01/old.pdf", "sha256": "actual 64-digit lowercase SHA-256"},
      "new": {"path": "Week01/new.pdf", "sha256": "actual 64-digit lowercase SHA-256"},
      "action": "remove_old",
      "reason": "The new revision covers the old material. The old file has no unique annotations."
    }
  ]
}
```

`resources` and `files` are optional arrays; supply at least one entry, give every entry a nonempty `reason`, and omit unchanged items.

### Resource decisions

| Decision | Effect |
|---|---|
| `fetch` | Restore normal acquisition attempts on the next fetch. |
| `unavailable` | Keep the requirement as a gap and skip routine acquisition attempts. |
| `exclude` | Place the resource outside scope and report it in `excluded`. |

A new decision replaces the previous one. Both `--asset` selection and `--refresh` honor `unavailable` and `exclude`; apply `fetch` first to retry a decided resource. Use decisions only when evidence supports the individual resource (for global login failures, restore browser authentication instead).

### File actions

| Action | Effect |
|---|---|
| `keep_both` | Keep both files and record the review. |
| `remove_old` | Remove the reviewed old file and keep the new file. |

Both `old` and `new` references require registered paths relative to the course archive and reviewed actual 64-digit lowercase SHA-256 hashes. The `new` file must already exist on disk and pass validation for `remove_old`; the CLI validates all deletion entries before modifying files.

If `remove_old` replaces a file of an active (planned) resource with a file owned by another resource, set a non-`fetch` decision (typically `exclude`) on the superseded resource in the plan or beforehand; otherwise `change apply` rejects the plan and future fetches would re-acquire it. Kept replacements for the same resource stay reusable.

## Preview and apply

Replace `<SKILL_ROOT>` with this skill's directory:

```bash
python3 "<SKILL_ROOT>/scripts/blackboard_cli.py" change apply plan.json --root DIR --dry-run
python3 "<SKILL_ROOT>/scripts/blackboard_cli.py" change apply plan.json --root DIR
```

- You MUST NOT run `change apply` with `remove_old` without comparing actual file content, previewing with `--dry-run`, and staying within the user's authorized scope, because `remove_old` permanently deletes local files that may carry annotations or unique content.
- `change apply` runs offline, recording decisions and performing local file actions only. A stale snapshot or file hash blocks execution (exit `3`); run the command in `errors[].solution` to refresh `change diff`.
- Recover unfinished acquisitions with `fetch` before applying a new plan. If file cleanup fails mid-batch, fix the filesystem error and rerun the exact same `change apply` plan; the error reports `completed` and `pending` entries, and rerunning finishes cleanup without downloading resources.
