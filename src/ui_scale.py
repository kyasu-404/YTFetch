"""DPI policy and bounded Tk viewport for Windows desktop UI."""
import ctypes
import io
import ctypes.wintypes as wt
import sys
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk
from resize_preview import ResizePreview, sizing

# Logical pixel sizes at 96 DPI, matching the pinned sv-ttk theme.
FONT_PIXELS = {
    "SunValleyCaptionFont": 12,
    "SunValleyBodyFont": 14,
    "SunValleyBodyStrongFont": 14,
    "SunValleyBodyLargeFont": 18,
    "SunValleySubtitleFont": 20,
    "SunValleyTitleFont": 28,
    "SunValleyTitleLargeFont": 40,
    "SunValleyDisplayFont": 68,
}


def enable_system_dpi():
    """EXE declares System in its manifest; also support python main.py."""
    if sys.platform != "win32":
        return
    try:
        # A manifest may already have set this; Windows refuses later changes.
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def window_handle(win):
    user = ctypes.windll.user32
    user.GetParent.argtypes = [wt.HWND]
    user.GetParent.restype = wt.HWND
    child = win.winfo_id()
    return user.GetParent(child) or child


def scale_for_window(win):
    """Use the DPI in the window's coordinate space. Do not double-scale."""
    if sys.platform == "win32":
        try:
            fn = ctypes.windll.user32.GetDpiForWindow
            fn.argtypes = [wt.HWND]
            fn.restype = wt.UINT
            dpi = fn(window_handle(win))
            if dpi:
                return dpi / 96.0
        except (AttributeError, OSError, tk.TclError):
            pass
    return max(0.5, float(win.tk.call("tk", "scaling")) * 72 / 96)


def px(value, scale):
    return int(round(value * scale))


def dimensions(value, scale):
    if isinstance(value, tuple):
        return tuple(px(v, scale) for v in value)
    return px(value, scale)


def configure_fonts(root, scale):
    # sv-ttk defines these as negative pixel sizes, ignoring tk scaling.
    # Always derive from the same baseline instead of accumulating rounding.
    for name, size in FONT_PIXELS.items():
        root.tk.call("font", "configure", name, "-size", -max(1, px(size, scale)))


def work_area(win):
    """Monitor work bounds in the same DPI coordinate space as this window."""
    bounds = (0, 0, win.winfo_screenwidth(), win.winfo_screenheight())
    if sys.platform == "win32":
        class MonitorInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                ("rcWork", wt.RECT), ("dwFlags", wt.DWORD),
            ]
        try:
            user = ctypes.windll.user32
            user.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
            user.MonitorFromWindow.restype = wt.HANDLE
            user.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MonitorInfo)]
            user.GetMonitorInfoW.restype = wt.BOOL
            info = MonitorInfo()
            info.cbSize = ctypes.sizeof(info)
            monitor = user.MonitorFromWindow(window_handle(win), 2)
            if monitor and user.GetMonitorInfoW(monitor, ctypes.byref(info)):
                bounds = (info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom)
        except (AttributeError, OSError, tk.TclError):
            pass
    return bounds


def available_size(win, scale):
    left, top, right, bottom = work_area(win)
    # Reserve room for the non-client frame and a little breathing space.
    return max(1, right - left - px(24, scale)), max(1, bottom - top - px(60, scale))


def clamp_position(win, bounds):
    if sys.platform != "win32" or not win.winfo_viewable():
        return
    try:
        user = ctypes.windll.user32
        hwnd = window_handle(win)
        rect = wt.RECT()
        user.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user.GetWindowRect.restype = wt.BOOL
        if not user.GetWindowRect(hwnd, ctypes.byref(rect)):
            return
        left, top, right, bottom = bounds
        x = max(left, min(rect.left, right - (rect.right - rect.left)))
        y = max(top, min(rect.top, bottom - (rect.bottom - rect.top)))
        if (x, y) != (rect.left, rect.top):
            user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
            user.SetWindowPos.restype = wt.BOOL
            user.SetWindowPos(hwnd, None, x, y, 0, 0, 0x0015)
    except (AttributeError, OSError, tk.TclError):
        pass


