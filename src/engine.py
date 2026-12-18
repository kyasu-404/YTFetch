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
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from packages import environment
from releases import DATA, HIDDEN, Problem
from releases import ROOT as HOME
from runtime import Runtime

from mutagen import File
from mutagen.flac import Picture
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus
from PIL import Image

runtime = Runtime("auto")
FORMATS = {".opus", ".m4a", ".mp3", ".flac", ".ogg", ".wav", ".aac", ".webm"}


def need(ok, message):
    if not ok:
        raise Problem(message)


def read_json(p, default=None):
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8-sig"))


def atomic(p, data):
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(p)


def write_json(p, obj):
    atomic(p, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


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
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", name):
        name = "_" + name
    return name


def executable(name):
    return str(runtime.paths[name])


def command(args, timeout=180):
    try:
        proc = sp.run(
            [executable(args[0]), *map(str, args[1:])],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            timeout=timeout,
            creationflags=HIDDEN,
            cwd=DATA,
            env=environment(),
        )
    except sp.TimeoutExpired:
        raise Problem("Превышено время ожидания " + args[0] + ". Повторите попытку.")
    if proc.returncode:
        # Не записывать сырые сообщения, URL потоков или данные авторизации.
        err = proc.stderr.decode("utf-8", "replace").lower()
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
            ("requested format", "Выбранный аудиопоток недоступен. Повторите попытку."),
            ("no space", "На диске закончилось место."),
            ("timed out", "Нет ответа от сервера. Повторите попытку."),
        ]:
            if key in err:
                raise Problem(msg)
        raise Problem(
            f"{args[0]} завершился с ошибкой {proc.returncode}. Проверьте доступность видео и программы."
        )
    return proc.stdout


def yt(params, url, timeout=600):
    return command(
        [
            "yt-dlp",
            *runtime.flags(),
            "--no-playlist",
            "--no-progress",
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
    )


def choose(formats):
    choices = []
    for f in formats:
        codec = f.get("acodec") or ""
        if f.get("vcodec") != "none" or f.get("has_drm"):
            continue
        if not (codec == "opus" or codec.startswith(("mp4a", "aac"))):
            continue
        if not re.fullmatch(r"[\w.-]+", f["format_id"]):
            continue
        rate = f.get("abr") or f.get("tbr") or 0
        note = (f.get("format_note") or "").lower()
        lang = f.get("language_preference") or 0
        orig = "original" in note or lang >= 10
        drc = "drc" in f["format_id"] or "drc" in note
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


def read_metadata(vid, timeout=600):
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
        )
    )
    need(
        meta.get("id") == vid
        and not meta.get("is_live")
        and meta.get("live_status") not in ("is_live", "is_upcoming"),
        "Для добавления нужен завершённый ролик с этим ID.",
    )
    return meta


def preview(vid):
    with runtime.server(lambda _: None):
        return time.monotonic(), read_metadata(vid, timeout=45)


def fetch(vid, cache, status, snapshot=None):
    url = "https://www.youtube.com/watch?v=" + vid
    with runtime.server(status):
        status("Проверяю доступные аудиопотоки…")
        if (
            snapshot
            and snapshot[1].get("id") == vid
            and time.monotonic() - snapshot[0] < 300
        ):
            meta = snapshot[1]
        else:
            meta = read_metadata(vid)
        fmt = choose(meta.get("formats", []))
        ext = fmt["ext"]
        code = fmt["format_id"]
        need(
            ext in ("webm", "m4a", "mp4", "ogg", "opus", "aac"),
            "Неподдерживаемый контейнер аудио.",
        )
        status(f"Загружаю {fmt['acodec']} и обложку…")
        folder = cache / vid / (code + "_" + str(int(fmt.get("filesize") or 0)))
        folder.mkdir(parents=True, exist_ok=True)
        template = str(folder).replace("%", "%%") + "/source.%(ext)s"
        src = folder / ("source." + ext)
        for retry in range(2):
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
            folder / ("source." + x) for x in ("webp", "jpg", "png", "jpeg", "avif")
        ]
        cover = next((x for x in images if x.is_file() and x.stat().st_size > 0), None)
        need(cover, "Не получена обложка ролика. Файл в библиотеку не добавлен.")
        return meta, fmt, src, cover


def ff(*args):
    return command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args], 600)


def info(p):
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
            ]
        )
    )


def audio_stream(probe):
    audio = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    need(len(audio) == 1, "Ожидалась одна аудиодорожка.")
    return audio[0]


