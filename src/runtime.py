"""Resolve dependencies without mutating the system. One active runtime per process."""

import contextlib
import json
import os
import re
import socket
import subprocess as sp
import time
import urllib.request
from pathlib import Path

from packages import (
    BG,
    FILES,
    PAIR,
    PLUGIN,
    PLUGIN_HASH,
    REPOS,
    environment,
    install,
    prune_unused,
    remove_entry,
    valid,
)
from releases import (
    DATA,
    HIDDEN,
    Problem,
    RateLimited,
    attach_job,
    close_job,
    digest,
    kill_tree,
    latest,
    read_json,
    update_error,
    version,
    write_json,
)

MODES = {
    "auto": "Автоматический",
    "local": "Полностью автономный",
    "system": "Только системные",
}
MINIMUM = {"deno": (2, 6), "yt-dlp": (2026, 3, 17), "ffmpeg": (6, 0), "ffprobe": (6, 0)}
PORT = 4416
DB = DATA / "installed.json"


def search(name):
    seen = set()
    candidates = []
    for entry in os.get_exec_path():
        cleaned = entry.strip().strip('"').strip()
        if not cleaned:
            continue
        p = Path(cleaned)
        if p.is_absolute():
            candidates.append(p / (name + ".exe"))
    if name == "deno":
        candidates.append(Path.home() / ".deno/bin/deno.exe")
    for cand in candidates:
        if not cand.is_file():
            continue
        key = os.path.normcase(str(cand.resolve()))
        if key not in seen:
            seen.add(key)
            yield cand


def probe(name, path):
    if not path.is_file():
        return
    args = (
        ["--ignore-config", "--no-plugin-dirs", "--version"]
        if name == "yt-dlp"
        else ["--version" if name == "deno" else "-version"]
    )
    try:
        r = sp.run(
            [path, *args],
            cwd=DATA if DATA.is_dir() else None,
            env=environment(),
            capture_output=True,
            stdin=sp.DEVNULL,
            timeout=20,
            creationflags=HIDDEN,
        )
        line = r.stdout.decode(errors="replace").splitlines()[0]
        prefix = {
            "deno": "deno ",
            "yt-dlp": "",
            "ffprobe": "ffprobe version ",
            "ffmpeg": "ffmpeg version ",
        }[name]
        if r.returncode == 0 and line.startswith(prefix):
            value = line.removeprefix(prefix).split()[0].lstrip("n")
            if version(value) >= MINIMUM[name]:
                return value
    except (OSError, IndexError, sp.TimeoutExpired, Problem):
        pass


def ping(port):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{port}/ping", timeout=0.65
        ) as r:
            d = json.loads(r.read(2048))
            return (
                r.status == 200
                and isinstance(d, dict)
                and d.get("version") == PAIR
                and "server_uptime" in d
            )
    except (ValueError, OSError):
        return False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def occupied():
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