class Viewport(ttk.Frame):
    """Normal fill/expand frame; reveal scrollbars only on actual overflow."""

    def __init__(self, win, *, bg, padding, live_resize=False):
        super().__init__(win)
        self.win = win
        self._layout_key = None
        self._fit_key = None
        self._minimum_width = 0
        self._scale = 1.0
        self._pending = None
        self._resize_job = None
        self._preview = None
        self._hwnd = window_handle(win) if live_resize and sys.platform == "win32" else None
        self._check_monitor = False
        self._destroying = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, bg=bg, borderwidth=0, highlightthickness=0,
                                width=1, height=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vscroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.hscroll = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vscroll.set,
                              xscrollcommand=self.hscroll.set)
        self.content = ttk.Frame(self.canvas, padding=padding)
        self.item = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.bind("<Configure>", self._resize, add="+")
        self.bind("<Destroy>", self._destroyed, add="+")
        win.bind("<MouseWheel>", self._wheel, add="+")
        win.bind("<FocusIn>", self._focus, add="+")
        for event_name in ("<Configure>", "<Map>", "<Unmap>"):
            win.bind(event_name, self._configured, add="+")

    def preferred(self):
        return self.content.winfo_reqwidth(), self.content.winfo_reqheight()

    def set_background(self, color):
        self.canvas.configure(bg=color)

    def _resize(self, event):
        if (self._hwnd and self._preview is None and self._layout_key
                and self.content.winfo_ismapped() and sizing(self._hwnd)
                and not self.vscroll.winfo_ismapped() and not self.hscroll.winfo_ismapped()):
            # Windows clips a child to the new client area before Tk resizes it.
            # Settle a large first inward step before caching the right/bottom controls.
            margin = px(10, self._scale)
            if (self.content.winfo_width() > event.width + margin
                    or self.content.winfo_height() > event.height + margin):
                self._layout()
                self.update_idletasks()
                if (not sizing(self._hwnd) or self.vscroll.winfo_ismapped()
                        or self.hscroll.winfo_ismapped()):
                    return
            try:
                self._preview = ResizePreview(self)
            except (OSError, ValueError, tk.TclError, KeyError, IndexError):
                # The native layout remains usable if the window cannot be rendered.
                self._layout()
                return
            self.canvas.itemconfigure(self.item, state="hidden")
            self._resize_job = self.after(16, self._finish_resize)
        if self._preview is not None:
            try:
                self._preview.draw(event.width, event.height)
            except (OSError, ValueError, tk.TclError):
                self.after_cancel(self._resize_job)
                self._restore_content()
        else:
            self._layout()

    def _finish_resize(self):
        if sizing(self._hwnd):
            self._resize_job = self.after(16, self._finish_resize)
            return
        self._restore_content()

    def _restore_content(self):
        self._resize_job = None
        self._preview.clear()
        self._preview = None
        self.canvas.itemconfigure(self.item, state="normal")
        self._layout_key = None
        self._layout()

    def _configured(self, event):
        if event.widget == self.win:
            self._check_monitor = True
        if self._destroying or self._pending is not None or self._preview is not None:
            return
        if event.widget != self.win and not self._in_content(event.widget):
            return
        self._pending = self.after_idle(self._refresh)

    def _destroyed(self, event):
        if event.widget != self:
            return
        self._destroying = True
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
            self._resize_job = None
        if self._pending is not None:
            try:
                self.after_cancel(self._pending)
            except tk.TclError:
                pass
            self._pending = None

    def _refresh(self):
        self._pending = None
        if not self.winfo_exists() or not self.win.winfo_viewable():
            return
        if self._check_monitor:
            self._check_monitor = False
            if self._fit_key is not None and work_area(self.win) != self._fit_key:
                self.fit(self._scale, self._minimum_width, preserve=True)
        if self._resize_job is None:
            self._layout()

    def _layout(self, _event=None):
        if self._preview is not None:
            return
        req_w, req_h = self.preferred()
        width, height = max(1, self.winfo_width()), max(1, self.winfo_height())
        if width <= 1 or height <= 1:
            return
        key = (req_w, req_h, width, height, self.vscroll.winfo_reqwidth(),
               self.hscroll.winfo_reqheight())
        if key == self._layout_key:
            return
        self._layout_key = key
        v = h = False
        for _ in range(2):
            h = req_w > width - (self.vscroll.winfo_reqwidth() if v else 0)
            v = req_h > height - (self.hscroll.winfo_reqheight() if h else 0)
        if v != bool(self.vscroll.winfo_manager()):
            if v:
                self.vscroll.grid(row=0, column=1, sticky="ns")
            else:
                self.vscroll.grid_remove()
                self.canvas.yview_moveto(0)
        if h != bool(self.hscroll.winfo_manager()):
            if h:
                self.hscroll.grid(row=1, column=0, sticky="ew")
            else:
                self.hscroll.grid_remove()
                self.canvas.xview_moveto(0)
        content_w = max(req_w, width - (self.vscroll.winfo_reqwidth() if v else 0))
        content_h = max(req_h, height - (self.hscroll.winfo_reqheight() if h else 0))
        self.canvas.itemconfigure(self.item, width=content_w, height=content_h)
        self.canvas.configure(scrollregion=(0, 0, content_w, content_h))

    def _in_content(self, widget):
        return str(widget).startswith(str(self.content) + ".")

    def _wheel(self, event):
        if not self._in_content(event.widget) or not self.vscroll.winfo_ismapped():
            return
        if event.widget.winfo_class() in ("Treeview", "Listbox", "Text", "TCombobox"):
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def _focus(self, event):
        # Keyboard navigation must also reveal a focused control outside the view.
        widget = event.widget
        if not self._in_content(widget) or not widget.winfo_ismapped():
            return
        x = widget.winfo_rootx() - self.content.winfo_rootx()
        y = widget.winfo_rooty() - self.content.winfo_rooty()
        for start, extent, visible, total, view, move in (
            (x, widget.winfo_width(), self.canvas.winfo_width(),
             self.content.winfo_width(), self.canvas.canvasx(0), self.canvas.xview_moveto),
            (y, widget.winfo_height(), self.canvas.winfo_height(),
             self.content.winfo_height(), self.canvas.canvasy(0), self.canvas.yview_moveto),
        ):
            if start < view:
                move(start / max(1, total))
            elif start + extent > view + visible:
                move((start + extent - visible) / max(1, total))

    def fit(self, scale, minimum_width=0, preserve=False):
        self._scale = scale
        self._minimum_width = minimum_width
        self._fit_key = work_area(self.win)
        self.win.update_idletasks()
        req_w, req_h = self.preferred()
        req_w = max(minimum_width, req_w)
        limit_w, limit_h = available_size(self.win, scale)
        bar_w, bar_h = self.vscroll.winfo_reqwidth(), self.hscroll.winfo_reqheight()
        width, height = min(req_w, limit_w), min(req_h, limit_h)
        # Account for the other scrollbar where there is room. In particular,
        # vertical overflow alone must not force horizontal scrolling.
        v = req_h > limit_h
        h = req_w > limit_w
        for _ in range(2):
            h = req_w + (bar_w if v else 0) > limit_w
            v = req_h + (bar_h if h else 0) > limit_h
        width = min(limit_w, req_w + (bar_w if v else 0))
        height = min(limit_h, req_h + (bar_h if h else 0))
        self.canvas.configure(width=max(1, width - (bar_w if v else 0)),
                              height=max(1, height - (bar_h if h else 0)))
        self.win.minsize(width, height)
        if self.win.wm_state() == "zoomed":
            return
        if preserve:
            width = min(limit_w, max(width, self.win.winfo_width()))
            height = min(limit_h, max(height, self.win.winfo_height()))
        bounds = self._fit_key
        self.win.geometry(f"{width}x{height}")
        self.win.update_idletasks()
        self._layout()
        clamp_position(self.win, bounds)


