# Blackboard

Archive Blackboard Learn course pages and linked files.
Keep each file connected to its source page.
Report missing resources and preserve earlier file versions.

This repository contains an agent skill and a Python CLI.
The caller supplies a signed-in browser for protected requests.

## Install the skill

Install Node.js and npm before you use the skills CLI.
Use this command in your project directory:

```bash
npx skills@latest add Lutra-Fs/blackboard-skill --skill blackboard
```

Select your agent when the installer asks.
The [skills CLI](https://github.com/vercel-labs/skills) installs the skill in the current project by default.
For Codex in all projects, use this command:

```bash
npx skills@latest add Lutra-Fs/blackboard-skill --skill blackboard --agent codex --global
```

In Codex, give `$blackboard` a course URL and an archive directory:

```text
Use $blackboard to sync https://learn.example.edu/ultra/courses/_123_1/outline
into ~/course-archive using my signed-in browser.
```

To update the skill, run `npx skills@latest update blackboard`.
The installer includes scripts and reference documents.
Install a browser tool separately.

## Prepare the runtime

| Requirement | Use |
|---|---|
| `uv` | Run `uv run scripts/blackboard_cli.py`. It resolves Python 3.11+ and the declared dependencies (`httpx`, `yt-dlp`, `filelock`) into a cached environment on first use. |
| `ego-browser` | Send protected requests through a signed-in browser. |

Without `uv`, use Python 3.11 or later on macOS or Linux and install `requirements-dev.txt` into a virtualenv.
The CLI declares its runtime dependencies in `scripts/blackboard_cli.py` (PEP 723); `requirements-dev.txt` mirrors them for pip.
Offline read commands (`status`, `files`, `validate`, `change diff`) need only the standard library.
Other commands report a missing dependency when the operation needs it.
YouTube and TED captions run `yt-dlp` from that environment, falling back to a `yt-dlp` binary on `PATH`.
Each site needs its own configuration and verification.
See [recorded evidence](SOURCES.md) for the limits of previous live checks.

## Use the CLI

Use these commands from a repository checkout.
Replace the example URL with your course URL.
Make the archive outside the repository:

```bash
mkdir -p ../course-archive
uv run scripts/blackboard_cli.py capture \
  https://learn.example.edu/ultra/courses/_123_1/outline \
  --root ../course-archive
```

When capture publishes a full snapshot, get its linked resources:

```bash
uv run scripts/blackboard_cli.py fetch \
  --root ../course-archive
```

Examine the archive without a browser:

```bash
uv run scripts/blackboard_cli.py status --root ../course-archive
uv run scripts/blackboard_cli.py files --root ../course-archive --format paths
uv run scripts/blackboard_cli.py validate --root ../course-archive
```

For a course ID, supply `--site https://learn.example.edu` on the first capture.
Later commands use the site recorded in the archive.
Use `uv run scripts/blackboard_cli.py --help` to see available commands.
Use each command's `--help` to read its options.

## Find the instructions

| Task | Document |
|---|---|
| Choose an operation and examine completion | [Agent workflow](SKILL.md) |
| Interpret contract terms and the result envelope | [Acquisition contract](SPEC.md) |
| Restore browser access | [Authentication](references/authentication.md) |
| Continue interrupted work or examine caption gaps | [Archive recovery](references/archive-state.md) |
| Review resource decisions or remove an old file | [Change plans](references/change-plan.md) |
| Configure reading-list or Panopto services | [Site configuration](references/site-configuration.md) |
| Report a problem or hand over a contribution | [Contributing](CONTRIBUTING.md) |

## Do the offline tests

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/pyrefly check
```

Tests use synthetic responses and temporary archives.
The suite operates without course access, browser sessions, or credentials.
Documentation links and CLI examples are checked by `python .github/scripts/check_docs.py`, which CI and the `pre-commit` hooks run.
Development dependencies include the tools for TED contract tests.
CI runs the suite on Linux (Python 3.11) alongside secret scanning.

## License

Copyright (C) 2026 Lutra-Fs and blackboard-skill contributors.

The project uses the GNU General Public License version 3 only (`GPL-3.0-only`).
See [LICENSE](LICENSE) for the license text.
The license covers this project's code and documentation.
Acquired course material keeps its own rights.
