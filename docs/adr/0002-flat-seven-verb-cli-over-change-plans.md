# Flat seven-verb CLI over JSON change plans

The CLI exposes seven flat verbs (`pull`, `status`, `files`, `validate`, `decide`, `rm`, `get`) and declarative review writes instead of a nested `change apply PLAN.json` schema. In blinded ablation runs, agents without extra schema documentation spent 8–11 trial-and-error retries discovering the JSON plan format and still misreported **Coverage**; after switching to self-discoverable CLI verbs and `--help` contracts, even a minimal prompt completed the same tasks with zero CLI retries.

## Considered Options

- **Keep `change apply PLAN.json` with reference docs**: Allows multi-**Resource** and multi-**File** edits in a single atomic file, but shifts schema complexity onto prompts and causes high retry rates whenever prose is omitted or compressed.
- **Collapse further into 4–5 modal verbs**: Reduces verb count, but turns inspection and listing flags into modal flag soup (`status` vs `files` vs `validate`).

## Consequences

- CLI `--help` and `<verb> --help` act as the single source of truth for flags and exit codes; Markdown docs no longer duplicate command schemas.
- Reviewing multiple **Decisions** and **File** removals takes separate `decide` and `rm` calls guarded by `--snapshot` instead of one batch file.