def packets(p):
    h = ff("-i", p, "-map", "0:a:0", "-c:a", "copy", "-f", "hash", "-").decode().strip()
    need(h.startswith("SHA256="), "Не удалось проверить аудиопакеты.")
    return h[7:]


def pcm(p, channels):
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
    )
    h = hashlib.sha256()
    size = 0
    try:
        while piece := proc.stdout.read(262144):
            h.update(piece)
            size += len(piece)
        need(
            proc.wait() == 0 and size > 0 and size % (2 * channels) == 0,
            "Ошибка декодирования аудио.",
        )
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return size // (2 * channels), h.hexdigest()


def packet_samples(pkt):
    # RFC 6716, продолжительность пакета в отсчётах 48 кГц.
    config = pkt[0] >> 3
    frame = (
        (480, 960, 1920, 2880)[config % 4]
        if config < 12
        else (
            (480, 960)[config % 2] if config < 16 else (120, 240, 480, 960)[config % 4]
        )
    )
    code = pkt[0] & 3
    count = 1 if code == 0 else 2 if code < 3 else pkt[1] & 63
    need(0 < frame * count <= 5760, "Некорректный пакет Opus.")
    return frame * count


def correct_ogg(p, total):
    # FFmpeg может округлять время WebM до миллисекунд. Пакеты не изменяются.
    with p.open("r+b") as handle:
        head = OggPage(handle)
        need(head.packets[0].startswith(b"OpusHead"), "Не найден OpusHead.")
        delay = struct.unpack_from("<H", head.packets[0], 10)[0]
        page = OggPage(handle)
        need(page.packets[0].startswith(b"OpusTags"), "Не найден OpusTags.")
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
        if isinstance(value, str) and value.strip():
            t[key] = value.strip()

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
    if year.isdigit() and len(year) == 4:
        t["DATE"] = year
    for k, key in [("TRACKNUMBER", "track_number"), ("DISCNUMBER", "disc_number")]:
        value = str(meta.get(key))
        if value.isdigit() and 0 < int(value) < 65536:
            t[k] = str(int(value))
    for key, value in validate_edits(edits).items():
        if value:
            t[key] = value
        else:
            t.pop(key, None)
    return t


def add_tags(p, t, img):
    raw = img.read_bytes()
    if p.suffix == ".opus":
        a = OggOpus(p)
        for k, v in t.items():
            a[k] = [v]
        pic = Picture()
        pic.type = 3
        pic.desc = "Cover (front)"
        pic.mime = "image/jpeg" if img.suffix in (".jpg", ".jpeg") else "image/png"
        with Image.open(img) as im:
            pic.width, pic.height = im.size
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
                    imageformat=MP4Cover.FORMAT_PNG
                    if img.suffix == ".png"
                    else MP4Cover.FORMAT_JPEG,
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


def prepare(meta, fmt, src, image, title, artist, folder, status, edits=None):
    status("Сверяю аудиопоток и готовлю обложку…")
    folder.mkdir(parents=True, exist_ok=True)
    s = info(src)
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
    total, h = pcm(src, channels)
    duration = total / rate
    need(
        meta.get("duration") and abs(meta["duration"] - duration) < 2,
        "Длительность не совпадает с роликом.",
    )
    tags = make_tags(meta, title, artist, edits)
    target = folder / ("track.opus" if codec == "opus" else "track.m4a")
    img = image
    if image.suffix not in (".jpg", ".jpeg", ".png"):
        img = folder / "cover.png"
        ff("-i", image, "-frames:v", "1", "-pix_fmt", "rgb24", "-n", img)
    with Image.open(img) as im:
        im.load()
        w, ht = im.size
    need(w > 0 and ht > 0, "Обложка не читается.")
    status("Переношу звук без перекодирования, записываю теги…")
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
    ff(*args, "-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy", "-n", target)
    add_tags(target, tags, img)
    if codec == "opus":
        correct_ogg(target, total)
    status("Проверяю звук, метаданные и встроенную обложку…")
    out = info(target)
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
    cover = ff("-i", target, "-map", "0:v:0", "-c:v", "copy", "-f", "image2pipe", "-")
    need(cover == img.read_bytes(), "Извлечённая обложка не совпадает с исходной.")
    Image.open(io.BytesIO(cover)).load()
    verify_tags(target, tags, cover)
    stream_hash = packets(src)
    need(
        stream_hash == packets(target) and pcm(target, channels) == (total, h),
        "Звук изменился при упаковке. Файл отклонён.",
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
        bitrate=int(a.get("bit_rate") or File(target).info.bitrate),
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


def technical(p):
    q = info(p)
    a = audio_stream(q)
    cover = next(
        (
            str(im["width"]) + "×" + str(im["height"])
            for im in q["streams"]
            if im.get("disposition", {}).get("attached_pic")
        ),
        "",
    )
    bitrate = a.get("bit_rate") or getattr(File(p).info, "bitrate", 0)
    return dict(
        codec=a["codec_name"],
        duration=float(a.get("duration") or q["format"].get("duration", 0)),
        channels=a["channels"],
        sample_rate=int(a["sample_rate"]),
        bitrate=int(bitrate or 0),
        cover=cover,
    )


def scan_path(p, checksum):
    a = File(p, easy=True)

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
        v = MP4(p).get(mpkey("YOUTUBE_ID"))
        if v:
            vid = bytes(v[0]).decode("utf-8")
    tech = technical(p)
    return dict(
        sha256=checksum,
        pcm_sha256=pcm(p, tech["channels"])[1],
        youtube_id=vid,
        title=get("title"),
        artist=get("artist"),
        **tech,
    )


@contextlib.contextmanager
def lock(folder):
    import msvcrt

    with (folder / "import.lock").open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise Problem("Уже выполняется добавление. Дождитесь его окончания.")
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def folder_state(folder):
    folder = Path(folder).resolve()
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(folder)))).hexdigest()[:24]
    return DATA / "libraries" / key


