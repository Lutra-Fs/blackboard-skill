"""ego-browser is the sole browser backend.

Every test here drives :class:`BrowserSession` through fakes at the single
subprocess seam (``_run_cli`` / the ``CommandRunner``), so no ego-browser
binary, daemon, or network is ever touched.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard import browser_backend
from blackboard.browser_backend import (
    BrowserSession,
    BrowserUnavailable,
    SessionRequired,
)
from blackboard.cli_requests import LockBusyError
from blackboard.runtime import CliResult
from site_fixture import EXAMPLE_SITE

EGO_TOOL = "/fake/ego-browser"


def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> CliResult:
    return CliResult(returncode, stdout, stderr)


def _cookies_result(cookies: list[dict], *, stderr: bool = True) -> CliResult:
    """A successful cookie ``__BB_RESULT__`` marker; ego-browser's nodejs mode logs to stderr."""
    line = f'__BB_RESULT__ {json.dumps({"ok": True, "cookies": cookies})}\n'
    return _result(0, "" if stderr else line, line if stderr else "")


class _FakeCli:
    """Records _run_cli calls and replays canned results."""

    def __init__(self, results=()) -> None:
        self.results = list(results)
        self.calls: list[dict] = []

    def __call__(self, cmd, *, timeout=None, input_text=None):
        self.calls.append({"cmd": cmd, "timeout": timeout, "input_text": input_text})
        result = self.results.pop(0) if self.results else _result(0, "", "")
        return result


class _FakeCommandRunner:
    """Stand-in for ``runtime.CommandRunner``: the one subprocess boundary."""

    def __init__(self, results=()) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], float, str | None]] = []

    def run_cli(self, cmd, *, timeout, input_text=None):
        self.calls.append((cmd, timeout, input_text))
        return self.results.pop(0) if self.results else _result(0, "", "")


class _ego_tool:
    """Context manager pointing the tool lookup at a fake binary (or none)."""

    def __init__(self, path: str | None = EGO_TOOL) -> None:
        self.path = path

    def __enter__(self):
        self._patch = patch.object(browser_backend, "_resolve_tool", return_value=self.path)
        self._patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self._patch.stop()


class SingleBackendTests(unittest.TestCase):
    def test_ego_is_the_only_backend_and_construction_runs_no_subprocess(self) -> None:
        with patch.object(browser_backend, "_run_cli", side_effect=AssertionError("construction must not run a CLI")):
            self.assertEqual(BrowserSession().backend, "ego")
            self.assertEqual(BrowserSession(session="t").backend, "ego")
        self.assertEqual(BrowserSession(session="t").session, "t")
        self.assertEqual(BrowserSession().session, "blackboard-sync")

    def test_missing_cli_raises_browser_unavailable_on_first_operation(self) -> None:
        with _ego_tool(None):
            session = BrowserSession(session="t")  # construction still succeeds
            with self.assertRaises(BrowserUnavailable) as ctx:
                session.cookies(["https://learn.example.edu/"])
        self.assertEqual(ctx.exception.code, "browser.unavailable")
        self.assertIn("ego-browser CLI not found", str(ctx.exception))


class CommandRunnerBoundaryTests(unittest.TestCase):
    def test_operations_go_through_the_single_command_runner_seam(self) -> None:
        runner = _FakeCommandRunner([_cookies_result([{"name": "BbRouter", "value": "bb"}])])
        with _ego_tool(), patch.object(browser_backend, "_COMMAND_RUNNER", runner):
            cookies = BrowserSession(session="t").cookies(["https://learn.example.edu/"])
        self.assertEqual(cookies, [{"name": "BbRouter", "value": "bb"}])
        self.assertEqual(len(runner.calls), 1)
        cmd, timeout, script = runner.calls[0]
        self.assertEqual(cmd, [EGO_TOOL, "nodejs"])
        self.assertEqual(timeout, 30)
        self.assertIn('taskSpace("t")', script)
        self.assertIn('page("p1")', script)
        self.assertIn("Network.getCookies", script)


