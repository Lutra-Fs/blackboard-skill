from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from blackboard.sync_models import Attachment, Page
from blackboard import archive_io
from blackboard import providers
from blackboard.runtime import CommandExecutionError
from blackboard import youtube_transcripts as yt
from blackboard import url_policy

class YouTubeUrlTests(unittest.TestCase):
    def test_video_transcript_host_allowlist(self) -> None:
        accept = (
            "www.youtube.com",
            "youtube.com",
            "youtu.be",
            "www.youtube-nocookie.com",
            "www.ted.com",
        )
        for host in accept:
            self.assertTrue(url_policy.is_video_transcript_url(f"https://{host}/x"), host)
        reject = (
            "https://example.com/watch?v=x",
            "https://learn.example.edu/",
            "ftp://www.youtube.com/watch?v=x",
            "not a url",
        )
        for url in reject:
            self.assertFalse(url_policy.is_video_transcript_url(url), url)

    def test_canonical_viewer_url_raises_for_non_youtube(self) -> None:
        for bad in ("https://example.com/x", "https://learn.example.edu/outline", ""):
            with self.assertRaises(ValueError):
                yt.canonical_viewer_url(bad)


class CaptionProjectionTests(unittest.TestCase):
    SAMPLE_VTT = (
        "WEBVTT\n\n"
        "NOTE auto-generated\n\n"
        "00:00:00.000 --> 00:00:02.560\n"
        "hi there <c.bg_green>everyone</c>\n\n"
        "00:00:02.560 --> 00:00:05.000\n"
        "welcome &amp; &#39;again&#39;\n\n"
        "00:00:06.000 --> 00:00:08.000\n"
        "second cue\n\n"
    )


    def test_safe_caption_items_drops_malformed_rows(self) -> None:
        raw = [
            {"Caption": "ok", "Time": 1, "CaptionDuration": 2},
            {"Caption": "", "Time": 3, "CaptionDuration": 1},          # dropped: empty caption
            {"Caption": "bad", "Time": "x", "CaptionDuration": 1},     # dropped: non-numeric Time
            "not a dict",                                                # dropped
            {"Caption": "extra", "Time": 4, "CaptionDuration": 1, "x": 9},  # kept, x stripped
        ]
        safe = yt.safe_caption_items(raw)
        self.assertEqual(safe, [
            {"Caption": "ok", "Time": 1.0, "CaptionDuration": 2.0},
            {"Caption": "extra", "Time": 4.0, "CaptionDuration": 1.0},
        ])


