from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from blackboard import panopto_transcripts as pan
from blackboard.browser_backend import SessionRequired
from blackboard.cli_requests import FetchRequest, attach_error_context
from blackboard.providers import FetchContext, PanoptoProvider
from site_fixture import EXAMPLE_SITE


class SessionRequiredTests(unittest.TestCase):
    def test_solution_defaults_to_none_and_is_assignable(self) -> None:
        exc = SessionRequired("Sign in required")
        self.assertIsNone(exc.solution)
        self.assertEqual(exc.code, "blackboard.browser_session_required")
        self.assertTrue(exc.retryable)

        exc.solution = "Sign in and rerun fetch"
        self.assertEqual(exc.solution, "Sign in and rerun fetch")

    def test_solution_keyword_argument_is_preserved(self) -> None:
        exc = SessionRequired("Expired", retryable=False, solution="Re-authenticate")
        self.assertFalse(exc.retryable)
        self.assertEqual(exc.solution, "Re-authenticate")


class AttachErrorContextTests(unittest.TestCase):
    def test_attaches_solution_and_data_to_os_error(self) -> None:
        exc = OSError("disk full")
        payload = {"pending": ["old.pdf"], "completed": []}
        attach_error_context(exc, solution="Free space and retry", data=payload)

        self.assertIs(type(exc), OSError)
        self.assertEqual(getattr(exc, "solution"), "Free space and retry")
        self.assertEqual(getattr(exc, "data"), payload)

    def test_attaches_solution_and_data_to_keyboard_interrupt(self) -> None:
        exc = KeyboardInterrupt()
        payload = {"pending": ["a.pdf"]}
        attach_error_context(exc, solution="Resume fetch", data=payload)

        self.assertIs(type(exc), KeyboardInterrupt)
        self.assertEqual(getattr(exc, "solution"), "Resume fetch")
        self.assertEqual(getattr(exc, "data"), payload)

    def test_none_arguments_do_not_overwrite_existing_attributes(self) -> None:
        exc = OSError("permission denied")
        original_data = {"pending": ["old.pdf"]}
        attach_error_context(exc, solution="Original solution", data=original_data)

        attach_error_context(exc, solution=None, data=None)
        self.assertEqual(getattr(exc, "solution"), "Original solution")
        self.assertEqual(getattr(exc, "data"), original_data)

        attach_error_context(exc, solution="Updated solution")
        self.assertEqual(getattr(exc, "solution"), "Updated solution")
        self.assertEqual(getattr(exc, "data"), original_data)

    def test_none_arguments_do_not_create_attributes_on_fresh_exception(self) -> None:
        exc = KeyboardInterrupt()
        attach_error_context(exc, solution=None, data=None)
        self.assertFalse(hasattr(exc, "solution"))
        self.assertFalse(hasattr(exc, "data"))


class PanoptoProviderBuildTests(unittest.TestCase):
    def _make_context(self, root: Path) -> FetchContext:
        return FetchContext(
            root=root,
            tree={},
            pages=[],
            site=EXAMPLE_SITE,
            request=FetchRequest(),
            snapshot="snap-1",
            session_factory=lambda: self.fail("session_factory should not be called"),
        )

    def test_build_exposes_panopto_link_and_uses_prefetched_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=abc-123",
                course_root=root,
            )
            key = "panopto:https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=abc-123"
            ctx = self._make_context(root)
            ctx.panopto_prefetched[key] = ("ok", {"Delivery": {"SessionName": "Lecture 1"}})

            provider = PanoptoProvider()
            callback = provider.build(ctx, {"asset_id": key, "source": link})

            self.assertTrue(callable(callback))
            self.assertEqual(getattr(callback, "_panopto_link", None), link)

            with (
                patch.object(provider, "fetch_with_bootstrap", side_effect=AssertionError("should use prefetch")),
                patch.object(pan, "save_transcripts", return_value={"status": "downloaded"}) as save_mock,
            ):
                result = callback(stage)

            self.assertEqual(result, {"status": "downloaded"})
            self.assertNotIn(key, ctx.panopto_prefetched)
            saved_link, saved_data = save_mock.call_args.args
            self.assertEqual(saved_link.course_root, stage)
            self.assertEqual(saved_link.url, link.url)
            self.assertEqual(saved_data, {"Delivery": {"SessionName": "Lecture 1"}})
            self.assertEqual(save_mock.call_args.kwargs, {"site_config": EXAMPLE_SITE})

    def test_build_reraises_prefetched_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=err-1",
                course_root=root,
            )
            key = "panopto:err-1"
            ctx = self._make_context(root)
            prefetched_err = SessionRequired("Panopto session expired")
            ctx.panopto_prefetched[key] = ("err", prefetched_err)

            provider = PanoptoProvider()
            callback = provider.build(ctx, {"asset_id": key, "source": link})

            with (
                patch.object(pan, "save_transcripts", side_effect=AssertionError("should not save on error")),
                self.assertRaises(SessionRequired) as raised,
            ):
                callback(root / "stage")

            self.assertIs(raised.exception, prefetched_err)

    def test_build_falls_back_to_fetch_with_bootstrap_when_not_prefetched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            link = pan.PanoptoLink(
                url="https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=miss-1",
                course_root=root,
            )
            key = "panopto:miss-1"
            ctx = self._make_context(root)

            provider = PanoptoProvider()
            callback = provider.build(ctx, {"asset_id": key, "source": link})

            with (
                patch.object(provider, "fetch_with_bootstrap", return_value={"Delivery": {"ok": True}}) as fetch_mock,
                patch.object(pan, "save_transcripts", return_value={"status": "downloaded"}) as save_mock,
            ):
                result = callback(stage)

            self.assertEqual(result, {"status": "downloaded"})
            fetch_mock.assert_called_once_with(ctx, link)
            saved_link, saved_data = save_mock.call_args.args
            self.assertEqual(saved_link.course_root, stage)
            self.assertEqual(saved_data, {"Delivery": {"ok": True}})


class PyreflyCheckTests(unittest.TestCase):
    def _pyrefly_bin(self) -> str:
        binary = shutil.which("pyrefly")
        self.assertIsNotNone(binary, "pyrefly must be installed in the test environment")
        assert binary is not None
        return binary

    def test_pyrefly_check_passes_on_repository(self) -> None:
        proc = subprocess.run(
            [self._pyrefly_bin(), "check"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"pyrefly check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("0 errors", proc.stderr + proc.stdout)

    def test_pyrefly_check_fails_on_synthetic_missing_attribute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "pyrefly.toml").write_text(
                'project-includes = ["synthetic_violation.py"]\n',
                encoding="utf-8",
            )
            bad_file = tmp_dir / "synthetic_violation.py"
            bad_file.write_text(
                "def trigger(exc: KeyboardInterrupt) -> None:\n"
                "    exc.solution = 'should fail missing-attribute'\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [self._pyrefly_bin(), "check"],
                cwd=tmp_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, msg="Expected pyrefly check to fail on missing-attribute")
            self.assertIn("missing-attribute", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
