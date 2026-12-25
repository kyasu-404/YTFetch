"""Font DPI regression and constrained-window integration tests."""
import sys
import tempfile
import unittest
from pathlib import Path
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