class MarkerAndErrorTests(unittest.TestCase):
    """Every operation shares one marker contract across both output streams."""

    def _session(self) -> BrowserSession:
        return BrowserSession(session="t")

    def test_marker_is_scanned_on_stdout_too(self) -> None:
        result = _cookies_result([{"name": "BbRouter", "value": "bb"}], stderr=False)
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([result])):
            self.assertEqual(self._session().cookies(["https://learn.example.edu/"]), [{"name": "BbRouter", "value": "bb"}])

    def test_non_ok_payload_raises_redacted_message(self) -> None:
        payload = '__BB_RESULT__ {"ok": false, "error": "cookie fetch blew up at https://learn.example.edu/p?token=secret&sig=abc"}'
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([_result(0, payload + "\n", "noise\n")])), \
                self.assertRaises(RuntimeError) as ctx:
            self._session().cookies(["https://learn.example.edu/"])
        message = str(ctx.exception)
        self.assertIn("cookie fetch blew up", message)
        self.assertIn("https://learn.example.edu/p", message)
        self.assertNotIn("secret", message)
        self.assertNotIn("abc", message)

    def test_nonzero_exit_raises_redacted_output(self) -> None:
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([_result(2, "", "boom at https://cdn.example.com/f?token=verysecret")])), \
                self.assertRaises(RuntimeError) as ctx:
            self._session().cookies(["https://learn.example.edu/"])
        self.assertIn("ego-browser cookie fetch failed", str(ctx.exception))
        self.assertNotIn("verysecret", str(ctx.exception))

    def test_missing_or_malformed_marker_raises(self) -> None:
        for result in (_result(0, "nothing here\n", ""), _result(0, "__BB_RESULT__ not json\n", ""),
                       _result(0, "__BB_RESULT__ [1, 2]\n", "")):
            with self.subTest(stdout=result.stdout.strip()), _ego_tool(), \
                    patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([result])), \
                    self.assertRaises(RuntimeError) as ctx:
                self._session().cookies(["https://learn.example.edu/"])
            self.assertIn("produced no result marker", str(ctx.exception))

    def _open_task_space(self, session: BrowserSession) -> None:
        session.open_and_poll_json(
            "https://learn.example.edu/",
            "() => ({ready: true})",
            ready_js="(v) => Boolean(v && v.ready)",
            timeout_seconds=1.0,
        )

    def test_close_finishes_task_and_swallows_errors(self) -> None:
        poll_ok = _result(0, '__BB_RESULT__ {"ok": true, "settled": true, "value": {"ready": true}, "cookies": null}\n', "")
        fake = _FakeCli([poll_ok, _result(1, "", "space gone")])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            self._open_task_space(session)
            session.close()  # must not raise
        self.assertEqual(len(fake.calls), 2)
        close_call = fake.calls[1]
        self.assertIn("task.finish({keep: []})", close_call["input_text"])
        self.assertNotIn('task.page("p1")', close_call["input_text"])
        self.assertEqual(close_call["timeout"], 30)

    def test_close_is_idempotent(self) -> None:
        poll_ok = _result(0, '__BB_RESULT__ {"ok": true, "settled": true, "value": {"ready": true}, "cookies": null}\n', "")
        fake = _FakeCli([poll_ok, _result(0, '__BB_RESULT__ {"ok": true}\n', "")])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            self._open_task_space(session)
            session.close()
            session.close()
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("task.finish({keep: []})", fake.calls[1]["input_text"])
        self.assertNotIn('task.page("p1")', fake.calls[1]["input_text"])

    def test_close_unused_session_runs_no_subprocess(self) -> None:
        fake = _FakeCli([])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            session.close()
            session.close()
        self.assertEqual(len(fake.calls), 0)

    def test_close_after_browser_unavailable_runs_no_subprocess(self) -> None:
        fake = _FakeCli([])
        with _ego_tool(None), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            with self.assertRaises(BrowserUnavailable):
                session.cookies(["https://learn.example.edu/"])
            session.close()
        self.assertEqual(len(fake.calls), 0)

    def test_close_without_the_cli_is_a_silent_noop(self) -> None:
        with _ego_tool(None):
            self._session().close()  # must not raise

    def test_cookie_only_flow_finishes_inline_in_one_subprocess(self) -> None:
        fake = _FakeCli([_cookies_result([{"name": "BbRouter", "value": "bb"}])])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            cookies = session.cookies(["https://learn.example.edu/"])
            session.close()
        self.assertEqual(cookies, [{"name": "BbRouter", "value": "bb"}])
        self.assertEqual(len(fake.calls), 1)
        script = fake.calls[0]["input_text"]
        self.assertIn("finally", script)
        self.assertIn("task.finish({keep: []})", script)

    def test_cookies_after_open_poll_defers_finish_to_close(self) -> None:
        poll_ok = _result(0, '__BB_RESULT__ {"ok": true, "settled": true, "value": {"ready": true}, "cookies": null}\n', "")
        cookie_ok = _cookies_result([{"name": "BbRouter", "value": "bb"}])
        close_ok = _result(0, '__BB_RESULT__ {"ok": true}\n', "")
        fake = _FakeCli([poll_ok, cookie_ok, close_ok])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            self._open_task_space(session)
            cookies = session.cookies(["https://learn.example.edu/"])
            session.close()
        self.assertEqual(cookies, [{"name": "BbRouter", "value": "bb"}])
        self.assertEqual(len(fake.calls), 3)
        self.assertNotIn("task.finish({keep: []})", fake.calls[1]["input_text"])
        self.assertIn("task.finish({keep: []})", fake.calls[2]["input_text"])
        self.assertNotIn('task.page("p1")', fake.calls[2]["input_text"])

    def test_cookies_mid_subprocess_failure_still_runs_close_cleanup(self) -> None:
        fake = _FakeCli([
            _result(1, "", "subprocess crashed"),
            _result(0, '__BB_RESULT__ {"ok": true}\n', ""),
        ])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            session = self._session()
            with self.assertRaises(RuntimeError):
                session.cookies(["https://learn.example.edu/"])
            session.close()
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("task.finish({keep: []})", fake.calls[1]["input_text"])
        self.assertNotIn('task.page("p1")', fake.calls[1]["input_text"])


