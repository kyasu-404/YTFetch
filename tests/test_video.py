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


if __name__ == "__main__":
    unittest.main()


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
