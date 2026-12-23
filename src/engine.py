"""Добавление одного трека в выбранную папку. Локальные настройки и проверка потока."""

import base64
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess as sp
import tempfile
import threading
import time
import unicodedata
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from packages import environment
from releases import (
    DATA,
    HIDDEN,
    Problem,
    attach_job,
    close_job,
    kill_tree,
    replace_retry,
)
from releases import ROOT as HOME
from releases import VERSION as APP_VERSION
from runtime import Runtime

from mutagen import File
from mutagen.flac import Picture
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus
from PIL import Image

runtime = Runtime("auto")
FORMATS = {".opus", ".m4a", ".mp3", ".flac", ".ogg", ".wav", ".aac", ".webm"}
SUPPORTED_CONTAINERS = ("webm", "m4a", "mp4", "ogg", "opus", "aac")
THUMB_HOSTS = (".ytimg.com", ".googleusercontent.com", ".ggpht.com", "img.youtube.com")


class Cancelled(Problem):
    pass


class FormatUnavailable(Problem):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled("Операция отменена.")


def need(ok, message):
    if not ok:
        raise Problem(message)


def read_json(p, default=None):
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


def atomic(p, data):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        replace_retry(tmp, p, retries=20, delay=0.05)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def write_json(p, obj):
    atomic(p, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


def digest(p, *, cancel=None):
    check_cancel(cancel)
    if cancel is None:
        with p.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            check_cancel(cancel)
            h.update(chunk)
    check_cancel(cancel)
    return h.hexdigest()


def youtube_id(raw):
    s = raw.strip().strip('<>"')
    if re.fullmatch(r"[\w-]{11}", s, re.ASCII):
        return s
    if "://" not in s:
        s = "https://" + s
    try:
        u = urlsplit(s)
        domain = (u.hostname or "").lower()
    except ValueError:
        raise Problem("Не удалось прочитать ссылку.")
    result = ""
    parts = u.path.strip("/").split("/")
    if u.scheme in ("http", "https") and not u.username and not u.password:
        if domain in ("youtu.be", "www.youtu.be"):
            result = parts[0]
        if domain in (
            "youtube.com",
            "www.youtube.com",
            "music.youtube.com",
            "m.youtube.com",
            "youtube-nocookie.com",
            "www.youtube-nocookie.com",
        ):
            if parts[0] == "watch":
                result = parse_qs(u.query).get("v", [""])[0]
            elif len(parts) > 1 and parts[0] in ("shorts", "live", "embed", "v"):
                result = parts[1]
    need(
        re.fullmatch(r"[A-Za-z0-9_-]{11}", result),
        "Вставьте ссылку на одно видео YouTube.",
    )
    return result


def field(s):
    v = unicodedata.normalize("NFC", s.strip())
    need(
        v and not re.search(r"[\x00-\x1f]", v),
        "Заполните название и исполнителя без переноса строк.",
    )
    return v


def filename(s):
    name = s.translate(str.maketrans('\\/:*?"<>|', "＼／：＊？＂＜＞｜")).rstrip(". ")
    need(
        name and len(name.encode("utf-16-le")) <= 404,
        "Сократите название для имени файла Windows.",
    )
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\s*\..*)?", name):
        name = "_" + name
    return name


def executable(name):
    return str(runtime.paths[name])


def _map_command_error(tool, returncode, stderr_bytes):
    # Не записывать сырые сообщения, URL потоков или данные авторизации.
    err = stderr_bytes.decode("utf-8", "replace").lower()
    for key, msg in [
        ("429", "YouTube ограничил частоту запросов. Повторите позже."),
        (
            "sign in",
            "YouTube требует входа. Используйте общедоступный ролик.",
        ),
        (
            "403",
            "YouTube отклонил запрос (403). Проверьте настройки yt-dlp и bgutil.",
        ),
        ("private video", "Это закрытое видео."),
        ("video unavailable", "Видео недоступно."),
        ("requested format", "Выбранный поток недоступен. Повторите попытку."),
        ("no space", "На диске закончилось место."),
        ("timed out", "Нет ответа от сервера. Повторите попытку."),
    ]:
        if key in err:
            if key == "requested format":
                raise FormatUnavailable(msg)
            raise Problem(msg)
    raise Problem(
        f"{tool} завершился с ошибкой {returncode}. Проверьте доступность видео и программы."
    )


def command(args, timeout=180, *, cancel=None, on_line=None):
    check_cancel(cancel)
    cwd = DATA if DATA.is_dir() else None
    proc = sp.Popen(
        [executable(args[0]), *map(str, args[1:])],
        stdin=sp.DEVNULL,
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        creationflags=HIDDEN,
        cwd=cwd,
        env=environment(),
    )
    job = attach_job(proc)
    if cancel is None and on_line is None:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except sp.TimeoutExpired:
            kill_tree(proc, job)
            raise Problem(
                "Превышено время ожидания " + args[0] + ". Повторите попытку."
            )
        finally:
            if proc.poll() is not None:
                close_job(job)
        if proc.returncode:
            _map_command_error(args[0], proc.returncode, stderr)
        return stdout

    out_chunks = []
    err_chunks = []

    def pump(stream, sink, notify):
        try:
            if notify is None:
                while chunk := stream.read(65536):
                    sink.append(chunk)
            else:
                for raw in iter(stream.readline, b""):
                    sink.append(raw)
                    for part in (
                        raw.decode("utf-8", "replace").replace("\r", "\n").splitlines()
                    ):
                        if part:
                            notify(part)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    t_out = threading.Thread(
        target=pump, args=(proc.stdout, out_chunks, on_line), daemon=True
    )
    t_err = threading.Thread(
        target=pump, args=(proc.stderr, err_chunks, on_line), daemon=True
    )
    t_out.start()
    t_err.start()
    deadline = time.monotonic() + timeout
    killed = False
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                kill_tree(proc, job)
                killed = True
                raise Cancelled("Операция отменена.")
            if time.monotonic() > deadline:
                kill_tree(proc, job)
                killed = True
                raise Problem(
                    "Превышено время ожидания " + args[0] + ". Повторите попытку."
                )
            time.sleep(0.06)
    finally:
        if not killed:
            if proc.poll() is None:
                kill_tree(proc, job)
            else:
                close_job(job)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
    check_cancel(cancel)
    if proc.returncode:
        _map_command_error(args[0], proc.returncode, b"".join(err_chunks))
    return b"".join(out_chunks)


