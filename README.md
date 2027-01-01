# Blackboard

Archive Blackboard Learn course pages and linked files.
Keep each file linked to its source page, report missing resources, and preserve earlier file versions.

This repository ships an agent skill and a Python CLI.
The caller supplies a signed-in browser session for cookie reads; crawls, LTI handshakes, downloads, and grades run over HTTP.

## Install

Add the skill with the [skills CLI](https://github.com/vercel-labs/skills):

```bash
npx skills@latest add Lutra-Fs/blackboard-skill --skill blackboard
```

Pass `--agent codex --global` for a global Codex install, and run `npx skills@latest update blackboard` to update.

## Runtime

| Requirement | Purpose |
|---|---|
| `uv` | Resolves Python 3.11+ and PEP 723 dependencies (`httpx`, `yt-dlp`, `filelock`) on first `uv run`. |
| `ego-browser` | Supplies signed-in session cookies via CDP for protected HTTP requests. |

Without `uv`, install `requirements-dev.txt` into a Python 3.11+ virtualenv on macOS or Linux.
Live checks targeted a single Blackboard Learn deployment and do not guarantee compatibility with every institutional configuration.

## Quick start

Run commands from a checkout and place the archive outside the repository:

```bash
mkdir -p ../course-archive
uv run scripts/blackboard_cli.py pull \
  https://learn.example.edu/ultra/courses/_123_1/outline \
  --root ../course-archive
```

Pass `--site https://learn.example.edu` when the first `pull` uses a bare course ID.
Inspect the archive offline:

```bash
uv run scripts/blackboard_cli.py status --root ../course-archive
uv run scripts/blackboard_cli.py files --root ../course-archive --format paths
uv run scripts/blackboard_cli.py validate --root ../course-archive
```

Run `uv run scripts/blackboard_cli.py --help` or `<verb> --help` for all verbs, flags, and exit codes.

## Documentation

| When you need to... | Read |
|---|---|
| Run the workflow as an agent | [SKILL.md](SKILL.md) |
| Check domain terms and vocabulary | [GLOSSARY.md](GLOSSARY.md) |
| Check system scope and contract invariants | [SPEC.md](SPEC.md) |
| Run offline tests, send a patch, or edit docs | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Check architectural decisions and trade-offs | [docs/adr/](docs/adr/) |

## License

Copyright (C) 2026 Lutra-Fs and blackboard-skill contributors.

Licensed under `GPL-3.0-only`. See [LICENSE](LICENSE).
Acquired course material keeps its own rights.
