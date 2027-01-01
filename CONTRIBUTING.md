# Contributing

Keep contributions inside the [acquisition contract](SPEC.md) and focused on one problem per pull request (PR).
For a new backend, archive format, or acquisition scope, open an issue to align on expected behavior before coding.

## Hand over a task or patch

Include:

1. Goal, acceptance criteria, and any related issue or commit links.
2. Actual vs. expected behavior with a minimal offline synthetic reproduction.
3. Key implementation choice or trade-off (when proposing a patch).
4. Verification commands run, observed outcomes, and any unverified live cases.

For bugs, include Python version, OS, and error code.
Agent-assisted contributions are welcome; the submitter owns verification of every claim against current code and tests.

## Checks

Set up the offline test environment (uses synthetic responses and temporary archives with no browser or network access):

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/pyrefly check
```

Install local hooks via `prek install` (see [.pre-commit-config.yaml](.pre-commit-config.yaml)).
Add a focused offline regression test when behavior changes; keep tests independent of live browsers and networks.
CI validates Conventional Commits, types (`pyrefly`), lint (`ruff`), dead code (`vulture`), imports, docs, privacy hygiene, and secrets (`gitleaks`).

## Document ownership

Keep each fact in one authoritative place instead of duplicating flag lists across Markdown files:

| Owner | Scope |
|---|---|
| CLI `--help` / `<verb> --help` | Exact verbs, flags, defaults, and exit codes. |
| [GLOSSARY.md](GLOSSARY.md) | Domain terms and `_Avoid_` vocabulary rules (no implementation details). |
| [SPEC.md](SPEC.md) | System scope and external contract invariants. |
| [SKILL.md](SKILL.md) | Agent verb routing and operational rules. |
| [README.md](README.md) | Installation, runtime setup, quick-start examples, and document pointers. |
| `docs/adr/` | Hard-to-reverse architectural trade-offs and their rationale. |

Write docs in ASD-STE100 using exact CLI identifiers and `GLOSSARY.md` terms.
When adding a non-`blackboard_cli.py` shell command, test it manually because `check_docs.py` only parses `blackboard_cli.py` examples.

## Privacy

Use synthetic domains (`learn.example.edu`), invented IDs (`_123_1`), and generic course codes (`COURSE101`) in every test, doc, issue, and PR.
Automated scanners (`check_privacy.py` and `gitleaks`) cannot detect every personal or course-content detail: review prompts, logs, and screenshots before sharing, and keep real course archives outside the repository.

Contributions use this repository's `GPL-3.0-only` license.