def parse_yt_progress(line):
    marker = "YTFETCH_PCT:"
    idx = line.find(marker)
    if idx < 0:
        return None
    parts = line[idx + len(marker) :].split(":", 3)
    if len(parts) >= 3:
        try:
            done = int(parts[0])
            total = (
                int(parts[1])
                if parts[1].isdigit() and int(parts[1]) > 0
                else int(parts[2])
                if parts[2].isdigit() and int(parts[2]) > 0
                else 0
            )
            if total > 0:
                return max(0.0, min(1.0, done / total))
        except ValueError:
            pass
    if len(parts) == 4:
        m = re.search(r"(\d+(?:\.\d+)?)%", parts[3])
        if m:
            return max(0.0, min(1.0, float(m.group(1)) / 100.0))
    return None


def yt(params, url, timeout=600, *, cancel=None, on_line=None, show_progress=False):
    progress_args = (
        [
            "--progress",
            "--newline",
            "--progress-template",
            "download:YTFETCH_PCT:%(progress.downloaded_bytes)s:%(progress.total_bytes)s:%(progress.total_bytes_estimate)s:%(progress._percent_str)s",
        ]
        if show_progress
        else ["--no-progress"]
    )
    return command(
        [
            "yt-dlp",
            *runtime.flags(),
            "--no-playlist",
            *progress_args,
            "--quiet",
            "--no-warnings",
            "--encoding",
            "utf-8",
            "--socket-timeout",
            "20",
            "--retries",
            "3",
            "--extractor-retries",
            "2",
            "--fragment-retries",
            "3",
            "--retry-sleep",
            "linear=2:8:2",
            "--no-write-info-json",
            "--extractor-args",
            "youtube:player_client=default,mweb",
            *params,
            url,
        ],
        timeout=timeout,
        cancel=cancel,
        on_line=on_line,
    )


def choose(formats, *, allowed_codecs=None):
    allowed = set(allowed_codecs or ("opus", "aac"))
    choices = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        codec = f.get("acodec") or ""
        if f.get("vcodec") != "none" or f.get("has_drm"):
            continue
        is_opus = codec == "opus"
        is_aac = codec.startswith(("mp4a", "aac"))
        if not ((is_opus and "opus" in allowed) or (is_aac and "aac" in allowed)):
            continue
        ext = f.get("ext")
        if ext is not None and ext not in SUPPORTED_CONTAINERS:
            continue
        fid = f.get("format_id")
        if not isinstance(fid, str) or not re.fullmatch(r"[\w.-]+", fid):
            continue
        rate = f.get("abr") or f.get("tbr") or 0
        note = (f.get("format_note") or "").lower()
        lang = f.get("language_preference") or 0
        orig = "original" in note or lang >= 10
        drc = "drc" in fid or "drc" in note
        # Сначала оригинальная дорожка, затем каналы и уровень качества.
        # Небольшой допуск для сопоставления Opus VBR и AAC-LC одной ступени.
        ch = f.get("audio_channels") or 2
        value = rate * (1.12 if codec == "opus" else 1)
        key = (
            orig,
            "descriptive" not in note and "dubbed" not in note,
            not drc,
            ch == 2,
            min(ch, 2),
            (f.get("asr") or 44100) >= 44100,
            value >= 200,
            value >= 115,
            f.get("quality") if f.get("quality") is not None else -1,
            value,
            f.get("asr") or 0,
            lang,
        )
        choices.append((key, f))
    need(
        choices, "Нет доступной отдельной дорожки Opus или AAC. Видеопоток не загружен."
    )
    return max(choices, key=lambda z: z[0])[1]


def read_metadata(vid, timeout=600, *, cancel=None):
    meta = json.loads(
        yt(
            [
                "--simulate",
                "--skip-download",
                "--dump-single-json",
                "--no-write-thumbnail",
            ],
            "https://www.youtube.com/watch?v=" + vid,
            timeout=timeout,
            cancel=cancel,
        )
    )
    need(
        meta.get("id") == vid
        and not meta.get("is_live")
        and meta.get("live_status") not in ("is_live", "is_upcoming"),
        "Для добавления нужен завершённый ролик с этим ID.",
    )
    return meta


def format_duration(seconds):
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _allowed_thumb_url(url):
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    try:
        u = urlsplit(raw)
        port = u.port
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    if (
        u.scheme == "https"
        and host
        and not u.username
        and not u.password
        and port in (None, 443)
        and any(
            host == h or (h.startswith(".") and host.endswith(h))
            for h in THUMB_HOSTS
        )
    ):
        return raw
    return ""


