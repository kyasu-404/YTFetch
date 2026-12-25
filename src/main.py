"""YTFetch for Windows."""

import argparse
import ctypes
import ctypes.wintypes as wt
import io
import os
import queue
import re
import subprocess as sp
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.error import HTTPError, URLError

import engine
import panels
import sv_ttk
import updater
import ui_scale
import video
from PIL import Image, ImageDraw, ImageOps, ImageTk
from releases import DATA, ROOT, VERSION, Problem, RateLimited, read_json, update_error, write_json
from runtime import MODES, Runtime

try:
    import winreg
except ImportError:
    winreg = None

SETTINGS = DATA / "settings.json"
THEMES = {
    "system": "Как в Windows",
    "light": "Светлая",
    "dark": "Тёмная",
}
DEFAULTS = dict(
    mode="auto",
    theme="system",
    dark=False,
    updates=True,
    auto_install=False,
    remember_dir=True,
    last_dir="",
    recent=[],
    last=0,
    media_mode="audio",
    video_dir="",
    video_recent=[],
    video_quality=video.QUALITY_UP_TO_1080,
    video_format=video.FORMAT_MP4,
)
COVER_SIZE = 72
MAX_RECENT = 5


def describe(error):
    if isinstance(error, HTTPError):
        return f"Сервер ответил HTTP {error.code}. Проверьте сеть и повторите позже."
    if isinstance(error, (URLError, TimeoutError)):
        return "Сервер недоступен. Проверьте подключение к интернету."
    return engine.friendly(error)


def system_theme():
    if winreg is None:
        return "light"
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "dark" if int(value) == 0 else "light"
    except OSError:
        return "light"


def resolve_theme(settings):
    choice = settings.get("theme")
    if choice in ("light", "dark"):
        return choice
    if choice == "system":
        return system_theme()
    return "dark" if settings.get("dark") else "light"


def apply_titlebar(win, dark):
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetParent.argtypes = [wt.HWND]
        user32.GetParent.restype = wt.HWND
        user32.SetWindowPos.argtypes = [
            wt.HWND,
            wt.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.UINT,
        ]
        user32.SetWindowPos.restype = wt.BOOL
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wt.HWND,
            wt.DWORD,
            wt.LPCVOID,
            wt.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        flag = ctypes.c_int(1 if dark else 0)
        res = dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(flag), ctypes.sizeof(flag)
        )
        if res != 0:
            dwmapi.DwmSetWindowAttribute(
                hwnd, 19, ctypes.byref(flag), ctypes.sizeof(flag)
            )
        ver = sys.getwindowsversion()
        if ver.major > 10 or (ver.major == 10 and ver.build >= 22000):
            color = ctypes.c_int(0x001C1C1C if dark else 0x00F3F3F3)
            dwmapi.DwmSetWindowAttribute(
                hwnd, 35, ctypes.byref(color), ctypes.sizeof(color)
            )
        elif ver.major == 10 and win.winfo_viewable():
            win.wm_attributes("-alpha", 0.99)
            win.wm_attributes("-alpha", 1.0)
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
    except Exception:
        pass


