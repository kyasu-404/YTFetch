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
