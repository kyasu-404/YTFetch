"""GitHub release metadata and verified streaming downloads."""

import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

VERSION = "1.1.0"
REPO = "kyasu-404/YTFetch"
ROOT = (
    Path(sys.executable).parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
DATA = ROOT / "data"
HIDDEN = 0x08000000


class Problem(Exception):
    pass


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def version(s):
    m = re.match(r"v?(\d+(?:\.\d+){1,3})", s)
    if not m:
        raise Problem("Неизвестная версия: " + s[:32])
    return tuple(map(int, m[1].split(".")))


def request(url, timeout=30):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "YTFetch/" + VERSION}),
        timeout=timeout,
    )


def latest(repo):
    try:
        with request(f"https://api.github.com/repos/{repo}/releases/latest", 10) as r:
            return json.load(r)
    except HTTPError as e:
        if e.code == 404 and repo == REPO:
            return None
        raise


def asset(release, name):
    for item in release["assets"]:
        if item["name"] == name:
            sha = item.get("digest") or ""
            if re.fullmatch("sha256:[0-9a-f]{64}", sha):
                return item["browser_download_url"], sha[7:]
    raise Problem("Нет проверяемого файла релиза: " + name)


def download(source, path, status):
    url, sha = source
    if not url.startswith(("https://github.com/", "https://codeload.github.com/")):
        raise Problem("Неизвестный источник файла.")
    with request(url) as r, path.open("xb") as f:
        total = int(r.headers.get("Content-Length", 0))
        seen = -1
        while block := r.read(512 * 1024):
            f.write(block)
            if total and (percent := 100 * f.tell() // total) != seen:
                status(f"Загрузка {path.name} · {percent}%")
                seen = percent
    if digest(path) != sha:
        path.unlink()
        raise Problem("SHA-256 не совпадает: " + path.name)


def write_json(p, value):
    temp = p.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(p)


def read_json(p, default):
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8-sig"))