class _ThumbRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_thumb_url(newurl):
            raise Problem("Недопустимый редирект обложки.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def preview_summary(meta):
    duration = format_duration(meta.get("duration"))
    ext = ".opus"
    format_label = ""
    try:
        fmt = choose(meta.get("formats", []))
        acodec = (fmt.get("acodec") or "").lower()
        is_opus = acodec == "opus"
        ext = ".opus" if is_opus else ".m4a"
        codec_name = "OPUS" if is_opus else "M4A · AAC"
        rate = int(round(fmt.get("abr") or fmt.get("tbr") or 0))
        format_label = f"{codec_name} · {rate} kbps" if rate else codec_name
    except Problem:
        pass
    thumb_url = ""
    thumbs = [
        t
        for t in (meta.get("thumbnails") or [])
        if isinstance(t, dict) and _allowed_thumb_url(t.get("url"))
    ]
    if thumbs:
        thumbs.sort(
            key=lambda t: (
                abs((t.get("width") or 320) - 240),
                -(t.get("height") or 0),
            )
        )
        thumb_url = _allowed_thumb_url(thumbs[0].get("url"))
    if not thumb_url:
        thumb_url = _allowed_thumb_url(meta.get("thumbnail"))
    return dict(
        duration=duration,
        ext=ext,
        format_label=format_label,
        channel=(meta.get("channel") or meta.get("uploader") or "").strip(),
        thumbnail_url=thumb_url,
    )


def fetch_thumbnail(meta, timeout=8, *, cancel=None):
    if cancel is not None and cancel.is_set():
        return None
    url = preview_summary(meta)["thumbnail_url"]
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "YTFetch/" + APP_VERSION})
        opener = urllib.request.build_opener(_ThumbRedirectHandler())
        with opener.open(req, timeout=timeout) as r:
            if not _allowed_thumb_url(getattr(r, "url", url)):
                return None
            data = r.read(2 * 1024 * 1024 + 1)
            return data if 0 < len(data) <= 2 * 1024 * 1024 else None
    except Exception:
        return None


def preview(vid, *, cancel=None):
    check_cancel(cancel)
    try:
        with runtime.server(lambda _: None, cancel=cancel):
            return time.monotonic(), read_metadata(vid, timeout=45, cancel=cancel)
    except Problem:
        check_cancel(cancel)
        raise


def fetch(vid, cache, status, snapshot=None, *, progress=None, cancel=None):
    url = "https://www.youtube.com/watch?v=" + vid
    check_cancel(cancel)
    try:
        with runtime.server(status, cancel=cancel):
            check_cancel(cancel)
            status("Проверяю доступные аудиопотоки…")
            if progress:
                progress(12)
            if (
                snapshot
                and snapshot[1].get("id") == vid
                and time.monotonic() - snapshot[0] < 300
            ):
                meta = snapshot[1]
            else:
                meta = read_metadata(vid, cancel=cancel)
            check_cancel(cancel)
            fmt = choose(meta.get("formats", []))
            ext = fmt.get("ext") or ""
            code = fmt["format_id"]
            need(
                ext in SUPPORTED_CONTAINERS,
                "Неподдерживаемый контейнер аудио.",
            )
            status(f"Загружаю {fmt['acodec']} и обложку…")
            if progress:
                progress(15)
            folder = cache / vid / (code + "_" + str(int(fmt.get("filesize") or 0)))
            folder.mkdir(parents=True, exist_ok=True)
            template = str(folder).replace("%", "%%") + "/source.%(ext)s"
            src = folder / ("source." + ext)

            def on_line(line):
                pct = parse_yt_progress(line)
                if pct is not None and progress:
                    progress(15 + int(round(pct * 55)))

            for retry in range(2):
                check_cancel(cancel)
                yt(
                    [
                        "--no-simulate",
                        "--continue",
                        "--part",
                        "--no-overwrites",
                        "--write-thumbnail",
                        "--fixup",
                        "never",
                        "-f",
                        code,
                        "-o",
                        template,
                    ],
                    url,
                    cancel=cancel,
                    on_line=on_line if progress else None,
                    show_progress=bool(progress),
                )
                if (
                    src.is_file()
                    and src.stat().st_size > 0
                    and (not fmt.get("filesize") or src.stat().st_size == fmt["filesize"])
                ):
                    break
                if src.exists():
                    src.rename(folder / ("incomplete-" + uuid.uuid4().hex + "." + ext))
            else:
                raise Problem("Не удалось получить аудиофайл целиком.")
            images = [
                folder / ("source." + x)
                for x in ("webp", "jpg", "png", "jpeg", "avif")
            ]
            cover = next(
                (x for x in images if x.is_file() and x.stat().st_size > 0), None
            )
            need(cover, "Не получена обложка ролика. Файл в библиотеку не добавлен.")
            if progress:
                progress(70)
            return meta, fmt, src, cover
    except Problem:
        check_cancel(cancel)
        raise


def ff(*args, timeout=600, cancel=None):
    return command(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args],
        timeout,
        cancel=cancel,
    )


def info(p, *, cancel=None):
    return json.loads(
        command(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                p,
            ],
            cancel=cancel,
        )
    )


def audio_stream(probe):
    audio = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    need(len(audio) == 1, "Ожидалась одна аудиодорожка.")
    return audio[0]