class LinkDiscoveryTests(unittest.TestCase):
    def _build_course(self, tmp: Path):
        course_root = tmp / "TEAC7116"
        pages = [
            Page('_9002_1', 'Video Lecture', None, None, 0, ['Video Lecture'], '', '',
                 attachments=[Attachment('Not a video', 'https://example.com/file.pdf'),
                              Attachment('Short video', 'https://www.youtube.com/shorts/qMmIVwyMrWE')],
                 child_links=[{'href': 'https://www.youtube.com/watch?v=qMmIVwyMrWF&t=42s&feature=share'}],
                 external_links=[{'text': '', 'href': 'https://www.youtube-nocookie.com/embed/qMmIVwyMrWA'},
                  {'text': 'Milgram', 'href': 'https://www.youtube.com/watch?v=O1VOZhwRvWo'},
                  {'href': 'https://www.youtube.com/watch?v=qMmIVwyMrWA'},
                  {'href': 'https://www.youtube-nocookie.com/embed/qMmIVwyMrWB'},
                  {'href': 'https://youtu.be/qMmIVwyMrWC'},
                  {'href': 'https://www.youtube.com/embed/qMmIVwyMrWD'},
                  {'href': 'https://www.ted.com/talks/dan_meyer_math_class_needs_a_makeover'},
                  {'href': 'https://www.ted.com/talks/dan_meyer_math_class_needs_a_makeover?utm_source=twitter'},
                  {'href': 'https://www.ted.com/talks/dan_meyer_math_class_needs_a_makeover_alt?utm_source=twitter'},
                  {'href': 'https://www.youtube.com/'},
                  {'href': 'https://www.youtube.com/channel/UC123'},
                  {'href': 'https://www.ted.com/'},
                  {'href': 'https://www.ted.com/playlists/42'},
                  {'href': 'https://example.com/watch?v=x'}]),
            Page('_9004_1', 'Video Lecture', None, None, 0, ['Video Lecture'], '', '',
                 external_links=[{'text': 'Lecture', 'href': 'https://youtu.be/qMmIVwyMrWA'}]),
        ]
        return course_root, pages

    def test_iter_youtube_links_dedupes_and_skips_non_youtube(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            course_root, pages = self._build_course(Path(tmpdir))
            links = yt.iter_youtube_links(course_root, pages=pages)
            expected = {
                video_id: f"https://www.youtube.com/watch?v={video_id}"
                for video_id in ("O1VOZhwRvWo", "qMmIVwyMrWA", "qMmIVwyMrWB", "qMmIVwyMrWC", "qMmIVwyMrWD", "qMmIVwyMrWE", "qMmIVwyMrWF")
            }
            expected.update({
                slug: f"https://www.ted.com/talks/{slug}"
                for slug in ("dan_meyer_math_class_needs_a_makeover", "dan_meyer_math_class_needs_a_makeover_alt")
            })
            self.assertEqual(len(links), len(expected))
            self.assertEqual({link.url for link in links}, set(expected.values()))
            self.assertEqual({link.video_id: link.url for link in links}, expected)
            # The duplicated nocookie/youtu.be forms collapsed onto one link.
            qmm = [link for link in links if link.video_id == "qMmIVwyMrWA"][0]
            self.assertEqual(qmm.url, "https://www.youtube.com/watch?v=qMmIVwyMrWA")


class CookieFallbackTests(unittest.TestCase):
    def test_public_caption_is_tried_before_explicit_browser_cookies(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Lecture 1", "uploader": "U", "uploader_id": "UC1",
            "duration": 3071, "upload_date": "20260101", "view_count": 5,
            "like_count": 2, "evil": "drop", "subtitles": {"en": []},
            "automatic_captions": {},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink(
                "https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir)
            )
            with patch.object(
                yt, "fetch_transcripts", side_effect=[{}, {"en": ("vtt", vtt)}]
            ) as fetch:
                result = yt.save_transcripts(
                    link, meta, languages=["en"], cookies_browser="firefox"
                )
            out = Path(result["out_dir"])
            captions = json.loads((out / "captions_en.json").read_text(encoding="utf-8"))
            self.assertEqual(len(captions), 3)
            self.assertEqual(captions[0], {"Caption": "hi there everyone", "Time": 0.0, "CaptionDuration": 2.56})
            self.assertEqual(captions[1]["Caption"], "welcome & 'again'")
            self.assertEqual(captions[2]["Caption"], "second cue")
            for caption in captions:
                self.assertEqual(set(caption), {"Caption", "Time", "CaptionDuration"})
            srt = (out / "captions_en.srt").read_text(encoding="utf-8")
            self.assertIn("00:00:00,000 --> 00:00:02,560", srt)
            self.assertIn("hi there everyone", srt)
            md = (out / "transcript_en.md").read_text(encoding="utf-8")
            self.assertIn("# Lecture 1", md)
            self.assertIn("`00:00:00.000` hi there everyone", md)
            summary = json.loads((out / "video.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["kind"], "youtube-video-summary")
            self.assertNotIn("evil", summary["video"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(fetch.call_args_list[0].kwargs["cookies_browser"], None)
        self.assertEqual(fetch.call_args_list[1].kwargs["cookies_browser"], "firefox")

    def test_used_cookies_browser_skips_unauthenticated_subtitle_attempt(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Lecture 1", "subtitles": {"en": []}, "automatic_captions": {}}
        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir))
            with patch.object(yt, "fetch_transcripts", return_value={"en": ("vtt", vtt)}) as fetch:
                result = yt.save_transcripts(
                    link,
                    meta,
                    languages=["en"],
                    cookies_browser="firefox",
                    used_cookies_browser="firefox",
                )
        self.assertEqual(result["status"], "downloaded")
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[1], ["en"])
        self.assertEqual(fetch.call_args.kwargs["cookies_browser"], "firefox")

    def test_batched_fetch_transcripts_downloads_two_languages_in_one_spawn(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Lecture 1", "subtitles": {"en": [], "es": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class FakeRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                langs = cmd[cmd.index("--sub-langs") + 1].split(",")
                for lang in langs:
                    out_prefix.with_name(f"{out_prefix.name}.{lang}.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir))
            result = yt.save_transcripts(
                link, meta, languages=["en", "es"], cookies_browser=None, runner=FakeRunner()
            )
            out = Path(result["out_dir"])
            self.assertTrue((out / "captions_en.json").exists())
            self.assertTrue((out / "captions_es.json").exists())
            summary = json.loads((out / "video.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["caption_languages"], ["en", "es"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("--sub-langs") + 1], "en,es")

    def test_partial_batch_preserves_written_vtt_and_retries_only_missing_languages(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Lecture 1", "subtitles": {"en": [], "es": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class FakeRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                has_cookies = "--cookies-from-browser" in cmd
                if not has_cookies:
                    # Partial failure: en succeeds, es fails, yt-dlp exits non-zero.
                    out_prefix.with_name(f"{out_prefix.name}.en.vtt").write_text(vtt, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="partial failure")
                langs = cmd[cmd.index("--sub-langs") + 1].split(",")
                for lang in langs:
                    out_prefix.with_name(f"{out_prefix.name}.{lang}.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir))
            result = yt.save_transcripts(
                link, meta, languages=["en", "es"], cookies_browser="firefox", runner=FakeRunner()
            )
            out = Path(result["out_dir"])
            self.assertTrue((out / "captions_en.json").exists())
            self.assertTrue((out / "captions_es.json").exists())
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--sub-langs") + 1], "en,es")
        self.assertNotIn("--cookies-from-browser", calls[0])
        self.assertEqual(calls[1][calls[1].index("--sub-langs") + 1], "es")
        self.assertIn("--cookies-from-browser", calls[1])

    def test_youtube_provider_propagates_cookie_fallback_to_single_subtitle_spawn(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Gated Lecture", "subtitles": {"en": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class CookieGatedRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                has_cookies = "--cookies-from-browser" in cmd
                if not has_cookies:
                    if check:
                        raise CommandExecutionError("Sign in to confirm you're not a bot")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Sign in required")
                if "--dump-json" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(meta) + "\n", stderr="")
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                langs = cmd[cmd.index("--sub-langs") + 1].split(",")
                for lang in langs:
                    out_prefix.with_name(f"{out_prefix.name}.{lang}.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser="firefox"),
                runner=CookieGatedRunner(),
            )
            resource = {"source": link}
            build_fn = providers.YouTubeProvider().build(ctx, resource)
            result = build_fn(stage)
        self.assertEqual(result["status"], "downloaded")
        # 1 failed unauthenticated metadata + 1 authenticated metadata + 1 authenticated subtitle
        self.assertEqual(len(calls), 3)
        subtitle_calls = [cmd for cmd in calls if "--write-subs" in cmd]
        self.assertEqual(len(subtitle_calls), 1)
        self.assertIn("--cookies-from-browser", subtitle_calls[0])
        self.assertEqual(subtitle_calls[0][subtitle_calls[0].index("--cookies-from-browser") + 1], "firefox")

    def test_fetch_transcript_wrapper_returns_single_language(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT

        class FakeRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                out_prefix.with_name(f"{out_prefix.name}.en.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        fetched = yt.fetch_transcript(
            "https://www.youtube.com/watch?v=abc123",
            "en",
            cookies_browser=None,
            runner=FakeRunner(),
        )
        self.assertEqual(fetched, ("vtt", vtt))


class YtdlpResolutionTests(unittest.TestCase):
    """yt-dlp stays behind the subprocess boundary and is resolved per invocation."""

    def test_prefers_this_interpreters_yt_dlp_module(self) -> None:
        with patch.object(yt.importlib.util, "find_spec", return_value=object()), \
                patch.object(yt.shutil, "which") as which:
            self.assertEqual(yt.ytdlp_command(), [sys.executable, "-m", "yt_dlp"])
        which.assert_not_called()

    def test_falls_back_to_a_path_binary_without_the_module(self) -> None:
        with patch.object(yt.importlib.util, "find_spec", return_value=None), \
                patch.object(yt.shutil, "which", return_value="/opt/homebrew/bin/yt-dlp") as which:
            self.assertEqual(yt.ytdlp_command(), ["/opt/homebrew/bin/yt-dlp"])
        which.assert_called_once_with("yt-dlp")

    def test_missing_yt_dlp_is_an_actionable_command_error(self) -> None:
        with patch.object(yt.importlib.util, "find_spec", return_value=None), \
                patch.object(yt.shutil, "which", return_value=None):
            with self.assertRaises(CommandExecutionError) as ctx:
                yt.ytdlp_command()
        self.assertIn("yt-dlp is not installed", str(ctx.exception))
        self.assertIn("uv run scripts/blackboard_cli.py", str(ctx.exception))

    def test_metadata_runs_yt_dlp_as_a_subprocess_of_this_interpreter(self) -> None:
        calls: list[tuple[list[str], bool, int | None]] = []

        class RecordingRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append((list(cmd), check, timeout))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"title": "Lecture"}) + "\n", stderr="",
                )

        url = "https://www.youtube.com/watch?v=abc123"
        with patch.object(yt.importlib.util, "find_spec", return_value=object()):
            meta = yt.fetch_video_metadata(url, cookies_browser="firefox", runner=RecordingRunner())
        self.assertEqual(meta, {"title": "Lecture"})
        (cmd, check, timeout), = calls
        self.assertEqual(cmd[:4], [sys.executable, "-m", "yt_dlp", "--no-warnings"])
        self.assertEqual(cmd[cmd.index("--cookies-from-browser") + 1], "firefox")
        self.assertIn("--dump-json", cmd)
        self.assertEqual(cmd[-1], url)
        self.assertEqual((check, timeout), (True, 120))

    def test_metadata_failure_points_at_updating_yt_dlp(self) -> None:
        class FailingRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                raise CommandExecutionError("ERROR: [youtube] abc123: Sign in to confirm you're not a bot")

        with self.assertRaises(CommandExecutionError) as ctx:
            yt.fetch_video_metadata(
                "https://www.youtube.com/watch?v=abc123", cookies_browser=None, runner=FailingRunner(),
            )
        self.assertIn("Sign in to confirm you're not a bot", str(ctx.exception))
        self.assertIn("uv run --upgrade scripts/blackboard_cli.py", str(ctx.exception))


class CookiesBrowserValidationTests(unittest.TestCase):
    """``--youtube-cookies-browser`` is checked against an explicit allowlist at the CLI edge."""

    ALLOWED = ("brave", "chrome", "chromium", "edge", "firefox", "opera", "safari", "vivaldi", "whale")

    def test_allowlisted_browsers_with_and_without_a_profile_pass_through_unchanged(self) -> None:
        for browser in self.ALLOWED:
            with self.subTest(browser=browser):
                self.assertEqual(yt.validate_cookies_browser(browser), browser)
                self.assertEqual(yt.validate_cookies_browser(f"{browser}:Profile 1"), f"{browser}:Profile 1")
                self.assertEqual(yt.validate_cookies_browser(f"{browser}:default-release_2"), f"{browser}:default-release_2")
        self.assertEqual(yt.validate_cookies_browser("Firefox"), "Firefox")
        self.assertEqual(yt.validate_cookies_browser("  chrome:Default  "), "chrome:Default")

    def test_none_means_not_requested(self) -> None:
        self.assertIsNone(yt.validate_cookies_browser(None))

    def test_unknown_browsers_and_malformed_values_are_rejected(self) -> None:
        rejected = [
            "netscape", "chrome64", "", " ", ":Default", "chrome:", "chrome:Profile 1:extra",
            "chrome+gnomekeyring", "chrome:Default::container", "chrome/profile", "chrome\\Profile",
            "chromium --user-data-dir=/tmp/x", "chrome;rm -rf /", "chrome$(id)",
        ]
        for value in rejected:
            with self.subTest(value=value), self.assertRaises(ValueError):
                yt.validate_cookies_browser(value)

    def test_path_traversal_and_flag_injection_profiles_are_rejected(self) -> None:
        for profile in ("../../etc", "..", "Profile/../..", "./Default", "-profile-directory=/tmp",
                        "--user-data-dir=x", "-flag", "-", ".", " ", "..."):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                yt.validate_cookies_browser(f"chrome:{profile}")

    def test_value_is_a_single_argv_element_for_ytdlp(self) -> None:
        cmd = yt._ytdlp_base("chrome:Profile 1", "https://www.youtube.com/watch?v=x")
        # The base command ends with the flag pair: callers append the URL, so the
        # value can never be split into extra yt-dlp arguments.
        self.assertEqual(cmd[-2:], ["--cookies-from-browser", "chrome:Profile 1"])
        self.assertEqual(cmd.count("chrome:Profile 1"), 1)
        self.assertEqual(yt._ytdlp_base(None, "https://www.youtube.com/watch?v=x")[-1], "--no-playlist")

    def test_cli_rejects_a_bad_value_as_invalid_input_before_any_archive_work(self) -> None:
        import contextlib
        import io
        import json

        from blackboard import cli
        from blackboard import course_service as service

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(service, "fetch", side_effect=AssertionError("fetch must not run")) as fetch:
            for value in ("netscape", "chrome:../../etc", "chrome:--flag", "chrome:-flag", "chrome+keyring"):
                with self.subTest(value=value), contextlib.redirect_stdout(io.StringIO()) as out:
                    code = cli.main(["fetch", "--site", "https://learn.example.edu", "--root", tmp, "--dry-run",
                                     "--youtube-cookies-browser", value])
                self.assertEqual(code, 2)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["status"], "failed")
                self.assertEqual(payload["errors"][0]["code"], "invalid-input")
                self.assertIn("youtube-cookies-browser", payload["errors"][0]["message"])
            fetch.assert_not_called()

    def test_cli_passes_a_valid_value_to_the_fetch_request(self) -> None:
        import contextlib
        import io

        from blackboard import cli
        from blackboard import course_service as service

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(service, "fetch", return_value={"outcome": "complete"}) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["fetch", "--site", "https://learn.example.edu", "--root", tmp, "--dry-run",
                             "--youtube-cookies-browser", "firefox:Profile 1"])
        self.assertEqual(code, 0)
        self.assertEqual(fetch.call_args.args[1].youtube_cookies_browser, "firefox:Profile 1")


class TrackSelectionTests(unittest.TestCase):
    VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n"

    def capture(self, meta, fetched=True, languages=None):
        with tempfile.TemporaryDirectory() as tmp:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=fixture", Path(tmp))
            def fake_fetch(url, langs, **kwargs):
                return {lang: ("vtt", self.VTT) for lang in langs} if fetched else {}
            with patch.object(yt, "fetch_transcripts", side_effect=fake_fetch) as fetch:
                result = yt.save_transcripts(link, meta, languages=languages or ["en"], cookies_browser=None)
                summary = archive_io.load_json_object(Path(result["out_dir"]) / "video.json", required=True)
            called_langs = [lang for call in fetch.call_args_list for lang in call.args[1]]
            return result, summary, called_langs

    def test_manual_english_variant_preferred_over_automatic(self):
        result, summary, calls = self.capture({"subtitles": {"en-GB": []}, "automatic_captions": {"en": []}})
        self.assertEqual(calls, ["en-GB"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(summary["caption_tracks"], [{"language": "en-GB", "source": "manual"}])

    def test_original_automatic_english_is_not_absent(self):
        result, summary, calls = self.capture({"automatic_captions": {"en-orig": [], "en": []}})
        self.assertEqual(calls, ["en-orig"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(summary["caption_tracks"], [{"language": "en-orig", "source": "automatic"}])

    def test_other_language_does_not_mean_video_has_no_captions(self):
        result, summary, calls = self.capture({"subtitles": {"de-DE": []}})
        self.assertEqual(result["status"], "no-captions")
        self.assertEqual(summary["caption_probe"]["reason"], "no-requested-language")
        self.assertEqual(summary["caption_probe"]["available_manual_languages"], ["de-DE"])
        self.assertEqual(calls, [])

    def test_genuinely_no_tracks_is_cached_with_probe_time(self):
        result, summary, calls = self.capture({})
        self.assertEqual(result["status"], "no-captions")
        self.assertEqual(summary["caption_probe"]["reason"], "no-tracks")
        self.assertTrue(summary["caption_probe"]["checked_at"])
        self.assertEqual(calls, [])

    def test_available_track_download_failure_is_not_absence(self):
        result, summary, calls = self.capture({"subtitles": {"en-US": []}}, fetched=False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(summary["caption_probe"]["reason"], "capture-failed")
        self.assertIn("en-US", result["error"])
        self.assertEqual(calls, ["en-US"])

    def test_explicit_regional_language_stays_exact(self):
        result, summary, calls = self.capture({"subtitles": {"en-GB": [], "en-US": []}}, languages=["en-US"])
        self.assertEqual(calls, ["en-US"])
        self.assertEqual(result["status"], "downloaded")


try:
    from yt_dlp.extractor.ted import TedTalkIE
except ImportError:
    TedTalkIE = None


@unittest.skipIf(TedTalkIE is None, "Run with the installed yt-dlp interpreter to test its plugin contract")
class TedSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "scripts/blackboard/ytdlp-plugins/ted-schema/yt_dlp_plugins/extractor/ted_schema.py"
        spec = importlib.util.spec_from_file_location("blackboard_ted_schema_test", path)
        cls.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.plugin)

    def bridge(self, video):
        data = {"props": {"pageProps": {"videoData": video}}}
        with patch.object(TedTalkIE, "_search_nextjs_data", return_value=data):
            return self.plugin.TedTalkSchemaIE()._search_nextjs_data("fixture", "855")["props"]["pageProps"]["videoData"]

    def test_current_player_object_is_adapted_for_old_extractor(self):
        player = {"resources": {"h264": []}, "languages": [{"languageCode": "en"}]}
        result = self.bridge({"id": "855", "videoPlayerData": player})
        self.assertEqual(json.loads(result["playerData"]), player)
        self.assertEqual(result["videoPlayerData"], player)

    def test_existing_legacy_player_data_remains_unchanged(self):
        old = '{"resources": {"h264": []}}'
        self.assertEqual(self.bridge({"playerData": old, "videoPlayerData": {"different": True}})["playerData"], old)

    def test_missing_or_invalid_current_player_is_not_fabricated(self):
        for current in (None, [], "not-a-player"):
            with self.subTest(current=current):
                result = self.bridge({"videoPlayerData": current})
                self.assertNotIn("playerData", result)


if __name__ == "__main__":
    unittest.main()
