"""A verified next EXE can replace the original after the onefile launcher exits."""

import os
import subprocess as sp
import sys
import time
from pathlib import Path

from releases import (
    DATA,
    HIDDEN,
    REPO,
    ROOT,
    VERSION,
    Problem,
    asset,
    digest,
    download,
    latest,
    version,
)


def available():
    rel = latest(REPO)
    if rel and version(rel["tag_name"]) > version(VERSION):
        return rel


def launch(path, *args):
    return sp.Popen(
        [path, *args],
        cwd=path.parent,
        creationflags=HIDDEN,
        env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
    )


def check(path):
    proc = launch(path, "--smoke-test")
    try:
        return proc.wait(timeout=45) == 0
    except sp.TimeoutExpired:
        proc.kill()
        proc.wait()
        return False


def stage(rel, status):
    if (
        not getattr(sys, "frozen", False)
        or Path(sys.executable).name.lower() != "ytfetch.exe"
    ):
        raise Problem("Для обновления используйте сборку с именем YTFetch.exe.")
    folder = DATA / "updates"
    folder.mkdir(exist_ok=True)
    file = folder / "next.exe"
    file.unlink(missing_ok=True)
    download(asset(rel, "YTFetch.exe"), file, status)
    if not check(file):
        raise Problem("Новая сборка не прошла проверку запуска.")
    launch(file, "--apply-update")


def apply():
    import shutil

    me = Path(sys.executable)
    if ROOT.name != "updates" or ROOT.parent.name != "data" or me.name != "next.exe":
        return 1
    target = ROOT.parents[1] / "YTFetch.exe"
    backup = ROOT / "previous.exe"
    candidate = ROOT / "verified.tmp"
    shutil.copyfile(me, candidate)
    if digest(me) != digest(candidate):
        return 1
    for _ in range(150):
        try:
            target.replace(backup)
        except PermissionError:
            time.sleep(0.2)
            continue
        break
    else:
        return 1
    try:
        candidate.replace(target)
        if not check(target):
            raise Problem("Сбой запуска новой версии.")
        launch(target)
    except Exception:
        backup.replace(target)
        launch(target, "--rolled-back")
        return 1
    return 0
