# Blackboard

Archive Blackboard Learn course pages and linked files.
Keep each file linked to its source page, report missing resources, and preserve earlier file versions.

This repository ships an agent skill and a Python CLI.
The caller supplies a signed-in browser session for cookie reads; crawls, LTI handshakes, downloads, and grades run over HTTP.

## Install the skill

Install Node.js and npm first, then add the skill in your project directory:

```bash
npx skills@latest add Lutra-Fs/blackboard-skill --skill blackboard
```

Select your agent when prompted.
The [skills CLI](https://github.com/vercel-labs/skills) installs into the current project by default.
To install globally for Codex, pass `--agent codex --global`:

```bash
npx skills@latest add Lutra-Fs/blackboard-skill --skill blackboard --agent codex --global
```

In Codex, give `$blackboard` a course URL and an archive directory:

```text
Use $blackboard to pull https://learn.example.edu/ultra/courses/_123_1/outline
into ~/course-archive using my signed-in browser.
```

To update the skill later, run `npx skills@latest update blackboard`.
Install the browser tool separately.

## Prepare the runtime

| Requirement | Purpose |
|---|---|
| `uv` | Resolves Python 3.11+ and the CLI's PEP 723 dependencies (`httpx`, `yt-dlp`, `filelock`) on first `uv run`. |
| `ego-browser` | Supplies signed-in session cookies via CDP for protected HTTP requests. |

Without `uv`, install `requirements-dev.txt` into a Python 3.11+ virtualenv on macOS or Linux.
YouTube and TED captions use `yt-dlp` from the CLI environment, falling back to `yt-dlp` on `PATH`.
Live checks targeted a single Blackboard Learn deployment and do not guarantee compatibility with every institutional configuration.

## Quick start

Run commands from a checkout and place the archive outside the repository:

```bash
mkdir -p ../course-archive
uv run scripts/blackboard_cli.py pull \
  https://learn.example.edu/ultra/courses/_123_1/outline \
  --root ../course-archive
```

If you pass a bare course ID on the first `pull`, also pass `--site https://learn.example.edu`.
Inspect the archive offline:

```bash
uv run scripts/blackboard_cli.py status --root ../course-archive
uv run scripts/blackboard_cli.py files --root ../course-archive --format paths
uv run scripts/blackboard_cli.py validate --root ../course-archive
```

To see every verb, option, and exit code, run `uv run scripts/blackboard_cli.py --help` or `<verb> --help`.

## Documentation

| When you need to... | Read |
|---|---|
| Run the workflow as an agent | [SKILL.md](SKILL.md) |
| Check domain terms and vocabulary | [GLOSSARY.md](GLOSSARY.md) |
| Check system scope and contract invariants | [SPEC.md](SPEC.md) |
| Report an issue, send a patch, or edit docs | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Check architectural decisions and trade-offs | [docs/adr/](docs/adr/) |

## Do the offline tests

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/pyrefly check
```

The test suite uses synthetic responses and temporary archives without browser or network access.
CI runs tests, static checks, link/CLI doc checks, and secret scanning on Linux (Python 3.11).

## License

Copyright (C) 2026 Lutra-Fs and blackboard-skill contributors.

This project uses the GNU General Public License version 3 only (`GPL-3.0-only`).
See [LICENSE](LICENSE) for the full text.
Acquired course material keeps its own rights.