def packets(p, *, cancel=None):
    h = (
        ff("-i", p, "-map", "0:a:0", "-c:a", "copy", "-f", "hash", "-", cancel=cancel)
        .decode()
        .strip()
    )
    need(h.startswith("SHA256="), "Не удалось проверить аудиопакеты.")
    return h[7:]


def pcm(p, channels, *, timeout=600, cancel=None):
    check_cancel(cancel)
    cwd = DATA if DATA.is_dir() else None
    proc = sp.Popen(
        [
            executable("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(p),
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "-",
        ],
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        stdin=sp.DEVNULL,
        creationflags=HIDDEN,
        cwd=cwd,
        env=environment(),
    )
    job = attach_job(proc)
    h = hashlib.sha256()
    state = {"size": 0, "done": False}

    def reader():
        try:
            while piece := proc.stdout.read(262144):
                h.update(piece)
                state["size"] += len(piece)
        except OSError:
            pass
        finally:
            state["done"] = True
            with contextlib.suppress(OSError):
                proc.stdout.close()

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    killed = False
    try:
        while not state["done"] or proc.poll() is None:
            if cancel is not None and cancel.is_set():
                kill_tree(proc, job)
                killed = True
                raise Cancelled("Операция отменена.")
            if time.monotonic() > deadline:
                kill_tree(proc, job)
                killed = True
                raise Problem("Превышено время декодирования аудио.")
            t.join(timeout=0.06)
    finally:
        if not killed:
            if proc.poll() is None:
                kill_tree(proc, job)
            else:
                close_job(job)
        t.join(timeout=2)
    check_cancel(cancel)
    size = state["size"]
    need(
        proc.returncode == 0 and size > 0 and size % (2 * channels) == 0,
        "Ошибка декодирования аудио.",
    )
    return size // (2 * channels), h.hexdigest()


def packet_samples(pkt):
    # RFC 6716, продолжительность пакета в отсчётах 48 кГц.
    need(bool(pkt), "Некорректный пакет Opus.")
    config = pkt[0] >> 3
    frame = (
        (480, 960, 1920, 2880)[config % 4]
        if config < 12
        else (
            (480, 960)[config % 2] if config < 16 else (120, 240, 480, 960)[config % 4]
        )
    )
    code = pkt[0] & 3
    if code == 3:
        need(len(pkt) >= 2, "Некорректный пакет Opus.")
        count = pkt[1] & 63
    else:
        count = 1 if code == 0 else 2
    need(0 < frame * count <= 5760, "Некорректный пакет Opus.")
    return frame * count


def correct_ogg(p, total):
    # FFmpeg может округлять время WebM до миллисекунд. Пакеты не изменяются.
    with p.open("r+b") as handle:
        head = OggPage(handle)
        need(
            bool(head.packets)
            and len(head.packets[0]) >= 12
            and head.packets[0].startswith(b"OpusHead"),
            "Не найден OpusHead.",
        )
        delay = struct.unpack_from("<H", head.packets[0], 10)[0]
        page = OggPage(handle)
        need(
            bool(page.packets) and page.packets[0].startswith(b"OpusTags"),
            "Не найден OpusTags.",
        )
        while not page.complete:
            page = OggPage(handle)
        pos = 0
        while not page.last:
            page = OggPage(handle)
            end = handle.tell()
            need(
                page.complete and not page.continued,
                "Необычная разбивка Ogg. Импорт остановлен.",
            )
            before = pos
            pos += sum(packet_samples(b) for b in page.packets)
            expected = total + delay if page.last else pos
            need(
                before <= expected <= pos,
                "Конец потока Opus не согласуется с числом отсчётов.",
            )
            if page.position != expected:
                page.position = expected
                buf = page.write()
                need(len(buf) == end - page.offset, "Некорректная страница Ogg.")
                handle.seek(page.offset)
                handle.write(buf)
        need(
            handle.tell() == p.stat().st_size, "После потока Ogg найдены лишние данные."
        )


KEYS = {
    "TITLE": "©nam",
    "ARTIST": "©ART",
    "ALBUM": "©alb",
    "ALBUMARTIST": "aART",
    "DATE": "©day",
    "GENRE": "©gen",
    "COMPOSER": "©wrt",
    "COMMENT": "©cmt",
    "TRACKNUMBER": "trkn",
    "DISCNUMBER": "disk",
}


def mpkey(k):
    return KEYS.get(k, "----:com.apple.iTunes:" + k)


EXTRA_FIELDS = {
    "ALBUM": "Альбом",
    "ALBUMARTIST": "Исполнитель альбома",
    "GENRE": "Жанр",
    "COMPOSER": "Композитор",
    "TRACKNUMBER": "Номер трека",
    "DISCNUMBER": "Номер диска",
    "DATE": "Год",
    "YOUTUBE_UPLOAD_DATE": "Загрузка (ГГГГММДД)",
    "ORIGINAL_TITLE": "Исходное название",
    "COMMENT": "Комментарий",
}


def suggested_tags(meta):
    def text(*keys):
        for key in keys:
            value = meta.get(key)
            if isinstance(value, list):
                value = ", ".join(
                    x.strip() for x in value if isinstance(x, str) and x.strip()
                )
            if isinstance(value, str) and value.strip():
                return " ".join(value.strip().splitlines())
        return ""

    return make_tags(
        meta,
        text("track", "title"),
        text("artists", "artist", "creator", "channel", "uploader"),
    )


def validate_edits(edits):
    result = {}
    for key, raw in (edits or {}).items():
        need(key in EXTRA_FIELDS, "Это поле определяется ссылкой на видео.")
        value = raw.strip()
        need(
            not re.search(r"[\x00-\x1f]", value),
            EXTRA_FIELDS[key] + " содержит управляющий символ.",
        )
        if value:
            if key == "DATE":
                need(
                    re.fullmatch(r"[0-9]{4}", value) and value != "0000",
                    "Укажите год четырьмя цифрами.",
                )
            if key in ("DISCNUMBER", "TRACKNUMBER"):
                need(
                    re.fullmatch(r"[0-9]{1,5}", value) and 1 <= int(value) <= 65535,
                    EXTRA_FIELDS[key] + " должен быть от 1 до 65535.",
                )
                value = str(int(value))
            if key == "YOUTUBE_UPLOAD_DATE":
                try:
                    if not re.fullmatch(r"[0-9]{8}", value):
                        raise ValueError
                    datetime.strptime(value, "%Y%m%d")
                except ValueError:
                    raise Problem("Укажите дату загрузки в формате ГГГГММДД.") from None
        result[key] = value
    return result


def validate_field(key, raw):
    try:
        validate_edits({key: raw})
        return None
    except Problem as exc:
        return str(exc)


def make_tags(meta, title, artist, edits=None):
    vid = meta["id"]
    url = "https://www.youtube.com/watch?v=" + vid
    t = {
        "TITLE": title,
        "ARTIST": artist,
        "PURL": url,
        "COMMENT": url,
        "YOUTUBE_ID": vid,
    }

    def add(key, value):
        if isinstance(value, str):
            clean = re.sub(r"[\x00-\x1f]+", " ", " ".join(value.strip().splitlines())).strip()
            if clean:
                t[key] = clean

    add("ORIGINAL_TITLE", meta.get("track") or meta.get("title"))
    add("ALBUM", meta.get("album"))
    add("ALBUMARTIST", meta.get("album_artist"))
    add("COMPOSER", meta.get("composer"))
    add("GENRE", meta.get("genre") or (meta.get("categories") or [None])[0])
    add("YOUTUBE_UPLOAD_DATE", meta.get("upload_date"))
    year = str(
        meta.get("release_year")
        or meta.get("release_date")
        or meta.get("upload_date")
        or ""
    )[:4]
    if re.fullmatch(r"[0-9]{4}", year) and year != "0000":
        t["DATE"] = year
    for k, key in [("TRACKNUMBER", "track_number"), ("DISCNUMBER", "disc_number")]:
        value = str(meta.get(key))
        if re.fullmatch(r"[0-9]{1,5}", value) and 0 < int(value) < 65536:
            t[k] = str(int(value))
    for key, value in validate_edits(edits).items():
        if value:
            t[key] = value
        else:
            t.pop(key, None)
    return t


def add_tags(p, t, img):
    raw = img.read_bytes()
    with Image.open(img) as im:
        im.load()
        img_fmt = (im.format or "").upper()
        pic_w, pic_h = im.size
    is_jpeg = img_fmt == "JPEG"
    if p.suffix == ".opus":
        a = OggOpus(p)
        for k, v in t.items():
            a[k] = [v]
        pic = Picture()
        pic.type = 3
        pic.desc = "Cover (front)"
        pic.mime = "image/jpeg" if is_jpeg else "image/png"
        pic.width, pic.height = pic_w, pic_h
        pic.depth = 24
        pic.data = raw
        a["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
    else:
        a = MP4(p)
        if a.tags is None:
            a.add_tags()
        for k, v in t.items():
            key = mpkey(k)
            if key in ("disk", "trkn"):
                a[key] = [(int(v), 0)]
            elif key.startswith("----"):
                a[key] = [MP4FreeForm(v.encode("utf-8"))]
            else:
                a[key] = [v]
        if "covr" not in a:
            a["covr"] = [
                MP4Cover(
                    raw,
                    imageformat=MP4Cover.FORMAT_JPEG
                    if is_jpeg
                    else MP4Cover.FORMAT_PNG,
                )
            ]
    a.save()


def verify_tags(p, t, raw):
    if p.suffix == ".opus":
        a = OggOpus(p)
        need(all(a.get(k) == [v] for k, v in t.items()), "Ошибка записи тегов Opus.")
        picture = Picture(base64.b64decode(a["metadata_block_picture"][0]))
        need(
            picture.type == 3 and picture.data == raw,
            "Не удалось проверить обложку Opus.",
        )
    else:
        a = MP4(p)
        for k, v in t.items():
            value = a[mpkey(k)][0]
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            elif isinstance(value, tuple):
                value = str(value[0])
            need(value == v, "Ошибка записи тега " + k)
        need(bytes(a["covr"][0]) == raw, "Не удалось проверить обложку M4A.")


def prepare(
    meta,
    fmt,
    src,
    image,
    title,
    artist,
    folder,
    status,
    edits=None,
    *,
    progress=None,
    cancel=None,
):
    check_cancel(cancel)
    status("Сверяю аудиопоток и готовлю обложку…")
    if progress:
        progress(74)
    folder.mkdir(parents=True, exist_ok=True)
    s = info(src, cancel=cancel)
    stream = audio_stream(s)
    codec = stream["codec_name"]
    need(
        codec in ("opus", "aac") and len(s["streams"]) == 1,
        "Получен неожиданный формат.",
    )
    rate = int(stream["sample_rate"])
    channels = stream["channels"]
    need(
        (fmt["acodec"] == "opus") == (codec == "opus")
        and (not fmt.get("audio_channels") or channels == fmt["audio_channels"]),
        "Параметры полученного аудио отличаются от выбранных.",
    )
    total, h = pcm(src, channels, cancel=cancel)
    duration = total / rate
    need(
        meta.get("duration") and abs(meta["duration"] - duration) < 2,
        "Длительность не совпадает с роликом.",
    )
    tags = make_tags(meta, title, artist, edits)
    target = folder / ("track.opus" if codec == "opus" else "track.m4a")
    img = image
    img_fmt = ""
    try:
        with Image.open(image) as im:
            im.load()
            img_fmt = (im.format or "").upper()
    except Exception:
        img_fmt = ""
    if img_fmt not in ("JPEG", "PNG"):
        img = folder / "cover.png"
        ff("-i", image, "-frames:v", "1", "-pix_fmt", "rgb24", "-n", img, cancel=cancel)
    with Image.open(img) as im:
        im.load()
        w, ht = im.size
    need(w > 0 and ht > 0, "Обложка не читается.")
    status("Переношу звук без перекодирования, записываю теги…")
    check_cancel(cancel)
    if progress:
        progress(80)
    args = ["-i", src]
    if codec == "aac":
        args += [
            "-i",
            img,
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-disposition:v:0",
            "attached_pic",
        ]
    else:
        args += ["-map", "0:a:0"]
    ff(
        *args,
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c",
        "copy",
        "-n",
        target,
        cancel=cancel,
    )
    add_tags(target, tags, img)
    if codec == "opus":
        correct_ogg(target, total)
    status("Проверяю звук, метаданные и встроенную обложку…")
    check_cancel(cancel)
    if progress:
        progress(88)
    out = info(target, cancel=cancel)
    a = audio_stream(out)
    need(
        a["codec_name"] == codec
        and int(a["sample_rate"]) == rate
        and a["channels"] == channels
        and ("ogg" if codec == "opus" else "m4a")
        in out["format"]["format_name"].split(","),
        "Неверный контейнер или параметры звука.",
    )
    pics = [s for s in out["streams"] if s["disposition"]["attached_pic"]]
    need(
        len(pics) == 1 and (pics[0]["width"], pics[0]["height"]) == (w, ht),
        "ffprobe не распознал обложку.",
    )
    cover = ff(
        "-i",
        target,
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-f",
        "image2pipe",
        "-",
        cancel=cancel,
    )
    need(cover == img.read_bytes(), "Извлечённая обложка не совпадает с исходной.")
    with Image.open(io.BytesIO(cover)) as check_im:
        check_im.load()
    verify_tags(target, tags, cover)
    stream_hash = packets(src, cancel=cancel)
    need(
        stream_hash == packets(target, cancel=cancel)
        and pcm(target, channels, cancel=cancel) == (total, h),
        "Звук изменился при упаковке. Файл отклонён.",
    )
    mf = File(target)
    bitrate = (
        a.get("bit_rate")
        or out.get("format", {}).get("bit_rate")
        or getattr(getattr(mf, "info", None), "bitrate", 0)
    )
    data = dict(
        title=title,
        artist=artist,
        youtube_id=meta["id"],
        url=tags["PURL"],
        tags=tags,
        format_id=fmt["format_id"],
        codec=codec,
        duration=round(duration, 6),
        sample_rate=rate,
        channels=channels,
        bitrate=int(bitrate or 0),
        cover=f"{w}×{ht}",
        cover_sha256=digest(img),
        audio_packets_sha256=stream_hash,
        pcm_sha256=h,
        sha256=digest(target),
        verified=True,
    )
    return target, data


def stamp(f):
    return [f.stat().st_size, f.stat().st_mtime_ns]


def technical(p, *, cancel=None):
    q = info(p, cancel=cancel)
    a = audio_stream(q)
    cover = next(
        (
            str(im["width"]) + "×" + str(im["height"])
            for im in q["streams"]
            if im.get("disposition", {}).get("attached_pic")
        ),
        "",
    )
    bitrate = a.get("bit_rate") or q.get("format", {}).get("bit_rate") or 0
    if not bitrate:
        try:
            mf = File(p)
            bitrate = getattr(getattr(mf, "info", None), "bitrate", 0)
        except Exception:
            bitrate = 0
    return dict(
        codec=a["codec_name"],
        duration=float(a.get("duration") or q["format"].get("duration", 0)),
        channels=a["channels"],
        sample_rate=int(a["sample_rate"]),
        bitrate=int(bitrate or 0),
        cover=cover,
    )


def scan_path(p, checksum, *, cancel=None):
    try:
        a = File(p, easy=True)
    except Exception:
        a = None

    def get(key):
        return (a.get(key) or [""])[0] if a is not None else ""

    vid = ""
    for key in ("youtube_id", "purl", "website", "comment"):
        try:
            vid = youtube_id(get(key))
            break
        except (Problem, KeyError, ValueError):
            pass
    if not vid and p.suffix.lower() == ".m4a":
        with contextlib.suppress(Exception):
            v = MP4(p).get(mpkey("YOUTUBE_ID"))
            if v:
                vid = bytes(v[0]).decode("utf-8")
    tech = technical(p, cancel=cancel)
    return dict(
        sha256=checksum,
        pcm_sha256=pcm(p, tech["channels"], cancel=cancel)[1],
        youtube_id=vid,
        title=get("title"),
        artist=get("artist"),
        **tech,
    )


@contextlib.contextmanager
def lock(folder):
    import msvcrt

    Path(folder).mkdir(parents=True, exist_ok=True)
    with (Path(folder) / "import.lock").open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise Problem("Уже выполняется операция. Дождитесь её окончания.")
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def folder_state(folder):
    folder = Path(folder).resolve()
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(folder)))).hexdigest()[:24]
    return DATA / "libraries" / key


