import io
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import engine as e
import main
import packages
import releases
import runtime
import updater
from PIL import Image


class TestApp(unittest.TestCase):
    def test_github_rate_limit_stops_checks_and_expires(self):
        error = HTTPError("https://api.github.com/", 403, "rate limit exceeded",
                          {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1500"}, None)
        self.addCleanup(error.close)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(releases, "DATA", Path(tmp)),
            patch.object(releases.time, "time", return_value=1000) as clock,
            patch.object(releases, "request", side_effect=error) as request,
        ):
            rt = runtime.Runtime("auto")
            rt.active = {}
            rt.update(lambda _: None)
            self.assertTrue(rt.rate_limited)
            self.assertEqual(len(rt.notes), 1)
            self.assertIn("HTTP 403", rt.notes[0])
            with self.assertRaises(releases.RateLimited):
                updater.available()
            request.assert_called_once()
            clock.return_value = 1501
            request.side_effect = None
            request.return_value = io.BytesIO(b'{"tag_name":"v1.0.0"}')
            self.assertIsNone(updater.available())
            self.assertEqual(request.call_count, 2)

    def test_retry_after_and_non_quota_errors(self):
        error = HTTPError("https://api.github.com/", 429, "", {"Retry-After": "120"}, None)
        self.addCleanup(error.close)
        self.assertEqual(releases._retry_time(error, 1000), 1120)
        error = HTTPError("https://api.github.com/", 403, "Forbidden", {}, None)
        self.addCleanup(error.close)
        self.assertIsNone(releases._retry_time(error, 1000))
        self.assertEqual(releases.update_error(error), "HTTP 403")

    def test_suggestions(self):
        source = dict(
            id="a" * 11,
            title="Video",
            channel="Channel",
            categories=["Music"],
            upload_date="20250201",
        )
        tags = e.suggested_tags(source)
        self.assertEqual(
            (tags["TITLE"], tags["ARTIST"], tags["DATE"], tags["GENRE"]),
            ("Video", "Channel", "2025", "Music"),
        )
        source.update(
            track="Song", artist="Singer", release_date="20230201", album="Record"
        )
        tags = e.suggested_tags(source)
        self.assertEqual(
            (tags["TITLE"], tags["ARTIST"], tags["DATE"]), ("Song", "Singer", "2023")
        )
        source["artists"] = ["A", "B"]
        self.assertEqual(e.suggested_tags(source)["ARTIST"], "A, B")
        edited = e.make_tags(
            source,
            "Name",
            "Author",
            {"ALBUM": "", "TRACKNUMBER": "01", "COMMENT": "Note"},
        )
        self.assertNotIn("ALBUM", edited)
        self.assertEqual(edited["TRACKNUMBER"], "1")
        self.assertEqual(edited["PURL"], tags["COMMENT"])
        self.assertEqual(edited["YOUTUBE_ID"], source["id"])
        self.assertEqual(e.make_tags(source, "Name", "Author")["ALBUM"], "Record")

    def test_invalid_edits(self):
        for key, value in [
            ("TRACKNUMBER", "-1"),
            ("DISCNUMBER", "65536"),
            ("DATE", "24"),
            ("YOUTUBE_UPLOAD_DATE", "20250229"),
            ("PURL", "another"),
        ]:
            with self.subTest(key=key), self.assertRaises(e.Problem):
                e.validate_edits({key: value})

    def test_form(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(main, "SETTINGS", Path(td) / "settings.json"),
            patch.object(main.Window, "prepare"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(main.tk.Tk, "deiconify"),
            patch.object(main.tk.Tk, "after"),
        ):
            win = main.Window(e.Library(), main.DEFAULTS.copy())
            self.addCleanup(win.root.destroy)
            win.ready = True
            old = "a" * 11
            vid = "b" * 11
            win.fields[0].set(old)
            win.fields[0].set(vid)
            win.finish_preview((old, (0, dict(id=old, title="Wrong")), None))
            self.assertEqual(win.tags["TITLE"].get(), "")
            win.tags["TITLE"].set("Manual")
            win.finish_preview(
                (
                    vid,
                    (0, dict(id=vid, title="Video", artist="Artist", album="Album")),
                    None,
                )
            )
            self.assertEqual(win.tags["TITLE"].get(), "Manual")
            self.assertEqual(win.tags["ARTIST"].get(), "Artist")
            self.assertFalse(win.advanced.get())
            win.toggle.invoke()
            self.assertEqual(win.tags["ALBUM"].get(), "Album")
            win.tags["ALBUM"].set("Edited")
            with (
                patch.object(win, "job", side_effect=lambda kind, fn: fn()),
                patch.object(win.library, "add") as add,
            ):
                win.add()
                self.assertEqual(add.call_args.kwargs["edits"], {"ALBUM": "Edited"})
                win.toggle.invoke()
                win.add()
                self.assertIsNone(add.call_args.kwargs["edits"])
            win.fields[0].set("")
            self.assertTrue(all(not v.get() for v in win.tags.values()))

    def test_links(self):
        for url in [
            "youtu.be/0123456789a",
            "music.youtube.com/watch?v=0123456789a&list=x",
            "youtube.com/shorts/0123456789a",
        ]:
            self.assertEqual(e.youtube_id(url), "0123456789a")
        for url in [
            "https://evil.example/watch?v=0123456789a",
            "youtube.com/playlist?list=x",
        ]:
            with self.assertRaises(e.Problem):
                e.youtube_id(url)
        self.assertEqual(e.filename("CON"), "_CON")

    def test_selection(self):
        f = dict(vcodec="none", acodec="opus", format_id="251", abr=131)
        self.assertIs(e.choose([dict(f, format_id="251-drc", abr=190), f]), f)
        self.assertEqual(
            e.choose([f, dict(f, format_id="140", acodec="mp4a", abr=256)])[
                "format_id"
            ],
            "140",
        )

    def test_checksum(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "test"
            response = io.BytesIO(b"bad")
            response.headers = {}
            with (
                patch.object(releases, "request", return_value=response),
                self.assertRaises(e.Problem),
            ):
                releases.download(("https://github.com/test", "0" * 64), out, print)
            self.assertFalse(out.exists())
            with self.assertRaises(e.Problem):
                releases.asset({"assets": [{"name": "test"}]}, "test")

    def test_modes(self):
        with (
            patch.object(runtime, "install") as install,
            patch.object(runtime, "search", return_value=[]) as search,
        ):
            rt = runtime.Runtime("system")
            self.assertEqual(list(rt.candidates("deno", print)), [])
            install.assert_not_called()
            search.reset_mock()
            rt = runtime.Runtime("local")
            rt.active = rt.backup = {}
            install.return_value = {"path": "bin/test"}
            self.assertEqual(len(list(rt.candidates("deno", print))), 1)
            search.assert_not_called()
            rt = runtime.Runtime("auto")
            rt.active = rt.backup = {}
            search.return_value = [Path("dir/deno.exe")]
            install.reset_mock()
            self.assertEqual(next(rt.candidates("deno", print))[0], Path("dir"))
            install.assert_not_called()

    def test_corruption(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(packages, "DATA", Path(td)),
        ):
            p = Path(td) / "deno.exe"
            p.write_bytes(b"fixture")
            entry = {"path": ".", "hashes": {"deno.exe": releases.digest(p)}}
            self.assertTrue(packages.valid("deno", entry))
            p.write_bytes(b"changed")
            self.assertFalse(packages.valid("deno", entry))

    def test_update_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            folder = base / "data/updates"
            folder.mkdir(parents=True)
            exe = base / "YTFetch.exe"
            exe.write_bytes(b"old")
            (folder / "next.exe").write_bytes(b"new")
            with (
                patch.object(updater, "ROOT", folder),
                patch.object(sys, "executable", str(folder / "next.exe")),
                patch.object(updater, "check", return_value=False),
                patch.object(updater, "launch") as launch,
            ):
                self.assertEqual(updater.apply(), 1)
                self.assertEqual(exe.read_bytes(), b"old")
                launch.assert_called_once_with(exe, "--rolled-back")

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required"
    )
    def test_audio(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(e, "DATA", Path(td)),
            patch.object(
                e.runtime, "paths", {k: shutil.which(k) for k in ("ffmpeg", "ffprobe")}
            ),
        ):
            folder = Path(td)
            lib = e.Library(folder, folder / "state")

            def fixture(vid, cache, status, snapshot=None):
                aac = vid.startswith("a")
                d = cache / vid
                d.mkdir(parents=True, exist_ok=True)
                src = d / ("input.m4a" if aac else "input.webm")
                img = d / "pic.webp"
                Image.new("RGB", (320, 180), "teal").save(img)
                e.ff(
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1.37",
                    "-c:a",
                    "aac" if aac else "libopus",
                    src,
                )
                return (
                    dict(id=vid, duration=1.37),
                    dict(format_id="1", acodec="aac" if aac else "opus"),
                    src,
                    img,
                )

            with patch.object(e, "fetch", fixture):
                edits = dict(
                    ALBUM="Запись",
                    ALBUMARTIST="Группа",
                    COMPOSER="Автор",
                    GENRE="Jazz",
                    TRACKNUMBER="02",
                    DISCNUMBER="1",
                    DATE="2024",
                    COMMENT="Тест",
                    ORIGINAL_TITLE="Original",
                    YOUTUBE_UPLOAD_DATE="20240229",
                )
                first, count, ok = lib.add("0" * 11, "Аудио", "Test", edits=edits)
                self.assertEqual(
                    e.OggOpus(folder / first["file"])["tracknumber"], ["2"]
                )
                self.assertTrue(ok)
                self.assertEqual(first["codec"], "opus")
                self.assertEqual(first["cover"], "320×180")
                with self.assertRaisesRegex(e.Problem, "Этот ролик"):
                    lib.add("0" * 11, "X", "Y")
                with self.assertRaisesRegex(e.Problem, "Такая запись"):
                    lib.add("1" * 11, "X", "Y")
                other, count, ok = lib.add("a" * 11, "Аудио", "歌手", edits=edits)
                self.assertEqual(e.MP4(folder / other["file"])["©alb"], ["Запись"])
                self.assertEqual(other["file"], "Аудио [歌手].m4a")
                self.assertEqual(count, 2)
                self.assertEqual(first["sha256"], e.digest(folder / first["file"]))
                (folder / first["file"]).rename(folder / "new.opus")
                with self.assertRaisesRegex(e.Problem, "new.opus"):
                    lib.add("0" * 11, "X", "Y")

    def test_preview_summary_and_progress(self):
        self.assertEqual(e.format_duration(222), "3:42")
        self.assertEqual(e.format_duration(3725), "1:02:05")
        self.assertEqual(e.format_duration(None), "")

        meta = dict(
            id="a" * 11,
            duration=195,
            channel="Demo Channel",
            formats=[
                dict(vcodec="none", acodec="opus", format_id="251", abr=131),
                dict(vcodec="none", acodec="mp4a.40.2", format_id="140", abr=128),
            ],
            thumbnails=[
                dict(url="http://i.ytimg.com/vi/x/default.jpg", width=120),
                dict(url="https://evil.example/cover.jpg", width=240),
                dict(url="https://i.ytimg.com/vi/x/mqdefault.jpg", width=320),
                dict(url="https://i.ytimg.com/vi/x/maxresdefault.jpg", width=1280),
            ],
        )
        summary = e.preview_summary(meta)
        self.assertEqual(summary["duration"], "3:15")
        self.assertEqual(summary["ext"], ".opus")
        self.assertIn("OPUS", summary["format_label"])
        self.assertEqual(
            summary["thumbnail_url"], "https://i.ytimg.com/vi/x/mqdefault.jpg"
        )

        self.assertAlmostEqual(
            e.parse_yt_progress("YTFETCH_PCT:500:1000:NA:50.0%"), 0.5
        )
        self.assertAlmostEqual(
            e.parse_yt_progress("YTFETCH_PCT:250:NA:1000:25.0%"), 0.25
        )
        self.assertAlmostEqual(
            e.parse_yt_progress("YTFETCH_PCT:NA:NA:NA: 72.5%"), 0.725
        )
        self.assertIsNone(e.parse_yt_progress("ordinary output line"))

        self.assertIsNone(e.validate_field("DATE", "2024"))
        self.assertIsNotNone(e.validate_field("DATE", "24"))
        self.assertIsNotNone(e.validate_field("YOUTUBE_UPLOAD_DATE", "20250229"))

    def test_library_helpers_and_cancel(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            lib = e.Library(folder, folder / "state")
            (folder / "Song.opus").write_bytes(b"audio")
            lib.state.mkdir(parents=True, exist_ok=True)
            e.write_json(
                lib.manifest,
                {
                    "items": [
                        dict(youtube_id="0" * 11, file="Song.opus"),
                        dict(youtube_id="1" * 11, file="Deleted.opus"),
                    ]
                },
            )
            self.assertEqual(lib.track_count(), 1)
            self.assertEqual(lib.find_duplicate("0" * 11), "Song.opus")
            self.assertIsNone(lib.find_duplicate("1" * 11))

            name, warn = lib.preview_filename("New Track", "Artist", ".opus")
            self.assertEqual((name, warn), ("New Track.opus", None))
            name, warn = lib.preview_filename("Song", "Artist", ".opus")
            self.assertEqual((name, warn), ("Song [Artist].opus", None))
            (folder / "Song [Artist].opus").write_bytes(b"audio")
            name, warn = lib.preview_filename("Song", "Artist", ".opus")
            self.assertIsNotNone(warn)

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(e.Cancelled):
                lib.add("2" * 11, "Title", "Artist", cancel=cancel)

    def test_ui_features(self):
        self.assertEqual(main.resolve_theme({"theme": "dark", "dark": False}), "dark")
        self.assertEqual(main.resolve_theme({"theme": "light", "dark": True}), "light")
        self.assertEqual(main.resolve_theme({"dark": True}), "dark")
        self.assertEqual(main.format_track_count(1), "1 трек")
        self.assertEqual(main.format_track_count(3), "3 трека")
        self.assertEqual(main.format_track_count(12), "12 треков")

        buf = io.BytesIO()
        Image.new("RGB", (120, 90), "teal").save(buf, format="PNG")
        thumb_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            lib = e.Library(folder, folder / "state")
            (folder / "Existing.opus").write_bytes(b"audio")
            lib.state.mkdir(parents=True, exist_ok=True)
            e.write_json(
                lib.manifest,
                {"items": [dict(youtube_id="d" * 11, file="Existing.opus")]},
            )
            with (
                patch.object(main, "SETTINGS", folder / "settings.json"),
                patch.object(main.Window, "prepare"),
                patch.object(main.tk.Tk, "mainloop"),
                patch.object(main.tk.Tk, "deiconify"),
                patch.object(main.tk.Tk, "after"),
                patch.object(main, "write_json"),
            ):
                win = main.Window(
                    lib, {**main.DEFAULTS, "theme": "light", "dark": False}
                )
                self.addCleanup(win.root.destroy)
                win.ready = True

                # In-place theme toggle preserves widget identity and fast vector styles
                children_before = set(win.root.winfo_children())
                win.toggle_theme_quick()
                self.assertTrue(win.is_dark())
                self.assertEqual(set(win.root.winfo_children()), children_before)
                self.assertEqual(str(win.banner_lbl.cget("foreground")), "")
                self.assertEqual(str(win.meta_lbl.cget("background")), "")
                self.assertIn(
                    "FastEntry.field",
                    str(win.style.layout("TEntry")),
                )
                self.assertIn(
                    "FastCard.border",
                    str(win.style.layout("Card.TFrame")),
                )

                # Preview with 4-tuple, cover image, filename preview, duplicate check
                vid = "d" * 11
                win.fields[0].set(vid)
                win.finish_preview(
                    (
                        vid,
                        (
                            0,
                            dict(
                                id=vid,
                                title="Song Name",
                                artist="Singer",
                                duration=180,
                                formats=[
                                    dict(
                                        vcodec="none",
                                        acodec="opus",
                                        format_id="251",
                                        abr=130,
                                    )
                                ],
                            ),
                        ),
                        thumb_bytes,
                        None,
                    )
                )
                self.assertIn("OPUS", win.meta_var.get())
                self.assertIn("3:00", win.meta_var.get())
                self.assertIn("Song Name.opus", win.file_var.get())
                self.assertIn("Existing.opus", win.dup_var.get())

                # Swap title and artist, then reset edits
                win.swap_title_artist()
                self.assertEqual(
                    (win.fields[1].get(), win.fields[2].get()),
                    ("Singer", "Song Name"),
                )
                win.reset_edits()
                self.assertEqual(
                    (win.fields[1].get(), win.fields[2].get()),
                    ("Song Name", "Singer"),
                )

                # Live validation on extra tags
                win.toggle.invoke()
                win.tags["DATE"].set("24")
                self.assertIn("DATE", win.validation_errors)
                self.assertIn("invalid", win.extra_entries["DATE"].state())
                with patch.object(win, "job") as job:
                    win.add()
                    job.assert_not_called()
                win.tags["DATE"].set("2024")
                self.assertNotIn("DATE", win.validation_errors)
                self.assertNotIn("invalid", win.extra_entries["DATE"].state())

                # Diagnostics report formatting & clear URL
                win.report_rows = main.parse_report_rows(
                    {"yt-dlp": "2026.03.17  ·  Локально  ·  C:\\bin\\yt-dlp.exe"}
                )
                report_txt = win.diagnostics_clipboard_text()
                self.assertIn("yt-dlp", report_txt)
                self.assertIn("2026.03.17", report_txt)

                win.clear_url()
                self.assertEqual(win.fields[0].get(), "")

                # Progress & cancelled handling in poll()
                win.busy = True
                win.determinate = True
                win.q.put(("progress", 57))
                win.poll()
                self.assertEqual(win.pct_var.get(), "57%")
                win.q.put(("cancelled", "Операция отменена."))
                win.poll()
                self.assertFalse(win.busy)
                self.assertEqual(win.message.get(), "Операция отменена.")

                # Settings preview does not mutate win.settings until Save
                orig_theme = win.settings["theme"]
                win._theme_preview = "light"
                self.assertFalse(win.is_dark())
                self.assertEqual(win.settings["theme"], orig_theme)
                win._theme_preview = None
                self.assertTrue(win.is_dark())

    def test_corrupt_json_version_and_download(self):
        self.assertEqual(releases.version("1.2"), releases.version("1.2.0"))
        self.assertEqual(releases.version("v1.2.0"), (1, 2))
        with self.assertRaises(e.Problem):
            releases.version(123)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text("{broken", encoding="utf-8")
            self.assertEqual(releases.read_json(p, {}), {})
            self.assertEqual(e.read_json(p, {}), {})
            p.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertEqual(releases.read_json(p, {}), {})

            with patch.object(main, "SETTINGS", p):
                loaded = main.load_settings()
                self.assertEqual(loaded["mode"], "auto")
                self.assertEqual(loaded["theme"], "system")

            # Partial download is deleted on mid-stream error
            out = Path(td) / "part.bin"

            class FailingStream:
                headers = {"Content-Length": "100"}
                url = "https://github.com/test"

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n=-1):
                    raise OSError("network dropped")

            with (
                patch.object(releases, "request", return_value=FailingStream()),
                self.assertRaises(OSError),
            ):
                releases.download(("https://github.com/test", "0" * 64), out, print)
            self.assertFalse(out.exists())

            # Untrusted redirect URL rejected
            self.assertFalse(releases._allowed_https_url("http://github.com/x"))
            self.assertFalse(releases._allowed_https_url("https://evil.example/x"))
            self.assertTrue(
                releases._allowed_https_url(
                    "https://objects.githubusercontent.com/file"
                )
            )

    def test_updater_apply_success_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            folder = base / "Data" / "Updates"
            folder.mkdir(parents=True)
            exe = base / "YTFetch.exe"
            exe.write_bytes(b"old-exe")
            nxt = folder / "Next.exe"
            nxt.write_bytes(b"new-exe")
            with (
                patch.object(updater, "ROOT", folder),
                patch.object(sys, "executable", str(nxt)),
                patch.object(updater, "check", return_value=True),
                patch.object(updater, "launch") as launch,
            ):
                self.assertEqual(updater.apply(), 0)
                self.assertEqual(exe.read_bytes(), b"new-exe")
                self.assertFalse((folder / "verified.tmp").exists())
                launch.assert_called_once_with(exe)

            with patch.object(updater, "DATA", base / "Data"):
                (folder / "next.exe").write_bytes(b"stale")
                (folder / "verified.tmp").write_bytes(b"stale")
                updater.cleanup_stale()
                self.assertFalse((folder / "next.exe").exists())
                self.assertFalse((folder / "verified.tmp").exists())

    def test_security_and_hardening(self):
        # choose() ignores unsupported container ext
        bad_ts = dict(vcodec="none", acodec="opus", format_id="999", abr=320, ext="ts")
        good = dict(vcodec="none", acodec="opus", format_id="251", abr=128, ext="webm")
        self.assertIs(e.choose([bad_ts, good]), good)

        # Thumbnail URL hardening
        self.assertEqual(e._allowed_thumb_url("https://evilimg.youtube.com/a.jpg"), "")
        self.assertEqual(e._allowed_thumb_url("https://user@i.ytimg.com/a.jpg"), "")
        self.assertEqual(e._allowed_thumb_url("https://i.ytimg.com:8443/a.jpg"), "")
        self.assertEqual(
            e._allowed_thumb_url("https://i.ytimg.com/vi/abc/hqdefault.jpg"),
            "https://i.ytimg.com/vi/abc/hqdefault.jpg",
        )

        # Filename reserved names with space before dot & make_tags sanitization
        self.assertEqual(e.filename("CON .txt"), "_CON .txt")
        tags = e.make_tags(
            dict(id="a" * 11, title="Line1\nLine2\x00", release_year="²²²²", track_number="²"),
            "Song",
            "Artist",
        )
        self.assertEqual(tags["ORIGINAL_TITLE"], "Line1 Line2")
        self.assertNotIn("DATE", tags)
        self.assertNotIn("TRACKNUMBER", tags)

        # Opus packet bounds check
        with self.assertRaises(e.Problem):
            e.packet_samples(b"")
        with self.assertRaises(e.Problem):
            e.packet_samples(bytes([3]))

        # NO_PROXY loopback preservation & generation pruning
        env = packages.environment()
        self.assertIn("127.0.0.1", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(packages, "DATA", Path(td)),
        ):
            keep = Path(td) / "bin" / "keep"
            stale = Path(td) / "bin" / "stale"
            keep.mkdir(parents=True)
            stale.mkdir(parents=True)
            packages.prune_unused({"deno": {"path": "bin/keep"}})
            self.assertTrue(keep.exists())
            self.assertFalse(stale.exists())

        # CSV formula escaping with leading whitespace/tabs
        with tempfile.TemporaryDirectory() as td:
            lib = e.Library(Path(td), Path(td) / "state")
            lib.state.mkdir(parents=True, exist_ok=True)
            lib.save([dict(file="a.opus", title=" =CMD()", artist="\t+1")])
            csv_text = lib.log.read_text(encoding="utf-8-sig")
            self.assertIn("' =CMD()", csv_text)
            self.assertIn("'\t+1", csv_text)

    def test_command_mid_flight_cancel(self):
        cancel = threading.Event()

        def trigger():
            import time

            time.sleep(0.15)
            cancel.set()

        t = threading.Thread(target=trigger, daemon=True)
        t.start()
        with patch.object(e, "executable", return_value=sys.executable):
            with self.assertRaises(e.Cancelled):
                e.command(
                    ["python", "-c", "import time; time.sleep(30)"],
                    timeout=10,
                    cancel=cancel,
                )
        t.join(timeout=2)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required"
    )
    def test_webm_and_corrupt_files_in_library(self):
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(e, "DATA", Path(td)),
            patch.object(
                e.runtime, "paths", {k: shutil.which(k) for k in ("ffmpeg", "ffprobe")}
            ),
        ):
            folder = Path(td)
            lib = e.Library(folder, folder / "state")
            # Real .webm file (mutagen.File returns None!) + corrupt .opus + corrupt .m4a
            e.ff(
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.6",
                "-c:a",
                "libopus",
                folder / "clip.webm",
            )
            (folder / "broken.opus").write_bytes(b"")
            (folder / "broken.m4a").write_bytes(b"not-an-mp4")
            items, _ = lib.index()
            by_file = {r["file"]: r for r in items}
            self.assertEqual(by_file["clip.webm"]["codec"], "opus")
            self.assertTrue(by_file["broken.opus"].get("unreadable"))
            self.assertTrue(by_file["broken.m4a"].get("unreadable"))
