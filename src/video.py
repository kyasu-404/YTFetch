"""Анализ видеопотоков YouTube, выбор качества/формата без перекодирования и безопасное именование."""

import contextlib
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import time
import unicodedata
import uuid

import engine

VIDEO_FORMATS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
QUALITY_UP_TO_1080 = "up_to_1080p"
QUALITY_MAX = "max"
FORMAT_MP4 = "mp4"
FORMAT_MKV = "mkv"
FORMAT_LABELS = {
    FORMAT_MP4: "MP4 · совместимость",
    FORMAT_MKV: "MKV · исходное качество",
}

_HDR_TRANSFERS = ("smpte2084", "pq", "arib-std-b67", "hlg")
_RESERVED_WIN_RE = re.compile(
    r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\s*\..*)?"
)
_SAFE_CHARS = str.maketrans('\\/:*?"<>|', "＼／：＊？＂＜＞｜")


@dataclass(frozen=True)
class StreamCandidate:
    video_format_id: str
    audio_format_id: str | None
    width: int
    height: int
    short_side: int
    fps: int | None
    vcodec: str
    acodec: str | None
    is_hdr: bool
    is_muxed: bool
    has_audio: bool
    approx_bytes: int | None
    container: str


@dataclass(frozen=True)
class QualityTier:
    short_side: int
    width: int
    height: int
    is_vertical: bool
    mp4: StreamCandidate | None
    mkv: StreamCandidate


@dataclass(frozen=True)
class VideoCatalog:
    video_id: str
    title: str
    duration: float | None
    is_vertical: bool
    has_any_audio: bool
    tiers: tuple[QualityTier, ...]


@dataclass(frozen=True)
class ConflictChoice:
    label: str
    quality_pref: str
    format_pref: str


@dataclass(frozen=True)
class ResolutionConflict:
    reason: str
    message: str
    choices: tuple[ConflictChoice, ...]


@dataclass(frozen=True)
class VideoPlan:
    tier: QualityTier
    candidate: StreamCandidate
    notice: str | None
    summary_line: str
    tier_tag: str


def _vcodec_family(raw):
    val = (raw or "").strip().lower()
    if val.startswith(("avc1", "avc3", "h264")):
        return "h264"
    if val.startswith(("vp9", "vp09")):
        return "vp9"
    if val.startswith(("av01", "av1")):
        return "av1"
    return "other"


def _acodec_family(raw):
    val = (raw or "").strip().lower()
    if val == "opus":
        return "opus"
    if val.startswith(("mp4a", "aac")):
        return "aac"
    return "other"


def is_hdr_format(fmt):
    """Определяет HDR строго по dynamic_range и характеристикам передачи цвета.
    Профиль vp09.02 означает 10/12-битный цвет и сам по себе не является признаком HDR.
    """
    if not isinstance(fmt, dict):
        return False
    dyn = fmt.get("dynamic_range")
    if isinstance(dyn, str) and dyn.strip():
        return dyn.strip().upper() != "SDR"
    for key in ("color_transfer", "transfer_characteristics"):
        val = fmt.get(key)
        if isinstance(val, str):
            low = val.strip().lower()
            if any(marker in low for marker in _HDR_TRANSFERS):
                return True
    return False


def _stream_size(fmt):
    for key in ("filesize", "filesize_approx"):
        raw = fmt.get(key)
        if isinstance(raw, (int, float)) and raw > 0:
            return int(raw)
    return None


def _stream_fps(fmt):
    raw = fmt.get("fps")
    if isinstance(raw, (int, float)) and raw > 0:
        return int(round(float(raw)))
    return None


def _safe_choose_audio(formats, *, allowed_codecs=None):
    try:
        return engine.choose(formats, allowed_codecs=allowed_codecs)
    except engine.Problem:
        return None


def _combine_sizes(video_fmt, audio_fmt):
    v_size = _stream_size(video_fmt)
    if v_size is None:
        return None
    if audio_fmt is None:
        return v_size
    a_size = _stream_size(audio_fmt)
    if a_size is None:
        return None
    return v_size + a_size


