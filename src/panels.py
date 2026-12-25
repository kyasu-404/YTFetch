"""Независимые панели настроек для режимов «Аудио» и «Видео» в едином окне YTFetch."""

import tkinter as tk
from tkinter import ttk

import engine
import video



def space(px, value):
    return tuple(px(v) for v in value) if isinstance(value, tuple) else px(value)

class AudioPanel:
    """Панель параметров аудиодорожки и боковая панель дополнительных тегов."""

    def __init__(
        self,
        parent_card,
        body,
        *,
        fields,
        tags,
        advanced,
        source_var,
        validation_var,
        px,
        bind_entry_helpers,
        on_swap,
        on_toggle_advanced,
        on_reset_edits,
        on_refresh_preview,
        on_submit,
    ):
        self.frame = ttk.Frame(parent_card, style="CardInner.TFrame")
        self.frame.columnconfigure(0, weight=1)
        self.entries = []
        self.main_labels = {}
        self.extra_entries = {}
        self.extra_labels = {}

        # Title + Swap
        self.main_labels["TITLE"] = ttk.Label(
            self.frame, text="Название трека", style="CardField.TLabel"
        )
        self.main_labels["TITLE"].grid(row=0, column=0, sticky="w", pady=space(px, (0, 4)))
        self.swap_btn = ttk.Button(
            self.frame,
            text="↕ Поменять местами",
            style="Card.Toolbutton",
            command=on_swap,
        )
        self.swap_btn.grid(row=0, column=1, columnspan=2, sticky="e", pady=space(px, (0, 4)))

        self.title_entry = ttk.Entry(self.frame, textvariable=fields[1])
        self.title_entry.grid(row=1, column=0, columnspan=3, sticky="ew", pady=space(px, (0, 8)))
        bind_entry_helpers(self.title_entry)
        self.title_entry.bind("<Return>", lambda _e: self.artist_entry.focus_set())
        self.entries.append(self.title_entry)

        # Artist
        self.main_labels["ARTIST"] = ttk.Label(
            self.frame, text="Исполнитель", style="CardField.TLabel"
        )
        self.main_labels["ARTIST"].grid(
            row=2, column=0, columnspan=3, sticky="w", pady=space(px, (0, 4))
        )
        self.artist_entry = ttk.Entry(self.frame, textvariable=fields[2])
        self.artist_entry.grid(row=3, column=0, columnspan=3, sticky="ew", pady=space(px, (0, 12)))
        bind_entry_helpers(self.artist_entry)
        self.artist_entry.bind("<Return>", lambda _e: on_submit())
        self.entries.append(self.artist_entry)

        # Card footer
        self.toggle = ttk.Checkbutton(
            self.frame,
            text="Дополнительные теги",
            variable=advanced,
            command=on_toggle_advanced,
            style="Switch.TCheckbutton",
        )
        self.toggle.grid(row=4, column=0, sticky="w")
        tag_actions = ttk.Frame(self.frame, style="CardInner.TFrame")
        tag_actions.grid(row=4, column=1, columnspan=2, sticky="e")
        self.reset_tags_btn = ttk.Button(
            tag_actions,
            text="Сбросить правки",
            style="Card.Toolbutton",
            command=on_reset_edits,
        )
        self.reset_tags_btn.pack(side="left", padx=space(px, (0, 6)))
        self.refresh_btn = ttk.Button(
            tag_actions, text="Обновить теги", command=on_refresh_preview
        )
        self.refresh_btn.pack(side="left")

        # Extra tags expandable panel
        self.details = ttk.Frame(body, style="Card.TFrame", padding=space(px, (14, 12)))
        self.details.columnconfigure((0, 1), weight=1, uniform="tags")
        for n, (key, caption) in enumerate(engine.EXTRA_FIELDS.items()):
            row, col = divmod(n, 2)
            lbl = ttk.Label(self.details, text=caption, style="ExtraField.TLabel")
            lbl.grid(row=2 * row, column=col, sticky="w", padx=space(px, 4), pady=space(px, (2, 2)))
            entry = ttk.Entry(self.details, textvariable=tags[key], width=20)
            entry.grid(row=2 * row + 1, column=col, sticky="ew", padx=space(px, 4), pady=space(px, (0, 6)))
            bind_entry_helpers(entry)
            entry.bind("<Return>", lambda _e: on_submit())
            self.entries.append(entry)
            self.extra_entries[key] = entry
            self.extra_labels[key] = (lbl, caption)

        self.validation_lbl = ttk.Label(
            self.details,
            textvariable=validation_var,
            style="CardErr.TLabel",
            wraplength=px(320),
        )
        self.validation_lbl.grid(
            row=10, column=0, columnspan=2, sticky="w", padx=space(px, 4), pady=space(px, (2, 2))
        )
        self.validation_lbl.grid_remove()

        ttk.Label(self.details, textvariable=source_var, style="CardMuted.TLabel").grid(
            row=11, column=0, columnspan=2, sticky="w", padx=space(px, 4), pady=space(px, (2, 0))
        )
        self.details.grid(row=0, column=1, sticky="nsew", padx=space(px, (10, 0)))
        if not advanced.get():
            self.details.grid_remove()

    def show(self, *, show_details=False):
        self.frame.grid(row=3, column=0, columnspan=3, sticky="ew")
        if show_details:
            self.details.grid()
        else:
            self.details.grid_remove()

    def hide(self):
        self.frame.grid_remove()
        self.details.grid_remove()


