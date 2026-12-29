# Acquisition contract

Blackboard gets course pages, their hierarchy, and linked resources.
The caller handles authentication and interprets the acquired content.
Coursework submission, grades, and independent bibliographic acquisition are outside this contract.

Read [SKILL.md](SKILL.md) for the runtime workflow, operational rules, and terms.

## Terms

Use these terms in code descriptions, documents, and contributions.
Use exact command names and JSON keys when you refer to the CLI.

| Term | Meaning |
|---|---|
| Snapshot | A published record of captured course pages and hierarchy. |
| Pull | One `pull` invocation: page acquisition, then file acquisition, or one phase when narrowed by `--pages-only` or `--files-only`. |
| Capture | Page acquisition and enumeration before snapshot publication. |
| Coverage | The reported state of resources within the requested scope. |
| Gap | A required resource that is not locally available; `unavailable` stays a gap. |
| Exclusion | A resource moved out of scope by an `exclude` decision; reported in `excluded`. |

## Results

The default output is one schema-v2 JSON envelope on stdout.
Progress messages go to stderr.
On errors, non-default `--format` modes still write a JSON envelope to stderr.

`validate` checks registered files even when a resource decision changes its scope.
A decision cannot hide a missing or damaged registered file.

## Changes

`status --diff` reports review facts without modifying the archive; `--verify-cloud` hashes iCloud dataless files to detect local edits.
`decide --asset ID --decision fetch|unavailable|exclude --reason TEXT` records one decision per resource.
`rm PATH [PATH ...] --reason TEXT` removes reviewed registered local files.
`rm` refuses a file whose local content or dataless size differs from its registered digest unless `--force` is passed.
`rm` refuses the last file of an active planned resource unless `--exclude-superseded` is passed.
Both write commands support `--dry-run`, reject a stale `--snapshot` with exit `3`, and return updated `coverage`, `gaps`, and `excluded`.

Run `uv run scripts/blackboard_cli.py --help` for exit codes and `<verb> --help` for `--format` and `--dry-run` behavior.
