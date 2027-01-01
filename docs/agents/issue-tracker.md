# Issue tracker: GitHub

Track issues and specs in `Lutra-Fs/blackboard-skill` with `gh`.

## Guardrails and quirks

- **Target repo**: Before the first `gh issue create` in a session, run `gh repo view --json nameWithOwner` and confirm the target with the user if it is not their repo (forks can default to upstream).
- **Sub-issues and blocking**: Prefer GitHub native sub-issues and issue dependencies (`blocked-by`) over body text. Fall back to `Part of #<parent>` or `Blocked by: #<n>` only when unavailable. Count open blockers via `.issue_dependencies_summary.blocked_by`, because `gh issue view --json blockedBy` also returns closed blockers.
- **Close quirk**: Post the closing comment with `gh issue comment` before `gh issue close`. On an already-closed issue, `gh issue close --comment` drops the comment and still exits 0.
- **PRs as a request surface**: no. (`/triage` reads this flag.)
- **Bare `#N` references**: GitHub shares one number space for issues and PRs. Check `gh pr view <n>` first, then fall back to `gh issue view <n>`.
- **Privacy**: Never put real university names, institutional domains, course codes, or student details in GitHub issues or PRs; use synthetic placeholders (`learn.example.edu`, `_123_1`, `COURSE101`).
