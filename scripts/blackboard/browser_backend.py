"""Browser automation through ego-browser.

BrowserSession provides open, goto, eval_text, eval_json, cookies and close.
ego-browser is the sole backend: one ``ego-browser nodejs`` subprocess per
operation, with the single subprocess boundary in :mod:`runtime`. Transport
errors are scrubbed before reaching logs.
"""

from __future__ import annotations

import functools
import json
import shutil
from pathlib import Path
from typing import Any

from .redaction import redact_urls_for_error
from .runtime import CliResult, CommandRunner

# Test/back-compat seam: the URL-redaction implementation lives in
# ``redaction``; the backend calls it through this private name.
_redact_urls_for_error = redact_urls_for_error


class BrowserUnavailable(RuntimeError):
    """No usable browser backend: the ego-browser CLI is missing or failed.

    The CLI maps this to exit 4 (dependency action needed) rather than a
    generic failure."""

    code = "browser.unavailable"


class SessionRequired(RuntimeError):
    """The browser session is not signed in to the site.

    Sign in externally in the same browser cookie profile, then re-run. ``retryable``
    marks it as a needs-action condition rather than a hard failure.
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


# ---------------------------------------------------------------------------
# Subprocess plumbing
# ---------------------------------------------------------------------------

# Back-compat/test seam: the result shape is owned by runtime.
_CliResult = CliResult

_COMMAND_RUNNER = CommandRunner()


def _run_cli(cmd: list[str], *, timeout: float, input_text: str | None = None) -> _CliResult:
    """Run one CLI command without raising; launch/timeout failures become results."""
    return _COMMAND_RUNNER.run_cli(cmd, timeout=timeout, input_text=input_text)


def _excerpt(text: str | None, limit: int = 400) -> str:
    cleaned = " ".join(str(text or "").split())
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


def _combined_output(result: _CliResult) -> str:
    """ego-browser's nodejs mode routes script ``console.log`` to stderr, so
    marker/result scanning always covers both streams."""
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


# ---------------------------------------------------------------------------
# Health probe
# ---------------------------------------------------------------------------

_EGO_RESULT_MARKER = "__BB_RESULT__ "
_EGO_PROBE_MARKER = "__BB_PROBE__"
_EGO_PROBE_SCRIPT = (
    'const task = await taskSpace("blackboard-probe");\n'
    f'console.log("{_EGO_PROBE_MARKER} ego-ok");\n'
    "try { await task.finish({ keep: [] }); } catch (e) {}\n"
)


def probe_ego_health() -> dict[str, Any]:
    """Roundtrip a minimal ego-browser script (create/reuse a probe task space).

    Healthy = clean exit plus the probe marker (``console.log`` lands on
    stderr in ego-browser's nodejs mode, so both streams are scanned).
    """
    tool = _resolve_tool()
    if not tool:
        return {"ok": False, "detail": "ego-browser CLI not found"}
    result = _run_cli([tool, "nodejs"], timeout=20, input_text=_EGO_PROBE_SCRIPT)
    combined = _combined_output(result)
    ok = result.returncode == 0 and _EGO_PROBE_MARKER in combined
    detail = "roundtrip ok" if ok else _excerpt(combined or f"exit {result.returncode}")
    return {"ok": ok, "bin": tool, "detail": detail}


# ---------------------------------------------------------------------------
# ego-browser backend
# ---------------------------------------------------------------------------

class _EgoImpl:
    """Drive ego-browser: one ``ego-browser nodejs`` subprocess per operation.

    Each script re-acquires ``taskSpace(<session>)`` and the tracked page
    label; results are printed as a ``__BB_RESULT__ `` JSON marker line.
    ego-browser's nodejs mode routes script ``console.log`` to stderr, so
    markers are scanned across both output streams and unrelated noise cannot
    corrupt them.
    """

    name = "ego"
    default_label = "p1"

    def __init__(self, *, session: str) -> None:
        self.session = session
        self.label = self.default_label

    def _script(self, body: str) -> str:
        return (
            f"const task = await taskSpace({json.dumps(self.session)});\n"
            f"const page = task.page({json.dumps(self.label)});\n"
            f"{body}"
        )

    def _run(self, op: str, body: str, *, timeout: float = 90) -> dict[str, Any]:
        tool = _resolve_tool()
        if not tool:
            raise BrowserUnavailable("ego-browser CLI not found on PATH or in ~/.local/bin")
        result = _run_cli([tool, "nodejs"], timeout=timeout, input_text=self._script(body))
        combined = _combined_output(result)
        if result.returncode != 0:
            raise RuntimeError(
                f"ego-browser {op} failed: "
                f"{_redact_urls_for_error(_excerpt(combined))}"
            )
        found, payload = _extract_marker(combined, _EGO_RESULT_MARKER)
        if not found or not isinstance(payload, dict):
            raise RuntimeError(
                f"ego-browser {op} produced no result marker: "
                f"{_redact_urls_for_error(_excerpt(combined))}"
            )
        if not payload.get("ok", True):
            raise RuntimeError(
                f"ego-browser {op} failed: {_redact_urls_for_error(_excerpt(payload.get('error')))}"
            )
        return payload

    def open(self, url: str) -> str:
        body = (
            f"await page.goto({json.dumps(url)}, "
            '{timeout: 30000, waitUntil: "domcontentloaded"});\n'
            'console.log("__BB_RESULT__ " + JSON.stringify({ok: true, url: String(await page.url())}));\n'
        )
        self._run("open", body, timeout=60)
        return self.label

    def goto(self, url: str) -> None:
        self.open(url)

    def eval_text(self, script: str) -> str:
        body = (
            f"const value = await page.evaluate({json.dumps(script)});\n"
            'console.log("__BB_RESULT__ " + JSON.stringify({ok: true, value: value === undefined ? null : value}));\n'
        )
        payload = self._run("eval", body, timeout=90)
        return _jsonish_to_text(payload.get("value"))

    def close(self) -> None:
        body = (
            "try { await task.finish({keep: []}); } catch (e) {}\n"
            'console.log("__BB_RESULT__ " + JSON.stringify({ok: true}));\n'
        )
        self._run("close", body, timeout=30)

    def cookies(self, urls: list[str]) -> list[dict[str, Any]]:
        """Read cookies for ``urls`` via the page's CDP passthrough."""
        body = (
            f"const res = await page.cdp('Network.getCookies', {{urls: {json.dumps(list(urls))}}});\n"
            f'console.log("{_EGO_RESULT_MARKER}" + JSON.stringify({{ok: true, cookies: (res && res.cookies) || []}}));\n'
        )
        payload = self._run("cookie fetch", body, timeout=30)
        cookies = payload.get("cookies")
        if not isinstance(cookies, list):
            raise RuntimeError(
                f"ego-browser cookie fetch returned no cookies: "
                f"{_redact_urls_for_error(_excerpt(json.dumps(payload)))}"
            )
        valid = [c for c in cookies if isinstance(c, dict) and c.get("name") and c.get("value")]
        return valid


def _jsonish_to_text(value: Any) -> str:
    """Stringify an eval result: strings pass through, everything else is JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value)


# ---------------------------------------------------------------------------
# BrowserSession — the facade callers use
# ---------------------------------------------------------------------------

class BrowserSession:
    """Chrome tab control through ego-browser.

    Provides the narrowed interface callers use (``open``, ``goto``,
    ``eval_text``, ``eval_json``, ``cookies``, ``close``) so integration callers
    (Panopto, Leganto) need no tab-id plumbing. ego-browser is the only
    backend, so ``self.backend`` is always ``"ego"`` and construction never
    probes or launches a browser: the first operation is the first subprocess.

    ``borrowed=True`` marks a non-owning session: one wrapped around a tab
    the caller already had, so ``close()`` will not close it.
    """

    backend = "ego"

    def __init__(self, *, session: str = "blackboard-sync", borrowed: bool = False) -> None:
        self._owns_session = not borrowed
        self._closed = False
        self.session = session
        self._impl = _EgoImpl(session=session)

    # -- public interface ---------------------------------------------------

    def open(self, url: str) -> str:
        """Navigate to ``url`` and return the backend's tab/page id."""
        return self._impl.open(url)

    def goto(self, url: str) -> None:
        """Navigate the current tab to a new URL."""
        self._impl.goto(url)

    def eval_text(self, script: str) -> str:
        """Evaluate a JS expression in the tab and return its string value."""
        return self._impl.eval_text(script)

    def eval_json(self, script: str) -> Any:
        """Evaluate a JS expression that returns JSON and parse it."""
        stdout = self.eval_text(script)
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Could not parse browser eval JSON: {_redact_urls_for_error(stdout[:500])}"
            ) from exc

    def cookies(self, urls: list[str]) -> list[dict[str, Any]]:
        """Read cookies for ``urls`` via CDP ``Network.getCookies``."""
        return self._impl.cookies(list(urls))

    def close(self) -> None:
        if self._closed or not self._owns_session:
            return
        impl = getattr(self, "_impl", None)
        if impl is not None:
            try:
                impl.close()
            except RuntimeError:
                pass
        self._closed = True
