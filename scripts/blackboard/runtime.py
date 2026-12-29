"""Single subprocess boundary for every external command the skill runs.

``CommandRunner.run`` raises; ``run_cli`` returns results (used by the ego-browser
backend). Child environments are sanitized once here so external interpreters
never inherit this project's ``PYTHONPATH``/``PYTHONHOME``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import NamedTuple

from .archive_io import AcquisitionError


class CommandExecutionError(AcquisitionError):
    """Raised by the single subprocess boundary on launch, timeout, or exit failure."""


class CliResult(NamedTuple):
    """One completed (or failed) CLI invocation."""

    returncode: int
    stdout: str
    stderr: str


def _clean_child_env() -> dict[str, str]:
    """Environment for external binaries: drop interpreter-leaking variables.

    A child Python that inherits this venv's ``PYTHONPATH`` (e.g. Homebrew's yt-dlp
    Python 3.14 against a 3.11 venv) mixes pure-Python packages with incompatible
    compiled backends — classically a cffi version-mismatch crash in Cryptodome.
    """
    env = dict(os.environ)
    for var in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(var, None)
    return env


class CommandRunner:
    """Single subprocess boundary used by every downloader entry point and the browser backend."""

    def run(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
                env=_clean_child_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandExecutionError(f"command could not complete: {cmd[0]}: {exc}") from exc
        if check and result.returncode != 0:
            message = result.stderr.strip() or result.stdout.strip() or f"command failed: {' '.join(cmd)}"
            raise CommandExecutionError(message)
        return result

    def run_cli(self, cmd: list[str], *, timeout: float, input_text: str | None = None) -> CliResult:
        """Run one CLI command without raising: launch failures map to returncode 127, timeouts to 124."""
        try:
            proc = subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=_clean_child_env(),
            )
            return CliResult(proc.returncode, proc.stdout or "", proc.stderr or "")
        except subprocess.TimeoutExpired:
            return CliResult(124, "", f"timed out after {timeout}s: {cmd[0]}")
        except OSError as exc:
            return CliResult(127, "", f"could not launch {cmd[0]}: {exc}")
