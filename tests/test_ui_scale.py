"""Font DPI regression and constrained-window integration tests."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tkinter as tk
import sv_ttk
import ui_scale


class DpiTests(unittest.TestCase):
    def test_logical_dimensions(self):
        for scale, expected in [(1, 14), (1.25, 18), (1.5, 21), (2, 28)]:
            self.assertEqual(ui_scale.px(14, scale), expected)
        self.assertEqual(ui_scale.dimensions((0, 8, 16), 1.25), (0, 10, 20))

    def test_named_font_sizes_and_idempotence(self):
        root = tk.Tk()
        try:
            root.withdraw()
            sv_ttk.set_theme("light", root)
            ui_scale.configure_fonts(root, 1)
            measure = lambda: int(root.tk.call("font", "measure", "SunValleyBodyFont",
                                               "Папка сохранения YTFetch 123"))
            baseline = measure()
            for scale in (1, 1.25, 1.5, 2, 1):
                for theme in ("light", "dark"):
                    sv_ttk.set_theme(theme, root)
                    ui_scale.configure_fonts(root, scale)
                    ui_scale.configure_fonts(root, scale)
                    for name, pixels in ui_scale.FONT_PIXELS.items():
                        size = int(root.tk.call("font", "configure", name, "-size"))
                        self.assertEqual(size, -ui_scale.px(pixels, scale))
                    self.assertAlmostEqual(measure() / baseline, scale, delta=0.16)
        finally:
            root.destroy()

    def test_vertical_overflow_reserves_scrollbar_without_horizontal_scroll(self):
        from tkinter import ttk

        root = tk.Tk()
        try:
            view = ui_scale.Viewport(root, bg="#ffffff", padding=8)
            view.pack(fill="both", expand=True)
            ttk.Label(view.content, text="Long vertical content\n" * 25).pack()
            with patch.object(ui_scale, "available_size", return_value=(700, 180)):
                view.fit(1)
                root.update()
            self.assertTrue(view.vscroll.winfo_ismapped())
            self.assertFalse(view.hscroll.winfo_ismapped())
        finally:
            root.destroy()

    def test_scroll_updates_after_dynamic_content_without_resize(self):
        from tkinter import ttk

        root = tk.Tk()
        try:
            root.geometry("360x180")
            view = ui_scale.Viewport(root, bg="#ffffff", padding=8)
            view.pack(fill="both", expand=True)
            ttk.Label(view.content, text="Initial content").pack()
            root.update()
            self.assertFalse(view.vscroll.winfo_ismapped())
            old_size = (root.winfo_width(), root.winfo_height())
            dynamic = ttk.Label(view.content, text="New warning\n" * 25)
            dynamic.pack()
            root.update()
            self.assertEqual((root.winfo_width(), root.winfo_height()), old_size)
            self.assertTrue(view.vscroll.winfo_ismapped())
            view.canvas.yview_moveto(1)
            self.assertGreater(view.canvas.yview()[0], 0)
            dynamic.pack_forget()
            root.update()
            self.assertFalse(view.vscroll.winfo_ismapped())
        finally:
            root.destroy()

    def test_setup_and_wide_status_do_not_change_restored_window_size(self):
        import main
        import engine

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(ui_scale, "scale_for_window", return_value=1.25),
            patch.object(ui_scale, "available_size", return_value=(2000, 1200)),
            patch.object(main.tk.Tk, "after"),
            patch.object(main.Window, "prepare"),
            patch.object(main.Window, "save_settings"),
            patch.object(main.tk.Tk, "mainloop"),
        ):
            win = main.Window(engine.Library(Path(tmp)), {**main.DEFAULTS, "theme": "dark"})
            root = win.root
            try:
                root.update()
                initial = root.minsize()
                notes = [f"{name} · обновление пропущено (HTTPError)"
                         for name in ("deno", "yt-dlp", "ffmpeg", "server")]
                win.q.put(("setup", SimpleNamespace(report={}, notes=notes)))
                win.poll()
                root.update()
                self.assertEqual(win.update_notes.get().splitlines(), notes)
                self.assertEqual(win.viewport.preferred(), initial)
                self.assertFalse(win.viewport.hscroll.winfo_ismapped())
                self.assertFalse(win.viewport.vscroll.winfo_ismapped())

                root.geometry("1500x950")
                win.message.set(" · ".join(notes))
                root.update()
                self.assertGreater(win.info.winfo_width(), initial[0])
                for mode in ("video", "audio"):
                    win.set_media_mode(mode)
                    root.update()
                    self.assertLessEqual(root.minsize()[0], initial[0])
                win.message.set("Готово")
                win.fit_window()
                root.update()
                self.assertEqual(root.minsize(), initial)
                self.assertEqual(root.winfo_width(), initial[0])
            finally:
                root.destroy()

    @unittest.skipUnless(sys.platform == "win32", "Windows sizing loop")
    def test_interactive_resize_restores_controls_and_latest_content(self):
        import main
        import engine
        from PIL import Image

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(main.Window, "prepare"),
            patch.object(main.Window, "save_settings"),
            patch.object(main.tk.Tk, "mainloop"),
            patch.object(ui_scale, "available_size", return_value=(2000, 1200)),
            patch.object(ui_scale, "scale_for_window", return_value=1),
            patch.object(main.tk.Tk, "after"),
            patch.object(ui_scale, "sizing", return_value=False) as sizing,
        ):
            win = main.Window(engine.Library(Path(tmp)), {**main.DEFAULTS, "theme": "dark"})
            root, view = win.root, win.viewport
            try:
                root.geometry("900x800")
                root.update()
                # CI runners may have no interactive desktop to paint the window.
                def render(*, window):
                    self.assertEqual(window, view.content.winfo_id())
                    size = view.content.winfo_width(), view.content.winfo_height()
                    self.assertLessEqual(size[0], root.winfo_width())
                    self.assertLessEqual(size[1], root.winfo_height())
                    return Image.new("RGB", size, "#222222")

                with patch("resize_preview.ImageGrab.grab", side_effect=OSError):
                    sizing.return_value = True
                    root.geometry("860x800")
                    root.update()
                    self.assertIsNone(view._preview)
                    self.assertEqual(view.content.winfo_width(), 860)
                    sizing.return_value = False

                with patch("resize_preview.ImageGrab.grab", side_effect=render):
                    for mode in ("audio", "video"):
                        win.set_media_mode(mode)
                        root.update()
                        sizing.return_value = True
                        for width in (740, 1000, 710, 850):
                            root.geometry(f"{width}x810")
                            root.update()
                            self.assertIsNotNone(view._preview)
                            self.assertFalse(view.content.winfo_ismapped())
                        win.message.set("Готово " + mode)
                        sizing.return_value = False
                        view.after_cancel(view._resize_job)
                        view._finish_resize()
                        root.update()
                        self.assertIsNone(view._preview)
                        self.assertTrue(win.info.winfo_ismapped())
                        self.assertEqual(view.content.winfo_width(), root.winfo_width())
                        self.assertEqual(view.canvas.find_all(), (view.item,))
                        self.assertEqual(win.message.get(), "Готово " + mode)
            finally:
                root.destroy()

    def test_full_window_at_multiple_scales_with_constrained_work_area(self):
        import main
        import engine

        for scale in (1, 1.25, 1.5, 2):
            with (
                self.subTest(scale=scale),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(ui_scale, "scale_for_window", return_value=scale),
                patch.object(ui_scale, "available_size", return_value=(520, 390)),
                patch.object(main.Window, "prepare"),
                patch.object(main.Window, "save_settings"),
                patch.object(main.tk.Tk, "mainloop"),
                patch.object(main.tk.Tk, "after"),
            ):
                win = main.Window(engine.Library(Path(tmp)), {**main.DEFAULTS, "theme": "light"})
                try:
                    win.root.update()
                    self.assertEqual(win.dpi_scale, scale)
                    self.assertEqual(win.cover_photo.width(), ui_scale.px(main.COVER_SIZE, scale))
                    self.assertLessEqual(win.root.winfo_width(), 520)
                    self.assertLessEqual(win.root.winfo_height(), 390)
                    self.assertTrue(win.viewport.hscroll.winfo_ismapped())
                    win.viewport.canvas.xview_moveto(1)
                    self.assertGreater(win.viewport.canvas.xview()[0], 0)
                    win.toggle.invoke()
                    win.root.update()
                    self.assertTrue(win.viewport.vscroll.winfo_ismapped())
                    win.viewport.canvas.yview_moveto(1)
                    self.assertGreater(win.viewport.canvas.yview()[0], 0)
                    win.set_media_mode("video")
                    win.toggle_theme_quick()
                    win.root.update_idletasks()
                    self.assertEqual(
                        int(win.root.tk.call("font", "configure", "SunValleyBodyFont", "-size")),
                        -ui_scale.px(14, scale),
                    )
                    win.options()
                    win.root.update()
                    self.assertLessEqual(win.dialog.winfo_width(), 520)
                    self.assertLessEqual(win.dialog.winfo_height(), 390)
                    win.dialog.destroy()
                finally:
                    win.root.destroy()


if __name__ == "__main__":
    unittest.main()
