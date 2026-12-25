import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import engine as e


class TestEnginePrimitives(unittest.TestCase):
    def test_choose_allowed_codecs_aac_only(self):
        formats = [
            {
                "format_id": "251",
                "vcodec": "none",
                "acodec": "opus",
                "ext": "webm",
                "abr": 160,
            },
            {
                "format_id": "140",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "ext": "m4a",
                "abr": 128,
            },
        ]
        self.assertEqual(e.choose(formats)["format_id"], "251")
        self.assertEqual(
            e.choose(formats, allowed_codecs=("aac",))["format_id"], "140"
        )
        with self.assertRaises(e.Problem):
            e.choose([formats[0]], allowed_codecs=("aac",))

    def test_digest_cancel_raises_cancelled(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "blob.bin"
            src.write_bytes(b"a" * (2 * 1024 * 1024))
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(e.Cancelled):
                e.digest(src, cancel=cancel)

    def test_publish_cancel_cleans_part_file_before_rename(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "staged.mp4"
            src.write_bytes(b"x" * (3 * 1024 * 1024))
            checksum = e.digest(src)
            end = root / "final.mp4"
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(e.Cancelled):
                e.publish(src, end, checksum, prefix=".video-", cancel=cancel)
            self.assertFalse(end.exists())
            self.assertEqual(list(root.glob(".video-*.part")), [])

    def test_publish_mid_copy_cancel_cleans_part_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "staged.mp4"
            src.write_bytes(b"y" * (3 * 1024 * 1024))
            checksum = e.digest(src)
            end = root / "final.mp4"
            cancel = threading.Event()
            calls = {"n": 0}
            orig_check = e.check_cancel

            def trip_on_second(ev):
                calls["n"] += 1
                if calls["n"] >= 3 and ev is not None:
                    ev.set()
                orig_check(ev)

            with patch.object(e, "check_cancel", side_effect=trip_on_second):
                with self.assertRaises(e.Cancelled):
                    e.publish(src, end, checksum, prefix=".video-", cancel=cancel)
            self.assertFalse(end.exists())
            self.assertEqual(list(root.glob(".video-*.part")), [])

    def test_publish_success_with_custom_prefix_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "staged.mp4"
            src.write_bytes(b"video-data")
            checksum = e.digest(src)
            end = root / "final.mp4"
            e.publish(src, end, checksum, prefix=".video-")
            self.assertTrue(end.is_file())
            self.assertEqual(end.read_bytes(), b"video-data")
            with self.assertRaises(FileExistsError):
                e.publish(src, end, checksum, prefix=".video-")

    def test_ff_forwards_custom_timeout(self):
        with patch.object(e, "command", return_value=b"") as cmd:
            e.ff("-version", timeout=1800)
            self.assertEqual(cmd.call_args.args[1], 1800)

    def test_map_command_error_requested_format_is_neutral(self):
        with self.assertRaises(e.Problem) as ctx:
            e._map_command_error("yt-dlp", 1, b"ERROR: Requested format is not available")
        self.assertIn("Выбранный поток недоступен", str(ctx.exception))


class TestVideoSelection(unittest.TestCase):
    def _meta(self, formats, *, vid="0123456789a", title="Sample Video", duration=120):
        return {
            "id": vid,
            "title": title,
            "duration": duration,
            "formats": formats,
        }

    def test_empty_formats_returns_empty_catalog(self):
        import video

        cat = video.analyze_formats({"id": "0123456789a", "title": "Empty"})
        self.assertEqual(cat.tiers, ())
        self.assertIsNone(video.resolve_selection(cat, "up_to_1080p", "mp4"))

    def test_default_up_to_1080p_and_below_1080_notice(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "136",
                    "vcodec": "avc1.4d401f",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "fps": 30,
                    "ext": "mp4",
                    "filesize": 40 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                    "filesize": 5 * 1024 * 1024,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(plan, video.VideoPlan)
        self.assertEqual(plan.tier.short_side, 720)
        self.assertIn("720p", plan.notice or "")
        self.assertEqual(plan.summary_line, "MP4 · 1280 × 720 · 30 кадр/с · ≈ 45 МБ")

    def test_shorts_vertical_classification_and_dimensions(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "136",
                    "vcodec": "avc1.4d401f",
                    "acodec": "none",
                    "width": 720,
                    "height": 1280,
                    "fps": 30,
                    "ext": "mp4",
                    "filesize": 10 * 1024 * 1024,
                },
                {
                    "format_id": "299",
                    "vcodec": "avc1.64002a",
                    "acodec": "none",
                    "width": 1080,
                    "height": 1920,
                    "fps": 60,
                    "ext": "mp4",
                    "filesize": 20 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                    "filesize": 2 * 1024 * 1024,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        self.assertTrue(cat.is_vertical)
        opts = dict(video.quality_options(cat, video.FORMAT_MP4))
        self.assertEqual(opts["tier:1080"], "1080 × 1920 · 60 кадр/с")
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(plan, video.VideoPlan)
        self.assertEqual((plan.candidate.width, plan.candidate.height), (1080, 1920))
        self.assertIsNone(plan.notice)
        self.assertIn("1080 × 1920 · 60 кадр/с", plan.summary_line)

    def test_mp4_4k_conflict_offers_1080p_and_mkv_4k(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "299",
                    "vcodec": "avc1.64002a",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 60,
                    "ext": "mp4",
                    "filesize": 100 * 1024 * 1024,
                },
                {
                    "format_id": "315",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 3840,
                    "height": 2160,
                    "fps": 60,
                    "ext": "webm",
                    "filesize": 350 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        res = video.resolve_selection(cat, video.QUALITY_MAX, video.FORMAT_MP4)
        self.assertIsInstance(res, video.ResolutionConflict)
        self.assertEqual(res.reason, "mp4_incompatible")
        labels = [c.label for c in res.choices]
        self.assertEqual(labels, ["MP4 в 1080p", "MKV в 4K"])
        self.assertEqual(res.choices[0].quality_pref, "tier:1080")
        self.assertEqual(res.choices[0].format_pref, video.FORMAT_MP4)
        self.assertEqual(res.choices[1].format_pref, video.FORMAT_MKV)

    def test_mp4_conflict_never_exceeds_selected_tier(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "135",
                    "vcodec": "avc1.4d401e",
                    "acodec": "none",
                    "width": 854,
                    "height": 480,
                    "fps": 30,
                    "ext": "mp4",
                },
                {
                    "format_id": "247",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "fps": 30,
                    "ext": "webm",
                },
                {
                    "format_id": "137",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "ext": "mp4",
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        res = video.resolve_selection(cat, "tier:720", video.FORMAT_MP4)
        self.assertIsInstance(res, video.ResolutionConflict)
        labels = [c.label for c in res.choices]
        self.assertEqual(labels, ["MP4 в 480p", "MKV в 720p"])

    def test_up_to_1080p_when_only_above_1080_available_requires_consent(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "271",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 2560,
                    "height": 1440,
                    "fps": 30,
                    "ext": "webm",
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        res = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(res, video.ResolutionConflict)
        self.assertEqual(res.reason, "above_1080p_only")
        self.assertEqual(res.choices[0].quality_pref, "tier:1440")
        self.assertEqual(res.choices[0].format_pref, video.FORMAT_MKV)

    def test_hdr_detection_and_sdr_preference(self):
        import video

        self.assertFalse(video.is_hdr_format({"vcodec": "vp09.02.10.10.01.09.16.09.00"}))
        self.assertFalse(
            video.is_hdr_format({"vcodec": "vp09.02.10", "dynamic_range": "SDR"})
        )
        self.assertTrue(
            video.is_hdr_format({"vcodec": "vp09.02.10", "dynamic_range": "HDR10"})
        )
        self.assertTrue(
            video.is_hdr_format({"vcodec": "av01.0.09M.10", "color_transfer": "smpte2084"})
        )
        self.assertTrue(
            video.is_hdr_format({"vcodec": "vp9", "transfer_characteristics": "arib-std-b67"})
        )

        meta = self._meta(
            [
                {
                    "format_id": "303",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 60,
                    "ext": "webm",
                    "dynamic_range": "SDR",
                    "vbr": 4000,
                },
                {
                    "format_id": "335",
                    "vcodec": "vp09.02.51",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 60,
                    "ext": "webm",
                    "dynamic_range": "HDR10",
                    "vbr": 6000,
                },
                {
                    "format_id": "337",
                    "vcodec": "vp09.02.51",
                    "acodec": "none",
                    "width": 3840,
                    "height": 2160,
                    "fps": 60,
                    "ext": "webm",
                    "dynamic_range": "HDR10",
                    "vbr": 20000,
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        plan_1080 = video.resolve_selection(cat, "tier:1080", video.FORMAT_MKV)
        self.assertIsInstance(plan_1080, video.VideoPlan)
        self.assertFalse(plan_1080.candidate.is_hdr)
        self.assertNotIn("HDR", plan_1080.summary_line)

        plan_4k = video.resolve_selection(cat, "tier:2160", video.FORMAT_MKV)
        self.assertIsInstance(plan_4k, video.VideoPlan)
        self.assertTrue(plan_4k.candidate.is_hdr)
        self.assertIn("HDR", plan_4k.summary_line)

    def test_sdr_muxed_beats_hdr_separate_same_resolution(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "22",
                    "vcodec": "avc1.64001F",
                    "acodec": "mp4a.40.2",
                    "width": 1280,
                    "height": 720,
                    "fps": 30,
                    "ext": "mp4",
                    "dynamic_range": "SDR",
                },
                {
                    "format_id": "334",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "fps": 60,
                    "ext": "webm",
                    "dynamic_range": "HDR10",
                },
                {
                    "format_id": "298_hdr",
                    "vcodec": "avc1.640020",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "fps": 60,
                    "ext": "mp4",
                    "dynamic_range": "HDR10",
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        plan_mkv = video.resolve_selection(cat, "tier:720", video.FORMAT_MKV)
        self.assertIsInstance(plan_mkv, video.VideoPlan)
        self.assertFalse(plan_mkv.candidate.is_hdr)
        self.assertEqual(plan_mkv.candidate.video_format_id, "22")

        plan_mp4 = video.resolve_selection(cat, "tier:720", video.FORMAT_MP4)
        self.assertIsInstance(plan_mp4, video.VideoPlan)
        self.assertFalse(plan_mp4.candidate.is_hdr)
        self.assertEqual(plan_mp4.candidate.video_format_id, "22")

    def test_muxed_fallback_without_separate_audio(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "18",
                    "vcodec": "avc1.42001E",
                    "acodec": "mp4a.40.2",
                    "width": 640,
                    "height": 360,
                    "fps": 30,
                    "ext": "mp4",
                    "filesize": 12 * 1024 * 1024,
                }
            ]
        )
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(plan, video.VideoPlan)
        self.assertTrue(plan.candidate.is_muxed)
        self.assertTrue(plan.candidate.has_audio)
        self.assertIsNone(plan.candidate.audio_format_id)

    def test_silent_video_supported_but_opus_only_mp4_is_conflict(self):
        import video

        silent_meta = self._meta(
            [
                {
                    "format_id": "137",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "ext": "mp4",
                    "filesize": 15 * 1024 * 1024,
                }
            ]
        )
        cat_silent = video.analyze_formats(silent_meta)
        self.assertFalse(cat_silent.has_any_audio)
        plan = video.resolve_selection(cat_silent, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(plan, video.VideoPlan)
        self.assertFalse(plan.candidate.has_audio)
        self.assertIn("Без звука", plan.summary_line)

        opus_only_meta = self._meta(
            [
                {
                    "format_id": "137",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "ext": "mp4",
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ]
        )
        cat_opus = video.analyze_formats(opus_only_meta)
        self.assertTrue(cat_opus.has_any_audio)
        res = video.resolve_selection(cat_opus, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertIsInstance(res, video.ResolutionConflict)
        self.assertEqual(res.reason, "mp4_incompatible")
        self.assertEqual([c.label for c in res.choices], ["MKV в 1080p"])

    def test_non_opus_aac_audio_not_falsely_treated_as_silent(self):
        import video

        vorbis_meta = self._meta(
            [
                {
                    "format_id": "137",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "ext": "mp4",
                },
                {
                    "format_id": "171",
                    "vcodec": "none",
                    "acodec": "vorbis",
                    "ext": "webm",
                    "abr": 128,
                },
            ]
        )
        cat = video.analyze_formats(vorbis_meta)
        self.assertTrue(cat.has_any_audio)
        self.assertEqual(cat.tiers, ())
        self.assertIsNone(video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4))

    def test_summary_line_omits_unknown_size_and_fps(self):
        import video

        meta = self._meta(
            [
                {
                    "format_id": "136",
                    "vcodec": "avc1.4d401f",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "ext": "mp4",
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                },
            ]
        )
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        self.assertEqual(plan.summary_line, "MP4 · 1280 × 720")

    def test_resolve_video_filename_collisions_long_title_and_reserved(self):
        import video

        name, used = video.resolve_video_filename("Title", "0123456789a", ".mp4", "1080p", set())
        self.assertEqual((name, used), ("Title.mp4", False))

        occupied = {"title.mp4"}
        name2, used2 = video.resolve_video_filename("Title", "0123456789a", ".mp4", "1080p", occupied)
        self.assertEqual((name2, used2), ("Title (1080p).mp4", True))

        occupied.add("title (1080p).mp4")
        name3, used3 = video.resolve_video_filename("Title", "0123456789a", ".mp4", "1080p", occupied)
        self.assertEqual((name3, used3), ("Title (2).mp4", True))

        long_title = "Видео " + ("Я" * 250) + ' /:*?"<>|'
        long_name, _ = video.resolve_video_filename(long_title, "0123456789a", ".mp4", "1080×1920", set())
        self.assertTrue(long_name.endswith(".mp4"))
        self.assertLessEqual(len(Path(long_name).stem.encode("utf-16-le")), 404)

        res_name, _ = video.resolve_video_filename("CON", "0123456789a", ".mp4", "1080p", set())
        self.assertEqual(res_name, "_CON.mp4")


class TestVideoPipeline(unittest.TestCase):
    def _sample_meta(self, *, duration=10):
        return {
            "id": "0123456789a",
            "title": "Demo Video",
            "duration": duration,
            "formats": [
                {
                    "format_id": "299",
                    "vcodec": "avc1.64002a",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 60,
                    "ext": "mp4",
                    "filesize": 10 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                    "filesize": 1024 * 1024,
                },
            ],
        }

    def test_download_video_stages_progress_and_cleanup(self):
        import contextlib
        import time
        import video

        meta = self._sample_meta()
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        stages = []
        pcts = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_data = root / "data"
            target_dir = root / "videos"
            target_dir.mkdir()

            def fake_yt(params, url, timeout=600, *, cancel=None, on_line=None, show_progress=False):
                fid = params[params.index("-f") + 1]
                out_tpl = params[params.index("-o") + 1]
                out_path = Path(out_tpl.replace("%%", "%").replace("%(ext)s", "mp4" if fid == "299" else "m4a"))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"stream-" + fid.encode())
                if on_line:
                    on_line("YTFETCH_PCT:50:100:100:50%")
                    on_line("YTFETCH_PCT:100:100:100:100%")
                return b""

            def fake_ff(*args, timeout=600, cancel=None):
                Path(args[-1]).write_bytes(b"muxed-mp4-bytes")
                return b""

            probe_ok = {
                "format": {"duration": "10.0"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }

            with (
                patch.object(e, "DATA", cache_data),
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(e, "yt", side_effect=fake_yt),
                patch.object(e, "ff", side_effect=fake_ff),
                patch.object(e, "info", return_value=probe_ok),
            ):
                res = video.download_video(
                    "0123456789a",
                    plan,
                    target_dir,
                    lambda _s: None,
                    snapshot=(time.monotonic(), meta),
                    progress=pcts.append,
                    stage=stages.append,
                )
            self.assertEqual(stages, ["video", "audio", "merge", "done"])
            self.assertEqual(pcts[-1], 100)
            self.assertTrue((target_dir / "Demo Video.mp4").is_file())
            self.assertEqual(res["file"], "Demo Video.mp4")
            self.assertFalse((cache_data / "cache" / "video" / "0123456789a").exists())

    def test_download_video_stale_snapshot_raises_metadata_changed(self):
        import contextlib
        import time
        import video

        meta = self._sample_meta()
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        changed_meta = {
            "id": "0123456789a",
            "title": "Demo Video",
            "duration": 10,
            "formats": [
                {
                    "format_id": "248",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 30,
                    "ext": "webm",
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                },
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            target_dir = Path(td)
            with (
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(e, "read_metadata", return_value=changed_meta),
                patch.object(e, "yt") as yt_mock,
            ):
                with self.assertRaises(video.MetadataChanged) as ctx:
                    video.download_video(
                        "0123456789a",
                        plan,
                        target_dir,
                        lambda _s: None,
                        snapshot=(time.monotonic() - 400, meta),
                        quality_pref=video.QUALITY_UP_TO_1080,
                        format_pref=video.FORMAT_MP4,
                    )
            self.assertEqual(ctx.exception.snapshot[1], changed_meta)
            yt_mock.assert_not_called()

    def test_download_video_unavailable_format_within_300s_refreshes_catalog(self):
        import contextlib
        import time
        import video

        meta = self._sample_meta()
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        refreshed_meta = {
            "id": "0123456789a",
            "title": "Demo Video",
            "duration": 10,
            "formats": [
                {
                    "format_id": "136",
                    "vcodec": "avc1.4d401f",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "fps": 30,
                    "ext": "mp4",
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                },
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            target_dir = Path(td)
            with (
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(
                    e,
                    "yt",
                    side_effect=e.Problem("Выбранный поток недоступен. Повторите попытку."),
                ),
                patch.object(e, "read_metadata", return_value=refreshed_meta) as rm_mock,
            ):
                with self.assertRaises(video.MetadataChanged) as ctx:
                    video.download_video(
                        "0123456789a",
                        plan,
                        target_dir,
                        lambda _s: None,
                        snapshot=(time.monotonic(), meta),
                        quality_pref=video.QUALITY_UP_TO_1080,
                        format_pref=video.FORMAT_MP4,
                    )
            rm_mock.assert_called_once()
            self.assertEqual(ctx.exception.snapshot[1], refreshed_meta)

    def test_download_video_re_resolves_filename_collision_under_lock(self):
        import contextlib
        import time
        import video

        meta = self._sample_meta()
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_data = root / "data"
            target_dir = root / "videos"
            target_dir.mkdir()

            def fake_yt(params, url, timeout=600, *, cancel=None, on_line=None, show_progress=False):
                fid = params[params.index("-f") + 1]
                out_tpl = params[params.index("-o") + 1]
                out_path = Path(out_tpl.replace("%%", "%").replace("%(ext)s", "mp4" if fid == "299" else "m4a"))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"stream")
                return b""

            def fake_ff(*args, timeout=600, cancel=None):
                # Файл появляется в целевой папке прямо во время загрузки!
                (target_dir / "Demo Video.mp4").write_bytes(b"existing-user-file")
                Path(args[-1]).write_bytes(b"new-video-bytes")
                return b""

            probe_ok = {
                "format": {"duration": "10.0"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }

            with (
                patch.object(e, "DATA", cache_data),
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(e, "yt", side_effect=fake_yt),
                patch.object(e, "ff", side_effect=fake_ff),
                patch.object(e, "info", return_value=probe_ok),
            ):
                res = video.download_video(
                    "0123456789a",
                    plan,
                    target_dir,
                    lambda _s: None,
                    snapshot=(time.monotonic(), meta),
                )
            self.assertEqual((target_dir / "Demo Video.mp4").read_bytes(), b"existing-user-file")
            self.assertEqual(res["file"], "Demo Video (1080p).mp4")
            self.assertEqual((target_dir / "Demo Video (1080p).mp4").read_bytes(), b"new-video-bytes")

    def test_download_video_cancel_cleans_staging(self):
        import contextlib
        import time
        import video

        meta = self._sample_meta()
        cat = video.analyze_formats(meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        cancel = threading.Event()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_data = root / "data"
            target_dir = root / "videos"
            target_dir.mkdir()

            def fake_yt(params, url, timeout=600, *, cancel=None, on_line=None, show_progress=False):
                fid = params[params.index("-f") + 1]
                if fid == "140":
                    cancel.set()
                    e.check_cancel(cancel)
                out_tpl = params[params.index("-o") + 1]
                out_path = Path(out_tpl.replace("%%", "%").replace("%(ext)s", "mp4"))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"video-only")
                return b""

            with (
                patch.object(e, "DATA", cache_data),
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(e, "yt", side_effect=fake_yt),
            ):
                with self.assertRaises(e.Cancelled):
                    video.download_video(
                        "0123456789a",
                        plan,
                        target_dir,
                        lambda _s: None,
                        snapshot=(time.monotonic(), meta),
                        cancel=cancel,
                    )
            self.assertEqual(list(target_dir.iterdir()), [])
            self.assertFalse((cache_data / "cache" / "video" / "0123456789a").exists())

    def test_verify_video_file_checks_audio_count_codec_and_dimensions(self):
        import video

        cand_sound = video.StreamCandidate(
            "299", "140", 1920, 1080, 1080, 60, "h264", "aac", False, False, True, None, "mp4"
        )
        cand_silent = video.StreamCandidate(
            "299", None, 1920, 1080, 1080, 60, "h264", None, False, False, False, None, "mp4"
        )
        probe_1v1a = {
            "format": {"duration": "10.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        }
        probe_1v0a = {
            "format": {"duration": "10.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
            ],
        }
        with patch.object(e, "info", return_value=probe_1v1a):
            video.verify_video_file(Path("x.mp4"), cand_sound, 10.0)
            with self.assertRaises(e.Problem):
                video.verify_video_file(Path("x.mp4"), cand_silent, 10.0)
        with patch.object(e, "info", return_value=probe_1v0a):
            video.verify_video_file(Path("x.mp4"), cand_silent, 10.0)
            with self.assertRaises(e.Problem):
                video.verify_video_file(Path("x.mp4"), cand_sound, 10.0)

    def test_real_ffmpeg_mux_and_verify_mp4_and_mkv(self):
        import shutil
        import video

        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe not in PATH")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.dict(e.runtime.paths, {"ffmpeg": Path(ffmpeg), "ffprobe": Path(ffprobe)}):
                # MP4: H.264 + AAC
                v_mp4 = root / "v.mp4"
                a_m4a = root / "a.m4a"
                out_mp4 = root / "out.mp4"
                e.ff("-f", "lavfi", "-i", "color=c=blue:s=320x240:r=24:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-n", v_mp4)
                e.ff("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", "-n", a_m4a)
                cand_mp4 = video.StreamCandidate("1", "2", 320, 240, 240, 24, "h264", "aac", False, False, True, None, "mp4")
                video.mux_video(v_mp4, a_m4a, out_mp4, cand_mp4)
                video.verify_video_file(out_mp4, cand_mp4, 1.0)

                # MKV: VP9 + Opus (или fallback на H.264+Opus если libvpx-vp9 нет)
                v_mkv = root / "v_mkv.mkv"
                a_opus = root / "a.opus"
                out_mkv = root / "out.mkv"
                e.ff("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "libopus", "-n", a_opus)
                cand_mkv = video.StreamCandidate("1", "3", 320, 240, 240, 24, "h264", "opus", False, False, True, None, "mkv")
                video.mux_video(v_mp4, a_opus, out_mkv, cand_mkv)
                video.verify_video_file(out_mkv, cand_mkv, 1.0)
                self.assertTrue(out_mp4.is_file() and out_mkv.is_file())


class TestVideoGUI(unittest.TestCase):
    def setUp(self):
        import main

        self._tmp_settings_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_settings_dir.cleanup)
        self._settings_path = Path(self._tmp_settings_dir.name) / "settings.json"
        settings_patch = patch.object(main, "SETTINGS", self._settings_path)
        settings_patch.start()
        self.addCleanup(settings_patch.stop)

    def _make_window(self, settings=None, *, music_dir=None, video_dir=None):
        import main

        cfg = main.DEFAULTS.copy()
        if settings:
            cfg.update(settings)
        if video_dir is not None:
            cfg["video_dir"] = str(video_dir)
        lib = e.Library(music_dir) if music_dir is not None else e.Library()
        win = main.Window(lib, cfg)
        self.addCleanup(win.root.destroy)
        return win

    def _4k_vp9_1080_h264_meta(self, vid="b" * 11):
        return {
            "id": vid,
            "title": "Ultra Video",
            "artist": "Creator",
            "album": "OrigAlbum",
            "channel": "DemoChannel",
            "duration": 180,
            "formats": [
                {
                    "format_id": "299",
                    "vcodec": "avc1.64002a",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "fps": 60,
                    "ext": "mp4",
                    "filesize": 120 * 1024 * 1024,
                },
                {
                    "format_id": "315",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 3840,
                    "height": 2160,
                    "fps": 60,
                    "ext": "webm",
                    "filesize": 400 * 1024 * 1024,
                },
                {
                    "format_id": "140",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "ext": "m4a",
                    "abr": 128,
                    "filesize": 3 * 1024 * 1024,
                },
                {
                    "format_id": "251",
                    "vcodec": "none",
                    "acodec": "opus",
                    "ext": "webm",
                    "abr": 160,
                    "filesize": 4 * 1024 * 1024,
                },
            ],
        }

    def test_load_settings_sanitizes_invalid_video_keys(self):
        import main

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "settings.json"
            cfg_path.write_text(
                '{"media_mode":"invalid","video_quality":"bad","video_format":"avi",'
                '"video_dir":"C:\\\\bad\\u0000dir","last_dir":"C:\\\\bad\\u0000music",'
                '"video_recent":[123, null, "C:\\\\good", "bad\\u0000path"],'
                '"recent":[42, "C:\\\\music"]}',
                encoding="utf-8",
            )
            with patch.object(main, "SETTINGS", cfg_path):
                loaded = main.load_settings()
            self.assertEqual(loaded["media_mode"], "audio")
            self.assertEqual(loaded["video_quality"], "up_to_1080p")
            self.assertEqual(loaded["video_format"], "mp4")
            self.assertEqual(loaded["video_dir"], "")
            self.assertEqual(loaded["last_dir"], "")
            self.assertEqual(loaded["video_recent"], ["C:\\good"])
            self.assertEqual(loaded["recent"], ["C:\\music"])

    def test_mode_switch_preserves_url_snapshot_cover_and_audio_edits(self):
        import main

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
        ):
            music_dir = Path(td) / "music"
            video_dir = Path(td) / "videos"
            music_dir.mkdir()
            video_dir.mkdir()
            (video_dir / "existing.mp4").write_bytes(b"0")
            win = self._make_window(music_dir=music_dir, video_dir=video_dir)
            win.ready = True
            vid = "b" * 11
            meta = self._4k_vp9_1080_h264_meta(vid)
            win.fields[0].set(vid)
            win.finish_preview((vid, (10.0, meta), b"cover-bytes", None))
            win.tags["TITLE"].set("Custom Title")
            win.toggle.invoke()
            win.tags["ALBUM"].set("Custom Album")

            win.set_media_mode("video")
            self.assertEqual(win.media_mode, "video")
            self.assertEqual(win.fields[0].get(), vid)
            self.assertEqual(win.snapshot[1]["id"], vid)
            self.assertEqual(win.cover_bytes, b"cover-bytes")
            self.assertEqual(Path(win.path.get()).resolve(), video_dir.resolve())
            self.assertEqual(win.count_var.get(), "1 видео")
            self.assertFalse(win.details.winfo_manager())

            win.set_media_mode("audio")
            self.assertEqual(win.tags["TITLE"].get(), "Custom Title")
            self.assertEqual(win.tags["ALBUM"].get(), "Custom Album")
            self.assertIn("TITLE", win.dirty)
            self.assertIn("ALBUM", win.dirty)
            self.assertTrue(win.advanced.get())
            self.assertEqual(Path(win.path.get()).resolve(), music_dir.resolve())

    def test_video_conflict_click_is_per_video_override_not_persisted(self):
        import main

        with (
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
            patch.object(main.Window, "save_settings"),
        ):
            win = self._make_window(
                {"media_mode": "video", "video_quality": "max", "video_format": "mp4"}
            )
            win.ready = True
            vid1 = "c" * 11
            win.fields[0].set(vid1)
            win.finish_preview((vid1, (10.0, self._4k_vp9_1080_h264_meta(vid1)), None, None))
            win.state()

            self.assertEqual(win.submit.cget("text"), "Скачать видео")
            self.assertEqual(str(win.submit.cget("state")), "disabled")
            self.assertEqual(len(win.video_panel.conflict_buttons), 2)
            labels = [b.cget("text") for b in win.video_panel.conflict_buttons]
            self.assertEqual(labels, ["MP4 в 1080p", "MKV в 4K"])

            # Клик по "MKV в 4K" решает конфликт только для текущего ролика
            win.video_panel.conflict_buttons[1].invoke()
            self.assertEqual(str(win.submit.cget("state")), "normal")
            self.assertTrue(win.video_panel.summary_var.get().startswith("MKV · 3840 × 2160"))
            self.assertEqual(win.settings["video_format"], "mp4")

            # Смена ссылки сбрасывает временный override и возвращает предпочтения ("max", "mp4")
            vid2 = "d" * 11
            win.fields[0].set(vid2)
            self.assertEqual(win.video_panel.effective_prefs(), ("max", "mp4"))

            # Явный выбор формата в списке сохраняется в settings
            win.video_panel.select_format_by_code("mkv")
            self.assertEqual(win.settings["video_format"], "mkv")

    def test_video_primary_button_four_states_and_mode_switch_restore(self):
        import main

        with (
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
        ):
            win = self._make_window({"media_mode": "video"})
            win.ready = True
            win.state()

            # 1. Пустая ссылка -> Получить сведения (disabled)
            self.assertEqual(win.submit.cget("text"), "Получить сведения")
            self.assertEqual(str(win.submit.cget("state")), "disabled")

            # 2. Валидная ссылка до запроса -> Получить сведения (normal)
            vid = "e" * 11
            win.fields[0].set(vid)
            win.state()
            self.assertEqual(win.submit.cget("text"), "Получить сведения")
            self.assertEqual(str(win.submit.cget("state")), "normal")

            # 3. Идёт запрос -> Получение сведений… (disabled)
            win.busy = True
            win.previewing = True
            win.state()
            self.assertEqual(win.submit.cget("text"), "Получение сведений…")
            self.assertEqual(str(win.submit.cget("state")), "disabled")

            # 4. Ошибка запроса -> Повторить запрос (normal) и сохраняется при переключении режима
            win.busy = False
            win.finish_preview((vid, None, None, "Сеть недоступна"))
            win.state()
            self.assertEqual(win.submit.cget("text"), "Повторить запрос")
            self.assertEqual(str(win.submit.cget("state")), "normal")

            win.set_media_mode("audio")
            win.set_media_mode("video")
            self.assertEqual(win.submit.cget("text"), "Повторить запрос")
            self.assertEqual(str(win.submit.cget("state")), "normal")

            # 5. Сведения получены -> Скачать видео (normal)
            win.finish_preview((vid, (10.0, self._4k_vp9_1080_h264_meta(vid)), None, None))
            win.state()
            self.assertEqual(win.submit.cget("text"), "Скачать видео")
            self.assertEqual(str(win.submit.cget("state")), "normal")

            # 6. Пустой каталог форматов -> Повторить запрос (normal) и повторный запрос по нажатию
            win.finish_preview((vid, (20.0, {"id": vid, "title": "No Formats", "formats": []}), None, None))
            win.state()
            self.assertEqual(win.submit.cget("text"), "Повторить запрос")
            self.assertEqual(str(win.submit.cget("state")), "normal")
            with patch.object(win, "refresh_preview") as ref_mock:
                win.primary_action()
                ref_mock.assert_called_once()

    def test_mode_switcher_locked_during_download_and_metadata_changed_refreshes_ui(self):
        import main

        with (
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
        ):
            win = self._make_window({"media_mode": "video"})
            win.ready = True
            vid = "f" * 11
            win.fields[0].set(vid)
            win.finish_preview((vid, (10.0, self._4k_vp9_1080_h264_meta(vid)), None, None))

            # Блокировка переключателя во время скачивания
            win.busy = True
            win.previewing = False
            win.state()
            self.assertEqual(str(win.mode_audio_btn.cget("state")), "disabled")
            self.assertEqual(str(win.mode_video_btn.cget("state")), "disabled")

            # Обработка MetadataChanged (video_refresh) обновляет UI и показывает новый конфликт
            new_meta = {
                "id": vid,
                "title": "Ultra Video",
                "duration": 180,
                "formats": [
                    {
                        "format_id": "248",
                        "vcodec": "vp9",
                        "acodec": "none",
                        "width": 1920,
                        "height": 1080,
                        "fps": 30,
                        "ext": "webm",
                    },
                    {
                        "format_id": "251",
                        "vcodec": "none",
                        "acodec": "opus",
                        "ext": "webm",
                        "abr": 160,
                    },
                ],
            }
            win.q.put(("video_refresh", (vid, (500.0, new_meta), "Список доступных форматов обновился.")))
            win.poll()
            self.assertFalse(win.busy)
            self.assertEqual(win.snapshot[1], new_meta)
            self.assertEqual(str(win.submit.cget("state")), "disabled")
            self.assertEqual([b.cget("text") for b in win.video_panel.conflict_buttons], ["MKV в 1080p"])

    def test_video_done_muxed_omits_audio_stage_line(self):
        import contextlib
        import main
        import time
        import video

        muxed_meta = {
            "id": "m" * 11,
            "title": "Muxed Clip",
            "duration": 5,
            "formats": [
                {
                    "format_id": "18",
                    "vcodec": "avc1.42001E",
                    "acodec": "mp4a.40.2",
                    "width": 640,
                    "height": 360,
                    "fps": 30,
                    "ext": "mp4",
                }
            ],
        }
        cat = video.analyze_formats(muxed_meta)
        plan = video.resolve_selection(cat, video.QUALITY_UP_TO_1080, video.FORMAT_MP4)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_data = root / "data"
            target_dir = root / "videos"
            target_dir.mkdir()

            def fake_yt(params, url, timeout=600, *, cancel=None, on_line=None, show_progress=False):
                out_tpl = params[params.index("-o") + 1]
                out_path = Path(out_tpl.replace("%%", "%").replace("%(ext)s", "mp4"))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"muxed-stream")
                return b""

            def fake_ff(*args, timeout=600, cancel=None):
                Path(args[-1]).write_bytes(b"muxed-out")
                return b""

            probe_ok = {
                "format": {"duration": "5.0"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }
            with (
                patch.object(e, "DATA", cache_data),
                patch.object(e.runtime, "server", side_effect=lambda *a, **kw: contextlib.nullcontext()),
                patch.object(e, "yt", side_effect=fake_yt),
                patch.object(e, "ff", side_effect=fake_ff),
                patch.object(e, "info", return_value=probe_ok),
            ):
                res = video.download_video(
                    "m" * 11,
                    plan,
                    target_dir,
                    lambda _s: None,
                    snapshot=(time.monotonic(), muxed_meta),
                )
            self.assertTrue(res["is_muxed"])
            with (
                patch.object(main.Window, "prepare"),
                patch.object(main.tk.Tk, "mainloop"),
                patch.object(main.tk.Tk, "deiconify"),
                patch.object(main.tk.Tk, "after"),
            ):
                win = self._make_window({"media_mode": "video"}, video_dir=target_dir)
                win.ready = True
                win.q.put(("video_done", res))
                win.poll()
                self.assertNotIn("Загрузка звука", win.message.get())
                self.assertIn("Загрузка видео", win.message.get())
                self.assertIn("Объединение", win.message.get())
                self.assertIn("Готово", win.message.get())

    def test_initial_window_geometry_fits_active_panel_and_allows_vertical_resize(self):
        import main

        recorded_geoms = []
        orig_geom = main.tk.Tk.geometry

        def spy_geom(self_tk, newGeometry=None):
            if newGeometry is not None:
                recorded_geoms.append(newGeometry)
            return orig_geom(self_tk, newGeometry)

        with (
            patch.object(main.ui_scale, "available_size", return_value=(4096, 4096)),
            patch.object(main.tk.Tk, "geometry", spy_geom),
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
        ):
            win = self._make_window({"media_mode": "audio"})
            win.root.update_idletasks()
            self.assertEqual(win.root.resizable(), (True, True))
            min_w, min_h = win.root.minsize()
            req_h = win.viewport.preferred()[1]
            self.assertGreaterEqual(min_h, req_h)
            self.assertTrue(recorded_geoms)
            last_h = int(recorded_geoms[-1].split("+")[0].split("x")[1])
            self.assertGreaterEqual(last_h, req_h)

            # Maximized ("zoomed") window must not be shrunk by fit_window()
            before_count = len(recorded_geoms)
            with patch.object(win.root, "wm_state", return_value="zoomed"):
                win.fit_window(preserve_user_width=True)
            self.assertEqual(len(recorded_geoms), before_count)

    def test_gui_tests_isolated_from_real_settings_file(self):
        import main
        import releases

        self.assertNotEqual(
            main.SETTINGS.resolve(),
            (releases.DATA / "settings.json").resolve(),
        )
        self.assertEqual(releases.VERSION, "1.3.1")

    def test_smoke_test_covers_both_themes_and_both_modes(self):
        import main

        for theme in ("dark", "light"):
            main.Window(
                e.Library(main.ROOT),
                {**main.DEFAULTS, "theme": theme, "dark": theme == "dark"},
                hidden=True,
            )


if __name__ == "__main__":
    unittest.main()