def make_logo_image(bg_hex, scale=1.0):
    path = Path(__file__).with_name("logo.png")
    with Image.open(path) as src:
        rgba = src.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, bg_hex)
        flat = Image.alpha_composite(canvas, rgba).convert("RGB")
        if scale != 1.0:
            flat = flat.resize(tuple(max(1, ui_scale.px(v, scale)) for v in flat.size),
                               Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(flat)


def make_cover_image(raw_bytes, size, bg_hex, surface_hex, border_hex, muted_hex):
    if raw_bytes:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as src:
                img = ImageOps.fit(
                    src.convert("RGBA"), (size, size), Image.Resampling.LANCZOS
                )
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, size - 1, size - 1), radius=max(1, round(10 * size / COVER_SIZE)), fill=255
            )
            canvas = Image.new("RGBA", (size, size), bg_hex)
            canvas.paste(img, (0, 0), mask)
            return ImageTk.PhotoImage(canvas.convert("RGB"))
        except Exception:
            pass
    canvas = Image.new("RGB", (size, size), bg_hex)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (1, 1, size - 2, size - 2),
        radius=max(1, round(10 * size / COVER_SIZE)),
        fill=surface_hex,
        outline=border_hex,
        width=1,
    )
    bars = [
        (0.24, 0.42, 0.58),
        (0.37, 0.28, 0.72),
        (0.50, 0.22, 0.78),
        (0.63, 0.34, 0.66),
        (0.76, 0.44, 0.56),
    ]
    w = max(3, size // 16)
    for cx, y1, y2 in bars:
        x = int(size * cx)
        draw.rounded_rectangle(
            (x - w // 2, int(size * y1), x + w // 2, int(size * y2)),
            radius=w // 2,
            fill=muted_hex,
        )
    return ImageTk.PhotoImage(canvas)


def format_track_count(n):
    mod100 = n % 100
    mod10 = n % 10
    if 11 <= mod100 <= 14:
        word = "треков"
    elif mod10 == 1:
        word = "трек"
    elif 2 <= mod10 <= 4:
        word = "трека"
    else:
        word = "треков"
    return f"{n} {word}"


def parse_report_rows(report):
    rows = []
    for name, raw in report.items():
        parts = [p.strip() for p in raw.split("·")]
        ver = parts[0].split("-essentials")[0] if parts else "—"
        src = parts[1] if len(parts) > 1 else "—"
        loc = parts[2] if len(parts) > 2 else ""
        rows.append((name, ver, src, loc))
    return rows


class Window:
    def __init__(
        self, library, settings, hidden=False, default_dir=None, video_dir=None
    ):
        self.root = tk.Tk()
        self.root.withdraw()
        self.hidden = hidden
        self.root.title("YTFetch")
        self.root.resizable(True, True)
        self.root.iconbitmap(str(Path(__file__).with_name("app.ico")))
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.settings = settings
        self.library = library
        self.default = (
            engine.Library(default_dir) if default_dir is not None else library
        )
        self.media_mode = (
            settings.get("media_mode")
            if settings.get("media_mode") in ("audio", "video")
            else "audio"
        )
        if video_dir is not None and Path(video_dir).is_dir():
            self.video_dir = Path(video_dir).resolve()
        elif (
            settings.get("remember_dir", True)
            and settings.get("video_dir")
            and Path(settings["video_dir"]).is_dir()
        ):
            self.video_dir = Path(settings["video_dir"]).resolve()
        else:
            self.video_dir = self.default.music
        self.fields = [tk.StringVar() for _ in range(3)]
        self.advanced = tk.BooleanVar(value=False)
        self.tags = {
            "TITLE": self.fields[1],
            "ARTIST": self.fields[2],
            **{key: tk.StringVar() for key in engine.EXTRA_FIELDS},
        }
        self.dirty = set()
        self.filling = False
        self.video = None
        self.snapshot = None
        self.summary = None
        self.cover_bytes = None
        self.cover_photo = None
        self.icon = None
        self.last_saved = None
        self.last_saved_video = None
        self.lookup_timer = None
        self.previewing = False
        self.preview_failed = False
        self.pending = False
        self.cancel_event = None
        self.cancellable = False
        self.determinate = False
        self.status_kind = "normal"
        self.report_rows = []
        self.report_notes = []
        self.extra_entries = {}
        self.extra_labels = {}
        self.main_labels = {}
        self.validation_errors = {}
        self.menus = []
        self.dialog = None
        self.diag_tree = None
        self.diag_note_var = None
        self.update_notes = tk.StringVar(master=self.root)
        self._vector_ready = set()
        self._dpi_images = []
        self._folder_stems = set()
        self._folder_by_vid = {}
        self._video_occupied = set()
        self._theme_preview = None
        self.root.update_idletasks()
        self.dpi_scale = ui_scale.scale_for_window(self.root)
        self.root.tk.call("tk", "scaling", self.dpi_scale * 96 / 72)
        self.dialog_viewport = None

        self.source = tk.StringVar(value="ID YouTube · —")
        self.path = tk.StringVar(value=str(library.music))
        self.count_var = tk.StringVar(value="")
        self.meta_var = tk.StringVar(
            value="Вставьте ссылку — обложка и параметры аудио загрузятся автоматически."
        )
        self.file_var = tk.StringVar(value="")
        self.dup_var = tk.StringVar(value="")
        self.validation_var = tk.StringVar(value="")
        self.pct_var = tk.StringVar(value="")
        self.message = tk.StringVar(value="Подготовка приложения…")
        self.diagnostics = tk.StringVar(value="Проверка ещё не завершена.")
        self.banner = tk.StringVar(value="Проверка")

        for key, var in self.tags.items():
            var.trace_add("write", lambda *_, k=key: self.on_tag_changed(k))
        self.fields[0].trace_add("write", self.link_changed)

        self.q = queue.Queue()
        self.busy = False
        self.ready = False
        self.release = None
        self.style = ttk.Style(self.root)
        # Load sv_ttk once and disable its tk_setPalette (RecolorTree) hook so
        # ttk.Label styles keep their own foreground and card background colors.
        sv_ttk.set_theme(resolve_theme(self.settings), self.root)
        try:
            self.root.tk.eval(
                "bind [winfo class .] <<ThemeChanged>> {}\n"
                "proc configure_colors {} {}"
            )
        except tk.TclError:
            pass
        ui_scale.configure_fonts(self.root, self.dpi_scale)
        self.build_ui()
        self._apply_mode_ui(fit=False)
        self.apply_theme()
        self.update_folder_info()
        self.update_preview_details()
        self.state()
        self.fit_window(preserve_user_width=False)

        if hidden:
            self.toggle.invoke()
            self.set_media_mode("video")
            self.set_media_mode("audio")
            self.options()
            self.root.update_idletasks()
            self.root.destroy()
            return
        self.root.deiconify()
        self.root.update_idletasks()
        ui_scale.clamp_position(self.root, ui_scale.work_area(self.root))
        apply_titlebar(self.root, self.is_dark())
        self.root.after(70, self.poll)
        self.prepare()
        self.root.mainloop()

    def px(self, value):
        return ui_scale.px(value, self.dpi_scale)

    def space(self, value):
        return ui_scale.dimensions(value, self.dpi_scale)

    def is_dark(self):
        if self._theme_preview is not None:
            return resolve_theme({"theme": self._theme_preview}) == "dark"
        return resolve_theme(self.settings) == "dark"

    def palette(self):
        if self.is_dark():
            return dict(
                bg="#1c1c1c",
                card_bg="#242424",
                card_border="#343434",
                surface="#2c2c2c",
                ink="#fafafa",
                muted="#a8b3bd",
                accent="#57c8ff",
                accent_bg="#4cc2ff",
                accent_hover="#64cbff",
                accent_pressed="#3bb0ec",
                accent_fg="#000000",
                ok="#6ccb5f",
                warn="#fce100",
                err="#ff99a4",
                border="#383838",
                entry_bg="#2b2b2b",
                entry_dis="#222222",
                entry_border="#444444",
                entry_hover="#5a5a5a",
                btn_bg="#303030",
                btn_hover="#3a3a3a",
                btn_pressed="#282828",
                btn_border="#424242",
                btn_dis_bg="#262626",
                btn_dis_fg="#707070",
                tool_hover="#333333",
                tool_pressed="#2a2a2a",
                trough="#333333",
                menu_bg="#2b2b2b",
            )
        return dict(
            bg="#f3f3f3",
            card_bg="#ffffff",
            card_border="#e2e2e2",
            surface="#f0f2f4",
            ink="#1a1a1a",
            muted="#5c6670",
            accent="#005fb8",
            accent_bg="#005fb8",
            accent_hover="#186ec0",
            accent_pressed="#00529e",
            accent_fg="#ffffff",
            ok="#0f7b0f",
            warn="#9d5d00",
            err="#c42b1c",
            border="#dcdcdc",
            entry_bg="#ffffff",
            entry_dis="#f5f5f5",
            entry_border="#c8c8c8",
            entry_hover="#9e9e9e",
            btn_bg="#fbfbfb",
            btn_hover="#f2f2f2",
            btn_pressed="#e8e8e8",
            btn_border="#d2d2d2",
            btn_dis_bg="#f2f2f2",
            btn_dis_fg="#9e9e9e",
            tool_hover="#e9e9e9",
            tool_pressed="#dedede",
            trough="#dcdcdc",
            menu_bg="#ffffff",
        )

    def bind_entry_helpers(self, entry):
        def shortcut(event):
            # Ignore AltGr (Ctrl+Alt on international keyboards)
            if event.state & 0x20000:
                return
            action = {
                86: "<<Paste>>",
                67: "<<Copy>>",
                88: "<<Cut>>",
                65: "<<SelectAll>>",
            }.get(event.keycode)
            if action:
                event.widget.event_generate(action)
                return "break"

        entry.bind("<Control-KeyPress>", shortcut)
        menu = tk.Menu(entry, tearoff=0)
        for name, event in [
            ("Вставить", "<<Paste>>"),
            ("Копировать", "<<Copy>>"),
            ("Вырезать", "<<Cut>>"),
            ("Выделить всё", "<<SelectAll>>"),
        ]:
            menu.add_command(
                label=name, command=lambda w=entry, v=event: w.event_generate(v)
            )

        def popup(event, w=entry, m=menu):
            if "disabled" in w.state():
                return
            m.tk_popup(event.x_root, event.y_root)

        entry.bind("<Button-3>", popup)
        self.menus.append(menu)

    def build_ui(self):
        root = self.root
        self.viewport = ui_scale.Viewport(root, bg=self.palette()["bg"], live_resize=True,
                                          padding=self.space((16, 12, 16, 14)))
        self.viewport.pack(fill="both", expand=True)
        outer = self.viewport.content
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)

        # Row 0: Header
        top = ttk.Frame(outer)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=self.space((0, 8)))
        self.icon_lbl = ttk.Label(top)
        self.icon_lbl.pack(side="left", padx=self.space((0, 10)))
        ttk.Label(top, text="YTFetch", style="Title.TLabel").pack(side="left")
        self.banner_lbl = ttk.Label(top, textvariable=self.banner, style="Badge.TLabel")
        self.banner_lbl.pack(side="left", padx=self.space((14, 0)))
        ttk.Button(top, text="Настройки", command=self.options).pack(side="right")
        self.theme_btn = ttk.Button(
            top,
            text="🌙",
            width=3,
            style="Icon.Toolbutton",
            command=self.toggle_theme_quick,
        )
        self.theme_btn.pack(side="right", padx=self.space((0, 6)))

        # Row 1: Audio / Video mode switcher
        mode_bar = ttk.Frame(outer)
        mode_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=self.space((0, 10)))
        mode_bar.columnconfigure((0, 1), weight=1, uniform="mode")
        self.mode_audio_btn = ttk.Button(
            mode_bar,
            text="Аудио",
            style="SegActive.TButton",
            command=lambda: self.set_media_mode("audio"),
        )
        self.mode_audio_btn.grid(row=0, column=0, sticky="ew", padx=self.space((0, 4)))
        self.mode_video_btn = ttk.Button(
            mode_bar,
            text="Видео",
            style="Seg.TButton",
            command=lambda: self.set_media_mode("video"),
        )
        self.mode_video_btn.grid(row=0, column=1, sticky="ew", padx=self.space((4, 0)))

        # Row 2: Destination folder card (flat grid — zero extra header frame)
        dest = ttk.Frame(outer, style="Card.TFrame", padding=self.space((14, 10)))
        dest.grid(row=2, column=0, columnspan=2, sticky="ew", pady=self.space((0, 10)))
        dest.columnconfigure(0, weight=1)
        ttk.Label(dest, text="Папка сохранения", style="CardSection.TLabel").grid(
            row=0, column=0, sticky="w", pady=self.space((0, 6))
        )
        ttk.Label(dest, textvariable=self.count_var, style="CardMuted.TLabel").grid(
            row=0, column=1, columnspan=2, sticky="e", pady=self.space((0, 6))
        )
        self.folder = ttk.Combobox(
            dest, textvariable=self.path, state="readonly", width=44
        )
        self.folder.grid(row=1, column=0, sticky="ew", padx=self.space((0, 8)))
        self.folder.bind(
            "<<ComboboxSelected>>", lambda _e: self.change(self.path.get())
        )
        self.choose_btn = ttk.Button(dest, text="Выбрать…", command=self.choose)
        self.choose_btn.grid(row=1, column=1, padx=self.space((0, 6)))
        self.reset_dir_btn = ttk.Button(
            dest,
            text="Сбросить",
            style="Card.Toolbutton",
            command=lambda: self.change(self.default.music),
        )
        self.reset_dir_btn.grid(row=1, column=2)

        # Row 3: Main card + optional extra tags card
        body = ttk.Frame(outer)
        body.grid(row=3, column=0, columnspan=2, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        card = ttk.Frame(body, style="Card.TFrame", padding=self.space((16, 12)))
        card.grid(row=0, column=0, sticky="nsew")
        card.columnconfigure(0, weight=1)

        # URL input (dedicated row so entry stretches right up to ✕ and Вставить)
        ttk.Label(
            card, text="Ссылка на YouTube или YouTube Music", style="CardField.TLabel"
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=self.space((0, 5)))
        url_row = ttk.Frame(card, style="CardInner.TFrame")
        url_row.grid(row=1, column=0, columnspan=3, sticky="ew")
        url_row.columnconfigure(0, weight=1)
        url_entry = ttk.Entry(url_row, textvariable=self.fields[0], width=40)
        url_entry.grid(row=0, column=0, sticky="ew")
        self.bind_entry_helpers(url_entry)
        url_entry.bind("<Return>", self._on_url_return)

        self.clear_btn = ttk.Button(
            url_row,
            text="✕",
            width=3,
            style="CardIcon.Toolbutton",
            command=self.clear_url,
        )
        self.clear_btn.grid(row=0, column=1, padx=self.space((6, 4)))
        self.paste_btn = ttk.Button(url_row, text="Вставить", command=self.paste)
        self.paste_btn.grid(row=0, column=2)

        # Preview strip
        preview_box = ttk.Frame(card, style="CardInner.TFrame")
        preview_box.grid(row=2, column=0, columnspan=3, sticky="ew", pady=self.space((10, 10)))
        preview_box.columnconfigure(1, weight=1)
        self.cover_lbl = ttk.Label(preview_box, style="CardMuted.TLabel")
        self.cover_lbl.grid(row=0, column=0, rowspan=3, sticky="nw", padx=self.space((0, 12)))
        self.meta_lbl = ttk.Label(
            preview_box,
            textvariable=self.meta_var,
            style="CardMuted.TLabel",
            wraplength=self.px(390),
        )
        self.meta_lbl.grid(row=0, column=1, sticky="w", pady=self.space((2, 2)))
        self.file_lbl = ttk.Label(
            preview_box,
            textvariable=self.file_var,
            style="CardMuted.TLabel",
            wraplength=self.px(390),
        )
        self.file_lbl.grid(row=1, column=1, sticky="w", pady=self.space((0, 2)))
        self.dup_lbl = ttk.Label(
            preview_box,
            textvariable=self.dup_var,
            style="CardWarn.TLabel",
            wraplength=self.px(390),
        )
        self.dup_lbl.grid(row=2, column=1, sticky="w")
        self.dup_lbl.grid_remove()

        # Mode-specific panels (independent controllers inside card)
        self.audio_panel = panels.AudioPanel(
            card,
            body,
            fields=self.fields,
            tags=self.tags,
            advanced=self.advanced,
            source_var=self.source,
            validation_var=self.validation_var,
            px=self.px,
            bind_entry_helpers=self.bind_entry_helpers,
            on_swap=self.swap_title_artist,
            on_toggle_advanced=self.show_advanced,
            on_reset_edits=self.reset_edits,
            on_refresh_preview=self.refresh_preview,
            on_submit=self.add,
        )
        self.video_panel = panels.VideoPanel(
            card,
            saved_quality=self.settings.get("video_quality", video.QUALITY_UP_TO_1080),
            saved_format=self.settings.get("video_format", video.FORMAT_MP4),
            px=self.px,
            on_prefs_changed=self._on_video_prefs_changed,
            on_selection_changed=self._on_video_selection_changed,
        )

        # Preserve compatibility references for audio controls
        self.entries = [url_entry] + self.audio_panel.entries
        self.main_labels = self.audio_panel.main_labels
        self.extra_entries = self.audio_panel.extra_entries
        self.extra_labels = self.audio_panel.extra_labels
        self.swap_btn = self.audio_panel.swap_btn
        self.toggle = self.audio_panel.toggle
        self.reset_tags_btn = self.audio_panel.reset_tags_btn
        self.refresh_btn = self.audio_panel.refresh_btn
        self.details = self.audio_panel.details
        self.validation_lbl = self.audio_panel.validation_lbl

        # Row 4: Progress bar + percentage directly in outer grid
        self.bar = ttk.Progressbar(
            outer, orient="horizontal", mode="indeterminate", maximum=100
        )
        self.bar.grid(row=4, column=0, sticky="ew", pady=self.space((14, 4)))
        self.pct_lbl = ttk.Label(
            outer, textvariable=self.pct_var, style="Muted.TLabel", width=5, anchor="e"
        )
        self.pct_lbl.grid(row=4, column=1, padx=self.space((8, 0)), pady=self.space((14, 4)))

        # Row 5: Status line
        self.info = ttk.Label(
            outer,
            textvariable=self.message,
            style="Status.TLabel",
            # The grid supplies the width. Status text must never set the window minimum.
            width=1,
            wraplength=self.px(540),
            justify="left",
        )
        self.info.grid(row=5, column=0, columnspan=2, sticky="ew", pady=self.space((2, 10)))

        # Row 6: Bottom action bar
        bottom = ttk.Frame(outer)
        bottom.grid(row=6, column=0, columnspan=2, sticky="ew")
        ttk.Button(bottom, text="Открыть папку", command=self.open_folder).pack(
            side="left"
        )
        self.reveal_btn = ttk.Button(
            bottom,
            text="Показать файл",
            style="Toolbutton",
            command=self.reveal_or_open_file,
        )
        self.reveal_btn.pack(side="left", padx=self.space((6, 0)))
        self.submit = ttk.Button(
            bottom,
            text="Добавить трек",
            style="Accent.TButton",
            command=self.primary_action,
        )
        self.submit.pack(side="right")
        self.cancel_btn = ttk.Button(bottom, text="Отмена", command=self.cancel_job)
        self.cancel_btn.pack(side="right", padx=self.space((0, 8)))

        root.bind("<Control-Return>", lambda _e: self.primary_action())
        root.bind("<Escape>", lambda _e: self.cancel_job())
        self.entries[0].focus_set()

    def _install_fast_vector_elements(self, theme_name):
        """Replace sv-ttk's tiny 9-slice tiled image elements with crisp vector clam
        elements on stretched/repeated controls to avoid hundreds of GDI BitBlts per
        resize frame while keeping native sv-ttk Switch, Checkbutton, Radiobutton,
        Notebook, and Treeview controls.
        """
        if theme_name in self._vector_ready:
            return
        st = self.style
        for elem, src_elem in [
            ("FastCard.border", "Labelframe.border"),
            ("FastEntry.field", "Entry.field"),
            ("FastCombo.field", "Combobox.field"),
            ("FastCombo.arrow", "Combobox.downarrow"),
            ("FastBtn.border", "Button.border"),
            ("FastPbar.trough", "Horizontal.Progressbar.trough"),
            ("FastPbar.pbar", "Horizontal.Progressbar.pbar"),
        ]:
            try:
                src_theme = "default" if elem.startswith("FastPbar.") else "clam"
                st.element_create(elem, "from", src_theme, src_elem)
            except tk.TclError:
                pass

        st.layout(
            "Card.TFrame",
            [
                (
                    "FastCard.border",
                    {
                        "sticky": "nswe",
                        "border": "1",
                        "children": [("Frame.padding", {"sticky": "nswe"})],
                    },
                )
            ],
        )
        st.layout(
            "TEntry",
            [
                (
                    "FastEntry.field",
                    {
                        "sticky": "nswe",
                        "border": "1",
                        "children": [
                            (
                                "Entry.padding",
                                {
                                    "sticky": "nswe",
                                    "children": [
                                        ("Entry.textarea", {"sticky": "nswe"})
                                    ],
                                },
                            )
                        ],
                    },
                )
            ],
        )
        st.layout(
            "TCombobox",
            [
                (
                    "FastCombo.field",
                    {
                        "sticky": "nswe",
                        "children": [
                            ("FastCombo.arrow", {"side": "right", "sticky": "ns"}),
                            (
                                "Combobox.padding",
                                {
                                    "sticky": "nswe",
                                    "children": [
                                        ("Combobox.textarea", {"sticky": "nswe"})
                                    ],
                                },
                            ),
                        ],
                    },
                )
            ],
        )
        btn_layout = [
            (
                "FastBtn.border",
                {
                    "sticky": "nswe",
                    "border": "1",
                    "children": [
                        (
                            "Button.padding",
                            {
                                "sticky": "nswe",
                                "children": [("Button.label", {"sticky": "nswe"})],
                            },
                        )
                    ],
                },
            )
        ]
        for btn_style in (
            "TButton",
            "Accent.TButton",
            "Seg.TButton",
            "SegActive.TButton",
            "Toolbutton",
            "Icon.Toolbutton",
            "Card.Toolbutton",
            "CardIcon.Toolbutton",
        ):
            st.layout(btn_style, btn_layout)

        st.layout(
            "Horizontal.TProgressbar",
            [
                (
                    "FastPbar.trough",
                    {
                        "sticky": "nswe",
                        "children": [
                            ("FastPbar.pbar", {"side": "left", "sticky": "ns"})
                        ],
                    },
                )
            ],
        )
        # Ensure TLabel renders its style's own -background (so labels inside cards
        # seamlessly match card_bg instead of the root window canvas color).
        st.layout(
            "TLabel",
            [
                ("background", {"sticky": "nswe"}),
                (
                    "Label.padding",
                    {
                        "sticky": "nswe",
                        "children": [("Label.label", {"sticky": "nswe"})],
                    },
                ),
            ],
        )
        self._vector_ready.add(theme_name)

    def apply_theme(self, preserve_user_width=False):
        resolved = (
            resolve_theme({"theme": self._theme_preview})
            if self._theme_preview is not None
            else resolve_theme(self.settings)
        )
        dark = resolved == "dark"
        sv_ttk.set_theme(resolved, self.root)
        theme_name = f"sun-valley-{resolved}"
        new_theme = theme_name not in self._vector_ready
        self._install_fast_vector_elements(theme_name)
        if new_theme:
            ui_scale.scale_indicators(self.root, self.style, resolved, self.dpi_scale,
                                      self._dpi_images)

        p = self.palette()
        st = self.style
        self.root.configure(bg=p["bg"])
        self.viewport.set_background(p["bg"])
        ui_scale.configure_fonts(self.root, self.dpi_scale)

        # Base canvas & cards
        st.configure(
            ".",
            background=p["bg"],
            foreground=p["ink"],
            troughcolor=p["bg"],
            focuscolor=p["accent"],
            selectbackground=p["accent_bg"],
            selectforeground=p["accent_fg"],
            insertwidth=1,
            insertcolor=p["ink"],
            fieldbackground=p["entry_bg"],
            font="SunValleyBodyFont",
            borderwidth=0,
            relief="flat",
        )
        st.map(".", foreground=[("disabled", p["btn_dis_fg"])])
        st.configure("TFrame", background=p["bg"])
        st.configure("TLabel", background=p["bg"], foreground=p["ink"])
        st.configure(
            "Card.TFrame",
            background=p["card_bg"],
            bordercolor=p["card_border"],
            lightcolor=p["card_border"],
            darkcolor=p["card_border"],
            relief="flat",
        )
        st.configure("CardInner.TFrame", background=p["card_bg"])

        # Vector Fluent Entry (with hover, focus, disabled, and red invalid states)
        st.configure(
            "TEntry",
            fieldbackground=p["entry_bg"],
            foreground=p["ink"],
            insertcolor=p["ink"],
            bordercolor=p["entry_border"],
            lightcolor=p["entry_bg"],
            darkcolor=p["entry_border"],
            padding=self.space((8, 6)),
        )
        st.map(
            "TEntry",
            fieldbackground=[("disabled", p["entry_dis"])],
            foreground=[("disabled", p["btn_dis_fg"])],
            bordercolor=[
                ("invalid", p["err"]),
                ("focus", p["accent"]),
                ("hover", p["entry_hover"]),
                ("disabled", p["card_border"]),
            ],
            lightcolor=[
                ("invalid", p["err"]),
                ("focus", p["accent"]),
                ("disabled", p["entry_dis"]),
            ],
            darkcolor=[
                ("invalid", p["err"]),
                ("focus", p["accent"]),
                ("hover", p["entry_hover"]),
            ],
        )

        # Vector Fluent Combobox
        st.configure(
            "TCombobox",
            fieldbackground=p["entry_bg"],
            background=p["btn_bg"],
            foreground=p["ink"],
            arrowcolor=p["ink"],
            bordercolor=p["entry_border"],
            lightcolor=p["entry_bg"],
            darkcolor=p["entry_border"],
            padding=self.space((8, 5)),
        )
        st.map(
            "TCombobox",
            fieldbackground=[
                ("readonly", "disabled", p["entry_dis"]),
                ("readonly", p["entry_bg"]),
            ],
            background=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["btn_pressed"]),
                ("active", p["btn_hover"]),
            ],
            foreground=[("disabled", p["btn_dis_fg"])],
            arrowcolor=[("disabled", p["btn_dis_fg"])],
            bordercolor=[
                ("focus", p["accent"]),
                ("hover", p["entry_hover"]),
            ],
        )

        # Vector Fluent Buttons (uniform 1px border on all 4 sides)
        st.configure(
            "TButton",
            background=p["btn_bg"],
            foreground=p["ink"],
            bordercolor=p["btn_border"],
            lightcolor=p["btn_border"],
            darkcolor=p["btn_border"],
            padding=self.space((12, 6)),
            anchor="center",
        )
        st.map(
            "TButton",
            background=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["btn_pressed"]),
                ("active", p["btn_hover"]),
            ],
            foreground=[("disabled", p["btn_dis_fg"])],
            bordercolor=[
                ("focus", p["accent"]),
                ("active", p["entry_hover"]),
                ("disabled", p["card_border"]),
            ],
            lightcolor=[
                ("focus", p["accent"]),
                ("active", p["entry_hover"]),
                ("disabled", p["card_border"]),
            ],
            darkcolor=[
                ("focus", p["accent"]),
                ("active", p["entry_hover"]),
                ("disabled", p["card_border"]),
            ],
        )

        st.configure(
            "Accent.TButton",
            background=p["accent_bg"],
            foreground=p["accent_fg"],
            bordercolor=p["accent_bg"],
            lightcolor=p["accent_bg"],
            darkcolor=p["accent_bg"],
            font="SunValleyBodyStrongFont",
            padding=self.space((16, 6)),
            anchor="center",
        )
        st.map(
            "Accent.TButton",
            background=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
            foreground=[("disabled", p["btn_dis_fg"])],
            bordercolor=[
                ("disabled", p["card_border"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
            lightcolor=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
        )

        st.configure(
            "Seg.TButton",
            background=p["card_bg"],
            foreground=p["muted"],
            bordercolor=p["card_border"],
            lightcolor=p["card_border"],
            darkcolor=p["card_border"],
            font="SunValleyBodyFont",
            padding=self.space((12, 6)),
            anchor="center",
        )
        st.map(
            "Seg.TButton",
            background=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["btn_pressed"]),
                ("active", p["btn_hover"]),
            ],
            foreground=[
                ("disabled", p["btn_dis_fg"]),
                ("active", p["ink"]),
            ],
            bordercolor=[
                ("focus", p["accent"]),
                ("active", p["entry_hover"]),
                ("disabled", p["card_border"]),
            ],
        )
        st.configure(
            "SegActive.TButton",
            background=p["accent_bg"],
            foreground=p["accent_fg"],
            bordercolor=p["accent_bg"],
            lightcolor=p["accent_bg"],
            darkcolor=p["accent_bg"],
            font="SunValleyBodyStrongFont",
            padding=self.space((12, 6)),
            anchor="center",
        )
        st.map(
            "SegActive.TButton",
            background=[
                ("disabled", p["btn_dis_bg"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
            foreground=[("disabled", p["btn_dis_fg"])],
            bordercolor=[
                ("disabled", p["card_border"]),
                ("pressed", p["accent_pressed"]),
                ("active", p["accent_hover"]),
            ],
        )

        for style_name, base_bg, pad in [
            ("Toolbutton", p["bg"], (10, 6)),
            ("Icon.Toolbutton", p["bg"], (6, 5)),
            ("Card.Toolbutton", p["card_bg"], (10, 5)),
            ("CardIcon.Toolbutton", p["card_bg"], (6, 5)),
        ]:
            st.configure(
                style_name,
                background=base_bg,
                foreground=p["ink"],
                bordercolor=base_bg,
                lightcolor=base_bg,
                darkcolor=base_bg,
                padding=self.space(pad),
                anchor="center",
            )
            st.map(
                style_name,
                background=[
                    ("disabled", base_bg),
                    ("pressed", p["tool_pressed"]),
                    ("active", p["tool_hover"]),
                ],
                foreground=[("disabled", p["btn_dis_fg"])],
                bordercolor=[
                    ("disabled", base_bg),
                    ("pressed", p["tool_pressed"]),
                    ("active", p["tool_hover"]),
                ],
                lightcolor=[
                    ("disabled", base_bg),
                    ("pressed", p["tool_pressed"]),
                    ("active", p["tool_hover"]),
                ],
                darkcolor=[
                    ("disabled", base_bg),
                    ("pressed", p["tool_pressed"]),
                    ("active", p["tool_hover"]),
                ],
            )

        # Switch inside card matches card_bg
        st.configure(
            "Switch.TCheckbutton", background=p["card_bg"], foreground=p["ink"]
        )
        st.map(
            "Switch.TCheckbutton",
            background=[("active", p["card_bg"]), ("disabled", p["card_bg"])],
            foreground=[("disabled", p["btn_dis_fg"])],
        )

        # Vector Progressbar (sleek 6px height)
        st.configure(
            "Horizontal.TProgressbar",
            troughcolor=p["trough"],
            background=p["accent_bg"],
            bordercolor=p["trough"],
            lightcolor=p["accent_bg"],
            darkcolor=p["accent_bg"],
            pbarrelief="flat",
            troughrelief="flat",
            borderwidth=0,
            padding=self.space(0),
            thickness=self.px(5),
        )
        st.configure("TProgressbar", thickness=self.px(5))
        st.configure("TCheckbutton", padding=self.px(4))
        st.configure("TRadiobutton", padding=self.px(4))
        st.configure("TNotebook.Tab", padding=self.space((8, 4)))
        line = int(self.root.tk.call("font", "metrics", "SunValleyBodyFont", "-linespace"))
        st.configure("Treeview", rowheight=max(self.px(27), line + self.px(8)))

        # Typography styles (window bg vs card bg)
        st.configure(
            "Title.TLabel",
            background=p["bg"],
            font="SunValleySubtitleFont",
            foreground=p["ink"],
        )
        st.configure(
            "Muted.TLabel",
            background=p["bg"],
            font="SunValleyCaptionFont",
            foreground=p["muted"],
        )
        st.configure(
            "Badge.TLabel",
            background=p["bg"],
            font="SunValleyCaptionFont",
            foreground=p["accent"],
        )
        st.configure(
            "BadgeOk.TLabel",
            background=p["bg"],
            font="SunValleyCaptionFont",
            foreground=p["ok"],
        )
        st.configure(
            "BadgeErr.TLabel",
            background=p["bg"],
            font="SunValleyCaptionFont",
            foreground=p["err"],
        )
        st.configure(
            "Status.TLabel",
            background=p["bg"],
            font="SunValleyBodyFont",
            foreground=p["muted"],
        )
        st.configure(
            "StatusOk.TLabel",
            background=p["bg"],
            font="SunValleyBodyFont",
            foreground=p["ok"],
        )
        st.configure(
            "StatusWarn.TLabel",
            background=p["bg"],
            font="SunValleyBodyFont",
            foreground=p["warn"],
        )
        st.configure(
            "StatusErr.TLabel",
            background=p["bg"],
            font="SunValleyBodyFont",
            foreground=p["err"],
        )
        # Card-interior labels
        st.configure(
            "CardSection.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["muted"],
        )
        st.configure(
            "CardField.TLabel",
            background=p["card_bg"],
            font="SunValleyBodyStrongFont",
            foreground=p["ink"],
        )
        st.configure(
            "CardFieldDirty.TLabel",
            background=p["card_bg"],
            font="SunValleyBodyStrongFont",
            foreground=p["accent"],
        )
        st.configure(
            "ExtraField.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["muted"],
        )
        st.configure(
            "ExtraDirty.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["accent"],
        )
        st.configure(
            "CardMuted.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["muted"],
        )
        st.configure(
            "CardWarn.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["warn"],
        )
        st.configure(
            "CardErr.TLabel",
            background=p["card_bg"],
            font="SunValleyCaptionFont",
            foreground=p["err"],
        )
        st.configure(
            "Field.TLabel",
            background=p["bg"],
            font="SunValleyBodyStrongFont",
            foreground=p["ink"],
        )

        self.theme_btn.configure(text="☀" if dark else "🌙")
        self.icon = make_logo_image(p["bg"], self.dpi_scale)
        self.icon_lbl.configure(image=self.icon)
        # Style Combobox popdown Listbox (since tk_setPalette is disabled)
        for opt, val in [
            ("*TCombobox*Listbox.font", "SunValleyBodyFont"),
            ("*TCombobox*Listbox.background", p["menu_bg"]),
            ("*TCombobox*Listbox.foreground", p["ink"]),
            ("*TCombobox*Listbox.selectBackground", p["accent_bg"]),
            ("*TCombobox*Listbox.selectForeground", p["accent_fg"]),
        ]:
            self.root.option_add(opt, val)
        try:
            popdown = self.root.tk.call(
                "ttk::combobox::PopdownWindow", str(self.folder)
            )
            self.root.tk.call(
                f"{popdown}.f.l",
                "configure",
                "-font", "SunValleyBodyFont",
                "-background",
                p["menu_bg"],
                "-foreground",
                p["ink"],
                "-selectbackground",
                p["accent_bg"],
                "-selectforeground",
                p["accent_fg"],
            )
        except tk.TclError:
            pass
        self.video_panel.style_popdowns(self.root, p)
        for menu in self.menus:
            try:
                menu.configure(
                    font="SunValleyBodyFont",
                    bg=p["menu_bg"],
                    fg=p["ink"],
                    activebackground=p["accent_bg"],
                    activeforeground=p["accent_fg"],
                )
            except tk.TclError:
                pass
        self.render_cover()
        self.set_status_style(self.status_kind)
        if not self.hidden:
            apply_titlebar(self.root, dark)
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.configure(bg=p["bg"])
            if self.dialog_viewport is not None:
                self.dialog_viewport.set_background(p["bg"])
                self.dialog_viewport.fit(self.dpi_scale, preserve=True)
            if not self.hidden:
                apply_titlebar(self.dialog, dark)
        self.fit_window(preserve_user_width=preserve_user_width)

    def fit_window(self, preserve_user_width=False):
        self.viewport.fit(self.dpi_scale, minimum_width=self.px(580),
                          preserve=preserve_user_width)

    def save_settings(self):
        if self.hidden:
            return
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            write_json(SETTINGS, self.settings)
        except OSError:
            pass

    def toggle_theme_quick(self):
        new_theme = "light" if self.is_dark() else "dark"
        self._theme_preview = None
        self.settings["theme"] = new_theme
        self.settings["dark"] = new_theme == "dark"
        self.save_settings()
        self.apply_theme(preserve_user_width=True)

    def render_cover(self):
        p = self.palette()
        self.cover_photo = make_cover_image(
            self.cover_bytes,
            self.px(COVER_SIZE),
            p["card_bg"],
            p["surface"],
            p["border"],
            p["muted"],
        )
        self.cover_lbl.configure(image=self.cover_photo)

    def set_status_style(self, kind):
        self.status_kind = kind
        style = {
            "error": "StatusErr.TLabel",
            "ok": "StatusOk.TLabel",
            "warn": "StatusWarn.TLabel",
        }.get(kind, "Status.TLabel")
        self.info.configure(style=style)

    def show_advanced(self):
        if self.media_mode == "audio" and self.advanced.get():
            self.details.grid()
        else:
            self.details.grid_remove()
        self.fit_window(preserve_user_width=False)

    def _on_url_return(self, _event=None):
        if self.media_mode == "audio":
            self.entries[1].focus_set()
        else:
            self.primary_action()

    def _on_video_prefs_changed(self, quality_code, format_code):
        self.settings["video_quality"] = quality_code
        self.settings["video_format"] = format_code
        self.save_settings()

    def _on_video_selection_changed(self):
        if self.media_mode == "video":
            self.update_preview_details()
            self.state()
            self.fit_window(preserve_user_width=True)

    def _apply_mode_ui(self, fit=True):
        is_video = self.media_mode == "video"
        self.mode_audio_btn.configure(
            style="Seg.TButton" if is_video else "SegActive.TButton"
        )
        self.mode_video_btn.configure(
            style="SegActive.TButton" if is_video else "Seg.TButton"
        )
        if is_video:
            self.audio_panel.hide()
            self.video_panel.show()
        else:
            self.video_panel.hide()
            self.audio_panel.show(show_details=bool(self.advanced.get()))
        if fit:
            self.fit_window(preserve_user_width=True)

    def set_media_mode(self, mode):
        if mode not in ("audio", "video") or mode == self.media_mode:
            return
        if self.busy and not self.previewing:
            return
        self.media_mode = mode
        self.settings["media_mode"] = mode
        self.save_settings()
        self._apply_mode_ui(fit=True)
        self.update_folder_info()
        self.update_preview_details()
        self.state()

    def update_dirty_indicators(self):
        for key, caption in (("TITLE", "Название трека"), ("ARTIST", "Исполнитель")):
            lbl = self.main_labels.get(key)
            if lbl is not None:
                edited = key in self.dirty and bool(self.video)
                lbl.configure(
                    text=caption + (" •" if edited else ""),
                    style="CardFieldDirty.TLabel" if edited else "CardField.TLabel",
                )
        for key, (lbl, caption) in self.extra_labels.items():
            edited = key in self.dirty
            lbl.configure(
                text=caption + (" •" if edited else ""),
                style="ExtraDirty.TLabel" if edited else "ExtraField.TLabel",
            )
        locked = self.busy and self.ready and not self.previewing
        self.reset_tags_btn.configure(
            state="normal" if (self.dirty and not locked) else "disabled"
        )

    def validate_extra_field(self, key):
        entry = self.extra_entries.get(key)
        if entry is None:
            return
        err = engine.validate_field(key, self.tags[key].get())
        if err:
            self.validation_errors[key] = err
            entry.state(["invalid"])
        else:
            self.validation_errors.pop(key, None)
            entry.state(["!invalid"])
        if self.validation_errors:
            first_err = next(iter(self.validation_errors.values()))
            self.validation_var.set("⚠ " + first_err)
            self.validation_lbl.grid()
        else:
            self.validation_var.set("")
            self.validation_lbl.grid_remove()

    def on_tag_changed(self, key):
        if not self.filling:
            self.dirty.add(key)
        if key in self.extra_entries:
            self.validate_extra_field(key)
        self.update_dirty_indicators()
        if key in ("TITLE", "ARTIST"):
            self.update_preview_details()

    def mark_edited(self, key):
        if not self.filling:
            self.dirty.add(key)

    def fill_tags(self, values):
        self.filling = True
        try:
            for key, var in self.tags.items():
                if key not in self.dirty:
                    var.set(values.get(key, ""))
        finally:
            self.filling = False
        for key in self.extra_entries:
            self.validate_extra_field(key)
        self.update_dirty_indicators()
        self.update_preview_details()

    def reset_edits(self):
        if self.busy and not self.previewing:
            return
        self.dirty.clear()
        if self.snapshot:
            self.fill_tags(engine.suggested_tags(self.snapshot[1]))
            self.message.set("Ручные правки сброшены к данным YouTube.")
            self.set_status_style("normal")
        else:
            self.update_dirty_indicators()

    def swap_title_artist(self):
        if self.busy and not self.previewing:
            return
        t, a = self.fields[1].get(), self.fields[2].get()
        if not (t or a):
            return
        self.fields[1].set(a)
        self.fields[2].set(t)

    def clear_url(self):
        if self.busy and not self.previewing:
            return
        self.fields[0].set("")
        self.entries[0].focus_set()

    def update_folder_info(self):
        if self.media_mode == "video":
            cur = str(self.video_dir)
            self.path.set(cur)
            values = [cur]
            for item in self.settings.get("video_recent", []):
                if item and item not in values and Path(item).is_dir():
                    values.append(item)
            self.folder.configure(values=values[:MAX_RECENT])
            occupied, count = video.video_folder_summary(self.video_dir)
            self._video_occupied = occupied
            self.count_var.set(video.format_video_count(count))
            return
        cur = str(self.library.music)
        self.path.set(cur)
        values = [cur]
        for item in self.settings.get("recent", []):
            if item and item not in values and Path(item).is_dir():
                values.append(item)
        self.folder.configure(values=values[:MAX_RECENT])
        stems, by_vid, count = self.library.folder_summary()
        self._folder_stems = stems
        self._folder_by_vid = by_vid
        self.count_var.set(format_track_count(count))

    def update_preview_details(self):
        if self.media_mode == "video":
            meta = self.snapshot[1] if self.snapshot else None
            if self.video:
                if meta:
                    parts = [
                        p
                        for p in (
                            (meta.get("title") or "").strip(),
                            (self.summary or {}).get("duration"),
                            (self.summary or {}).get("channel"),
                        )
                        if p
                    ]
                    self.meta_var.set("  ·  ".join(parts) if parts else f"ID {self.video}")
                elif self.previewing or self.pending:
                    self.meta_var.set("Загружаю сведения и обложку с YouTube…")
                elif self.preview_failed:
                    self.meta_var.set("Не удалось получить сведения с YouTube.")
                else:
                    self.meta_var.set(f"Видео YouTube · {self.video}")
            else:
                self.meta_var.set(
                    "Вставьте ссылку — сведения, обложка и доступные качества загрузятся автоматически."
                )

            res = self.video_panel.current_resolution()
            if meta and isinstance(res, video.VideoPlan):
                fname, used_suffix = video.resolve_video_filename(
                    meta.get("title"),
                    self.video,
                    "." + res.candidate.container,
                    res.tier_tag,
                    self._video_occupied,
                )
                self.file_var.set(f"Файл: {fname}")
                if used_suffix:
                    self.dup_var.set(
                        "Файл с таким именем уже есть — сохранится с суффиксом, без перезаписи."
                    )
                    self.dup_lbl.configure(style="CardMuted.TLabel")
                    self.dup_lbl.grid()
                else:
                    self.dup_var.set("")
                    self.dup_lbl.grid_remove()
            else:
                self.file_var.set("")
                self.dup_var.set("")
                self.dup_lbl.grid_remove()
            return

        ext = (self.summary or {}).get("ext", ".opus")
        title = self.fields[1].get().strip()
        artist = self.fields[2].get().strip()

        if self.video:
            if self.summary:
                parts = [
                    p
                    for p in (
                        self.summary.get("format_label"),
                        self.summary.get("duration"),
                        self.summary.get("channel"),
                    )
                    if p
                ]
                self.meta_var.set("  ·  ".join(parts) if parts else f"ID {self.video}")
            elif self.previewing or self.pending:
                self.meta_var.set("Загружаю метаданные и обложку с YouTube…")
            else:
                self.meta_var.set(f"Видео YouTube · {self.video}")
        else:
            self.meta_var.set(
                "Вставьте ссылку — обложка и параметры аудио загрузятся автоматически."
            )

        dup = (
            self.library.find_duplicate(self.video, by_vid=self._folder_by_vid)
            if self.video
            else None
        )
        fname, fname_warn = self.library.preview_filename(
            title, artist, ext, occupied=self._folder_stems
        )
        self.file_var.set(f"Файл: {fname}" if fname else "")

        if dup:
            self.dup_var.set(f"⚠ Уже есть в этой папке: {dup}")
            self.dup_lbl.configure(style="CardWarn.TLabel")
            self.dup_lbl.grid()
        elif fname_warn:
            self.dup_var.set(f"⚠ {fname_warn}")
            self.dup_lbl.configure(style="CardErr.TLabel")
            self.dup_lbl.grid()
        else:
            self.dup_var.set("")
            self.dup_lbl.grid_remove()

    def link_changed(self, *_):
        raw = self.fields[0].get().strip()
        try:
            vid = engine.youtube_id(raw) if raw else None
            self.entries[0].state(["!invalid"])
        except Problem:
            vid = None
            self.entries[0].state(["invalid"] if raw else ["!invalid"])
        if vid == self.video:
            return
        if self.lookup_timer is not None:
            self.root.after_cancel(self.lookup_timer)
            self.lookup_timer = None
        if self.previewing and self.cancel_event is not None:
            self.cancel_event.set()
        if self.video:
            self.dirty.clear()
            self.fill_tags({})
        self.video = vid
        self.source.set("ID YouTube · " + (vid or "—"))
        self.snapshot = None
        self.summary = None
        self.cover_bytes = None
        self.preview_failed = False
        self.video_panel.clear_video()
        self.render_cover()
        self.pending = bool(vid)
        self.update_preview_details()
        self.state()
        if vid:
            self.lookup_timer = self.root.after(450, self.begin_preview)

    def refresh_preview(self):
        if self.busy:
            return
        if not self.video:
            self.message.set("Вставьте ссылку на одно видео YouTube.")
            self.set_status_style("warn")
            return
        if self.lookup_timer is not None:
            self.root.after_cancel(self.lookup_timer)
        self.pending = True
        self.preview_failed = False
        self.snapshot = None
        self.summary = None
        self.video_panel.clear_video()
        self.begin_preview()

    def begin_preview(self):
        self.lookup_timer = None
        if self.busy or not self.ready or not self.pending:
            return
        vid = self.video
        self.pending = False
        self.previewing = True
        self.preview_failed = False
        self.message.set(
            "Получаю сведения о видео и доступные качества с YouTube…"
            if self.media_mode == "video"
            else "Получаю название, исполнителя, обложку и теги с YouTube…"
        )
        self.set_status_style("normal")
        self.update_preview_details()

        def lookup():
            cancel = self.cancel_event
            try:
                snap = engine.preview(vid, cancel=cancel)
                thumb = (
                    None
                    if (cancel is not None and cancel.is_set())
                    else engine.fetch_thumbnail(snap[1], cancel=cancel)
                )
                return vid, snap, thumb, None
            except engine.Cancelled:
                return vid, None, None, None
            except Exception as exc:
                return vid, None, None, describe(exc)

        self.job("preview", lookup)

    def finish_preview(self, result):
        self.previewing = False
        if len(result) == 3:
            vid, snapshot, error = result
            thumb = None
        else:
            vid, snapshot, thumb, error = result
        if vid != self.video:
            return (
                "Вставьте ссылку на видео." if not self.video else "Ссылка изменилась."
            )
        if error:
            self.preview_failed = True
            self.summary = None
            self.cover_bytes = None
            self.video_panel.clear_video()
            self.render_cover()
            self.update_preview_details()
            if self.media_mode == "video":
                return "Не удалось получить сведения. " + error
            return (
                "Автозаполнение недоступно. " + error + " Можно заполнить поля вручную."
            )
        if snapshot is None:
            self.preview_failed = False
            self.video_panel.clear_video()
            self.update_preview_details()
            return "Получение сведений отменено."
        self.preview_failed = False
        self.snapshot = snapshot
        meta = snapshot[1]
        self.summary = engine.preview_summary(meta)
        self.cover_bytes = thumb
        self.render_cover()
        self.fill_tags(engine.suggested_tags(meta))
        self.video_panel.set_catalog(video.analyze_formats(meta))
        self.update_preview_details()
        if self.media_mode == "video":
            res = self.video_panel.current_resolution()
            if isinstance(res, video.ResolutionConflict):
                return "Выберите подходящий вариант формата или качества перед скачиванием."
            return "Сведения получены. Проверьте параметры и нажмите «Скачать видео»."
        if (
            not any(meta.get(k) for k in ("artist", "artists", "creator"))
            and "ARTIST" not in self.dirty
        ):
            if not self.tags["ARTIST"].get():
                return "YouTube не указал исполнителя. Введите его вручную."
            return "YouTube не указал исполнителя. Подставлено название канала."
        return "Данные получены с YouTube. Перед добавлением их можно изменить."

    def populate_diag_tree(self):
        if self.diag_tree is None or not self.diag_tree.winfo_exists():
            return
        for item in self.diag_tree.get_children():
            self.diag_tree.delete(item)
        if self.report_rows:
            for name, ver, src, loc in self.report_rows:
                self.diag_tree.insert("", "end", text=name, values=(ver, src, loc))
        else:
            self.diag_tree.insert(
                "", "end", text="Статус", values=("—", self.diagnostics.get(), "")
            )

    def diagnostics_clipboard_text(self):
        lines = [
            f"YTFetch {VERSION}",
            f"Режим: {self.settings.get('mode', 'auto')}",
            f"Тема: {self.settings.get('theme', 'system')}",
            f"Масштаб интерфейса при запуске: {self.dpi_scale:.0%} "
            f"({self.dpi_scale * 96:.0f} DPI, Tk {self.root.tk.call('package', 'provide', 'Tk')})",
            "",
        ]
        if self.report_rows:
            for name, ver, src, loc in self.report_rows:
                lines.append(f"{name:<10} {ver:<18} {src:<16} {loc}")
        else:
            lines.append(self.diagnostics.get())
        if self.report_notes:
            lines.append("")
            lines.extend(self.report_notes)
        return "\n".join(lines)

    def copy_diagnostics(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.diagnostics_clipboard_text())
        if self.diag_note_var is not None:
            self.diag_note_var.set("Отчёт диагностики скопирован в буфер обмена.")

    def options(self):
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        win = self.dialog = tk.Toplevel(self.root)
        if self.hidden:
            win.withdraw()
        win.title("Настройки YTFetch")
        win.transient(self.root)
        win.resizable(True, True)
        win.configure(bg=self.palette()["bg"])
        try:
            win.iconbitmap(str(Path(__file__).with_name("app.ico")))
        except tk.TclError:
            pass

        view = self.dialog_viewport = ui_scale.Viewport(win, bg=self.palette()["bg"],
                                                         padding=self.space((16, 14, 16, 14)))
        view.pack(fill="both", expand=True)
        shell = view.content

        notebook = ttk.Notebook(shell)
        notebook.pack(fill="both", expand=True)

        # Tab 1: General
        tab_general = ttk.Frame(notebook, padding=self.space((14, 12)))
        notebook.add(tab_general, text="Основные")

        ttk.Label(tab_general, text="Тема оформления", style="Field.TLabel").pack(
            anchor="w", pady=self.space((0, 6))
        )
        theme_var = tk.StringVar(
            value=self.settings.get(
                "theme", "dark" if self.settings.get("dark") else "light"
            )
        )
        theme_row = ttk.Frame(tab_general)
        theme_row.pack(fill="x", pady=self.space((0, 12)))

        def preview_theme():
            self._theme_preview = theme_var.get()
            self.apply_theme(preserve_user_width=True)

        for code, text in THEMES.items():
            ttk.Radiobutton(
                theme_row,
                text=text,
                variable=theme_var,
                value=code,
                command=preview_theme,
            ).pack(side="left", padx=self.space((0, 14)))

        ttk.Separator(tab_general).pack(fill="x", pady=self.space((0, 10)))
        ttk.Label(tab_general, text="Поведение и обновления", style="Field.TLabel").pack(
            anchor="w", pady=self.space((0, 6))
        )
        flags = {}
        for key, text in [
            ("remember_dir", "Запоминать последнюю папку сохранения"),
            ("updates", "Ежедневно проверять версии и обновлять локальные компоненты"),
            ("auto_install", "Автоматически устанавливать новые версии YTFetch"),
        ]:
            flags[key] = tk.BooleanVar(value=bool(self.settings.get(key, DEFAULTS[key])))
            ttk.Checkbutton(tab_general, text=text, variable=flags[key]).pack(
                anchor="w", pady=self.space(3)
            )

        upd_row = ttk.Frame(tab_general)
        upd_row.pack(fill="x", pady=self.space((12, 0)))
        ttk.Button(
            upd_row, text="Проверить обновления", command=lambda: save("update")
        ).pack(side="left")
        if self.release:
            ttk.Button(
                upd_row,
                text="Установить YTFetch " + self.release["tag_name"],
                style="Accent.TButton",
                command=lambda: save("app"),
            ).pack(side="right")

        # Tab 2: Components & Diagnostics
        tab_comp = ttk.Frame(notebook, padding=self.space((14, 12)))
        notebook.add(tab_comp, text="Компоненты и диагностика")

        ttk.Label(tab_comp, text="Источники компонентов", style="Field.TLabel").pack(
            anchor="w", pady=self.space((0, 4))
        )
        mode = tk.StringVar(value=self.settings["mode"])
        mode_row = ttk.Frame(tab_comp)
        mode_row.pack(fill="x", pady=self.space((0, 4)))
        for code, text in MODES.items():
            ttk.Radiobutton(mode_row, text=text, variable=mode, value=code).pack(
                side="left", padx=self.space((0, 12))
            )
        ttk.Label(
            tab_comp,
            text="Авто · локальные → системные → установка рядом с EXE",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=self.space((0, 10)))

        self.diag_tree = ttk.Treeview(
            tab_comp,
            columns=("ver", "src", "path"),
            show="tree headings",
            height=6,
        )
        self.diag_tree.heading("#0", text="Компонент", anchor="w")
        self.diag_tree.heading("ver", text="Версия", anchor="w")
        self.diag_tree.heading("src", text="Источник", anchor="w")
        self.diag_tree.heading("path", text="Расположение", anchor="w")
        self.diag_tree.column("#0", width=self.px(95), stretch=False)
        self.diag_tree.column("ver", width=self.px(110), stretch=False)
        self.diag_tree.column("src", width=self.px(110), stretch=False)
        self.diag_tree.column("path", width=self.px(230), stretch=True)
        self.diag_tree.pack(fill="both", expand=True, pady=self.space((0, 8)))
        self.populate_diag_tree()

        ttk.Label(
            tab_comp, textvariable=self.update_notes, style="Muted.TLabel",
            wraplength=self.px(540), justify="left",
        ).pack(anchor="w")
        self.diag_note_var = tk.StringVar(
            value="Подробности: data/logs/diagnostics.json"
        )
        ttk.Label(
            tab_comp, textvariable=self.diag_note_var, style="Muted.TLabel"
        ).pack(anchor="w", pady=self.space((0, 8)))

        comp_btns = ttk.Frame(tab_comp)
        comp_btns.pack(fill="x")
        ttk.Button(
            comp_btns,
            text="Копировать диагностику",
            command=self.copy_diagnostics,
        ).pack(side="left")
        ttk.Button(
            comp_btns,
            text="Проверить и восстановить",
            command=lambda: save("repair"),
        ).pack(side="right")

        # Footer
        dialog_msg = tk.StringVar(value="")
        dialog_msg_lbl = ttk.Label(
            shell, textvariable=dialog_msg, style="BadgeErr.TLabel"
        )
        dialog_msg_lbl.pack(fill="x", pady=self.space((8, 0)))
        dialog_msg_lbl.pack_forget()

        foot = ttk.Frame(shell)
        foot.pack(fill="x", pady=self.space((10, 0)))
        ttk.Label(foot, text="YTFetch " + VERSION, style="Muted.TLabel").pack(
            side="left"
        )

        def close_without_saving():
            self._theme_preview = None
            self.apply_theme(preserve_user_width=True)
            win.destroy()

        def save(action):
            if self.busy:
                dialog_msg.set(
                    "Настройки можно сохранить после завершения текущей операции."
                )
                dialog_msg_lbl.pack(fill="x", pady=self.space((8, 0)), before=foot)
                return
            changed = mode.get() != self.settings["mode"]
            self._theme_preview = None
            self.settings.update(
                mode=mode.get(),
                theme=theme_var.get(),
                **{k: v.get() for k, v in flags.items()},
            )
            self.settings["dark"] = self.is_dark()
            self.save_settings()
            win.destroy()
            self.apply_theme(preserve_user_width=True)
            if action == "app" and self.release:
                self.install()
            elif changed or action in ("repair", "update"):
                self.prepare(action == "update", action == "repair")

        ttk.Button(
            foot, text="Сохранить", style="Accent.TButton", command=lambda: save("save")
        ).pack(side="right")
        ttk.Button(foot, text="Отмена", command=close_without_saving).pack(
            side="right", padx=self.space((0, 8))
        )
        win.protocol("WM_DELETE_WINDOW", close_without_saving)
        win.bind("<Escape>", lambda _e: close_without_saving())

        view.fit(self.dpi_scale)
        if not self.hidden:
            win.deiconify()
            win.update()
            ui_scale.clamp_position(win, ui_scale.work_area(win))
            apply_titlebar(win, self.is_dark())
            win.grab_set()

    def record_recent_dir(self, folder):
        folder_str = str(Path(folder).resolve())
        recent_key = "video_recent" if self.media_mode == "video" else "recent"
        dir_key = "video_dir" if self.media_mode == "video" else "last_dir"
        recent = [
            d
            for d in self.settings.get(recent_key, [])
            if d and d != folder_str and Path(d).is_dir()
        ]
        recent.insert(0, folder_str)
        self.settings[recent_key] = recent[:MAX_RECENT]
        if self.settings.get("remember_dir", True):
            self.settings[dir_key] = folder_str
        self.save_settings()

    def change(self, path):
        if path and not self.busy:
            p = Path(path)
            if not p.is_dir():
                self.message.set("Выбранная папка недоступна.")
                self.set_status_style("warn")
                return
            if self.media_mode == "video":
                self.video_dir = p.resolve()
                self.record_recent_dir(self.video_dir)
            else:
                self.library = engine.Library(p)
                self.record_recent_dir(self.library.music)
            self.update_folder_info()
            self.update_preview_details()

    def choose(self):
        if not self.busy:
            picked = filedialog.askdirectory(
                parent=self.root, initialdir=self.path.get(), mustexist=True
            )
            if picked:
                self.change(picked)

    def open_folder(self):
        try:
            os.startfile(self.path.get())
        except OSError:
            self.message.set("Папка недоступна.")
            self.set_status_style("error")

    def reveal_last_file(self):
        if not self.last_saved or not self.last_saved.is_file():
            self.open_folder()
            return
        try:
            sp.Popen(f'explorer /select,"{self.last_saved}"')
        except OSError:
            self.open_folder()

    def open_last_video(self):
        if not self.last_saved_video or not self.last_saved_video.is_file():
            self.open_folder()
            return
        try:
            os.startfile(str(self.last_saved_video))
        except OSError:
            self.open_folder()

    def reveal_or_open_file(self):
        if self.media_mode == "video":
            self.open_last_video()
        else:
            self.reveal_last_file()

    def paste(self):
        try:
            self.fields[0].set(self.root.clipboard_get().strip())
        except tk.TclError:
            self.message.set("В буфере обмена нет текста.")
            self.set_status_style("warn")
            return
        if self.media_mode == "audio":
            self.entries[1].focus_set()

    def cancel_job(self):
        if self.busy and self.cancellable and self.cancel_event is not None:
            self.cancel_event.set()
            self.message.set("Отмена операции…")
            self.set_status_style("warn")
            self.cancel_btn.configure(state="disabled")

    def close(self):
        if self.busy:
            self.message.set(
                "Дождитесь окончания или нажмите «Отмена»."
                if self.cancellable
                else "Дождитесь окончания текущей операции."
            )
            self.set_status_style("warn")
        else:
            if self.lookup_timer is not None:
                self.root.after_cancel(self.lookup_timer)
                self.lookup_timer = None
            self.root.destroy()

    def video_button_state(self):
        if not self.ready:
            return ("Повторить проверку", not self.busy)
        if self.busy and self.previewing:
            return ("Получение сведений…", False)
        if self.busy:
            return ("Скачать видео", False)
        if not self.video:
            return ("Получить сведения", False)
        if self.snapshot is None:
            return ("Повторить запрос" if self.preview_failed else "Получить сведения", True)
        if self.video_panel.catalog is not None and not self.video_panel.catalog.tiers:
            return ("Повторить запрос", True)
        res = self.video_panel.current_resolution()
        return ("Скачать видео", isinstance(res, video.VideoPlan))

    def state(self):
        locked = self.busy and self.ready and not self.previewing
        mode_locked = self.busy and not self.previewing
        self.mode_audio_btn.configure(state="disabled" if mode_locked else "normal")
        self.mode_video_btn.configure(state="disabled" if mode_locked else "normal")
        self.refresh_btn.configure(
            state="normal" if self.ready and not self.busy else "disabled"
        )
        self.reset_tags_btn.configure(
            state="normal" if (self.dirty and not locked) else "disabled"
        )
        if self.media_mode == "video":
            btn_text, btn_enabled = self.video_button_state()
            self.submit.configure(
                text=btn_text,
                state="normal" if btn_enabled else "disabled",
            )
            self.reveal_btn.configure(
                text="Открыть файл",
                state="normal"
                if (self.last_saved_video and self.last_saved_video.is_file())
                else "disabled",
            )
        else:
            self.submit.configure(
                text="Добавить трек" if self.ready or self.busy else "Повторить проверку",
                state="disabled" if self.busy else "normal",
            )
            self.reveal_btn.configure(
                text="Показать файл",
                state="normal"
                if (self.last_saved and self.last_saved.is_file())
                else "disabled",
            )
        self.cancel_btn.configure(
            state="normal"
            if (
                self.busy
                and self.cancellable
                and self.cancel_event is not None
                and not self.cancel_event.is_set()
            )
            else "disabled"
        )
        self.folder.configure(state="disabled" if self.busy else "readonly")
        self.choose_btn.configure(state="disabled" if self.busy else "normal")
        self.reset_dir_btn.configure(state="disabled" if self.busy else "normal")
        if self.busy:
            if not self.determinate:
                self.bar.configure(mode="indeterminate")
                self.bar.start(14)
        else:
            self.bar.stop()
            self.bar.configure(mode="determinate", value=0)
            self.pct_var.set("")
        for w in self.entries + [
            self.paste_btn,
            self.clear_btn,
            self.swap_btn,
            self.toggle,
        ]:
            w.configure(state="disabled" if locked else "normal")
        self.video_panel.set_locked(locked)

    def status(self, text):
        self.q.put(("status", text))

    def progress(self, pct):
        self.q.put(("progress", max(0, min(100, int(pct)))))

    def job(self, kind, fn):
        self.busy = True
        self.cancellable = kind in ("added", "video_done", "preview")
        self.determinate = kind in ("added", "video_done")
        self.cancel_event = threading.Event() if self.cancellable else None
        if self.determinate:
            self.bar.stop()
            self.bar.configure(mode="determinate", value=0)
            self.pct_var.set("0%")
        self.banner.set(
            {
                "setup": "Подготовка",
                "preview": "Получаю сведения…",
                "added": "Загрузка…",
                "video_done": "Загрузка видео…",
                "restart": "Обновление…",
            }.get(kind, "В работе")
        )
        self.banner_lbl.configure(style="Badge.TLabel")
        self.state()

        def worker():
            try:
                self.q.put((kind, fn()))
            except video.MetadataChanged as e:
                self.q.put(("video_refresh", (e.snapshot[1].get("id"), e.snapshot, str(e))))
            except engine.Cancelled as e:
                self.q.put(("cancelled", str(e)))
            except Exception as e:
                self.q.put(("error", describe(e)))

        threading.Thread(target=worker, daemon=True).start()

    def prepare(self, manual=False, repair=False):
        self.ready = False
        cfg_mode = self.settings["mode"]
        cfg_updates = bool(self.settings["updates"])
        cfg_last = float(self.settings.get("last") or 0)
        cfg_auto = bool(self.settings["auto_install"])

        def setup():
            check = manual or (
                not repair and cfg_updates and time.time() - cfg_last > 86400
            )
            candidate = Runtime(cfg_mode)
            found_release = None
            checked_at = None
            with engine.lock(DATA):
                engine.runtime = candidate.resolve(self.status, check)
                if check and not candidate.rate_limited:
                    old_note_count = len(candidate.notes)
                    self.status("Проверяю версию YTFetch…")
                    try:
                        found_release = updater.available()
                        checked_at = time.time()
                    except RateLimited as e:
                        candidate.notes.append(str(e))
                    except Exception as e:
                        candidate.notes.append(f"Проверка YTFetch недоступна ({update_error(e)})")
                    if (
                        found_release
                        and cfg_auto
                        and getattr(sys, "frozen", False)
                    ):
                        try:
                            updater.stage(found_release, self.status)
                            return None
                        except Exception as e:
                            candidate.notes.append(f"Обновление YTFetch отложено ({update_error(e)})")
                    if len(candidate.notes) != old_note_count:
                        candidate.save_diagnostics()
            return candidate, found_release, checked_at

        self.job("setup", setup)

    def install(self):
        rel = self.release

        def run_install():
            with engine.lock(DATA):
                updater.stage(rel, self.status)

        self.job("restart", run_install)

    def primary_action(self):
        if self.media_mode == "video":
            if self.busy:
                return
            if not self.ready:
                self.prepare()
                return
            if not self.video:
                self.message.set("Вставьте ссылку на одно видео YouTube.")
                self.set_status_style("warn")
                return
            if self.snapshot is None or (
                self.video_panel.catalog is not None
                and not self.video_panel.catalog.tiers
            ):
                self.refresh_preview()
                return
            self.download_video_job()
        else:
            self.add()

    def download_video_job(self):
        if self.busy or not self.ready or not self.video or self.snapshot is None:
            return
        plan = self.video_panel.current_resolution()
        if not isinstance(plan, video.VideoPlan):
            self.message.set("Выберите подходящий вариант формата или качества перед скачиванием.")
            self.set_status_style("warn")
            return
        vid = self.video
        target_dir = self.video_dir
        snapshot = self.snapshot
        eff_q, eff_f = self.video_panel.effective_prefs()
        self.set_status_style("normal")

        def run_video():
            return video.download_video(
                vid,
                plan,
                target_dir,
                self.status,
                snapshot=snapshot,
                quality_pref=eff_q,
                format_pref=eff_f,
                progress=self.progress,
                cancel=self.cancel_event,
            )

        self.job("video_done", run_video)

    def add(self):
        if self.busy:
            return
        if not self.ready:
            self.prepare()
            return
        values = [v.get() for v in self.fields]
        if not all(v.strip() for v in values):
            self.message.set("Нужны ссылка, название и исполнитель.")
            self.set_status_style("warn")
            return
        if self.advanced.get() and self.validation_errors:
            self.message.set(next(iter(self.validation_errors.values())))
            self.set_status_style("error")
            return
        edits = (
            {k: self.tags[k].get() for k in engine.EXTRA_FIELDS if k in self.dirty}
            if self.advanced.get()
            else None
        )
        snapshot = self.snapshot
        self.set_status_style("normal")

        def run_add():
            return self.library.add(
                *values,
                status=self.status,
                edits=edits,
                snapshot=snapshot,
                progress=self.progress,
                cancel=self.cancel_event,
            )

        self.job("added", run_add)

    def poll(self):
        while not self.q.empty():
            kind, value = self.q.get()
            if kind == "status":
                self.message.set(value)
                continue
            if kind == "progress":
                if self.busy and self.determinate:
                    self.bar.configure(mode="determinate", value=value)
                    self.pct_var.set(f"{value}%")
                continue
            if kind == "restart" or (kind == "setup" and value is None):
                self.root.destroy()
                return
            self.busy = False
            self.cancellable = False
            self.determinate = False
            self.cancel_event = None
            status_kind = "normal"
            if kind == "setup":
                candidate, found_release, checked_at = (
                    value if isinstance(value, tuple) else (value, self.release, None)
                )
                self.ready = True
                if checked_at is not None:
                    self.release = found_release
                    self.settings["last"] = checked_at
                    self.save_settings()
                self.report_rows = parse_report_rows(candidate.report)
                self.report_notes = list(candidate.notes)
                self.update_notes.set("\n".join(self.report_notes))
                lines = [
                    f"{n}    {v}    ·    {s}" for n, v, s, _ in self.report_rows
                ]
                self.diagnostics.set(
                    "\n".join(lines + ["Подробности в data/logs/diagnostics.json"])
                )
                self.populate_diag_tree()
                text = "Все компоненты готовы. Звук сохраняется без перекодирования."
                if candidate.notes:
                    text = "Компоненты готовы. Подробности обновлений — в настройках."
                if self.release:
                    text = (
                        "Доступен YTFetch "
                        + self.release["tag_name"]
                        + " · откройте настройки для установки."
                    )
                    status_kind = "warn"
            elif kind == "preview":
                text = self.finish_preview(value)
            elif kind == "added":
                row, count, ok = value
                self.last_saved = self.library.music / row["file"]
                self.fields[0].set("")
                self.update_folder_info()
                text = (
                    f"Добавлено · {row['file']}\n"
                    f"{row['codec'].upper()}  ·  {row['cover']}  ·  "
                    f"В папке {format_track_count(count)}"
                )
                if not ok:
                    text += "\nЗакройте tracks.csv для обновления таблицы."
                status_kind = "ok"
                self.entries[0].focus_set()
            elif kind == "video_done":
                self.last_saved_video = Path(value["path"])
                self.update_folder_info()
                self.update_preview_details()
                has_audio_step = bool(value.get("has_audio")) and not bool(
                    value.get("is_muxed")
                )
                stage_line = video.format_stage_line("done", has_audio_step=has_audio_step)
                size_txt = video.format_size(value.get("size"))
                details = [
                    value["container"].upper(),
                    f"{value['width']} × {value['height']}",
                ]
                if value.get("fps"):
                    details.append(f"{value['fps']} кадр/с")
                if value.get("is_hdr"):
                    details.append("HDR")
                if not value.get("has_audio"):
                    details.append("Без звука")
                if size_txt:
                    details.append(size_txt)
                text = f"{stage_line}\nСохранено · {value['file']}  ({' · '.join(details)})"
                status_kind = "ok"
            elif kind == "video_refresh":
                vid, fresh_snap, msg = value
                if vid == self.video and fresh_snap is not None:
                    self.snapshot = fresh_snap
                    self.summary = engine.preview_summary(fresh_snap[1])
                    self.video_panel.set_catalog(video.analyze_formats(fresh_snap[1]))
                    self.update_preview_details()
                text = msg
                status_kind = "warn"
            elif kind == "cancelled":
                text = value
                status_kind = "warn"
            else:
                text = value
                status_kind = "error"
                if not self.ready:
                    self.diagnostics.set("Проверка не завершена.\n" + text)
                    self.populate_diag_tree()
            self.message.set(text)
            self.set_status_style(status_kind)
            self.banner.set("Готово" if self.ready else "Нужна проверка")
            self.banner_lbl.configure(
                style="BadgeOk.TLabel" if self.ready else "BadgeErr.TLabel"
            )
            self.state()
            if self.pending and self.lookup_timer is None:
                self.begin_preview()
        self.root.after(80, self.poll)


def load_settings():
    raw = read_json(SETTINGS, {})
    if not isinstance(raw, dict):
        raw = {}
    settings = {**DEFAULTS, **raw}
    if "theme" not in raw and "dark" in raw:
        settings["theme"] = "dark" if raw["dark"] else "light"
    if settings.get("mode") not in MODES:
        settings["mode"] = DEFAULTS["mode"]
    if settings.get("theme") not in THEMES:
        settings["theme"] = DEFAULTS["theme"]
    if not isinstance(settings.get("last_dir"), str) or "\x00" in settings["last_dir"]:
        settings["last_dir"] = ""
    if not isinstance(settings.get("recent"), list):
        settings["recent"] = []
    else:
        settings["recent"] = [
            x for x in settings["recent"] if isinstance(x, str) and x and "\x00" not in x
        ]
    if settings.get("media_mode") not in ("audio", "video"):
        settings["media_mode"] = DEFAULTS["media_mode"]
    if not isinstance(settings.get("video_dir"), str) or "\x00" in settings["video_dir"]:
        settings["video_dir"] = ""
    if not isinstance(settings.get("video_recent"), list):
        settings["video_recent"] = []
    else:
        settings["video_recent"] = [
            x
            for x in settings["video_recent"]
            if isinstance(x, str) and x and "\x00" not in x
        ]
    vq = settings.get("video_quality")
    if not (
        isinstance(vq, str)
        and (
            vq in (video.QUALITY_UP_TO_1080, video.QUALITY_MAX)
            or re.fullmatch(r"tier:[1-9][0-9]{1,4}", vq)
        )
    ):
        settings["video_quality"] = DEFAULTS["video_quality"]
    if settings.get("video_format") not in (video.FORMAT_MP4, video.FORMAT_MKV):
        settings["video_format"] = DEFAULTS["video_format"]
    return settings


def main():
    if getattr(sys, "frozen", False):
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    ui_scale.enable_system_dpi()
    if sys.argv[1:] == ["--apply-update"]:
        return updater.apply()
    if sys.argv[1:] == ["--smoke-test"]:
        for theme in ("dark", "light"):
            Window(
                engine.Library(ROOT),
                {**DEFAULTS, "theme": theme, "dark": theme == "dark"},
                True,
            )
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("-d", "--directory", type=Path, default=None)
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--rolled-back", action="store_true")
    parser.add_argument("track", nargs="*")
    args = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    updater.cleanup_stale()
    settings = load_settings()
    if args.mode:
        settings["mode"] = args.mode
    if args.rolled_back:
        settings["auto_install"] = False
        write_json(SETTINGS, settings)
        ctypes.windll.user32.MessageBoxW(
            None,
            "Обновление не запустилось. Возвращена предыдущая версия.",
            "YTFetch",
            48,
        )
    if args.directory is not None:
        target_dir = args.directory
    elif (
        not args.track
        and not args.diagnose
        and settings.get("remember_dir", True)
        and settings.get("last_dir")
        and Path(settings["last_dir"]).is_dir()
    ):
        target_dir = Path(settings["last_dir"])
    else:
        target_dir = ROOT
    lib = engine.Library(target_dir)
    if not args.track and not args.diagnose:
        Window(
            lib,
            settings,
            default_dir=args.directory or ROOT,
            video_dir=args.directory,
        )
        return 0
    try:
        with engine.lock(DATA):
            engine.runtime = Runtime(settings["mode"]).resolve()
        if args.track:
            snapshot = None
            if len(args.track) == 1:
                snapshot = engine.preview(engine.youtube_id(args.track[0]))
                tags = engine.suggested_tags(snapshot[1])
                args.track.extend([tags["TITLE"], tags["ARTIST"]])
            if len(args.track) != 3 or not all(args.track):
                raise Problem("Укажите URL либо URL, название и исполнителя.")
            print(lib.add(*args.track, snapshot=snapshot)[0]["file"])
        return 0
    except Exception as e:
        (DATA / "last-error.txt").write_text(describe(e), encoding="utf-8")
        print(describe(e))
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        if sys.stderr is not None:
            raise
        if "--smoke-test" not in sys.argv and "--diagnose" not in sys.argv:
            ctypes.windll.user32.MessageBoxW(
                None,
                "Ошибка запуска. Выберите папку с правом записи.\n" + describe(exc),
                "YTFetch",
                16,
            )
        sys.exit(1)
