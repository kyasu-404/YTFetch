"""GitHub release metadata, verified streaming downloads, and Windows process helpers."""

import contextlib
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import re
import subprocess as sp
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

VERSION = "1.3.1"
REPO = "kyasu-404/YTFetch"
ROOT = (
    Path(sys.executable).parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
DATA = ROOT / "data"
HIDDEN = 0x08000000
ALLOWED_DOWNLOAD_HOSTS = (
    "github.com",
    "codeload.github.com",
    ".githubusercontent.com",
)


class Problem(Exception):
    pass


class RateLimited(Problem):
    def __init__(self, until, code):
        when = time.strftime("%d.%m %H:%M:%S", time.localtime(until))
        super().__init__(f"Исчерпан лимит запросов GitHub (HTTP {code}). "
                         f"Повторите проверку после {when}.")


def _retry_time(error, now):
    headers = error.headers or {}
    exhausted = headers.get("X-RateLimit-Remaining") == "0"
    if error.code != 429 and not (error.code == 403 and (exhausted or headers.get("Retry-After"))):
        return None
    deadlines = []
    if exhausted:
        with contextlib.suppress(ValueError):
            deadlines.append(int(headers.get("X-RateLimit-Reset", "")))
    with contextlib.suppress(ValueError):
        deadlines.append(now + int(headers.get("Retry-After", "")))
    return max((t for t in deadlines if now < t <= now + 86400), default=now + 60)


def update_error(error):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    return type(error).__name__


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount",
        "WriteOperationCount",
        "OtherOperationCount",
        "ReadTransferCount",
        "WriteTransferCount",
        "OtherTransferCount",
    )]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win_kernel32():
    if sys.platform != "win32":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
    k32.SetInformationJobObject.restype = wt.BOOL
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    k32.AssignProcessToJobObject.restype = wt.BOOL
    k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    k32.TerminateJobObject.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL
    return k32


def attach_job(proc):
    """Attach a subprocess.Popen instance to a Win32 Job Object with KILL_ON_JOB_CLOSE.
    Returns the Job handle or None if unavailable.
    """
    k32 = _win_kernel32()
    if k32 is None or not hasattr(proc, "_handle"):
        return None
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        k32.CloseHandle(job)
        return None
    if not k32.AssignProcessToJobObject(job, int(proc._handle)):
        k32.CloseHandle(job)
        return None
    return job


def close_job(job):
    if not job:
        return
    k32 = _win_kernel32()
    if k32 is not None:
        with contextlib.suppress(OSError):
            k32.CloseHandle(job)


def kill_tree(proc, job=None):
    """Terminate a process and all its descendants reliably on Windows."""
    terminated = False
    if job:
        k32 = _win_kernel32()
        if k32 is not None:
            try:
                terminated = bool(k32.TerminateJobObject(job, 1))
            except OSError:
                terminated = False
            finally:
                close_job(job)
    if not terminated and proc.poll() is None:
        if sys.platform == "win32":
            with contextlib.suppress(OSError, sp.SubprocessError):
                sp.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdin=sp.DEVNULL,
                    stdout=sp.DEVNULL,
                    stderr=sp.DEVNULL,
                    timeout=10,
                    creationflags=HIDDEN,
                )
        with contextlib.suppress(OSError):
            if proc.poll() is None:
                proc.kill()
    with contextlib.suppress(OSError, sp.TimeoutExpired):
        proc.wait(timeout=5)


def replace_retry(src, dst, retries=60, delay=0.15):
    """Atomically replace dst with src, retrying transient Windows AV/file locks."""
    src = Path(src)
    dst = Path(dst)
    for attempt in range(retries):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(delay)


def digest(p):
    with Path(p).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def version(s):
    if not isinstance(s, str):
        raise Problem("Неизвестная версия.")
    m = re.match(r"v?(\d+(?:\.\d+){1,3})(?=$|[+\-.\s_])", s.strip())
    if not m:
        raise Problem("Неизвестная версия: " + s[:32])
    parts = list(map(int, m[1].split(".")))
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _allowed_https_url(url, hosts=ALLOWED_DOWNLOAD_HOSTS):
    if not isinstance(url, str):
        return False
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password:
        return False
    return any(
        host == h or (h.startswith(".") and host.endswith(h))
        for h in hosts
    )


class _StrictHttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_https_url(newurl):
            raise Problem("Недопустимый редирект при загрузке файла.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url, timeout=30, *, strict_download=False):
    headers = {"User-Agent": "YTFetch/" + VERSION}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        try:
            if (urlsplit(url).hostname or "").lower() == "api.github.com":
                headers["Authorization"] = "Bearer " + token
        except ValueError:
            pass
    req = urllib.request.Request(url, headers=headers)
    if strict_download:
        opener = urllib.request.build_opener(_StrictHttpsRedirect())
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def latest(repo):
    # All public release checks share the same GitHub API quota, even across restarts.
    auth = bool(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    cache = DATA / "cache" / ("github-auth.json" if auth else "github-public.json")
    saved = read_json(cache, {})
    until, code = saved.get("until"), saved.get("code")
    now = int(time.time())
    if code in (403, 429) and isinstance(until, int) and now < until <= now + 86400:
        raise RateLimited(until, code)
    try:
        with request(f"https://api.github.com/repos/{repo}/releases/latest", 10) as r:
            data = json.load(r)
            if not isinstance(data, dict):
                raise Problem("Некорректный ответ GitHub API.")
            return data
    except HTTPError as e:
        until = _retry_time(e, int(time.time()))
        if until:
            e.close()
            with contextlib.suppress(OSError):
                write_json(cache, {"until": until, "code": e.code})
            raise RateLimited(until, e.code) from e
        if e.code == 404 and repo == REPO:
            e.close()
            return None
        raise


def asset(release, name):
    if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
        raise Problem("Некорректное описание релиза.")
    for item in release["assets"]:
        if isinstance(item, dict) and item.get("name") == name:
            sha = (item.get("digest") or "").strip().lower()
            url = item.get("browser_download_url") or ""
            if re.fullmatch(r"sha256:[0-9a-f]{64}", sha) and isinstance(url, str):
                return url, sha[7:]
    raise Problem("Нет проверяемого файла релиза: " + name)


def download(source, path, status):
    url, sha = source
    path = Path(path)
    if not _allowed_https_url(url, ("github.com", "codeload.github.com")):
        raise Problem("Неизвестный источник файла.")
    try:
        with request(url, strict_download=True) as r:
            final_url = getattr(r, "url", None)
            if isinstance(final_url, str) and not _allowed_https_url(final_url):
                raise Problem("Неизвестный источник файла после перенаправления.")
            try:
                total = max(0, int(r.headers.get("Content-Length", 0) or 0))
            except (TypeError, ValueError):
                total = 0
            seen = -1
            with path.open("xb") as f:
                while block := r.read(512 * 1024):
                    f.write(block)
                    if total and (percent := min(100, 100 * f.tell() // total)) != seen:
                        status(f"Загрузка {path.name} · {percent}%")
                        seen = percent
        if digest(path) != sha.lower():
            raise Problem("SHA-256 не совпадает: " + path.name)
    except Exception:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise


def write_json(p, value):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    temp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        replace_retry(temp, p, retries=20, delay=0.05)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)


def read_json(p, default):
    p = Path(p)
    if not p.exists():
        return default
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default
    if default is not None and not isinstance(data, type(default)):
        return default
    return data
