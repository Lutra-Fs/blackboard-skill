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

`change diff` reports review facts without modifying the archive.
`change decide --asset ID --decision fetch|unavailable|exclude --reason TEXT` records one decision per resource.
`change remove-file --path REL --sha256 HEX --reason TEXT` removes one reviewed local file, with an optional reviewed `--replaced-by REL --replaced-by-sha256 HEX`.
Both write commands support `--dry-run`, reject a stale `--snapshot` with exit `3`, and return updated `coverage`, `gaps`, and `excluded`.

Run `uv run scripts/blackboard_cli.py --help` for exit codes and `<command> --help` for `--format` and `--dry-run` behavior.
