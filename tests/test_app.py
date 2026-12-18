import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import engine as e
import main
import packages
import releases
import runtime
import updater
from PIL import Image


class TestApp(unittest.TestCase):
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