class VideoPanel:
    """Панель настроек видео: Качество, Формат, явное разрешение конфликтов и итоговая строка.

    Раздельно хранит сохранённые предпочтения (saved_quality / saved_format) и временный выбор
    для текущего ролика (override_quality / override_format), сбрасываемый при смене ссылки.
    """

    def __init__(
        self,
        parent_card,
        *,
        saved_quality,
        saved_format,
        px,
        on_prefs_changed,
        on_selection_changed,
    ):
        self.frame = ttk.Frame(parent_card, style="CardInner.TFrame")
        self.frame.columnconfigure((0, 1), weight=1, uniform="vidopts")

        self._px = px
        self._on_prefs_changed = on_prefs_changed
        self._on_selection_changed = on_selection_changed

        self.saved_quality = saved_quality or video.QUALITY_UP_TO_1080
        self.saved_format = (
            saved_format
            if saved_format in (video.FORMAT_MP4, video.FORMAT_MKV)
            else video.FORMAT_MP4
        )
        self.override_quality = None
        self.override_format = None
        self.catalog = None
        self.resolution = None
        self._quality_items = []
        self._format_items = [
            (video.FORMAT_MP4, video.FORMAT_LABELS[video.FORMAT_MP4]),
            (video.FORMAT_MKV, video.FORMAT_LABELS[video.FORMAT_MKV]),
        ]
        self._syncing = False
        self._locked = False

        # Row 0-1: Quality & Format selectors
        ttk.Label(self.frame, text="Качество", style="CardField.TLabel").grid(
            row=0, column=0, sticky="w", padx=space(px, (0, 8)), pady=space(px, (0, 4))
        )
        ttk.Label(self.frame, text="Формат", style="CardField.TLabel").grid(
            row=0, column=1, sticky="w", padx=space(px, (8, 0)), pady=space(px, (0, 4))
        )

        self.quality_var = tk.StringVar()
        self.quality_combo = ttk.Combobox(
            self.frame, textvariable=self.quality_var, state="readonly"
        )
        self.quality_combo.grid(row=1, column=0, sticky="ew", padx=space(px, (0, 8)), pady=space(px, (0, 8)))
        self.quality_combo.bind("<<ComboboxSelected>>", self._on_quality_selected)

        self.format_var = tk.StringVar()
        self.format_combo = ttk.Combobox(
            self.frame, textvariable=self.format_var, state="readonly"
        )
        self.format_combo.grid(row=1, column=1, sticky="ew", padx=space(px, (8, 0)), pady=space(px, (0, 8)))
        self.format_combo.configure(values=[lbl for _, lbl in self._format_items])
        self.format_combo.bind("<<ComboboxSelected>>", self._on_format_selected)

        # Row 2: Quality notice (e.g. max 720p when До 1080p is chosen)
        self.notice_var = tk.StringVar(value="")
        self.notice_lbl = ttk.Label(
            self.frame,
            textvariable=self.notice_var,
            style="CardMuted.TLabel",
            wraplength=px(480),
        )
        self.notice_lbl.grid(
            row=2, column=0, columnspan=2, sticky="w", pady=space(px, (0, 6))
        )
        self.notice_lbl.grid_remove()

        # Row 3: Conflict resolution banner (shown only on conflict)
        self.conflict_frame = ttk.Frame(self.frame, style="CardInner.TFrame")
        self.conflict_frame.columnconfigure(0, weight=1)
        self.conflict_var = tk.StringVar(value="")
        self.conflict_lbl = ttk.Label(
            self.conflict_frame,
            textvariable=self.conflict_var,
            style="CardWarn.TLabel",
            wraplength=px(480),
        )
        self.conflict_lbl.grid(row=0, column=0, sticky="w", pady=space(px, (0, 6)))
        self.conflict_btn_row = ttk.Frame(self.conflict_frame, style="CardInner.TFrame")
        self.conflict_btn_row.grid(row=1, column=0, sticky="w")
        self.conflict_buttons = []
        self.conflict_frame.grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=space(px, (0, 8))
        )
        self.conflict_frame.grid_remove()

        # Row 4: Single summary line below settings
        self.summary_var = tk.StringVar(
            value="Вставьте ссылку, чтобы увидеть доступные качества и размер."
        )
        self.summary_lbl = ttk.Label(
            self.frame,
            textvariable=self.summary_var,
            style="CardMuted.TLabel",
            wraplength=px(480),
        )
        self.summary_lbl.grid(
            row=4, column=0, columnspan=2, sticky="w", pady=space(px, (2, 2))
        )

        self._rebuild_view(notify=False)

    def show(self):
        self.frame.grid(row=3, column=0, columnspan=3, sticky="ew")

    def hide(self):
        self.frame.grid_remove()

    def effective_prefs(self):
        q = self.override_quality if self.override_quality is not None else self.saved_quality
        f = self.override_format if self.override_format is not None else self.saved_format
        return q, f

    def current_resolution(self):
        return self.resolution

    def set_catalog(self, catalog, *, preserve_override=False):
        self.catalog = catalog
        if not preserve_override:
            self.override_quality = None
            self.override_format = None
        self._rebuild_view(notify=True)

    def clear_video(self):
        self.catalog = None
        self.override_quality = None
        self.override_format = None
        self.resolution = None
        self._rebuild_view(notify=True)

    def select_quality_by_code(self, code):
        self.saved_quality = code
        self.override_quality = None
        self._on_prefs_changed(self.saved_quality, self.saved_format)
        self._rebuild_view(notify=True)

    def select_format_by_code(self, code):
        if code not in (video.FORMAT_MP4, video.FORMAT_MKV):
            return
        self.saved_format = code
        self.override_format = None
        self._on_prefs_changed(self.saved_quality, self.saved_format)
        self._rebuild_view(notify=True)

    def apply_conflict_choice(self, choice):
        # Временное решение только для текущего ролика — настройки пользователя не меняем.
        self.override_quality = choice.quality_pref
        self.override_format = choice.format_pref
        self._rebuild_view(notify=True)

    def _on_quality_selected(self, _event=None):
        if self._syncing:
            return
        idx = self.quality_combo.current()
        if 0 <= idx < len(self._quality_items):
            code = self._quality_items[idx][0]
            self.select_quality_by_code(code)

    def _on_format_selected(self, _event=None):
        if self._syncing:
            return
        idx = self.format_combo.current()
        if 0 <= idx < len(self._format_items):
            code = self._format_items[idx][0]
            self.select_format_by_code(code)

    def _rebuild_conflict_buttons(self, conflict):
        for btn in self.conflict_buttons:
            btn.destroy()
        self.conflict_buttons = []
        if conflict is None:
            self.conflict_frame.grid_remove()
            return
        self.conflict_var.set("⚠ " + conflict.message)
        for i, choice in enumerate(conflict.choices):
            btn = ttk.Button(
                self.conflict_btn_row,
                text=choice.label,
                command=lambda ch=choice: self.apply_conflict_choice(ch),
            )
            btn.pack(side="left", padx=(0 if i == 0 else self._px(8), 0))
            if self._locked:
                btn.configure(state="disabled")
            self.conflict_buttons.append(btn)
        self.conflict_frame.grid()

    def _rebuild_view(self, *, notify=True):
        eff_q, eff_f = self.effective_prefs()
        self._quality_items = video.quality_options(self.catalog, eff_f)
        self._syncing = True
        try:
            self.quality_combo.configure(values=[lbl for _, lbl in self._quality_items])
            codes = [code for code, _ in self._quality_items]
            if eff_q in codes:
                self.quality_var.set(self._quality_items[codes.index(eff_q)][1])
            else:
                # Сохранённой ступени нет у этого ролика: визуально показываем «До 1080p»,
                # не перезаписывая saved_quality.
                self.quality_var.set(self._quality_items[0][1])

            f_codes = [code for code, _ in self._format_items]
            f_idx = f_codes.index(eff_f) if eff_f in f_codes else 0
            self.format_var.set(self._format_items[f_idx][1])
        finally:
            self._syncing = False

        if self.catalog is None:
            self.resolution = None
            self.notice_var.set("")
            self.notice_lbl.grid_remove()
            self._rebuild_conflict_buttons(None)
            self.summary_var.set(
                "Вставьте ссылку, чтобы увидеть доступные качества и размер."
            )
            self.summary_lbl.configure(style="CardMuted.TLabel")
        elif not self.catalog.tiers:
            self.resolution = None
            self.notice_var.set("")
            self.notice_lbl.grid_remove()
            self._rebuild_conflict_buttons(None)
            self.summary_var.set("Для этого ролика не найдено доступных видеопотоков.")
            self.summary_lbl.configure(style="CardErr.TLabel")
        else:
            res = video.resolve_selection(self.catalog, eff_q, eff_f)
            self.resolution = res
            if isinstance(res, video.ResolutionConflict):
                self.notice_var.set("")
                self.notice_lbl.grid_remove()
                self._rebuild_conflict_buttons(res)
                self.summary_var.set("Выберите один из вариантов выше перед скачиванием.")
                self.summary_lbl.configure(style="CardMuted.TLabel")
            elif isinstance(res, video.VideoPlan):
                self._rebuild_conflict_buttons(None)
                if res.notice:
                    self.notice_var.set(res.notice)
                    self.notice_lbl.grid()
                else:
                    self.notice_var.set("")
                    self.notice_lbl.grid_remove()
                self.summary_var.set(res.summary_line)
                self.summary_lbl.configure(style="CardField.TLabel")

        if notify:
            self._on_selection_changed()

    def set_locked(self, locked):
        self._locked = bool(locked)
        c_state = "disabled" if locked else "readonly"
        self.quality_combo.configure(state=c_state)
        self.format_combo.configure(state=c_state)
        b_state = "disabled" if locked else "normal"
        for btn in self.conflict_buttons:
            btn.configure(state=b_state)

    def style_popdowns(self, root, palette):
        for combo in (self.quality_combo, self.format_combo):
            try:
                popdown = root.tk.call("ttk::combobox::PopdownWindow", str(combo))
                root.tk.call(
                    f"{popdown}.f.l",
                    "configure",
                    "-font", "SunValleyBodyFont",
                    "-background",
                    palette["menu_bg"],
                    "-foreground",
                    palette["ink"],
                    "-selectbackground",
                    palette["accent_bg"],
                    "-selectforeground",
                    palette["accent_fg"],
                )
            except tk.TclError:
                pass