def publish(tmp, end, checksum):
    # Копируем рядом с местом назначения, даже если кэш на другом диске.
    # В Windows rename внутри одного каталога не заменяет существующий файл.
    partial = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=end.parent, prefix=".music-", suffix=".part", delete=False
        ) as out:
            partial = Path(out.name)
            with tmp.open("rb") as src:
                shutil.copyfileobj(src, out)
        need(
            digest(partial) == checksum,
            "Копия не прошла проверку. Повторите сохранение.",
        )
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
        for row in items:
            out.writerow(
                [
                    (
                        "'" + v
                        if isinstance(v, str) and v.startswith(("=", "+", "-", "@"))
                        else v
                    )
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

    def index(self, status=print):
        self.state.mkdir(parents=True, exist_ok=True)
        status("Сверяю файлы в выбранной папке…")
        view = self.snapshot()
        old = read_json(self.manifest, {}).get("items", [])
        by_name = {r["file"]: r for r in old}
        by_hash = {r["sha256"]: r for r in old}
        by_pcm = {
            r["pcm_sha256"]: r
            for r in by_hash.values()
            if r.get("youtube_id") and r.get("pcm_sha256")
        }
        items = []
        for name, st in sorted(view.items(), key=lambda x: x[0].casefold()):
            p = self.music / name
            row = by_name.get(name)
            if not row or row.get("stamp") != st:
                checksum = digest(p)
                row = by_hash.get(checksum)
                if not row:
                    row = scan_path(p, checksum)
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
            if not row.get("codec"):
                row = {**row, **technical(p)}
            row = dict(row, file=name, stamp=st)
            if row.get("youtube_id"):
                row["url"] = "https://www.youtube.com/watch?v=" + row["youtube_id"]
            items.append(row)
        self.save(items)
        return items, view

    def add(self, url, title, artist, status=print, *, edits=None, snapshot=None):
        vid = youtube_id(url)
        edits = validate_edits(edits)
        title = field(title)
        artist = field(artist)
        stem = filename(title)
        self.state.mkdir(parents=True, exist_ok=True)
        with lock(self.state):
            items, view = self.index(status)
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
            meta, fmt, src, img = fetch(vid, self.cache, status, snapshot)
            stage = src.parent / uuid.uuid4().hex
            tmp, data = prepare(
                meta, fmt, src, img, title, artist, stage, status, edits
            )
            for x in items:
                if x["pcm_sha256"] == data["pcm_sha256"]:
                    raise Problem("Такая запись уже есть — " + x["file"])
            end = self.music / (stem + tmp.suffix)
            need(
                self.snapshot() == view and not end.exists(),
                "Содержимое папки изменилось. Повторите добавление.",
            )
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
            # Удаляем только проверенные служебные копии текущего импорта.
            for f in [src, img, stage / "cover.png", tmp]:
                if f.is_file() and f.resolve().is_relative_to(self.cache.resolve()):
                    with contextlib.suppress(OSError):
                        f.unlink()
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
