"""A verified next EXE can replace the original after the onefile launcher exits."""

import contextlib
import ctypes
import os
import shutil
import subprocess as sp
import sys
from pathlib import Path

from releases import (
    DATA,
    HIDDEN,
    REPO,
    ROOT,
    VERSION,
    Problem,
    asset,
    attach_job,
    close_job,
    digest,
    download,
    kill_tree,
    latest,
    replace_retry,
    version,
)


def available():
    rel = latest(REPO)
    tag = rel.get("tag_name") if isinstance(rel, dict) else None
    if isinstance(tag, str) and version(tag) > version(VERSION):
        return rel
    return None


def launch(path, *args):
    return sp.Popen(
        [path, *args],
        cwd=path.parent,
        creationflags=HIDDEN,
        env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
    )


def check(path):
    proc = launch(path, "--smoke-test")
    job = attach_job(proc)
    try:
        return proc.wait(timeout=45) == 0
    except sp.TimeoutExpired:
        kill_tree(proc, job)
        return False
    finally:
        if proc.poll() is not None:
            close_job(job)


def cleanup_stale():
    """Remove leftover update staging files when running normally."""
    folder = DATA / "updates"
    if not folder.is_dir():
        return
    for name in ("next.exe", "verified.tmp"):
        with contextlib.suppress(OSError):
            (folder / name).unlink(missing_ok=True)


def stage(rel, status):
    if (
        not getattr(sys, "frozen", False)
        or Path(sys.executable).name.lower() != "ytfetch.exe"
    ):
        raise Problem("Для обновления используйте сборку с именем YTFetch.exe.")
    folder = DATA / "updates"
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / "next.exe"
    file.unlink(missing_ok=True)
    download(asset(rel, "YTFetch.exe"), file, status)
    if not check(file):
        with contextlib.suppress(OSError):
            file.unlink(missing_ok=True)
        raise Problem("Новая сборка не прошла проверку запуска.")
    launch(file, "--apply-update")


def _notify_failed(target):
    if target.is_file():
        with contextlib.suppress(OSError):
            launch(target)
            return
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            ctypes.windll.user32.MessageBoxW(
                None,
                "Не удалось применить обновление YTFetch. Запустите приложение снова.",
                "YTFetch",
                48,
            )


def apply():
    me = Path(sys.executable)
    if (
        ROOT.name.lower() != "updates"
        or ROOT.parent.name.lower() != "data"
        or me.name.lower() != "next.exe"
    ):
        return 1
    target = ROOT.parents[1] / "YTFetch.exe"
    backup = ROOT / "previous.exe"
    candidate = ROOT / "verified.tmp"
    try:
        shutil.copyfile(me, candidate)
        if digest(me) != digest(candidate):
            _notify_failed(target)
            return 1
        try:
            replace_retry(target, backup, retries=150, delay=0.2)
        except OSError:
            _notify_failed(target)
            return 1
        try:
            replace_retry(candidate, target, retries=60, delay=0.2)
            if not check(target):
                raise Problem("Сбой запуска новой версии.")
            launch(target)
        except Exception:
            if backup.is_file():
                with contextlib.suppress(OSError):
                    replace_retry(backup, target, retries=100, delay=0.2)
            if target.is_file():
                with contextlib.suppress(OSError):
                    launch(target, "--rolled-back")
            else:
                _notify_failed(target)
            return 1
        return 0
    finally:
        with contextlib.suppress(OSError):
            candidate.unlink(missing_ok=True)
