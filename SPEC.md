# Acquisition contract

Blackboard archives course pages, their hierarchy, and linked resources.
The caller supplies authentication and interprets the acquired content.
Coursework submission, grades, and independent bibliographic acquisition stay outside this contract.

- For agent runtime rules and verb routing, read [SKILL.md](SKILL.md).
- For exact verbs, flags, and exit codes, run `uv run scripts/blackboard_cli.py --help` and `<verb> --help`.

## Terms

Use these terms in code, documentation, and contributions.
Use exact command names and JSON keys when referring to the CLI.

| Term | Meaning |
|---|---|
| Snapshot | A published record of captured course pages and hierarchy. |
| Capture | Page acquisition and enumeration before snapshot publication. |
| Coverage | The reported state of resources within the requested scope. |
| Gap | A required resource that is not locally available; `unavailable` stays a gap. |
| Exclusion | A resource moved out of scope by an `exclude` decision; reported in `excluded`. |

## Output invariants

Default output is one schema-v2 JSON envelope on stdout.
Progress messages go to stderr.
When an error occurs, non-default `--format` modes write the JSON envelope to stderr.

## Integrity invariants

`validate` checks every registered file even when a resource decision changes scope.
A resource decision cannot hide a missing or damaged registered file.

## Change invariants

Change inspection reads the archive without modifying it.
Write operations require an explicit review reason and support `--dry-run` preview without modifying state.
During `--dry-run`, returned `coverage`, `gaps`, and `excluded` reflect the current unchanged archive; committed writes return the updated values.
When a caller pins a snapshot that no longer matches the published archive, write operations fail with exit `3`.
File removal protects locally modified files unless the caller overrides explicitly after review.
File removal protects the last registered file of an active planned resource unless the caller excludes that resource.
