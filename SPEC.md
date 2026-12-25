# Acquisition contract

Blackboard gets course pages, their hierarchy, and linked resources.
The caller handles authentication and interprets the acquired content.
Coursework submission, grades, and independent bibliographic acquisition are outside this contract.

Read [SKILL.md](SKILL.md) for the runtime workflow and `references/*.md` for authentication, recovery, and change-plan rules.

## Terms

Use these terms in code descriptions, documents, and contributions.
Use exact command names and JSON keys when you refer to the CLI.
Read [SKILL.md](SKILL.md) and `references/*.md` for runtime resource, archive, gap, exclusion, and plan terms.

| Term | Meaning |
|---|---|
| Snapshot | A published record of captured course pages and hierarchy. |
| Capture | Page acquisition and enumeration before snapshot publication. |
| Coverage | The reported state of resources within the requested scope. |

## Results

The default output is one schema-v2 JSON envelope on stdout.
Progress messages go to stderr.
On errors, non-default `--format` modes still write a JSON envelope to stderr.

`validate` checks registered files even when a resource decision changes its scope.
A decision cannot hide a missing or damaged registered file.

Run `python3 scripts/blackboard_cli.py --help` for exit codes and `<command> --help` for `--format` and `--dry-run` behavior.
