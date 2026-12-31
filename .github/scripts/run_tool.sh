#!/bin/sh
# Run a development tool from the repository's .venv when it is installed
# there (the versions requirements-dev.txt pins), otherwise through
# `uv run --no-project --with-requirements requirements-dev.txt`.
# Used by the pre-commit hooks so a fresh clone without .venv still lints.
set -eu
tool=$1
shift
if [ -x ".venv/bin/$tool" ]; then
    exec ".venv/bin/$tool" "$@"
fi
exec uv run --no-project --with-requirements requirements-dev.txt "$tool" "$@"
