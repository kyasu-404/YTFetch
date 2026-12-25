"""Single-layer preview of the main form during the Windows sizing loop."""

import ctypes
import ctypes.wintypes as wt
import sys
from typing import NamedTuple

from PIL import ImageGrab, ImageTk

GUI_INMOVESIZE = 0x0002


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("active", wt.HWND),
        ("focus", wt.HWND),
        ("capture", wt.HWND),
        ("menu", wt.HWND),
        ("move_size", wt.HWND),
        ("caret", wt.HWND),
        ("rect", wt.RECT),
    ]


def sizing(hwnd):
    if sys.platform != "win32":
        return False
    info = _GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    thread = ctypes.windll.kernel32.GetCurrentThreadId()
    return bool(
        ctypes.windll.user32.GetGUIThreadInfo(thread, ctypes.byref(info))
        and info.flags & GUI_INMOVESIZE
        and info.move_size == hwnd
    )


def _axis(weights, start, span, sticky, near, far):
    """Fraction of added space before and inside a grid cell."""
    total = sum(weights) or 1
    offset = sum(weights[:start]) / total
    size = sum(weights[start : start + span]) / total
    if near in sticky and far in sticky:
        return offset, size
    if near not in sticky:
        offset += size if far in sticky else size / 2
    return offset, 0


class _Growth(NamedTuple):
    """How much of a width/height change goes to each position and extent."""

    x: float
    y: float
    width: float
    height: float


class ResizePreview:
    """Cache only this form's pixels, preserving text size and grid alignment."""

    def __init__(self, view):
        self.canvas = view.canvas
        self.items = []
        self.photos = []
        self.clipped = []
        self.scale = view._scale
        frame = view.content
        self.width, self.height = frame.winfo_width(), frame.winfo_height()
        handle = frame.winfo_id()
        if not handle:
            raise ValueError("No content window")
        image = ImageGrab.grab(window=handle)
        bounds = image.getbbox()
        margin = round(10 * self.scale)
        if (
            image.size != (self.width, self.height)
            or not bounds
            or bounds[2] < self.width - margin
            or bounds[3] < self.height - margin
        ):
            raise ValueError("No rendered content")
        try:
            self._children(image, frame, 0, 0, _Growth(0, 0, 1, 1))
        except Exception:
            self.clear()
            raise

    def _children(self, image, frame, x, y, growth):
        cols, rows = frame.grid_size()
        cw = [frame.columnconfigure(i, "weight") for i in range(cols)]
        rh = [frame.rowconfigure(i, "weight") for i in range(rows)]
        # The main form uses grid for stretching rows/columns and pack for
        # fixed-size buttons anchored to either side of the action bars.
        for w in frame.winfo_children():
            if not w.winfo_ismapped():
                continue
            if w.winfo_manager() == "pack":
                left = int(w.pack_info()["side"] == "right")
                top = wide = tall = 0
            else:
                g = w.grid_info()
                left, wide = _axis(cw, g["column"], g["columnspan"], g["sticky"], "w", "e")
                top, tall = _axis(rh, g["row"], g["rowspan"], g["sticky"], "n", "s")
            motion = _Growth(
                growth.x + growth.width * left,
                growth.y + growth.height * top,
                growth.width * wide,
                growth.height * tall,
            )
            left_px, top_px = x + w.winfo_x(), y + w.winfo_y()
            width, height = w.winfo_width(), w.winfo_height()
            right_px, bottom = left_px + width, top_px + height
            kind = w.winfo_class()
            if kind == "TFrame":
                if str(w.cget("style")) == "Card.TFrame":
                    self._rect(
                        left_px,
                        top_px,
                        right_px,
                        bottom,
                        motion,
                        image.getpixel((left_px + 3, top_px + 3)),
                    )
                self._children(image, w, left_px, top_px, motion)
                continue
            a, b, u, _ = motion
            tile = image.crop((left_px, top_px, right_px, bottom))
            if u and kind == "TButton":
                # Both mode buttons expand symmetrically around their caption.
                self._rect(left_px, top_px, right_px, bottom, motion, tile.getpixel((4, 4)))
                half = min(width // 2, round(60 * self.scale))
                start = width // 2 - half
                self._image(
                    tile.crop((start, 0, start + 2 * half, height)),
                    left_px + start,
                    top_px,
                    a + u / 2,
                    b,
                )
            elif u and kind in ("TEntry", "TCombobox"):
                edge = round((20 if kind == "TCombobox" else 4) * self.scale)
                self._rect(
                    left_px,
                    top_px,
                    right_px,
                    bottom,
                    motion,
                    tile.getpixel((4, 4)),
                    tile.getpixel((0, height // 2)),
                )
                self._image(tile.crop((0, 0, width - edge, height)), left_px, top_px, a, b, u)
                self._image(
                    tile.crop((width - edge, 0, width, height)), right_px - edge, top_px, a + u, b
                )
            elif u and kind == "TProgressbar":
                self._rect(left_px, top_px, right_px, bottom, motion, tile.getpixel((width - 1, 0)))
                self._image(tile, left_px, top_px, a, b, u)
            else:
                self._image(tile, left_px, top_px, a, b, u)

    def _rect(self, left_px, top_px, right_px, bottom, motion, fill, border=None):
        a, b, u, v = motion
        color = "#%02x%02x%02x"
        item = self.canvas.create_rectangle(
            left_px,
            top_px,
            right_px - 1,
            bottom - 1,
            fill=color % fill,
            outline=color % (border or fill),
        )
        self.items.append((item, (left_px, top_px, right_px - 1, bottom - 1), (a, b, a + u, b + v)))

    def _image(self, tile, x, y, a, b, clip=0):
        photo = ImageTk.PhotoImage(tile, master=self.canvas)
        item = self.canvas.create_image(x, y, anchor="nw", image=photo)
        self.photos.append(photo)
        if clip:
            self.clipped.append((photo, tile, clip))
        self.items.append((item, (x, y), (a, b)))

    def draw(self, width, height):
        dx, dy = width - self.width, height - self.height
        for item, coords, factors in self.items:
            if any(factors):
                self.canvas.coords(
                    item, *(p + round(f * d) for p, f, d in zip(coords, factors, (dx, dy, dx, dy)))
                )
        for photo, tile, clip in self.clipped:
            width = max(1, tile.width + min(0, round(clip * dx)))
            # Tk discards pixels when clipping. Restore them on re-expansion.
            old = self.canvas.tk.call("image", "width", str(photo))
            if old != width:
                self.canvas.tk.call(str(photo), "configure", "-width", width)
                if width > old:
                    photo.paste(tile.crop((0, 0, width, tile.height)))

    def clear(self):
        for item, *_ in self.items:
            self.canvas.delete(item)
        self.photos.clear()
        self.clipped.clear()
