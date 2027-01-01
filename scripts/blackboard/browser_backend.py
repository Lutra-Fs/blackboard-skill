"""Browser backend: ego-browser, used only to read cookies.

``BrowserSession`` drives one task space with one ``ego-browser nodejs`` subprocess per
operation. Its sole runtime job is the ``CookieProvider`` contract: read the signed-in
profile's cookies through the page's CDP ``Network.getCookies`` passthrough. Every
production workflow (REST crawl, attachments, grades, Panopto/Leganto LTI) is pure HTTP
over those cookies; no browser navigation happens from this module.
"""

from __future__ import annotations

import functools
import json
import shutil
from pathlib import Path
from typing import Any

from .archive_io import AcquisitionError
from .redaction import redact_urls_for_error
from .runtime import CliResult, CommandRunner


class BrowserUnavailable(AcquisitionError):
    """No usable browser backend: the ego-browser CLI is missing or failed (mapped to CLI exit 4)."""

    code = "browser.unavailable"


class SessionRequired(AcquisitionError):
    """The browser session is not signed in to the site; sign in externally in the same profile, then re-run.

    ``retryable`` marks it as a needs-action condition rather than a hard failure.
    """

    solution: str | None = None

    def __init__(
        self,
        message: str,
        *,
        code: str = "blackboard.browser_session_required",
        retryable: bool = True,
        solution: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.solution = solution

    @property
    def requires_user_action(self) -> bool:
        return self.retryable


# Subprocess plumbing

_COMMAND_RUNNER = CommandRunner()


def _run_cli(cmd: list[str], *, timeout: float, input_text: str | None = None) -> CliResult:
    return _COMMAND_RUNNER.run_cli(cmd, timeout=timeout, input_text=input_text)


def _excerpt(text: str | None, limit: int = 400) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:limit]


def _extract_marker(stdout: str, marker: str) -> tuple[bool, Any]:
    """Find the last ``marker``-prefixed output line and parse its JSON tail."""
    for line in reversed((stdout or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith(marker):
            raw = stripped[len(marker):].strip()
            try:
                return True, json.loads(raw)
            except json.JSONDecodeError:
                return True, None
    return False, None


def _combined_output(result: CliResult) -> str:
    """Both streams: ego-browser's nodejs mode routes script ``console.log`` to stderr."""
    return (result.stdout or "") + "\n" + (result.stderr or "")


_EGO_TOOL = "ego-browser"
_EGO_TOOL_FALLBACKS = (".local/bin/ego-browser",)


@functools.lru_cache(maxsize=1)
def _resolve_tool() -> str | None:
    """Locate the ego-browser CLI on PATH, falling back to its known install path."""
    found = shutil.which(_EGO_TOOL)
    if not found:
        for relative in _EGO_TOOL_FALLBACKS:
            candidate = Path.home() / relative
            if candidate.is_file():
                found = str(candidate)
                break
    return found


_EGO_RESULT_MARKER = "__BB_RESULT__ "
_EGO_PAGE_LABEL = "p1"


class BrowserSession:
    """One ego-browser task space, driven by one subprocess per operation; a ``CookieProvider``.

    Each script re-acquires ``taskSpace(<session>)`` and the tracked page label; results
    are printed as a ``__BB_RESULT__ `` JSON marker line. Construction never probes or
    launches a browser: the first operation is the first subprocess.
    """

    backend = "ego"

    def __init__(self, *, session: str = "blackboard-sync") -> None:
        self.session = session
        self._closed = False
        self._task_open = False

    def __enter__(self) -> BrowserSession:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _script(self, body: str, *, include_page: bool = True) -> str:
        lines = [f"const task = await taskSpace({json.dumps(self.session)});"]
        if include_page:
            lines.append(f"const page = task.page({json.dumps(_EGO_PAGE_LABEL)});")
        lines.append(body)
        return "\n".join(lines)

    def _run(
        self,
        op: str,
        body: str,
        *,
        timeout: float = 90,
        include_page: bool = True,
        finish_inline: bool = False,
    ) -> dict[str, Any]:
        tool = _resolve_tool()
        if not tool:
            raise BrowserUnavailable("ego-browser CLI not found on PATH or in ~/.local/bin")
        self._task_open = True
        result = _run_cli(
            [tool, "nodejs"],
            timeout=timeout,
            input_text=self._script(body, include_page=include_page),
        )
        combined = _combined_output(result)
        if result.returncode != 0:
            raise RuntimeError(
                f"ego-browser {op} failed: "
                f"{redact_urls_for_error(_excerpt(combined))}"
            )
        found, payload = _extract_marker(combined, _EGO_RESULT_MARKER)
        if not found or not isinstance(payload, dict):
            raise RuntimeError(
                f"ego-browser {op} produced no result marker: "
                f"{redact_urls_for_error(_excerpt(combined))}"
            )
        if not payload.get("ok", True):
            raise RuntimeError(
                f"ego-browser {op} failed: {redact_urls_for_error(_excerpt(payload.get('error')))}"
            )
        if finish_inline:
            self._task_open = False
        return payload

    def close(self) -> None:
        """Finish the task space once; repeat calls and transport failures are no-ops."""
        if self._closed or not self._task_open:
            self._closed = True
            return
        self._closed = True
        self._task_open = False
        body = (
            "try { await task.finish({keep: []}); } catch (e) {}\n"
            'console.log("__BB_RESULT__ " + JSON.stringify({ok: true}));\n'
        )
        try:
            self._run("close", body, timeout=30, include_page=False, finish_inline=True)
        except RuntimeError:
            pass
        finally:
            self._task_open = False

    def cookies(self, urls: list[str]) -> list[dict[str, Any]]:
        """Read cookies for ``urls`` via the page's CDP passthrough; ``urls`` is required so the
        browser profile is never dumped wholesale (``None`` reads every site's cookies)."""
        if not urls:
            raise ValueError("cookie fetch requires at least one URL")
        finish_inline = not self._task_open
        cdp_params = {"urls": list(urls)}
        read = (
            f"const res = await page.cdp('Network.getCookies', {json.dumps(cdp_params)});\n"
            f'console.log("{_EGO_RESULT_MARKER}" + JSON.stringify({{ok: true, cookies: (res && res.cookies) || []}}));\n'
        )
        if finish_inline:
            body = (
                "try {\n"
                + "".join(f"  {line}\n" for line in read.splitlines())
                +
                "} finally {\n"
                "  try { await task.finish({keep: []}); } catch (e) {}\n"
                "}\n"
            )
        else:
            body = read
        payload = self._run("cookie fetch", body, timeout=30, finish_inline=finish_inline)
        return _extract_valid_cookies(payload, op="cookie fetch")

def _extract_valid_cookies(payload: dict[str, Any], *, op: str) -> list[dict[str, Any]]:
    cookies = payload.get("cookies")
    if not isinstance(cookies, list):
        raise RuntimeError(
            f"ego-browser {op} returned no cookies: "
            f"{redact_urls_for_error(_excerpt(json.dumps(payload)))}"
        )
    return [c for c in cookies if isinstance(c, dict) and c.get("name") and c.get("value")]