# Indicator states match the bundled sv-ttk 2.6.1 theme. Its fixed image
# dimensions would otherwise leave tiny checkboxes/switches after text scaling.
INDICATORS = (
    ("TCheckbutton", "Checkbutton.indicator", 26, "check-unsel-rest", (
        ("alternate", "disabled", "check-tri-dis"),
        ("selected", "disabled", "check-dis"),
        ("disabled", "check-unsel-dis"),
        ("pressed", "alternate", "check-tri-hover"),
        ("active", "focus", "alternate", "check-tri-focus-hover"),
        ("active", "alternate", "check-tri-hover"),
        ("focus", "alternate", "check-tri-focus"),
        ("alternate", "check-tri-rest"),
        ("pressed", "selected", "check-hover"),
        ("active", "focus", "selected", "check-focus-hover"),
        ("active", "selected", "check-hover"),
        ("focus", "selected", "check-focus"),
        ("selected", "check-rest"),
        ("pressed", "!selected", "check-unsel-pressed"),
        ("active", "focus", "check-unsel-focus-hover"),
        ("active", "check-unsel-hover"),
        ("focus", "check-unsel-focus"),
    )),
    ("Switch.TCheckbutton", "Switch.indicator", 46, "switch-off-rest", (
        ("selected", "disabled", "switch-dis"),
        ("disabled", "switch-off-dis"),
        ("pressed", "selected", "switch-pressed"),
        ("active", "focus", "selected", "switch-focus-hover"),
        ("active", "selected", "switch-hover"),
        ("focus", "selected", "switch-focus"),
        ("selected", "switch-rest"),
        ("pressed", "!selected", "switch-off-pressed"),
        ("active", "focus", "switch-off-focus-hover"),
        ("active", "switch-off-hover"),
        ("focus", "switch-off-focus"),
    )),
    ("TRadiobutton", "Radiobutton.indicator", 26, "radio-unsel-rest", (
        ("selected", "disabled", "radio-dis"),
        ("disabled", "radio-unsel-dis"),
        ("pressed", "selected", "radio-pressed"),
        ("active", "focus", "selected", "radio-focus-hover"),
        ("active", "selected", "radio-hover"),
        ("focus", "selected", "radio-focus"),
        ("selected", "radio-rest"),
        ("pressed", "!selected", "radio-unsel-pressed"),
        ("active", "focus", "radio-unsel-focus-hover"),
        ("active", "radio-unsel-hover"),
        ("focus", "radio-unsel-focus"),
    )),
)


