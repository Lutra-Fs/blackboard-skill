from __future__ import annotations

import builtins
import contextlib
import http.server
import io
import json
import sys
import tempfile
import threading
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

    def test_batched_fetch_transcripts_downloads_two_languages_in_one_session(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Lecture 1",
            "subtitles": {
                "en": [{"ext": "json3", "url": "https://example.test/en.json3"}, {"ext": "vtt", "url": "https://example.test/en.vtt"}],
                "es": [{"ext": "vtt", "url": "https://example.test/es.vtt"}],
            },
            "automatic_captions": {},
        }
        created_opts: list[dict] = []
        downloaded_urls: list[str] = []

        class FakeYoutubeDL:
            def __init__(self, opts):
                created_opts.append(dict(opts))

            def dl(self, name, info, subtitle=False):
                self.assert_subtitle = subtitle
                downloaded_urls.append(info["url"])
                Path(name).write_text(vtt, encoding="utf-8")
                return True

            def close(self):
                pass

        fake_yt_dlp = SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=SimpleNamespace(YoutubeDLError=RuntimeError),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir))
            with patch.object(yt, "_import_yt_dlp", return_value=fake_yt_dlp):
                result = yt.save_transcripts(
                    link, meta, languages=["en", "es"], cookies_browser=None
                )
            out = Path(result["out_dir"])
            self.assertTrue((out / "captions_en.json").exists())
            self.assertTrue((out / "captions_es.json").exists())
            summary = json.loads((out / "video.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["caption_languages"], ["en", "es"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(created_opts), 1)
        self.assertNotIn("cookiesfrombrowser", created_opts[0])
        self.assertEqual(downloaded_urls, ["https://example.test/en.vtt", "https://example.test/es.vtt"])

    def test_partial_batch_preserves_written_vtt_and_retries_only_missing_languages(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Lecture 1",
            "subtitles": {
                "en": [{"ext": "vtt", "url": "https://example.test/en.vtt"}],
                "es": [{"ext": "vtt", "url": "https://example.test/es.vtt"}],
            },
            "automatic_captions": {},
        }
        created_opts: list[dict] = []
        extract_calls: list[tuple[str, bool]] = []
        downloaded_urls: list[tuple[bool, str]] = []

        class FakeYdlError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, opts):
                self.opts = dict(opts)
                created_opts.append(self.opts)

            def extract_info(self, url, download=False):
                extract_calls.append((url, download))
                return meta

            def dl(self, name, info, subtitle=False):
                has_cookies = "cookiesfrombrowser" in self.opts
                downloaded_urls.append((has_cookies, info["url"]))
                if not has_cookies and info["url"].endswith("es.vtt"):
                    raise FakeYdlError("429 Too Many Requests")
                Path(name).write_text(vtt, encoding="utf-8")
                return True

            def close(self):
                pass

        fake_yt_dlp = SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=SimpleNamespace(YoutubeDLError=FakeYdlError),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=Path(tmpdir))
            with patch.object(yt, "_import_yt_dlp", return_value=fake_yt_dlp):
                result = yt.save_transcripts(
                    link, meta, languages=["en", "es"], cookies_browser="firefox"
                )
            out = Path(result["out_dir"])
            self.assertTrue((out / "captions_en.json").exists())
            self.assertTrue((out / "captions_es.json").exists())
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(created_opts), 2)
        self.assertNotIn("cookiesfrombrowser", created_opts[0])
        self.assertEqual(created_opts[1]["cookiesfrombrowser"], ("firefox", None, None, None))
        # Retry with cookies re-extracts metadata once and downloads only the missing track (es).
        self.assertEqual(extract_calls, [("https://www.youtube.com/watch?v=abc123", False)])
        self.assertEqual(
            downloaded_urls,
            [
                (False, "https://example.test/en.vtt"),
                (False, "https://example.test/es.vtt"),
                (True, "https://example.test/es.vtt"),
            ],
        )

    def test_youtube_provider_propagates_cookie_fallback_and_reuses_authenticated_session(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Gated Lecture",
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.test/en.vtt"}]},
            "automatic_captions": {},
        }
        created_opts: list[dict] = []
        extract_calls: list[tuple[bool, str]] = []
        dl_calls: list[tuple[bool, str]] = []
        closed_count = 0

        class FakeYdlError(Exception):
            pass

        class CookieGatedYoutubeDL:
            def __init__(self, opts):
                self.opts = dict(opts)
                created_opts.append(self.opts)

            def extract_info(self, url, download=False):
                has_cookies = "cookiesfrombrowser" in self.opts
                extract_calls.append((has_cookies, url))
                if not has_cookies:
                    raise FakeYdlError("Sign in to confirm you're not a bot")
                return meta

            def dl(self, name, info, subtitle=False):
                has_cookies = "cookiesfrombrowser" in self.opts
                dl_calls.append((has_cookies, info["url"]))
                Path(name).write_text(vtt, encoding="utf-8")
                return True

            def close(self):
                nonlocal closed_count
                closed_count += 1

        fake_yt_dlp = SimpleNamespace(
            YoutubeDL=CookieGatedYoutubeDL,
            utils=SimpleNamespace(YoutubeDLError=FakeYdlError),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=abc123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser="firefox"),
            )
            resource = {"source": link}
            with patch.object(yt, "_import_yt_dlp", return_value=fake_yt_dlp):
                build_fn = providers.YouTubeProvider().build(ctx, resource)
                result = build_fn(stage)
        self.assertEqual(result["status"], "downloaded")
        # 1 failed unauthenticated session + 1 authenticated session reused for both metadata & subtitle
        self.assertEqual(len(created_opts), 2)
        self.assertNotIn("cookiesfrombrowser", created_opts[0])
        self.assertEqual(created_opts[1]["cookiesfrombrowser"], ("firefox", None, None, None))
        self.assertEqual(
            extract_calls,
            [
                (False, "https://www.youtube.com/watch?v=abc123"),
                (True, "https://www.youtube.com/watch?v=abc123"),
            ],
        )
        self.assertEqual(dl_calls, [(True, "https://example.test/en.vtt")])
        self.assertEqual(closed_count, 2)

    def test_fetch_transcript_wrapper_returns_single_language(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Lecture",
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.test/en.vtt"}]},
            "automatic_captions": {},
        }

        class FakeYoutubeDL:
            def __init__(self, opts):
                self.opts = opts

            def extract_info(self, url, download=False):
                return meta

            def dl(self, name, info, subtitle=False):
                Path(name).write_text(vtt, encoding="utf-8")
                return True

            def close(self):
                pass

        fake_yt_dlp = SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=SimpleNamespace(YoutubeDLError=RuntimeError),
        )
        with patch.object(yt, "_import_yt_dlp", return_value=fake_yt_dlp):
            fetched = yt.fetch_transcript(
                "https://www.youtube.com/watch?v=abc123",
                "en",
                cookies_browser=None,
            )
        self.assertEqual(fetched, ("vtt", vtt))

    def test_missing_yt_dlp_raises_actionable_command_execution_error(self):
        real_import = builtins.__import__

        def block_yt_dlp(name, *args, **kwargs):
            if name == "yt_dlp" or name.startswith("yt_dlp."):
                raise ModuleNotFoundError("No module named 'yt_dlp'")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=block_yt_dlp):
            with self.assertRaises(CommandExecutionError) as cm:
                yt.fetch_video_metadata("https://www.youtube.com/watch?v=abc123", cookies_browser=None)
        self.assertIn("pip install yt-dlp", str(cm.exception))

    def test_cookies_browser_spec_parsing(self):
        self.assertEqual(yt._parse_cookies_browser("firefox"), ("firefox", None, None, None))
        self.assertEqual(yt._parse_cookies_browser("Chrome:Profile 1"), ("chrome", "Profile 1", None, None))
        self.assertEqual(
            yt._parse_cookies_browser("firefox+gnomekeyring:default::Work"),
            ("firefox", "default", "GNOMEKEYRING", "Work"),
        )
        with self.assertRaises(CommandExecutionError):
            yt._parse_cookies_browser("   ")

    def test_inline_subtitle_data_is_used_without_downloading(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Inline Lecture",
            "subtitles": {"en": [{"ext": "vtt", "data": vtt}]},
            "automatic_captions": {},
        }

        class NoDownloadYoutubeDL:
            def __init__(self, opts):
                pass

            def dl(self, name, info, subtitle=False):
                raise AssertionError("dl should not be called for inline subtitle data")

            def close(self):
                pass

        fake_yt_dlp = SimpleNamespace(
            YoutubeDL=NoDownloadYoutubeDL,
            utils=SimpleNamespace(YoutubeDLError=RuntimeError),
        )
        with patch.object(yt, "_import_yt_dlp", return_value=fake_yt_dlp):
            fetched = yt.fetch_transcript(
                "https://www.youtube.com/watch?v=abc123",
                "en",
                cookies_browser=None,
                meta=meta,
            )
        self.assertEqual(fetched, ("vtt", vtt))

    def test_real_yt_dlp_downloads_vtt_silently_over_local_http(self):
        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            self.skipTest("yt_dlp is not installed in this interpreter")

        vtt = CaptionProjectionTests.SAMPLE_VTT

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt")
                self.end_headers()
                self.wfile.write(vtt.encode("utf-8"))

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            meta = {
                "title": "Local HTTP Lecture",
                "subtitles": {"en": [{"ext": "vtt", "url": f"http://127.0.0.1:{port}/en.vtt"}]},
                "automatic_captions": {},
            }
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                fetched = yt.fetch_transcript(
                    "https://www.youtube.com/watch?v=abc123",
                    "en",
                    cookies_browser=None,
                    meta=meta,
                )
            self.assertEqual(fetched, ("vtt", vtt))
            self.assertEqual(stdout_buf.getvalue(), "")
            self.assertEqual(stderr_buf.getvalue(), "")
        finally:
            srv.shutdown()
            srv.server_close()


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


if __name__ == "__main__":
    unittest.main()
