"""Install immutable generations. Only activate a generation after health checks."""

import os
import shutil
import subprocess as sp
import uuid
import zipfile
from pathlib import Path

from releases import DATA, HIDDEN, Problem, asset, digest, download, latest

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


def environment():
    return dict(
        os.environ,
        DENO_DIR=str(DATA / "cache" / "deno"),
        DENO_NO_UPDATE_CHECK="1",
        DENO_NO_PROMPT="1",
        npm_config_cache=str(DATA / "cache" / "npm"),
        NO_COLOR="1",
    )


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
            result = sp.run(
                [
                    deno,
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
                timeout=420,
            )
            if result.returncode:
                raise Problem(
                    "Не удалось установить модули bgutil. Проверьте доступ к npm и GitHub."
                )
        else:
            rel = release or latest(REPOS[key])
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
                        matches = [n for n in z.namelist() if Path(n).name == file]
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
    if not entry:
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
