## Agent skills

### Issue tracker

Issues and specs are tracked in GitHub Issues (`Lutra-Fs/blackboard-skill`) via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five default triage labels verbatim (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`) with no remapping.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily). See `docs/agents/domain.md`.

## Repository contracts

- System scope and external invariants: [SPEC.md](SPEC.md).
- Contribution, review, and document ownership rules: [CONTRIBUTING.md](CONTRIBUTING.md).
- Before committing, run the hooks in [.pre-commit-config.yaml](.pre-commit-config.yaml) (`prek run --all-files`) and `.venv/bin/pytest -q`.
