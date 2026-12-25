from __future__ import annotations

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
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                if "--write-info-json" in cmd:
                    out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                        json.dumps(meta), encoding="utf-8"
                    )
                if "--write-subs" in cmd:
                    out_prefix.with_name(f"{out_prefix.name}.en.vtt").write_text(vtt, encoding="utf-8")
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
        # 1 failed unauthenticated combined attempt + 1 authenticated combined attempt
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--cookies-from-browser", calls[0])
        self.assertIn("--write-info-json", calls[0])
        self.assertIn("--write-subs", calls[0])
        self.assertIn("--cookies-from-browser", calls[1])
        self.assertEqual(calls[1][calls[1].index("--cookies-from-browser") + 1], "firefox")
        self.assertIn("--write-info-json", calls[1])
        self.assertIn("--write-subs", calls[1])

    def test_youtube_provider_public_video_uses_single_combined_spawn(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Public Lecture", "subtitles": {"en": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class PublicRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                    json.dumps(meta), encoding="utf-8"
                )
                out_prefix.with_name(f"{out_prefix.name}.en.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=pub123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser=None),
                runner=PublicRunner(),
            )
            result = providers.YouTubeProvider().build(ctx, {"source": link})(stage)
            out = Path(result["out_dir"])
            self.assertTrue((out / "transcript_en.vtt").exists())
            self.assertTrue((out / "captions_en.srt").exists())
            self.assertTrue((out / "captions_en.json").exists())
            self.assertTrue((out / "transcript_en.md").exists())
            self.assertTrue((out / "video.json").exists())
            self.assertTrue((out / "source.json").exists())
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(calls), 1)
        self.assertIn("--write-info-json", calls[0])
        self.assertIn("--write-subs", calls[0])
        self.assertEqual(calls[0][calls[0].index("--sub-langs") + 1], "en,en-.*")

    def test_combined_capture_writes_only_selected_caption_track_from_multiple_variants(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {
            "title": "Variants Lecture",
            "subtitles": {"en-GB": []},
            "automatic_captions": {"en-orig": [], "en": []},
        }
        calls: list[list[str]] = []

        class MultiVariantRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                    json.dumps(meta), encoding="utf-8"
                )
                for variant in ("en", "en-GB", "en-orig"):
                    out_prefix.with_name(f"{out_prefix.name}.{variant}.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=var123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser=None),
                runner=MultiVariantRunner(),
            )
            result = providers.YouTubeProvider().build(ctx, {"source": link})(stage)
            out = Path(result["out_dir"])
            vtt_files = sorted(p.name for p in out.glob("transcript_*.vtt"))
            summary = json.loads((out / "video.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(calls), 1)
        self.assertEqual(vtt_files, ["transcript_en-GB.vtt"])
        self.assertEqual(summary["caption_tracks"], [{"language": "en-GB", "source": "manual"}])
        self.assertEqual(summary["caption_languages"], ["en-GB"])

    def test_combined_capture_partial_cookie_fallback_retries_only_missing_subtitles(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "Partial Gated", "subtitles": {"en-US": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class PartialCookieRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                if "--cookies-from-browser" not in cmd:
                    # Metadata succeeds unauthenticated, but subtitle download fails.
                    out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                        json.dumps(meta), encoding="utf-8"
                    )
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP Error 429")
                for lang in cmd[cmd.index("--sub-langs") + 1].split(","):
                    out_prefix.with_name(f"{out_prefix.name}.{lang}.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=part123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser="firefox"),
                runner=PartialCookieRunner(),
            )
            result = providers.YouTubeProvider().build(ctx, {"source": link})(stage)
            out = Path(result["out_dir"])
            self.assertTrue((out / "transcript_en-US.vtt").exists())
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(len(calls), 2)
        self.assertIn("--write-info-json", calls[0])
        self.assertNotIn("--cookies-from-browser", calls[0])
        self.assertNotIn("--write-info-json", calls[1])
        self.assertIn("--cookies-from-browser", calls[1])
        self.assertEqual(calls[1][calls[1].index("--cookies-from-browser") + 1], "firefox")
        self.assertEqual(calls[1][calls[1].index("--sub-langs") + 1], "en-US")

    def test_combined_capture_no_matching_captions_records_probe_in_one_spawn(self):
        meta = {"title": "German Only", "subtitles": {"de-DE": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class NoMatchRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                    json.dumps(meta), encoding="utf-8"
                )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            stage = Path(tmpdir)
            link = yt.YouTubeLink("https://www.youtube.com/watch?v=de123", course_root=stage)
            ctx = SimpleNamespace(
                request=SimpleNamespace(youtube_cookies_browser="firefox"),
                runner=NoMatchRunner(),
            )
            result = providers.YouTubeProvider().build(ctx, {"source": link})(stage)
            summary = json.loads((Path(result["out_dir"]) / "video.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "no-captions")
        self.assertEqual(summary["caption_probe"]["reason"], "no-requested-language")
        self.assertEqual(len(calls), 1)

    def test_combined_capture_preserves_plugin_dirs_for_ted_urls(self):
        vtt = CaptionProjectionTests.SAMPLE_VTT
        meta = {"title": "TED Talk", "subtitles": {"en": []}, "automatic_captions": {}}
        calls: list[list[str]] = []

        class TedRunner:
            def run(self, cmd, *, cwd=None, check=True, timeout=None):
                calls.append(list(cmd))
                out_prefix = Path(cmd[cmd.index("-o") + 1])
                out_prefix.with_name(f"{out_prefix.name}.info.json").write_text(
                    json.dumps(meta), encoding="utf-8"
                )
                out_prefix.with_name(f"{out_prefix.name}.en.vtt").write_text(vtt, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        returned_meta, prefetched = yt.fetch_video_and_transcripts(
            "https://www.ted.com/talks/dan_meyer_math_class_needs_a_makeover",
            ["en", "en-US"],
            cookies_browser=None,
            runner=TedRunner(),
        )
        self.assertEqual(returned_meta["title"], "TED Talk")
        self.assertEqual(prefetched, {"en": ("vtt", vtt)})
        self.assertEqual(len(calls), 1)
        self.assertIn("--plugin-dirs", calls[0])
        plugin_dir = Path(calls[0][calls[0].index("--plugin-dirs") + 1])
        self.assertEqual(plugin_dir.name, "ytdlp-plugins")
        self.assertEqual(calls[0][calls[0].index("--sub-langs") + 1], "en,en-.*,en-US")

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
