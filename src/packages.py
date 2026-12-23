"""Install immutable generations. Only activate a generation after health checks."""

import contextlib
import os
import shutil
import subprocess as sp
import uuid
import zipfile
from pathlib import Path

from releases import (
    DATA,
    HIDDEN,
    Problem,
    asset,
    attach_job,
    close_job,
    digest,
    download,
    kill_tree,
    latest,
)

BG = "Brainicism/bgutil-ytdlp-pot-provider"
PAIR = "2.0.2"
PLUGIN = "bgutil-ytdlp-pot-provider.zip"
PLUGIN_HASH = "a26b980bf6d8e8400d8f21445daa4d8381bf6183d20f0be309391f86b31e27ef"
SERVER_HASH = "df68ee6210e4960757bceae298927fb2ebd4d5cd9d390f9ff3a8287b0d2d1054"
REPOS = {
    "deno": "denoland/deno",
    "yt-dlp": "yt-dlp/yt-dlp",
    "ffmpeg": "GyanD/codexffmpeg",
}
FILES = {
    "deno": ["deno.exe"],
    "yt-dlp": ["yt-dlp.exe"],
    "ffmpeg": ["ffmpeg.exe", "ffprobe.exe"],
    "plugin": [PLUGIN],
    "server": [
        "src/main.ts",
        "src/utils.ts",
        "src/session_manager.ts",
        "package.json",
        "deno.lock",
        "deno.json",
    ],
}


def _merge_no_proxy(existing):
    items = [x.strip() for x in (existing or "").split(",") if x.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in items:
            items.append(host)
    return ",".join(items)


def environment():
    env = dict(os.environ)
    no_proxy = _merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy"))
    env.update(
        DENO_DIR=str(DATA / "cache" / "deno"),
        DENO_NO_UPDATE_CHECK="1",
        DENO_NO_PROMPT="1",
        npm_config_cache=str(DATA / "cache" / "npm"),
        NO_COLOR="1",
        NO_PROXY=no_proxy,
        no_proxy=no_proxy,
    )
    return env


def extract(archive, name, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(name) as src, dest.open("xb") as f:
        shutil.copyfileobj(src, f)


def install(key, status, deno=None, release=None):
    base = {"server": "bgutil", "plugin": "plugins"}.get(key, "bin")
    folder = DATA / base / (key + "-" + uuid.uuid4().hex[:10])
    folder.mkdir(parents=True)
    status("Установка · " + key)
    try:
        if key == "plugin":
            tag = PAIR
            download(
                (
                    f"https://github.com/{BG}/releases/download/{PAIR}/{PLUGIN}",
                    PLUGIN_HASH,
                ),
                folder / PLUGIN,
                status,
            )
        elif key == "server":
            if not deno:
                raise Problem("Для установки bgutil требуется Deno.")
            tag = PAIR
            package = folder / "bgutil.zip"
            download(
                (f"https://codeload.github.com/{BG}/zip/refs/tags/{PAIR}", SERVER_HASH),
                package,
                status,
            )
            with zipfile.ZipFile(package) as z:
                for file in FILES[key]:
                    extract(
                        z,
                        f"bgutil-ytdlp-pot-provider-{PAIR}/server/{file}",
                        folder / file,
                    )
            package.unlink()
            status("bgutil · установка модулей Deno…")
            proc = sp.Popen(
                [
                    str(deno),
                    "install",
                    "--prod",
                    "--node-modules-linker=hoisted",
                    "--allow-scripts=npm:canvas",
                    "--frozen",
                ],
                env=environment(),
                cwd=folder,
                creationflags=HIDDEN,
                stdin=sp.DEVNULL,
                stdout=sp.PIPE,
                stderr=sp.STDOUT,
            )
            job = attach_job(proc)
            try:
                out, _ = proc.communicate(timeout=420)
            except sp.TimeoutExpired:
                kill_tree(proc, job)
                raise Problem(
                    "Превышено время установки модулей bgutil. Повторите попытку."
                )
            finally:
                if proc.poll() is not None:
                    close_job(job)
            if proc.returncode:
                with contextlib.suppress(OSError):
                    log_dir = DATA / "logs"
                    log_dir.mkdir(parents=True, exist_ok=True)
                    text = (out or b"").decode("utf-8", "replace")[-16384:]
                    (log_dir / "bgutil-install.log").write_text(text, encoding="utf-8")
                raise Problem(
                    "Не удалось установить модули bgutil. Проверьте доступ к npm и GitHub."
                )
        else:
            rel = release or latest(REPOS[key])
            if not isinstance(rel, dict) or not isinstance(rel.get("tag_name"), str):
                raise Problem("Некорректный ответ GitHub для " + key)
            tag = rel["tag_name"].lstrip("v")
            name = {
                "yt-dlp": "yt-dlp.exe",
                "deno": "deno-x86_64-pc-windows-msvc.zip",
                "ffmpeg": f"ffmpeg-{tag}-essentials_build.zip",
            }[key]
            package = folder / name
            download(asset(rel, name), package, status)
            if name.endswith(".zip"):
                with zipfile.ZipFile(package) as z:
                    for file in FILES[key]:
                        matches = [
                            info.filename
                            for info in z.infolist()
                            if not info.is_dir() and Path(info.filename).name == file
                        ]
                        if len(matches) != 1:
                            raise Problem("Ошибка архива: " + file)
                        extract(z, matches[0], folder / file)
                package.unlink()
        return dict(
            path=folder.relative_to(DATA).as_posix(),
            version=tag,
            hashes={file: digest(folder / file) for file in FILES[key]},
        )
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def valid(key, entry):
    if not isinstance(entry, dict):
        return False
    try:
        folder = DATA / entry["path"]
        if not folder.resolve().is_relative_to(DATA.resolve()):
            return False
        if key in ("plugin", "server") and entry.get("version") != PAIR:
            return False
        return all(digest(folder / f) == entry["hashes"][f] for f in FILES[key])
    except (OSError, KeyError, TypeError):
        return False


def remove_entry(entry):
    if not isinstance(entry, dict) or not entry.get("path"):
        return
    try:
        folder = (DATA / entry["path"]).resolve()
        if folder.is_relative_to(DATA.resolve()) and folder != DATA.resolve():
            shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


def prune_unused(*dbs):
    """Remove generation directories in data/{bin,plugins,bgutil} not referenced by active/backup."""
    keep = set()
    data_root = DATA.resolve()
    for db in dbs:
        if not isinstance(db, dict):
            continue
        for entry in db.values():
            if isinstance(entry, dict) and entry.get("path"):
                with contextlib.suppress(OSError):
                    p = (DATA / entry["path"]).resolve()
                    if p.is_relative_to(data_root):
                        keep.add(p)
    for sub in ("bin", "plugins", "bgutil"):
        parent = DATA / sub
        if not parent.is_dir():
            continue
        for child in parent.iterdir():
            if not child.is_dir():
                continue
            with contextlib.suppress(OSError):
                resolved = child.resolve()
                if resolved not in keep and resolved.is_relative_to(data_root):
                    shutil.rmtree(resolved, ignore_errors=True)