def _make_candidate(vfmt, afmt, *, container, is_muxed, has_audio):
    w = int(vfmt["width"])
    h = int(vfmt["height"])
    return StreamCandidate(
        video_format_id=vfmt["format_id"],
        audio_format_id=afmt["format_id"] if afmt is not None else None,
        width=w,
        height=h,
        short_side=min(w, h),
        fps=_stream_fps(vfmt),
        vcodec=_vcodec_family(vfmt.get("vcodec")),
        acodec=(
            _acodec_family(afmt.get("acodec"))
            if afmt is not None
            else (_acodec_family(vfmt.get("acodec")) if is_muxed and has_audio else None)
        ),
        is_hdr=is_hdr_format(vfmt),
        is_muxed=is_muxed,
        has_audio=has_audio,
        approx_bytes=_combine_sizes(vfmt, afmt),
        container=container,
    )


def analyze_formats(meta):
    """Анализирует список форматов yt-dlp и строит каталог доступных ступеней качества."""
    if not isinstance(meta, dict):
        return VideoCatalog("", "", None, False, False, ())
    vid = str(meta.get("id") or "")
    title = str(meta.get("title") or "").strip()
    raw_dur = meta.get("duration")
    duration = float(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None
    formats = meta.get("formats")
    if not isinstance(formats, list) or not formats:
        return VideoCatalog(vid, title, duration, False, False, ())

    best_mkv_audio = _safe_choose_audio(formats)
    best_mp4_audio = _safe_choose_audio(formats, allowed_codecs=("aac",))

    video_entries = []
    has_muxed_audio = False
    has_other_audio_only = False
    for f in formats:
        if not isinstance(f, dict) or f.get("has_drm"):
            continue
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        if vcodec in (None, "", "none"):
            if isinstance(acodec, str) and acodec and acodec != "none":
                has_other_audio_only = True
            continue
        if not isinstance(vcodec, str):
            continue
        if (f.get("ext") or "").lower() == "mhtml":
            continue
        fid = f.get("format_id")
        if not isinstance(fid, str) or not re.fullmatch(r"[\w.-]+", fid):
            continue
        w = f.get("width")
        h = f.get("height")
        if not (isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0):
            continue
        is_muxed = isinstance(acodec, str) and bool(acodec) and acodec != "none"
        if is_muxed:
            has_muxed_audio = True
        video_entries.append((f, is_muxed))

    if not video_entries:
        return VideoCatalog(
            vid, title, duration, False, bool(best_mkv_audio or has_other_audio_only), ()
        )

    has_any_audio = bool(
        best_mkv_audio or best_mp4_audio or has_muxed_audio or has_other_audio_only
    )

    grouped = {}
    for f, is_muxed in video_entries:
        short_side = min(int(f["width"]), int(f["height"]))
        grouped.setdefault(short_side, []).append((f, is_muxed))

    mkv_codec_rank = {"av1": 3, "vp9": 2, "h264": 1, "other": 0}
    tiers = []
    for short_side in sorted(grouped):
        items = grouped[short_side]
        mkv_candidates = []
        mp4_candidates = []

        for f, is_muxed in items:
            vfam = _vcodec_family(f.get("vcodec"))
            hdr = is_hdr_format(f)
            fps = _stream_fps(f) or 0
            rate = float(f.get("vbr") or f.get("tbr") or 0)

            # MKV-кандидат (приоритет SDR строго выше способа объединения потоков)
            if has_any_audio:
                if not is_muxed and best_mkv_audio is not None:
                    cand = _make_candidate(
                        f, best_mkv_audio, container=FORMAT_MKV, is_muxed=False, has_audio=True
                    )
                    mkv_candidates.append(((not hdr, 1, fps, mkv_codec_rank[vfam], rate), cand))
                elif is_muxed:
                    cand = _make_candidate(
                        f, None, container=FORMAT_MKV, is_muxed=True, has_audio=True
                    )
                    mkv_candidates.append(((not hdr, 0, fps, mkv_codec_rank[vfam], rate), cand))
            else:
                cand = _make_candidate(
                    f, None, container=FORMAT_MKV, is_muxed=False, has_audio=False
                )
                mkv_candidates.append(((not hdr, 1, fps, mkv_codec_rank[vfam], rate), cand))

            # MP4-кандидат (строго H.264 + AAC, либо H.264 без звука только если звука нет вообще)
            if vfam == "h264":
                if has_any_audio:
                    if not is_muxed and best_mp4_audio is not None:
                        cand = _make_candidate(
                            f, best_mp4_audio, container=FORMAT_MP4, is_muxed=False, has_audio=True
                        )
                        mp4_candidates.append(((not hdr, 1, fps, rate), cand))
                    elif is_muxed and _acodec_family(f.get("acodec")) == "aac":
                        cand = _make_candidate(
                            f, None, container=FORMAT_MP4, is_muxed=True, has_audio=True
                        )
                        mp4_candidates.append(((not hdr, 0, fps, rate), cand))
                else:
                    cand = _make_candidate(
                        f, None, container=FORMAT_MP4, is_muxed=False, has_audio=False
                    )
                    mp4_candidates.append(((not hdr, 1, fps, rate), cand))

        if not mkv_candidates:
            continue
        best_mkv = max(mkv_candidates, key=lambda x: x[0])[1]
        best_mp4 = max(mp4_candidates, key=lambda x: x[0])[1] if mp4_candidates else None
        ref = best_mp4 or best_mkv
        tiers.append(
            QualityTier(
                short_side=short_side,
                width=ref.width,
                height=ref.height,
                is_vertical=ref.height > ref.width,
                mp4=best_mp4,
                mkv=best_mkv,
            )
        )

    is_vertical = bool(tiers) and tiers[-1].is_vertical
    return VideoCatalog(
        video_id=vid,
        title=title,
        duration=duration,
        is_vertical=is_vertical,
        has_any_audio=has_any_audio,
        tiers=tuple(tiers),
    )


def _short_tier_label(tier):
    if tier.is_vertical:
        return f"{tier.width} × {tier.height}"
    if tier.short_side == 2160:
        return "4K"
    if tier.short_side == 4320:
        return "8K"
    return f"{tier.short_side}p"


def _dropdown_tier_label(tier, format_pref):
    cand = tier.mp4 if (format_pref == FORMAT_MP4 and tier.mp4 is not None) else tier.mkv
    if tier.is_vertical:
        base = f"{cand.width} × {cand.height}"
    elif tier.short_side == 2160:
        base = "2160p (4K)"
    elif tier.short_side == 4320:
        base = "4320p (8K)"
    else:
        base = f"{tier.short_side}p"
    if cand.fps:
        return f"{base} · {cand.fps} кадр/с"
    return base


def _tier_tag(tier):
    if tier.is_vertical:
        return f"{tier.width}×{tier.height}"
    return f"{tier.short_side}p"


def quality_options(catalog, format_pref=FORMAT_MP4):
    """Возвращает список пар (ключ_настройки, подпись) для выпадающего списка качества."""
    opts = [(QUALITY_UP_TO_1080, "До 1080p")]
    if catalog and catalog.tiers:
        for tier in catalog.tiers:
            opts.append((f"tier:{tier.short_side}", _dropdown_tier_label(tier, format_pref)))
        opts.append((QUALITY_MAX, "Максимум"))
    else:
        opts.append((QUALITY_MAX, "Максимум"))
    return opts


def format_size(num_bytes):
    if not isinstance(num_bytes, (int, float)) or num_bytes <= 0:
        return ""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        gb = mb / 1024
        return f"≈ {gb:.1f}".replace(".", ",") + " ГБ"
    if mb >= 1:
        return f"≈ {int(round(mb))} МБ"
    kb = max(1, int(round(num_bytes / 1024)))
    return f"≈ {kb} КБ"


def format_summary_line(candidate):
    parts = [
        candidate.container.upper(),
        f"{candidate.width} × {candidate.height}",
    ]
    if candidate.fps:
        parts.append(f"{candidate.fps} кадр/с")
    if candidate.is_hdr:
        parts.append("HDR")
    if not candidate.has_audio:
        parts.append("Без звука")
    size_txt = format_size(candidate.approx_bytes)
    if size_txt:
        parts.append(size_txt)
    return " · ".join(parts)


def resolve_selection(catalog, quality_pref=QUALITY_UP_TO_1080, format_pref=FORMAT_MP4):
    """Возвращает готовый VideoPlan или ResolutionConflict (или None, если форматов нет)."""
    if not catalog or not catalog.tiers:
        return None
    fmt = format_pref if format_pref in (FORMAT_MP4, FORMAT_MKV) else FORMAT_MP4
    qpref = quality_pref or QUALITY_UP_TO_1080
    notice = None
    target_tier = None
    used_max_pref = qpref == QUALITY_MAX

    if qpref == QUALITY_MAX:
        target_tier = catalog.tiers[-1]
    elif qpref.startswith("tier:"):
        try:
            wanted = int(qpref.split(":", 1)[1])
        except ValueError:
            wanted = -1
        for t in catalog.tiers:
            if t.short_side == wanted:
                target_tier = t
                break
        if target_tier is None:
            qpref = QUALITY_UP_TO_1080

    if target_tier is None:
        # Режим «До 1080p»: никогда не выбираем выше 1080p без явного согласия.
        eligible = [t for t in catalog.tiers if t.short_side <= 1080]
        if not eligible:
            min_tier = catalog.tiers[0]
            min_lbl = _short_tier_label(min_tier)
            choices = []
            if fmt == FORMAT_MP4 and min_tier.mp4 is not None:
                choices.append(
                    ConflictChoice(
                        f"MP4 в {min_lbl}",
                        f"tier:{min_tier.short_side}",
                        FORMAT_MP4,
                    )
                )
            choices.append(
                ConflictChoice(
                    f"MKV в {min_lbl}",
                    f"tier:{min_tier.short_side}",
                    FORMAT_MKV,
                )
            )
            return ResolutionConflict(
                reason="above_1080p_only",
                message=f"У ролика нет вариантов до 1080p. Минимальный доступный: {min_lbl}.",
                choices=tuple(choices),
            )
        target_tier = eligible[-1]
        if catalog.tiers[-1].short_side < 1080:
            notice = f"Для этого ролика доступно максимум {_short_tier_label(target_tier)}."

    if fmt == FORMAT_MKV:
        cand = target_tier.mkv
        return VideoPlan(
            tier=target_tier,
            candidate=cand,
            notice=notice,
            summary_line=format_summary_line(cand),
            tier_tag=_tier_tag(target_tier),
        )

    # Формат MP4 · совместимость
    if target_tier.mp4 is not None:
        cand = target_tier.mp4
        return VideoPlan(
            tier=target_tier,
            candidate=cand,
            notice=notice,
            summary_line=format_summary_line(cand),
            tier_tag=_tier_tag(target_tier),
        )

    # Конфликт совместимости MP4: ищем MP4 строго не выше выбранной ступени.
    mp4_below = [
        t
        for t in catalog.tiers
        if t.short_side <= target_tier.short_side and t.mp4 is not None
    ]
    target_lbl = _short_tier_label(target_tier)
    choices = []
    if mp4_below:
        mp4_tier = mp4_below[-1]
        choices.append(
            ConflictChoice(
                f"MP4 в {_short_tier_label(mp4_tier)}",
                f"tier:{mp4_tier.short_side}",
                FORMAT_MP4,
            )
        )
    choices.append(
        ConflictChoice(
            f"MKV в {target_lbl}",
            QUALITY_MAX if used_max_pref else f"tier:{target_tier.short_side}",
            FORMAT_MKV,
        )
    )
    msg = (
        f"Для {target_lbl} нет совместимого потока MP4 (H.264 + AAC). Выберите вариант:"
        if mp4_below
        else f"Для этого ролика нет совместимого MP4 (H.264 + AAC). Доступен MKV в {target_lbl}:"
    )
    return ResolutionConflict(
        reason="mp4_incompatible",
        message=msg,
        choices=tuple(choices),
    )


def video_folder_summary(folder):
    """Быстрый подсчёт видеофайлов и занятых имён (casefold) в выбранной папке."""
    occupied = set()
    count = 0
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                occupied.add(entry.name.casefold())
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in VIDEO_FORMATS:
                    count += 1
    except OSError:
        return set(), 0
    return occupied, count


def format_video_count(n):
    return f"{int(n)} видео"


def _sanitize_base_name(raw, fallback, max_utf16_bytes=360):
    text = unicodedata.normalize("NFC", (raw or "").strip())
    text = re.sub(r"[\x00-\x1f]+", " ", text).strip()
    name = text.translate(_SAFE_CHARS).rstrip(". ").strip()
    if not name:
        name = fallback
    if _RESERVED_WIN_RE.fullmatch(name):
        name = "_" + name
    # Усечение с запасом под суффикс коллизии (например " (1080×1920)") в пределах 404 байт UTF-16-LE
    encoded = name.encode("utf-16-le")
    if len(encoded) > max_utf16_bytes:
        out = []
        used = 0
        for ch in name:
            sz = len(ch.encode("utf-16-le"))
            if used + sz > max_utf16_bytes:
                break
            out.append(ch)
            used += sz
        name = "".join(out).rstrip(". ").strip() or fallback
        if _RESERVED_WIN_RE.fullmatch(name):
            name = "_" + name
    return name


def resolve_video_filename(title, vid, ext, tier_tag, occupied):
    """Подбирает безопасное имя видеофайла без перезаписи существующих."""
    ext = ext if ext.startswith(".") else "." + ext
    fallback = f"video_{vid}" if vid else "video"
    base = _sanitize_base_name(title, fallback)
    occ = {x.casefold() for x in (occupied or ())}

    first = base + ext
    if first.casefold() not in occ:
        return first, False

    if tier_tag:
        tagged = f"{base} ({tier_tag}){ext}"
        if tagged.casefold() not in occ:
            return tagged, True

    n = 2
    while True:
        cand = f"{base} ({n}){ext}"
        if cand.casefold() not in occ:
            return cand, True
        n += 1


class MetadataChanged(engine.Problem):
    """Поднимается, если после обновления устаревшего снимка (>300 с) параметры потока изменились."""

    def __init__(self, snapshot, message):
        super().__init__(message)
        self.snapshot = snapshot


STAGE_ORDER = ("video", "audio", "merge", "done")
STAGE_LABELS = {
    "video": "Загрузка видео",
    "audio": "Загрузка звука",
    "merge": "Объединение",
    "done": "Готово",
}


def format_stage_line(active_stage, *, has_audio_step=True):
    """Форматирует цепочку этапов: Загрузка видео → Загрузка звука → Объединение → Готово."""
    steps = [s for s in STAGE_ORDER if has_audio_step or s != "audio"]
    try:
        idx = steps.index(active_stage)
    except ValueError:
        idx = -1
    out = []
    for i, key in enumerate(steps):
        label = STAGE_LABELS[key]
        if active_stage == "done":
            out.append(f"✓ {label}" if key != "done" else label)
        elif i < idx:
            out.append(f"✓ {label}")
        elif i == idx:
            out.append(f"● {label}")
        else:
            out.append(label)
    return " → ".join(out)


def _candidate_signature(cand):
    return (
        cand.video_format_id,
        cand.audio_format_id,
        cand.width,
        cand.height,
        cand.fps,
        cand.is_hdr,
        cand.has_audio,
        cand.container,
    )


def _download_single_stream(vid, fid, dest_dir, pct_start, pct_span, *, progress=None, cancel=None):
    dest_dir.mkdir(parents=True, exist_ok=True)
    template = str(dest_dir).replace("%", "%%") + "/stream.%(ext)s"
    url = "https://www.youtube.com/watch?v=" + vid

    def on_line(line):
        pct = engine.parse_yt_progress(line)
        if pct is not None and progress:
            progress(pct_start + int(round(pct * pct_span)))

    engine.yt(
        [
            "--no-simulate",
            "--continue",
            "--part",
            "--no-overwrites",
            "--fixup",
            "never",
            "-f",
            fid,
            "-o",
            template,
        ],
        url,
        timeout=3600,
        cancel=cancel,
        on_line=on_line if progress else None,
        show_progress=bool(progress),
    )
    files = [
        p
        for p in dest_dir.iterdir()
        if p.is_file() and not p.name.endswith(".part") and p.stat().st_size > 0
    ]
    engine.need(bool(files), "Не удалось получить поток целиком.")
    return max(files, key=lambda p: p.stat().st_size)


def mux_video(video_path, audio_path, output_path, candidate, *, cancel=None):
    """Упаковывает или объединяет видео и звук без перекодирования (-c copy)."""
    args = ["-i", video_path]
    if audio_path is not None:
        args += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0"]
    elif candidate.is_muxed and candidate.has_audio:
        args += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        args += ["-map", "0:v:0"]
    args += ["-c", "copy"]
    if candidate.container == FORMAT_MP4:
        args += ["-movflags", "+faststart"]
    args += ["-n", output_path]
    engine.ff(*args, timeout=1800, cancel=cancel)


def verify_video_file(path, candidate, expected_duration, *, cancel=None):
    """Базовая проверка итогового контейнера через ffprobe (кодеки, дорожки, размеры, длительность)."""
    probe = engine.info(path, cancel=cancel)
    streams = probe.get("streams") or []
    vstreams = [
        s
        for s in streams
        if s.get("codec_type") == "video"
        and not s.get("disposition", {}).get("attached_pic")
    ]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    engine.need(len(vstreams) == 1, "В итоговом файле ожидалась одна видеодорожка.")
    expected_audio = 1 if candidate.has_audio else 0
    engine.need(
        len(astreams) == expected_audio,
        "Число аудиодорожек в итоговом файле не соответствует выбранным параметрам.",
    )
    vs = vstreams[0]
    if candidate.vcodec != "other":
        engine.need(
            _vcodec_family(vs.get("codec_name")) == candidate.vcodec,
            "Видеокодек итогового файла не соответствует выбранному потоку.",
        )
    if candidate.has_audio and candidate.acodec and candidate.acodec != "other":
        engine.need(
            _acodec_family(astreams[0].get("codec_name")) == candidate.acodec,
            "Аудиокодек итогового файла не соответствует выбранному потоку.",
        )
    pw = vs.get("width")
    ph = vs.get("height")
    if isinstance(pw, (int, float)) and isinstance(ph, (int, float)) and pw > 0 and ph > 0:
        engine.need(
            (int(pw), int(ph)) == (candidate.width, candidate.height),
            "Разрешение итогового видео не соответствует выбранному потоку.",
        )
    if expected_duration and expected_duration > 0:
        raw_dur = probe.get("format", {}).get("duration") or vs.get("duration")
        try:
            actual_dur = float(raw_dur)
        except (TypeError, ValueError):
            actual_dur = 0.0
        if actual_dur > 0:
            tol = max(3.0, expected_duration * 0.02)
            engine.need(
                abs(actual_dur - expected_duration) <= tol,
                "Длительность итогового видео не совпадает с роликом.",
            )
    return probe


def download_video(
    vid,
    plan,
    target_dir,
    status,
    *,
    snapshot=None,
    quality_pref=QUALITY_UP_TO_1080,
    format_pref=FORMAT_MP4,
    progress=None,
    stage=None,
    cancel=None,
):
    """Скачивает видео и звук, объединяет без перекодирования, проверяет ffprobe и публикует с SHA-256."""
    engine.check_cancel(cancel)
    target_dir = Path(target_dir).resolve()
    engine.need(target_dir.is_dir(), "Папка сохранения недоступна: " + str(target_dir))
    cand = plan.candidate
    has_audio_step = cand.has_audio and not cand.is_muxed
    work = engine.DATA / "cache" / "video" / vid / uuid.uuid4().hex
    cache_root = (engine.DATA / "cache" / "video").resolve()

    def notify_stage(key):
        if stage:
            stage(key)
        status(format_stage_line(key, has_audio_step=has_audio_step))

    try:
        with engine.runtime.server(status, cancel=cancel):
            engine.check_cancel(cancel)
            if (
                snapshot
                and snapshot[1].get("id") == vid
                and time.monotonic() - snapshot[0] < 300
            ):
                meta = snapshot[1]
            else:
                status("Обновляю список доступных потоков…")
                meta = engine.read_metadata(vid, cancel=cancel)
                fresh = (time.monotonic(), meta)
                refreshed_catalog = analyze_formats(meta)
                refreshed = resolve_selection(refreshed_catalog, quality_pref, format_pref)
                if not isinstance(refreshed, VideoPlan) or _candidate_signature(
                    refreshed.candidate
                ) != _candidate_signature(cand):
                    raise MetadataChanged(
                        fresh,
                        "Список доступных форматов обновился. Проверьте параметры и подтвердите скачивание.",
                    )

            title = str(meta.get("title") or "").strip()
            raw_dur = meta.get("duration")
            duration = float(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None

            # Этап 1: Загрузка видео (при исчезновении потока раньше 300 с — обновляем каталог)
            def _download_or_refresh(fid, subdir, pct_start, pct_span):
                try:
                    return _download_single_stream(
                        vid,
                        fid,
                        work / subdir,
                        pct_start,
                        pct_span,
                        progress=progress,
                        cancel=cancel,
                    )
                except engine.Problem as exc:
                    if (
                        isinstance(exc, engine.FormatUnavailable)
                        or "Выбранный поток недоступен" in str(exc)
                    ):
                        status("Выбранный поток недоступен — обновляю список форматов…")
                        fresh_meta = engine.read_metadata(vid, cancel=cancel)
                        raise MetadataChanged(
                            (time.monotonic(), fresh_meta),
                            "Выбранный поток стал недоступен. Список доступных форматов обновлён — проверьте параметры и повторите скачивание.",
                        ) from None
                    raise

            notify_stage("video")
            if progress:
                progress(2)
            v_span = 63 if has_audio_step else 83
            v_file = _download_or_refresh(cand.video_format_id, "v", 2, v_span)

            # Этап 2: Загрузка звука (если раздельный поток)
            a_file = None
            if has_audio_step:
                notify_stage("audio")
                if progress:
                    progress(65)
                a_file = _download_or_refresh(cand.audio_format_id, "a", 65, 20)

            # Этап 3: Объединение без перекодирования
            notify_stage("merge")
            if progress:
                progress(85)
            staged = work / ("output." + cand.container)
            mux_video(v_file, a_file, staged, cand, cancel=cancel)
            if progress:
                progress(92)

            # Базовая проверка ffprobe и прерываемый расчёт SHA-256
            verify_video_file(staged, cand, duration, cancel=cancel)
            checksum = engine.digest(staged, cancel=cancel)
            if progress:
                progress(95)

            # Публикация под блокировкой с перепроверкой свободного имени
            lock_key = hashlib.sha256(
                os.fsencode(os.path.normcase(str(target_dir)))
            ).hexdigest()[:24]
            ext = "." + cand.container
            with engine.lock(engine.DATA / "video_locks" / lock_key):
                occupied, _ = video_folder_summary(target_dir)
                final_name, _ = resolve_video_filename(
                    title, vid, ext, plan.tier_tag, occupied
                )
                end = target_dir / final_name
                engine.publish(
                    staged, end, checksum, prefix=".video-", cancel=cancel
                )

            # После атомарного rename файл считается сохранённым
            notify_stage("done")
            if progress:
                progress(100)
            return {
                "file": end.name,
                "path": str(end),
                "container": cand.container,
                "width": cand.width,
                "height": cand.height,
                "fps": cand.fps,
                "is_hdr": cand.is_hdr,
                "is_muxed": cand.is_muxed,
                "has_audio": cand.has_audio,
                "has_audio_step": has_audio_step,
                "size": end.stat().st_size,
                "sha256": checksum,
            }
    except engine.Problem:
        engine.check_cancel(cancel)
        raise
    finally:
        with contextlib.suppress(OSError):
            if work.exists() and work.resolve().is_relative_to(cache_root):
                shutil.rmtree(work, ignore_errors=True)
        with contextlib.suppress(OSError):
            vid_dir = work.parent
            if (
                vid_dir.is_dir()
                and vid_dir.resolve().is_relative_to(cache_root)
                and not any(vid_dir.iterdir())
            ):
                vid_dir.rmdir()