def scale_indicators(root, style, resolved, scale, keepalive):
    if scale == 1:
        return
    namespace = "::ttk::theme::sv_" + resolved + "::I"
    images = {}

    def image(key):
        if key not in images:
            source = root.tk.call("set", f"{namespace}({key})")
            raw = root.tk.call(source, "data", "-format", "png")
            with Image.open(io.BytesIO(raw)) as original:
                size = tuple(max(1, px(v, scale)) for v in original.size)
                scaled = original.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
                images[key] = ImageTk.PhotoImage(scaled, master=root)
        return images[key]

    def swap(layout, original, replacement):
        result = []
        for element, config in layout:
            opts = dict(config)
            if "children" in opts:
                opts["children"] = swap(opts["children"], original, replacement)
            result.append((replacement if element == original else element, opts))
        return result

    # Load all sprites before replacing layouts; keep PhotoImages alive as long
    # as the theme's ttk elements use them.
    for style_name, element, width, default, states in INDICATORS:
        image(default)
        for state in states:
            image(state[-1])
    keepalive.extend(images.values())
    for style_name, element, width, default, states in INDICATORS:
        replacement = "Scaled." + element
        mapped = [(*state[:-1], image(state[-1])) for state in states]
        style.element_create(replacement, "image", image(default), *mapped,
                             width=px(width, scale), sticky="w")
        style.layout(style_name, swap(style.layout(style_name), element, replacement))
