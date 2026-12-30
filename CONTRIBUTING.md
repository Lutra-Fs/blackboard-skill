# Contributing

Give a verified problem report, a minimal reproduction, compatibility evidence, documentation, or a patch.
A useful report is a contribution even when its code does not become part of the project.
The maintainer selects requests to accept.

## Choose the contribution

Keep work within the [acquisition contract](SPEC.md).
For a focused fix or document correction, open an issue or pull request (PR).
A patch is optional for a problem report.
For a new backend, archive format, or acquisition scope, discuss the expected behavior first.
Keep each PR focused on one problem.

## Hand over the task

Give the next contributor:

1. Task, acceptance conditions, and related issue or commit links.
2. Actual and expected results with a minimal synthetic reproduction.
3. Implementation choice and tradeoff for a patch.
4. Verification commands, observed results, unverified cases, failed attempts, and remaining work.

For bugs, include Python version, OS, browser backend, and error code.
Separate live checks from offline tests.
Make reproductions work without institutional access.

## Supply agent context

Agent-assisted contributions are welcome.
The submitter owns the handoff and verification claims.
Task prompts and shared conversations are optional.
Before publishing, remove private data and mark removals `[REDACTED]`.
Before sharing a conversation, get contributor confirmation.
If omitted, put needed context in the PR.
Verify conversation claims against current code and tests.
Use PR comments for new evidence and decisions.

## Expect maintainer takeover

The maintainer can merge, modify, partly use, take over, or independently implement a contribution.
The maintainer can replace all code in the original patch.
Takeover does not require repeated revision requests to the contributor.

At takeover, the maintainer records that decision in the issue or PR.
When work is completed, the maintainer records the outcome and a link to the final implementation.
Adopted problem reports, reproductions, and verification keep contributor credit and source links.
Use `Co-authored-by` only for actual joint authorship.
Record other contributions as reporting, reproduction, or verification credit.

## Do checks

Use the [offline test instructions](README.md#do-the-offline-tests).
Add a focused regression test when behavior changes.
Document changes need no new tests.
Keep tests independent of live browsers and network access.
Update the owning document when behavior changes (see [Document ownership](#document-ownership)).
CI enforces Conventional Commits on PR titles in [.github/workflows/conventional-commits.yml](.github/workflows/conventional-commits.yml).
The same validator, [.github/scripts/check_conventional_commit.py](.github/scripts/check_conventional_commit.py), checks local commit messages through the `commit-msg` hook.

## Write readable documents

Use [ASD-STE100 Issue 9](https://www.asd-ste100.org/assets/files/ASD-STE100_ISSUE9.pdf) for technical English.
Use approved dictionary meanings and consistent terms from [GLOSSARY.md](GLOSSARY.md).
Use exact identifiers for commands, options, paths, and JSON keys.
Use short sentences and active instructions.
Keep procedural sentences within 20 words and descriptive sentences within 25 words.
Put one instruction in each sentence.
Put a condition before its action.
Keep each paragraph on one topic.

### Document ownership

Keep each fact in one authoritative place instead of copying flag lists across Markdown files:

| Owner | Scope |
|---|---|
| CLI `--help` / `<verb> --help` | Exact verbs, flags, defaults, and exit codes. |
| [GLOSSARY.md](GLOSSARY.md) | Domain terms and `_Avoid_` vocabulary rules (no implementation details). |
| [SPEC.md](SPEC.md) | System scope and external contract invariants. |
| [SKILL.md](SKILL.md) | Agent verb routing and operational rules. |
| [README.md](README.md) | Installation, runtime setup, quick-start examples, and document pointers. |
| `docs/adr/` | Hard-to-reverse architectural trade-offs and their rationale. |

When linking to another document, state the condition that makes it useful.
Run `python .github/scripts/check_docs.py` to validate local links and CLI examples.
The checker lives in [.github/scripts/check_docs.py](.github/scripts/check_docs.py); CI runs it on every push and pull request.
Install the hooks with `prek install` or `pre-commit install` to run all repository checks before each commit.
See [.pre-commit-config.yaml](.pre-commit-config.yaml).
Before submission, verify that each link points to the correct content.
Test non-`blackboard_cli.py` shell commands manually because the automated check only parses `blackboard_cli.py` examples.

## Protect private information

Use example domains, invented identifiers, and synthetic course responses.
Keep credentials, cookies, meeting access links, real course content, and personal configuration outside public contributions.
Replace private URLs and local paths before you share command output.
Examine prompts, attachments, and conversation links as well as patches.

CI runs `gitleaks` automatically on pushes and pull requests in [.github/workflows/tests.yml](.github/workflows/tests.yml).

Examine personal information and course content separately.
A secret scanner does not detect every private detail.
Deleted files can stay in Git history.
Keep private recovery backups outside the repository and published artifacts.

Contributions use this repository's `GPL-3.0-only` license.
