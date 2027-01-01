# Acquisition contract

Blackboard archives course pages, their hierarchy, and linked **Resources** (plus opt-in read-only personal grades, feedback, rubrics, and submitted files via `pull --kind grades`).
The caller supplies authentication and interprets the acquired content.
Submitting coursework, modifying grades, and independent bibliographic acquisition stay outside this contract.

- For domain terms and vocabulary rules, read [GLOSSARY.md](GLOSSARY.md).
- For agent runtime rules and verb routing, read [SKILL.md](SKILL.md).
- For exact verbs, flags, and exit codes, run `uv run scripts/blackboard_cli.py --help` and `<verb> --help`.

## Output invariants

Default output is one schema-v2 JSON envelope on stdout.
Progress messages go to stderr.
When an error occurs, non-default `--format` modes write the JSON envelope to stderr.

## Integrity invariants

`validate` checks every registered **File** even when a **Decision** changes **Resource** scope.
A **Decision** cannot hide a missing or damaged registered **File**.
A `complete` **Run Outcome** reflects only the items attempted in that command, never archive-wide **Coverage**.

## Change invariants

Change inspection reads the **Course Archive** without modifying it.
Write operations require an explicit review reason and support `--dry-run` preview without modifying state.
During `--dry-run`, returned **Coverage**, **Gaps**, and **Exclusions** reflect the unchanged **Course Archive**; committed writes return updated values.
When a caller pins a **Snapshot** that no longer matches the published archive, write operations fail with exit `3`.
**File** removal protects locally modified **Files** unless the caller overrides explicitly after review.
**File** removal protects the last registered **File** of an active planned **Resource** unless the caller excludes that **Resource**.
