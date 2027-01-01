## Agent skills

### Issue tracker

Issues and specs are tracked in GitHub Issues (`Lutra-Fs/blackboard-skill`) via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five default triage labels verbatim (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`) with no remapping.

### Domain docs

Single-context layout: read [GLOSSARY.md](GLOSSARY.md) and relevant [docs/adr/](docs/adr/) files before exploring or editing.
Use `GLOSSARY.md` terms in issues, proposals, and tests; avoid `_Avoid_` synonyms and flag any ADR contradiction explicitly instead of overriding it silently.

## Repository contracts

- System scope and external invariants: [SPEC.md](SPEC.md).
- Contribution, review, and ASD-STE100 doc ownership rules: [CONTRIBUTING.md](CONTRIBUTING.md).
- Before committing, run the hooks in [.pre-commit-config.yaml](.pre-commit-config.yaml) (`prek run --all-files`) and `.venv/bin/pytest -q`.