class EgoCookieTests(unittest.TestCase):
    def _session(self) -> BrowserSession:
        return BrowserSession(session="blackboard-sync")

    def test_cookies_parses_marker_cookies(self) -> None:
        fake = _FakeCli([_result(
            0,
            "",
            # ego-browser routes console.log to stderr; markers are scanned there too.
            '__BB_RESULT__ {"ok": true, "cookies": ['
            '{"name": "BbRouter", "value": "bb", "domain": "learn.example.edu", "path": "/", "secure": true}]}',
        )])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake):
            cookies = self._session().cookies(["https://learn.example.edu/"])
        self.assertEqual(cookies[0]["name"], "BbRouter")
        self.assertEqual(fake.calls[0]["cmd"], [EGO_TOOL, "nodejs"])
        self.assertEqual(fake.calls[0]["timeout"], 30)
        script = fake.calls[0]["input_text"]
        self.assertIn('taskSpace("blackboard-sync")', script)
        self.assertIn('page("p1")', script)
        self.assertIn("Network.getCookies", script)
        self.assertIn('"https://learn.example.edu/"', script)

    def test_cookies_filters_entries_without_name_or_value(self) -> None:
        payload = ('__BB_RESULT__ {"ok": true, "cookies": ['
                   '{"name": "good", "value": "v"}, {"name": "empty", "value": ""}, {"value": "no-name"}, {}, "not-a-dict"]}')
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([_result(0, payload, "")])):
            self.assertEqual(self._session().cookies(["https://learn.example.edu/"]), [{"name": "good", "value": "v"}])

    def test_cookies_empty_set_is_a_valid_read(self) -> None:
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([_result(0, '__BB_RESULT__ {"ok": true, "cookies": []}', "")])):
            self.assertEqual(self._session().cookies(["https://learn.example.edu/"]), [])

    def test_cookies_failure_redacts_signed_url(self) -> None:
        fake = _FakeCli([_result(1, "", "fetch failed at https://cdn.example.com/f?token=verysecret")])
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=fake), \
                self.assertRaises(RuntimeError) as ctx:
            self._session().cookies(["https://learn.example.edu/"])
        self.assertIn("ego-browser cookie fetch failed", str(ctx.exception))
        self.assertNotIn("verysecret", str(ctx.exception))

    def test_cookies_missing_cookies_key_raises(self) -> None:
        with _ego_tool(), patch.object(browser_backend, "_run_cli", side_effect=_FakeCli([_result(0, '__BB_RESULT__ {"ok": true, "nomatch": 1}', "")])), \
                self.assertRaises(RuntimeError) as ctx:
            self._session().cookies(["https://learn.example.edu/"])
        self.assertIn("returned no cookies", str(ctx.exception))