class Runtime:
    def __init__(self, mode):
        if mode not in MODES:
            raise Problem("Неизвестный режим зависимостей.")
        self.mode = mode
        self.paths = {}
        self.report = {}
        self.port = PORT
        self.notes = []
        self.rate_limited = False

    def record(self, key, path, v):
        self.paths[key] = path
        source = "Локально" if path.is_relative_to(DATA) else "В системе"
        self.report[key] = f"{v}  ·  {source}  ·  {path}"

    def candidates(self, key, status):
        if self.mode != "system":
            for db in (self.active, self.backup):
                entry = db.get(key)
                if valid(key, entry):
                    yield DATA / entry["path"], entry
        if self.mode != "local":
            if key == "plugin":
                dirs = [
                    self.paths["yt-dlp"].parent / "yt-dlp-plugins",
                    *(p.parent / "yt-dlp-plugins" for p in search("yt-dlp")),
                    Path.home() / ".config/yt-dlp/plugins",
                    Path(os.environ.get("APPDATA", Path.home())) / "yt-dlp/plugins",
                ]
                for d in dirs:
                    yield d, None
            elif key == "server":
                yield Path.home() / "bgutil-ytdlp-pot-provider/server", None
            else:
                for p in search(key):
                    yield p.parent, None
        if self.mode != "system":
            entry = install(key, status, self.paths.get("deno"))
            yield DATA / entry["path"], entry

    def accept(self, key, folder, status):
        if key == "plugin":
            p = folder / PLUGIN
            if not p.is_file() or digest(p) != PLUGIN_HASH:
                return False
            self.record(key, folder, PAIR)
        elif key == "server":
            if (
                not (folder / "src/main.ts").is_file()
                or not (folder / "node_modules").is_dir()
            ):
                return False
            pkg = read_json(folder / "package.json", {})
            if not isinstance(pkg, dict) or pkg.get("version") != PAIR:
                return False
            self.paths[key] = folder
            with self.server(status):
                pass
            self.record(key, folder, PAIR)
        else:
            found = {}
            for f in FILES[key]:
                name = Path(f).stem
                v = probe(name, folder / f)
                if not v:
                    return False
                found[name] = v
            for name, v in found.items():
                self.record(name, folder / (name + ".exe"), v)
        return True

    def resolve(self, status=print, updates=False):
        (DATA / "logs").mkdir(parents=True, exist_ok=True)
        self.active = read_json(DB, {}) if self.mode != "system" else {}
        self.backup = (
            read_json(DATA / "previous.json", {}) if self.mode != "system" else {}
        )
        selected = dict(self.active)
        for key in FILES:
            status("Проверка · " + key)
            if (
                key == "server"
                and self.mode != "local"
                and not (
                    valid("server", self.active.get(key))
                    and (DATA / self.active[key]["path"] / "node_modules").is_dir()
                )
                and occupied()
                and ping(PORT)
            ):
                selected.pop(key, None)
                self.report[key] = f"{PAIR}  ·  Внешний сервер  ·  127.0.0.1:{PORT}"
                continue
            for folder, entry in self.candidates(key, status):
                fresh = bool(
                    entry
                    and entry not in (self.active.get(key), self.backup.get(key))
                )
                try:
                    if not self.accept(key, folder, status):
                        if fresh:
                            remove_entry(entry)
                        continue
                except (Problem, OSError, ValueError):
                    if fresh:
                        remove_entry(entry)
                        raise
                    continue
                if entry:
                    selected[key] = entry
                    # A later network failure must not discard completed installs.
                    if entry != self.active.get(key) and key not in self.active:
                        write_json(
                            DB,
                            {
                                **self.active,
                                **{
                                    k: v
                                    for k, v in selected.items()
                                    if k not in self.active
                                },
                            },
                        )
                else:
                    selected.pop(key, None)
                break
            else:
                raise Problem(
                    f"Не найден совместимый компонент {key}. Проверьте PATH или выберите автоматический режим."
                )
        try:
            self.check_stack()
        except (Problem, sp.TimeoutExpired):
            if self.mode == "system":
                raise
            # A system yt-dlp can report a compatible version yet lack EJS.
            fallback = self.backup.get("yt-dlp")
            if not (
                valid("yt-dlp", fallback)
                and fallback != selected.get("yt-dlp")
                and self.accept("yt-dlp", DATA / fallback["path"], status)
            ):
                fallback = install("yt-dlp", status)
                if not self.accept("yt-dlp", DATA / fallback["path"], status):
                    remove_entry(fallback)
                    raise Problem("Загруженный yt-dlp не запускается.")
            selected["yt-dlp"] = fallback
            self.check_stack()
        if self.mode != "system":
            if selected != self.active:
                if self.active:
                    write_json(DATA / "previous.json", self.active)
                    self.backup = dict(self.active)
                write_json(DB, selected)
            self.active = selected
            if updates:
                self.update(status)
            prune_unused(self.active, self.backup)
        self.save_diagnostics()
        return self

    def save_diagnostics(self):
        write_json(
            DATA / "logs" / "diagnostics.json",
            dict(mode=self.mode, components=self.report, notes=self.notes),
        )

    def flags(self):
        return [
            "--ignore-config",
            "--no-plugin-dirs",
            "--plugin-dirs",
            str(self.paths["plugin"]),
            "--no-js-runtimes",
            "--js-runtimes",
            "deno:" + str(self.paths["deno"]),
            "--ffmpeg-location",
            str(self.paths["ffmpeg"].parent),
            "--cache-dir",
            str(DATA / "cache" / "yt-dlp"),
            "--extractor-args",
            f"youtubepot-bgutilhttp:base_url=http://127.0.0.1:{self.port}",
        ]

    def check_stack(self):
        result = sp.run(
            [self.paths["yt-dlp"], *self.flags(), "-v", "--simulate"],
            env=environment(),
            cwd=DATA,
            stdin=sp.DEVNULL,
            capture_output=True,
            creationflags=HIDDEN,
            timeout=35,
        )
        # With no URL yt-dlp emits diagnostics and a usage error without network I/O.
        debug = result.stderr.decode(errors="replace")
        if not (
            re.search(r"Plugin directories: .*bgutil", debug)
            and "JS runtimes: deno-" in debug
            and "yt_dlp_ejs-" in debug
            and "Error while importing" not in debug
        ):
            raise Problem(
                "yt-dlp не видит плагин bgutil, EJS или Deno. Попробуйте автономный режим."
            )

    def update(self, status):
        if self.mode == "system":
            return
        pre_update = dict(self.active)
        backup_written = False
        for key, repo in {**REPOS, "server": BG}.items():
            try:
                status("Проверяю обновления · " + key)
                rel = latest(repo)
                tag = rel.get("tag_name") if isinstance(rel, dict) else None
                if not isinstance(tag, str):
                    continue
                if version(tag) <= version(self.report[key].split()[0]):
                    continue
                if (
                    key == "server"
                    or key not in self.paths
                    or not self.paths[key].is_relative_to(DATA)
                ):
                    self.notes.append(
                        f"{key} {tag} доступен · "
                        + ("обновляется с YTFetch" if key == "server" else "системный")
                    )
                    continue
                old_paths, old_report = self.paths.copy(), self.report.copy()
                entry = None
                try:
                    entry = install(key, status, self.paths["deno"], rel)
                    if not self.accept(key, DATA / entry["path"], status):
                        raise Problem("Ошибка версии")
                    self.check_stack()
                    if key == "deno":
                        with self.server(status):
                            pass
                    if not backup_written and pre_update:
                        write_json(DATA / "previous.json", pre_update)
                        self.backup = dict(pre_update)
                        backup_written = True
                    updated = {**self.active, key: entry}
                    write_json(DB, updated)
                    self.active = updated
                except Exception:
                    self.paths, self.report = old_paths, old_report
                    remove_entry(entry)
                    raise
                self.notes.append(f"{key} обновлён до {tag}")
            except RateLimited as e:
                self.rate_limited = True
                self.notes.append(str(e))
                break
            except Exception as e:
                self.notes.append(f"{key} · обновление пропущено ({update_error(e)})")

    @contextlib.contextmanager
    def server(self, status, *, cancel=None):
        if (
            "server" not in self.paths
            and self.mode != "local"
            and occupied()
            and ping(PORT)
        ):
            self.port = PORT
            yield
            return
        if "server" not in self.paths:
            raise Problem("Внешний bgutil остановлен. Повторите проверку компонентов.")

        p = None
        job = None
        for attempt in range(3):
            if cancel is not None and cancel.is_set():
                raise Problem("Операция отменена.")
            self.port = (
                free_port()
                if (attempt > 0 or occupied())
                else PORT
            )
            status(f"Запускаю bgutil · 127.0.0.1:{self.port}")
            p = sp.Popen(
                [
                    self.paths["deno"],
                    "run",
                    "--cached-only",
                    "--node-modules-dir=manual",
                    "--allow-env",
                    "--allow-net",
                    "--allow-ffi=.",
                    "--allow-read=.",
                    "../src/main.ts",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                ],
                cwd=self.paths["server"] / "node_modules",
                env=environment(),
                creationflags=HIDDEN,
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.PIPE,
            )
            job = attach_job(p)
            started = False
            exited_early = False
            try:
                for _ in range(80):
                    if cancel is not None and cancel.is_set():
                        kill_tree(p, job)
                        job = None
                        raise Problem("Операция отменена.")
                    if p.poll() is not None:
                        exited_early = True
                        break
                    if ping(self.port):
                        started = True
                        break
                    time.sleep(0.2)
            except BaseException:
                kill_tree(p, job)
                raise
            if started:
                break
            err_text = ""
            if p.stderr is not None:
                with contextlib.suppress(OSError):
                    err_text = p.stderr.read(8192).decode("utf-8", "replace")
                    p.stderr.close()
            kill_tree(p, job)
            job = None
            if exited_early and attempt < 2:
                continue
            if err_text:
                with contextlib.suppress(OSError):
                    log_dir = DATA / "logs"
                    log_dir.mkdir(parents=True, exist_ok=True)
                    (log_dir / "bgutil.log").write_text(err_text, encoding="utf-8")
            raise Problem(
                "bgutil завершился при запуске." if exited_early else "Нет ответа от bgutil."
            )

        try:
            yield
        finally:
            if p is not None:
                if p.stderr is not None:
                    with contextlib.suppress(OSError):
                        p.stderr.close()
                kill_tree(p, job)
