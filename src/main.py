"""YTFetch for Windows."""

import argparse
import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.error import HTTPError, URLError

import engine
import updater
from releases import DATA, ROOT, VERSION, Problem, read_json, write_json
from runtime import MODES, Runtime

SETTINGS = DATA / "settings.json"
DEFAULTS = dict(mode="auto", dark=False, updates=True, auto_install=False, last=0)


def describe(error):
    if isinstance(error, HTTPError):
        return f"Сервер ответил HTTP {error.code}. Проверьте сеть и повторите позже."
    if isinstance(error, (URLError, TimeoutError)):
        return "Сервер недоступен. Проверьте подключение к интернету."
    return engine.friendly(error)


class Window:
    def __init__(self, library, settings, hidden=False):
        self.root = tk.Tk()
        self.root.withdraw()
        self.hidden = hidden
        self.root.title("YTFetch")
        self.root.resizable(True, False)
        self.root.iconbitmap(str(Path(__file__).with_name("app.ico")))
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.settings = settings
        self.default = self.library = library
        self.fields = [tk.StringVar() for _ in range(3)]
        self.path = tk.StringVar(value=str(library.music))
        self.message = tk.StringVar(value="Подготовка приложения…")
        self.diagnostics = tk.StringVar(value="Проверка ещё не завершена.")
        self.banner = tk.StringVar(value="Проверка")
        self.q = queue.Queue()
        self.busy = False
        self.ready = False
        self.release = None
        self.render()
        if hidden:
            self.options()
            self.root.update_idletasks()
            self.root.destroy()
            return
        self.root.deiconify()
        self.root.after(70, self.poll)
        self.prepare()
        self.root.mainloop()

    def label(self, parent, text, size=10, bold=False, fg=None, **kw):
        opts = (
            {"textvariable": text} if isinstance(text, tk.Variable) else {"text": text}
        )
        return tk.Label(
            parent,
            bg=parent["bg"],
            fg=fg or self.ink,
            font=("Segoe UI", size, "bold" if bold else "normal"),
            anchor="w",
            justify="left",
            **opts,
            **kw,
        )

    def button(self, parent, text, fn, primary=False):
        return tk.Button(
            parent,
            text=text,
            command=fn,
            bg=self.accent if primary else self.soft,
            fg="white" if primary else self.link,
            activebackground="#095E55",
            activeforeground="white",
            font=("Segoe UI", 10, "bold"),
            padx=14,
            pady=8,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        )

    def render(self):
        for widget in self.root.winfo_children():
            widget.destroy()
        dark = self.settings["dark"]
        self.bg, self.paper, self.ink, self.muted, self.soft, self.link, self.border = (
            (
                "#121923",
                "#1c2633",
                "#f1f5fb",
                "#b4c1d1",
                "#233f42",
                "#86ead2",
                "#435263",
            )
            if dark
            else (
                "#f0f4f6",
                "#ffffff",
                "#162a39",
                "#50697b",
                "#e2f2ef",
                "#08685f",
                "#c9d6dd",
            )
        )
        self.accent = "#08786a"
        root = self.root
        root.configure(bg=self.bg)
        top = tk.Frame(root, bg=self.bg, padx=24, pady=16)
        top.pack(fill="x")
        self.icon = tk.PhotoImage(file=str(Path(__file__).with_name("logo.png")))
        tk.Label(top, image=self.icon, bg=self.bg).pack(side="left", padx=(0, 8))
        self.label(top, "YTFetch", 18, True).pack(side="left")
        self.label(top, self.banner, 9, True, self.link).pack(side="left", padx=16)
        self.button(top, "Настройки", self.options).pack(side="right")
        dest = tk.Frame(root, bg=self.paper, padx=18, pady=13)
        dest.pack(fill="x", padx=20)
        dest.columnconfigure(0, weight=1)
        self.label(dest, "Папка сохранения", 9, True, self.muted).grid(
            row=0, column=0, sticky="w"
        )
        self.folder = tk.Entry(
            dest,
            textvariable=self.path,
            state="readonly",
            readonlybackground=self.paper,
            bd=0,
            fg=self.ink,
            font=("Segoe UI", 10),
        )
        self.folder.grid(row=1, column=0, sticky="ew", padx=(0, 10))
        self.button(dest, "Выбрать…", self.choose).grid(
            row=0, column=1, rowspan=2, padx=(0, 6)
        )
        self.button(dest, "Сбросить", lambda: self.change(self.default.music)).grid(
            row=0, column=2, rowspan=2
        )
        card = tk.Frame(root, bg=self.paper, padx=18, pady=14)
        card.pack(fill="x", padx=20, pady=(10, 0))
        card.columnconfigure(0, weight=1)
        self.entries = []
        for i, caption in enumerate(
            ("Ссылка на YouTube или YouTube Music", "Название трека", "Исполнитель")
        ):
            self.label(card, caption, 10, True).grid(
                row=i * 2, column=0, columnspan=2, sticky="w", pady=(2, 6)
            )
            box = tk.Frame(
                card, bg=self.bg, highlightthickness=1, highlightbackground=self.border
            )
            box.grid(
                row=i * 2 + 1,
                column=0,
                columnspan=1 if i == 0 else 2,
                sticky="ew",
                pady=(0, 9),
            )
            entry = tk.Entry(
                box,
                font=("Segoe UI", 11),
                width=42,
                bd=0,
                bg=self.bg,
                fg=self.ink,
                insertbackground=self.ink,
                textvariable=self.fields[i],
            )
            entry.pack(fill="x", padx=10, pady=8)
            entry.bind(
                "<FocusIn>", lambda e, b=box: b.config(highlightbackground=self.accent)
            )
            entry.bind(
                "<FocusOut>", lambda e, b=box: b.config(highlightbackground=self.border)
            )
            entry.bind(
                "<Return>",
                lambda e, n=i: self.entries[n + 1].focus_set() if n < 2 else self.add(),
            )

            def shortcut(event):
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
                ("Выделить всё", "<<SelectAll>>"),
            ]:
                menu.add_command(
                    label=name, command=lambda w=entry, v=event: w.event_generate(v)
                )
            entry.bind("<Button-3>", lambda e, m=menu: m.tk_popup(e.x_root, e.y_root))
            self.entries.append(entry)
        self.paste_btn = self.button(card, "Вставить", self.paste)
        self.paste_btn.grid(row=1, column=1, padx=(8, 0), pady=(0, 9))
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Load.Horizontal.TProgressbar",
            troughcolor=self.border,
            background=self.accent,
            borderwidth=0,
            thickness=4,
        )
        self.bar = ttk.Progressbar(
            root, style="Load.Horizontal.TProgressbar", mode="indeterminate"
        )
        self.bar.pack(fill="x", padx=22, pady=(15, 5))
        self.info = self.label(
            root, self.message, 10, False, self.muted, height=3, wraplength=460
        )
        self.info.pack(fill="x", padx=23)
        self.info.bind(
            "<Configure>", lambda e: self.info.config(wraplength=max(200, e.width - 6))
        )
        bottom = tk.Frame(root, bg=self.bg)
        bottom.pack(fill="x", padx=20, pady=(7, 18))
        self.button(bottom, "Открыть папку", self.open_folder).pack(side="left")
        self.submit = self.button(bottom, "Добавить трек", self.add, True)
        self.submit.pack(side="right")
        root.bind("<Control-Return>", lambda e: self.add())
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())
        self.folder.xview_moveto(1)
        self.entries[0].focus_set()
        self.state()

    def options(self):
        if getattr(self, "dialog", None) and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        win = self.dialog = tk.Toplevel(self.root)
        if self.hidden:
            win.withdraw()
        win.title("Настройки YTFetch")
        win.transient(self.root)
        win.configure(bg=self.paper, padx=22, pady=16)
        win.resizable(False, False)
        self.label(win, "Настройки", 16, True).pack(fill="x")
        self.label(win, "Источники компонентов", 10, True, self.muted).pack(
            fill="x", pady=(12, 3)
        )
        mode = tk.StringVar(value=self.settings["mode"])
        opts = dict(
            bg=self.paper,
            fg=self.ink,
            selectcolor=self.bg,
            activebackground=self.paper,
            activeforeground=self.link,
            font=("Segoe UI", 10),
            anchor="w",
        )
        for code, text in MODES.items():
            tk.Radiobutton(win, text=text, variable=mode, value=code, **opts).pack(
                fill="x"
            )
        self.label(
            win,
            "Авто · локальные → системные → установка рядом с EXE",
            9,
            False,
            self.muted,
        ).pack(fill="x", pady=(3, 8))
        flags = {}
        for key, text in [
            ("dark", "Тёмная тема"),
            ("updates", "Ежедневно проверять версии и обновлять локальные компоненты"),
            ("auto_install", "Автоматически устанавливать новые версии YTFetch"),
        ]:
            flags[key] = tk.BooleanVar(value=self.settings[key])
            tk.Checkbutton(win, text=text, variable=flags[key], **opts).pack(fill="x")
        self.label(win, "Диагностика   /   YTFetch " + VERSION, 11, True).pack(
            fill="x", pady=(12, 4)
        )
        self.label(
            win, self.diagnostics, 9, False, self.muted, height=8, wraplength=510
        ).pack(fill="x")
        self.label(
            win, self.message, 9, False, self.link, height=2, wraplength=500
        ).pack(fill="x", pady=(4, 6))

        def save(action):
            if self.busy:
                self.message.set("Настройки можно сохранить после завершения операции.")
                return
            changed = mode.get() != self.settings["mode"]
            self.settings.update(
                mode=mode.get(), **{k: v.get() for k, v in flags.items()}
            )
            write_json(SETTINGS, self.settings)
            win.destroy()
            self.render()
            if action == "app" and self.release:
                self.install()
            elif changed or action in ("repair", "update"):
                self.prepare(action == "update", action == "repair")

        row = tk.Frame(win, bg=self.paper)
        row.pack(fill="x")
        self.button(row, "Проверить и восстановить", lambda: save("repair")).pack(
            side="left"
        )
        self.button(row, "Обновления", lambda: save("update")).pack(side="left", padx=7)
        self.button(row, "Сохранить", lambda: save("save"), True).pack(side="right")
        if self.release:
            self.button(
                win,
                "Установить YTFetch " + self.release["tag_name"],
                lambda: save("app"),
                True,
            ).pack(fill="x", pady=(8, 0))
        if not self.hidden:
            win.grab_set()

    def change(self, path):
        if path and not self.busy:
            self.library = engine.Library(path)
            self.path.set(str(self.library.music))
            self.folder.xview_moveto(1)

    def choose(self):
        if not self.busy:
            self.change(
                filedialog.askdirectory(
                    parent=self.root, initialdir=self.path.get(), mustexist=True
                )
            )

    def open_folder(self):
        try:
            os.startfile(self.path.get())
        except OSError:
            self.message.set("Папка недоступна.")

    def paste(self):
        try:
            self.fields[0].set(self.root.clipboard_get().strip())
        except tk.TclError:
            self.message.set("В буфере обмена нет текста.")
            return
        self.entries[1].focus_set()

    def close(self):
        if self.busy:
            self.message.set("Дождитесь окончания операции.")
        else:
            self.root.destroy()

    def state(self):
        self.submit.configure(
            text="Добавить трек" if self.ready or self.busy else "Повторить проверку",
            state="disabled" if self.busy else "normal",
        )
        if self.busy:
            self.bar.start(14)
        else:
            self.bar.stop()
        for w in self.entries + [self.paste_btn]:
            w.configure(state="disabled" if self.busy and self.ready else "normal")

    def status(self, text):
        self.q.put(("status", text))

    def job(self, kind, fn):
        self.busy = True
        self.banner.set("Подготовка" if kind == "setup" else "В работе")
        self.state()

        def worker():
            try:
                self.q.put((kind, fn()))
            except Exception as e:
                self.q.put(("error", describe(e)))

        threading.Thread(target=worker).start()

    def prepare(self, manual=False, repair=False):
        self.ready = False

        def setup():
            check = manual or (
                not repair
                and self.settings["updates"]
                and time.time() - self.settings["last"] > 86400
            )
            candidate = Runtime(self.settings["mode"])
            with engine.lock(DATA):
                engine.runtime = candidate.resolve(self.status, check)
                if check:
                    self.status("Проверяю версию YTFetch…")
                    try:
                        self.release = updater.available()
                        self.settings["last"] = time.time()
                        write_json(SETTINGS, self.settings)
                    except Exception:
                        candidate.notes.append("Проверка YTFetch недоступна")
                    if (
                        self.release
                        and self.settings["auto_install"]
                        and getattr(sys, "frozen", False)
                    ):
                        try:
                            updater.stage(self.release, self.status)
                            return None
                        except Exception:
                            candidate.notes.append("Обновление YTFetch отложено")
            return candidate

        self.job("setup", setup)

    def install(self):
        self.job("restart", lambda: updater.stage(self.release, self.status))

    def add(self):
        if self.busy:
            return
        if not self.ready:
            self.prepare()
            return
        values = [v.get() for v in self.fields]
        if not all(v.strip() for v in values):
            self.message.set("Нужны ссылка, название и исполнитель.")
            return
        self.job("added", lambda: self.library.add(*values, status=self.status))

    def poll(self):
        while not self.q.empty():
            kind, value = self.q.get()
            if kind == "status":
                self.message.set(value)
                continue
            if kind == "restart" or kind == "setup" and value is None:
                self.root.destroy()
                return
            self.busy = False
            if kind == "setup":
                self.ready = True
                lines = [
                    k
                    + "    "
                    + v.split("  ·  ")[0].split("-essentials")[0]
                    + "    ·    "
                    + v.split("  ·  ")[1]
                    for k, v in value.report.items()
                ]
                self.diagnostics.set(
                    "\n".join(lines + ["Подробности в data/logs/diagnostics.json"])
                )
                text = "Все компоненты готовы. Звук сохраняется без перекодирования."
                if value.notes:
                    text += "\n" + " · ".join(value.notes)
                if self.release:
                    text = (
                        "Доступен YTFetch "
                        + self.release["tag_name"]
                        + " · откройте настройки для установки."
                    )
            elif kind == "added":
                row, count, ok = value
                for field in self.fields:
                    field.set("")
                text = f"Добавлено · {row['file']}\n{row['codec'].upper()}  ·  {row['cover']}  ·  Треков в папке — {count}"
                if not ok:
                    text += "\nЗакройте tracks.csv для обновления таблицы."
                self.entries[0].focus_set()
            else:
                text = value
                if not self.ready:
                    self.diagnostics.set("Проверка не завершена.\n" + text)
            self.message.set(text)
            self.info.config(
                fg=("#ff9981" if self.settings["dark"] else "#a72c18")
                if kind == "error"
                else self.muted
            )
            self.banner.set("Готово" if self.ready else "Нужна проверка")
            self.state()
        self.root.after(80, self.poll)


def main():
    if getattr(sys, "frozen", False):
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    if sys.argv[1:] == ["--apply-update"]:
        return updater.apply()
    if sys.argv[1:] == ["--smoke-test"]:
        for dark in (True, False):
            Window(engine.Library(ROOT), {**DEFAULTS, "dark": dark}, True)
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("-d", "--directory", type=Path, default=ROOT)
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--rolled-back", action="store_true")
    parser.add_argument("track", nargs="*")
    args = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    settings = {**DEFAULTS, **read_json(SETTINGS, {})}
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
    lib = engine.Library(args.directory)
    if not args.track and not args.diagnose:
        Window(lib, settings)
        return 0
    try:
        with engine.lock(DATA):
            engine.runtime = Runtime(settings["mode"]).resolve()
        if args.track:
            if len(args.track) != 3:
                raise Problem("Укажите URL, название и исполнителя.")
            print(lib.add(*args.track)[0]["file"])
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