class CliBrowserFlagTests(unittest.TestCase):
    def test_browser_session_flag_reaches_the_service_without_a_backend_selector(self) -> None:
        from blackboard import course_service as svc
        from blackboard.cli import build_parser, main

        with tempfile.TemporaryDirectory() as tmp:
            for scope in (["pull", "_1_1"], ["pull", "_1_1", "--pages-only"], ["pull", "--files-only"]):
                argv = [*scope, "--root", tmp, "--dry-run", "--browser-session", "shared session",
                        "--site", EXAMPLE_SITE.origin]
                with self.subTest(command=scope):
                    args = build_parser().parse_args(argv)
                    self.assertEqual(args.browser_session, "shared session")
                    self.assertFalse(hasattr(args, "browser_backend"))
                    session = MagicMock()
                    session.site = EXAMPLE_SITE
                    with patch.object(svc, "Session", return_value=session) as factory, \
                            patch.object(svc, "capture", return_value={"outcome": "complete"}) as capture, \
                            patch.object(svc, "fetch", return_value={"outcome": "complete"}) as fetch, \
                            contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(argv), 0)
                    if "--files-only" not in scope:
                        self.assertIs(capture.call_args.args[2], session)
                        self.assertEqual(factory.call_args.args[1].browser_session, "shared session")
                        self.assertFalse(hasattr(factory.call_args.args[1], "browser_backend"))
                        fetch.assert_not_called()  # a dry run previews the capture phase only
                    else:
                        self.assertEqual(fetch.call_args.args[1].browser_session, "shared session")
                        self.assertFalse(hasattr(fetch.call_args.args[1], "browser_backend"))

    def test_browser_backend_flag_is_rejected_as_invalid_input(self) -> None:
        from blackboard.cli import main

        for scope in (["pull"], ["pull", "_1_1"], ["pull", "--files-only"]):
            argv = [*scope, "--root", "/tmp/course", "--dry-run", "--browser-backend", "ego"]
            with self.subTest(command=scope), contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(browser_backend, "_run_cli", side_effect=AssertionError("no browser may run")):
                self.assertEqual(main(argv), 2)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("--browser-backend", payload["errors"][0]["message"])

    def test_login_is_not_a_blackboard_command(self) -> None:
        from blackboard.cli import UsageError, build_parser
        with self.assertRaises(UsageError):
            build_parser().parse_args(["login"])

    def test_paths_format_rejected_for_non_files_command(self) -> None:
        from blackboard.cli import UsageError, build_parser
        with self.assertRaises(UsageError):
            build_parser().parse_args(["status", "--root", "/tmp/x", "--format", "paths"])


class OutcomeMappingTests(unittest.TestCase):
    def test_exit_code_by_reported_outcome(self) -> None:
        # main()'s exit code must follow the outcome the service reports.
        from blackboard import course_service as svc
        from blackboard.cli import main

        cases = [("complete", 0), ("partial", 1), ("blocked", 3), ("needs-action", 4), ("failed", 1)]
        with tempfile.TemporaryDirectory() as tmp:
            for outcome, expected in cases:
                with self.subTest(outcome=outcome):
                    with patch.object(svc, "fetch", return_value={"outcome": outcome}), \
                            contextlib.redirect_stdout(io.StringIO()):
                        code = main(["pull", "--files-only", "--site", EXAMPLE_SITE.origin, "--root", tmp, "--dry-run"])
                    self.assertEqual(code, expected)

    def test_browser_unavailable_exits_needs_action(self) -> None:
        from blackboard.cli import main
        from blackboard import course_service as svc

        with patch.object(svc, "request_get", side_effect=BrowserUnavailable("ego-browser CLI not found")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["get", "/learn/api/public/v1/courses", "--root", "/tmp/course"])
        self.assertEqual(code, 4)
        self.assertIn("browser.unavailable", out.getvalue())

    def test_lock_busy_exits_writer_lock_code(self) -> None:
        # A same-named exception from another module must not be mistaken for it.
        from blackboard.cli import main
        from blackboard import course_service as svc

        with patch.object(svc, "request_get", side_effect=LockBusyError(Path("/tmp/course"), {"operation": "fetch", "pid": 42})), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["get", "/learn/api/public/v1/courses", "--root", "/tmp/course"])
        self.assertEqual(code, 75)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "locked")
        self.assertEqual(payload["errors"][0]["code"], "LockBusyError")
        self.assertIn("pid 42", payload["errors"][0]["message"])

        decoy = type("LockBusyError", (RuntimeError,), {})  # same class name, different class

        with patch.object(svc, "request_get", side_effect=decoy("decoy")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["get", "/learn/api/public/v1/courses", "--root", "/tmp/course"])
        self.assertEqual(code, 1)  # matched by isinstance, never by class name
        self.assertEqual(json.loads(out.getvalue())["status"], "failed")

    def test_internal_value_error_is_not_invalid_input(self) -> None:
        from blackboard.cli import main
        from blackboard import course_service as svc

        with patch.object(svc, "request_get", side_effect=ValueError("boom")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["get", "/learn/api/public/v1/courses", "--root", "/tmp/course"])
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["errors"][0]["code"], "ValueError")

    def test_session_required_maps_retryability_to_exit_code(self) -> None:
        from blackboard.cli import main
        from blackboard import course_service as svc

        for retryable, expected in ((True, 4), (False, 1)):
            with self.subTest(retryable=retryable):
                with patch.object(svc, "request_get", side_effect=SessionRequired("Sign in first", retryable=retryable)), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = main(["get", "/learn/api/public/v1/courses", "--root", "/tmp/course"])
                self.assertEqual(code, expected)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["errors"][0]["code"], "blackboard.browser_session_required")
                self.assertNotIn("metadata enumeration", payload["errors"][0]["solution"])


if __name__ == "__main__":
    unittest.main()