def publish(tmp, end, checksum, *, prefix=".music-", cancel=None):
    # Копируем рядом с местом назначения, даже если кэш на другом диске.
    # В Windows rename внутри одного каталога не заменяет существующий файл.
    check_cancel(cancel)
    partial = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=end.parent, prefix=prefix, suffix=".part", delete=False
        ) as out:
            partial = Path(out.name)
            with tmp.open("rb") as src:
                while chunk := src.read(1024 * 1024):
                    check_cancel(cancel)
                    out.write(chunk)
        need(
            digest(partial, cancel=cancel) == checksum,
            "Копия не прошла проверку. Повторите сохранение.",
        )
        # Точка невозврата: последняя проверка отмены строго до атомарного rename.
        check_cancel(cancel)
        partial.rename(end)
        partial = None
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


class Library:
    def __init__(self, music=HOME, state=None):
        self.music = Path(music).resolve()
        self.state = folder_state(self.music) if state is None else Path(state)
        self.manifest = self.state / "manifest.json"
        self.cache = self.state / "cache"
        self.log = self.state / "tracks.csv"

    def save(self, items):
        write_json(
            self.manifest,
            {"library": str(self.music), "count": len(items), "items": items},
        )
        buf = io.StringIO(newline="")
        out = csv.writer(buf, delimiter=";")
        out.writerow(
            [
                "Файл",
                "Название",
                "Исполнитель",
                "YouTube",
                "Кодек",
                "Частота Гц",
                "Каналы",
                "Битрейт бит/с",
                "Секунды",
                "Обложка",
                "SHA-256",
            ]
        )
        def csv_safe(v):
            if isinstance(v, str) and (
                v.startswith(("\t", "\r", "\n"))
                or v.lstrip(" \t\r\n").startswith(("=", "+", "-", "@"))
            ):
                return "'" + v
            return v

        for row in items:
            out.writerow(
                [
                    csv_safe(v)
                    for v in (
                        row.get(k, "")
                        for k in (
                            "file",
                            "title",
                            "artist",
                            "url",
                            "codec",
                            "sample_rate",
                            "channels",
                            "bitrate",
                            "duration",
                            "cover",
                            "sha256",
                        )
                    )
                ]
            )
        try:
            atomic(self.log, buf.getvalue().encode("utf-8-sig"))
        except PermissionError:
            return False
        return True

    def snapshot(self):
        need(self.music.is_dir(), "Папка библиотеки не найдена: " + str(self.music))
        return {
            p.name: stamp(p)
            for p in self.music.iterdir()
            if p.is_file() and p.suffix.lower() in FORMATS
        }

    def folder_summary(self):
        """Fast UI-friendly folder summary without per-file stat() calls."""
        stems = set()
        files = set()
        try:
            with os.scandir(self.music) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext in FORMATS:
                        files.add(entry.name)
                        stems.add(Path(entry.name).stem.casefold())
        except OSError:
            return set(), {}, 0
        by_vid = {}
        manifest = read_json(self.manifest, {})
        for row in manifest.get("items", []):
            if isinstance(row, dict):
                vid = row.get("youtube_id")
                name = row.get("file")
                if vid and name and name in files:
                    by_vid[vid] = name
        return stems, by_vid, len(files)

    def track_count(self):
        return self.folder_summary()[2]

    def find_duplicate(self, vid, *, by_vid=None):
        if not vid:
            return None
        if by_vid is not None:
            return by_vid.get(vid)
        manifest = read_json(self.manifest, {})
        for row in manifest.get("items", []):
            if isinstance(row, dict) and row.get("youtube_id") == vid:
                name = row.get("file") or ""
                if name and (self.music / name).is_file():
                    return name
        return None

    def preview_filename(self, title, artist="", ext=".opus", *, occupied=None):
        t = (title or "").strip()
        if not t:
            return "", None
        try:
            stem = filename(t)
        except Problem as exc:
            return "", str(exc)
        if occupied is None:
            occupied = self.folder_summary()[0]
        if stem.casefold() in occupied:
            a = (artist or "").strip()
            if a:
                try:
                    stem = filename(t + " [" + a + "]")
                except Problem as exc:
                    return "", str(exc)
            if stem.casefold() in occupied:
                return stem + ext, "Такое имя файла уже занято. Уточните название."
        return stem + ext, None

    def index(self, status=print, *, cancel=None):
        check_cancel(cancel)
        self.state.mkdir(parents=True, exist_ok=True)
        status("Сверяю файлы в выбранной папке…")
        view = self.snapshot()
        manifest = read_json(self.manifest, {})
        raw_old = manifest.get("items", []) if isinstance(manifest, dict) else []
        old = [
            r
            for r in raw_old
            if isinstance(r, dict) and r.get("file") and r.get("sha256")
        ]
        by_name = {r["file"]: r for r in old}
        by_hash = {r["sha256"]: r for r in old}
        by_pcm = {
            r["pcm_sha256"]: r
            for r in by_hash.values()
            if r.get("youtube_id") and r.get("pcm_sha256")
        }
        items = []
        for name, st in sorted(view.items(), key=lambda x: x[0].casefold()):
            check_cancel(cancel)
            p = self.music / name
            row = by_name.get(name)
            if not row or row.get("stamp") != st:
                checksum = digest(p)
                row = by_hash.get(checksum)
                if not row:
                    try:
                        row = scan_path(p, checksum, cancel=cancel)
                    except Cancelled:
                        raise
                    except (Problem, OSError, ValueError, KeyError):
                        row = dict(sha256=checksum, unreadable=True)
            prev = by_pcm.get(row.get("pcm_sha256"))
            if prev and not row.get("youtube_id"):
                row = {
                    **{
                        k: prev[k]
                        for k in (
                            "codec",
                            "duration",
                            "sample_rate",
                            "channels",
                            "bitrate",
                            "cover",
                        )
                        if k in prev
                    },
                    **row,
                    "youtube_id": prev["youtube_id"],
                }
            if not row.get("codec") and not row.get("unreadable"):
                try:
                    row = {**row, **technical(p, cancel=cancel)}
                except Cancelled:
                    raise
                except (Problem, OSError, ValueError, KeyError):
                    row = dict(row, unreadable=True)
            row = dict(row, file=name, stamp=st)
            if row.get("youtube_id"):
                row["url"] = "https://www.youtube.com/watch?v=" + row["youtube_id"]
            items.append(row)
        self.save(items)
        return items, view

    def add(
        self,
        url,
        title,
        artist,
        status=print,
        *,
        edits=None,
        snapshot=None,
        progress=None,
        cancel=None,
    ):
        check_cancel(cancel)
        if progress:
            progress(3)
        vid = youtube_id(url)
        edits = validate_edits(edits)
        title = field(title)
        artist = field(artist)
        stem = filename(title)
        self.state.mkdir(parents=True, exist_ok=True)
        with lock(self.state):
            items, view = (
                self.index(status, cancel=cancel)
                if cancel is not None
                else self.index(status)
            )
            if progress:
                progress(10)
            occupied = {Path(f).stem.casefold() for f in view}
            for r in items:
                if vid == r.get("youtube_id"):
                    raise Problem("Этот ролик уже есть в библиотеке — " + r["file"])
                if (
                    title.casefold() == r.get("title", "").casefold()
                    and artist.casefold() == r.get("artist", "").casefold()
                ):
                    raise Problem(
                        "Уже есть "
                        + r["file"]
                        + ". Для другой версии уточните название."
                    )
            if stem.casefold() in occupied:
                stem = filename(title + " [" + artist + "]")
            need(
                stem.casefold() not in occupied,
                "Такое имя файла уже занято. Уточните название версии.",
            )
            if progress is None and cancel is None:
                meta, fmt, src, img = fetch(vid, self.cache, status, snapshot)
            else:
                meta, fmt, src, img = fetch(
                    vid,
                    self.cache,
                    status,
                    snapshot,
                    progress=progress,
                    cancel=cancel,
                )
            stage = src.parent / uuid.uuid4().hex
            try:
                tmp, data = prepare(
                    meta,
                    fmt,
                    src,
                    img,
                    title,
                    artist,
                    stage,
                    status,
                    edits,
                    progress=progress,
                    cancel=cancel,
                )
                check_cancel(cancel)
                for x in items:
                    if x.get("pcm_sha256") and x["pcm_sha256"] == data["pcm_sha256"]:
                        raise Problem("Такая запись уже есть — " + x["file"])
                end = self.music / (stem + tmp.suffix)
                need(
                    self.snapshot() == view and not end.exists(),
                    "Содержимое папки изменилось. Повторите добавление.",
                )
                if progress:
                    progress(95)
                data.update(file=end.name, stamp=stamp(tmp))
                write_json(stage / "verified.json", data)
                publish(tmp, end, data["sha256"])
                try:
                    need(
                        digest(end) == data["sha256"],
                        "Контрольная сумма после переноса изменилась.",
                    )
                    data["stamp"] = stamp(end)
                    csv_ok = self.save(items + [data])
                except Exception:
                    if end.exists() and digest(end) == data["sha256"] and tmp.is_file():
                        end.unlink()
                    raise
                # Удаляем проверенные служебные копии и неполные остатки текущего импорта.
                cache_root = self.cache.resolve()
                for f in [src, img]:
                    if f.is_file() and f.resolve().is_relative_to(cache_root):
                        with contextlib.suppress(OSError):
                            f.unlink()
                if src.parent.resolve().is_relative_to(cache_root):
                    for leftover in src.parent.glob("incomplete-*"):
                        with contextlib.suppress(OSError):
                            leftover.unlink()
            finally:
                with contextlib.suppress(OSError):
                    if stage.resolve().is_relative_to(self.cache.resolve()):
                        shutil.rmtree(stage, ignore_errors=True)
                with contextlib.suppress(OSError):
                    if src.parent.is_dir() and not any(src.parent.iterdir()):
                        src.parent.rmdir()
                with contextlib.suppress(OSError):
                    vid_dir = self.cache / vid
                    if vid_dir.is_dir() and not any(vid_dir.iterdir()):
                        vid_dir.rmdir()
            if progress:
                progress(100)
            return data, len(items) + 1, csv_ok


def friendly(e):
    if isinstance(e, Problem):
        return str(e)
    if isinstance(e, PermissionError):
        return "Файл занят или закрыт для записи. Закройте его и повторите."
    if isinstance(e, OSError) and e.errno == 28:
        return "Недостаточно места на диске."
    return (
        "Добавление остановлено ("
        + type(e).__name__
        + "). Проверьте ссылку и доступ к папке."
    )
