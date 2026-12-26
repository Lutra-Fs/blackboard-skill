#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "httpx>=0.28,<1",
#   "yt-dlp",
#   "filelock>=3.16,<4",
# ]
# ///
"""Public Blackboard CLI entrypoint.

The inline script metadata above (PEP 723) lists the runtime dependencies, so
``uv run scripts/blackboard_cli.py --help`` resolves them into an ephemeral
environment on first use. A virtualenv that installed ``requirements-dev.txt``
works too; ``python3`` without those packages keeps offline commands usable and
reports the missing dependency when an operation needs it.
"""
import sys

if sys.version_info < (3, 11):
    sys.stderr.write(
        'blackboard: Python 3.11+ required (running %s); use `uv run scripts/blackboard_cli.py`\n'
        % sys.version.split()[0]
    )
    raise SystemExit(4)

from blackboard.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
