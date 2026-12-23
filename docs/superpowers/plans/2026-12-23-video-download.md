# Скачивание видео в YTFetch — План реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Добавить в YTFetch скачивание видео YouTube и Shorts без перекодирования (`MP4 · совместимость` и `MKV · исходное качество`) в едином окне с переключателем `Аудио | Видео`, раздельными настройками режимов, явным разрешением конфликтов и пошаговым прогрессом.

**Architecture:** Вся доменная логика видео (анализ `formats`, группировка по короткой стороне для Shorts, SDR/HDR, конфликт MP4, умные неперезаписывающие имена, 3-этапная загрузка `yt-dlp` + склейка `ffmpeg -c copy` + проверка `ffprobe` + прерываемая публикация с `SHA-256`) выносится в новый модуль `src/video.py`. В `src/engine.py` добавляются минимальные обратно совместимые расширения общих примитивов (`digest`, `publish`, `choose`, `ff`). Интерфейс раскладывается на две независимые панели (`AudioPanel` и `VideoPanel`) в `src/panels.py`, подключаемые в единое окно `src/main.py`.

**Tech Stack:** Python 3.14/3.15, Tkinter + `sv_ttk` (векторная тема Sun Valley, светлая/тёмная/системная), Pillow, `unittest`, `yt-dlp`, `FFmpeg >= 6.0`, `FFprobe >= 6.0`, PyInstaller (`YTFetch.spec`).

**Spec:** [docs/superpowers/specs/2026-12-23-video-download-design.md](../specs/2026-12-23-video-download-design.md)

## Global Constraints

- Переносимое приложение Windows 10/11 x64 в одном `YTFetch.exe` (PyInstaller), без прав администратора и изменения системного `PATH`.
- Используются только существующие внешние компоненты (`yt-dlp`, `Deno`, `FFmpeg >= 6.0`, `FFprobe >= 6.0`, `bgutil`); новых зависимостей нет.
- Никакого перекодирования видео/аудио (`ffmpeg -c copy`) и никакой перезаписи существующих пользовательских медиафайлов.
- Никакого скрытого понижения разрешения или молчаливой смены `.mp4` на `.mkv` без согласия пользователя.
- Существующий аудиорежим, режимы компонентов (`auto`, `local`, `system`), существующий CLI и система обновлений остаются полностью совместимыми.
- Все длительные операции выполняются вне главного потока Tkinter и поддерживают отмену через `threading.Event` и Win32 Job Object.
- Временные файлы и кэш хранятся строго внутри `data/` и очищаются в `finally`.
- Поддержка обеих тем (светлая и тёмная, плюс системная Windows); тесты запускаются командой `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`.

## Review Focus

1. **Длинный заголовок ролика или запрещённые символы Windows + суффикс коллизии**: `resolve_video_filename` должен безопасно усекать базовое имя под лимит Windows UTF-16 с запасом под суффикс и расширение, не падая и не создавая зарезервированных имён (`CON`, `NUL` и т.д.). → Тест в Task 2.
2. **Звук у ролика есть только в Opus (нет AAC), а выбран `MP4 · совместимость`**: система не должна молча скачивать видео без звука — должна показать конфликт совместимости MP4 с предложением `MKV` со звуком. → Тест в Task 2.
3. **Файл с таким именем появился в целевой папке во время долгой загрузки**: `download_video` перед `publish()` под блокировкой обязан пересчитать свободный суффикс, а не упасть с ошибкой или перезаписать файл. → Тест в Task 3.
4. **Переключение `Видео → Аудио → Видео` при ошибке предпросмотра или неразрешённом конфликте MP4**: при возврате в «Видео» главная кнопка и баннер конфликта должны точно восстанавливать своё состояние (`Повторить запрос` или отключённая `Скачать видео` с кнопками выбора). → Тест в Task 4.
5. **Некорректные значения новых ключей в `settings.json`** (например, после ручной правки или отката версии): `load_settings()` обязан безопасно откатывать невалидные `media_mode`, `video_quality`, `video_format`, `video_recent` к значениям по умолчанию. → Тест в Task 4.

---

### Task 1: Расширение общих примитивов в `src/engine.py`

**Files:**
- Modify: `src/engine.py:94-97` (`digest`)
- Modify: `src/engine.py:158-179` (`_map_command_error`)
- Modify: `src/engine.py:341-387` (`choose`)
- Modify: `src/engine.py:606-609` (`ff`)
- Modify: `src/engine.py:1227-1244` (`publish`)
- Test: `tests/test_video.py`

**Interfaces:**
- Consumes: существующие `check_cancel`, `Cancelled`, `need`, `command`, `SUPPORTED_CONTAINERS` в `src/engine.py`.
- Produces:
  - `engine.digest(p, *, cancel=None) -> str`
  - `engine.choose(formats, *, allowed_codecs=None) -> dict` (`allowed_codecs`: `None` для `("opus", "aac")` по умолчанию, либо подмножество вроде `("aac",)`)
  - `engine.ff(*args, timeout=600, cancel=None) -> bytes`
  - `engine.publish(tmp, end, checksum, *, prefix=".music-", cancel=None) -> None`

- [ ] **Step 1: Написать падающие тесты для `digest`, `publish` и `choose` в `tests/test_video.py`**

```python
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import engine as e


class TestEnginePrimitives(unittest.TestCase):
    def test_choose_allowed_codecs_aac_only(self):
        formats = [
            {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "abr": 128},
        ]
        self.assertEqual(e.choose(formats)["format_id"], "251")
        self.assertEqual(e.choose(formats, allowed_codecs=("aac",))["format_id"], "140")
        with self.assertRaises(e.Problem):
            e.choose([formats[0]], allowed_codecs=("aac",))

    def test_digest_cancel_raises_cancelled(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "blob.bin"
            src.write_bytes(b"a" * (2 * 1024 * 1024))
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(e.Cancelled):
                e.digest(src, cancel=cancel)

    def test_publish_cancel_cleans_part_file_before_rename(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "staged.mp4"
            src.write_bytes(b"x" * (3 * 1024 * 1024))
            checksum = e.digest(src)
            end = root / "final.mp4"
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(e.Cancelled):
                e.publish(src, end, checksum, prefix=".video-", cancel=cancel)
            self.assertFalse(end.exists())
            self.assertEqual(list(root.glob(".video-*.part")), [])

    def test_publish_success_with_custom_prefix_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "staged.mp4"
            src.write_bytes(b"video-data")
            checksum = e.digest(src)
            end = root / "final.mp4"
            e.publish(src, end, checksum, prefix=".video-")
            self.assertTrue(end.is_file())
            self.assertEqual(end.read_bytes(), b"video-data")
            with self.assertRaises(FileExistsError):
                e.publish(src, end, checksum, prefix=".video-")
```

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `.\.venv\Scripts\python.exe -m unittest tests.test_video.TestEnginePrimitives -v`
Expected: FAIL (`TypeError: unexpected keyword argument 'allowed_codecs' / 'cancel' / 'prefix'`).

- [ ] **Step 3: Реализовать расширения в `src/engine.py`**

- `digest(p, *, cancel=None) -> str`: при `cancel is None` сохранить быстрый путь `hashlib.file_digest`; при переданном `cancel` читать блоками по `1024 * 1024` байт, вызывая `check_cancel(cancel)` перед чтением и после каждого блока.
- `choose(formats, *, allowed_codecs=None) -> dict`: нормализовать `allowed = set(allowed_codecs or ("opus", "aac"))`; допускать `codec == "opus"` только если `"opus" in allowed`, и `codec.startswith(("mp4a", "aac"))` только если `"aac" in allowed`.
- `ff(*args, timeout=600, cancel=None) -> bytes`: передавать `timeout` в `command(..., timeout, cancel=cancel)`.
- `_map_command_error(...)`: заменить текст для `"requested format"` на `"Выбранный поток недоступен. Повторите попытку."`.
- `publish(tmp, end, checksum, *, prefix=".music-", cancel=None) -> None`:
  - Проверять `check_cancel(cancel)` перед созданием `.part`.
  - Копировать блоками по `1024 * 1024` байт с проверкой `check_cancel(cancel)` на каждом блоке, затем сверять `digest(partial, cancel=cancel) == checksum` (перечитывая `.part` с диска, как раньше, для гарантии целостности записанного на диск файла).
  - Выполнить последнюю проверку `check_cancel(cancel)` строго до `partial.rename(end)` (точка невозврата: после `rename` файл считается сохранённым и не удаляется).
  - В `finally` при `partial is not None` гарантированно удалять `.part`.

- [ ] **Step 4: Запустить новые и существующие тесты**

Run: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`
Expected: Все тесты в `TestEnginePrimitives` и `tests/test_app.py` проходят (PASS).

- [ ] **Step 5: Коммит**

```powershell
git add src/engine.py tests/test_video.py
git commit -m "refactor(engine): add cancellable publish/digest and codec-filtered choose"
```

---

### Task 2: Анализ форматов, выбор качества, HDR, конфликты и имена файлов в `src/video.py`

**Files:**
- Create: `src/video.py`
- Test: `tests/test_video.py`

**Interfaces:**
- Consumes: `engine.choose`, `engine.filename`, `engine.Problem`, `engine.need`.
- Produces (точные имена и типы, используемые в Task 3 и Task 4):
  - Константы:
    - `VIDEO_FORMATS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}`
    - `QUALITY_UP_TO_1080 = "up_to_1080p"`
    - `QUALITY_MAX = "max"`
    - `FORMAT_MP4 = "mp4"`
    - `FORMAT_MKV = "mkv"`
    - `FORMAT_LABELS = {"mp4": "MP4 · совместимость", "mkv": "MKV · исходное качество"}`
  - Датаклассы (`@dataclass(frozen=True)`):
    - `StreamCandidate(video_format_id: str, audio_format_id: str | None, width: int, height: int, short_side: int, fps: int | None, vcodec: str, acodec: str | None, is_hdr: bool, is_muxed: bool, has_audio: bool, approx_bytes: int | None, container: str)`
    - `QualityTier(short_side: int, width: int, height: int, is_vertical: bool, mp4: StreamCandidate | None, mkv: StreamCandidate)`
    - `VideoCatalog(video_id: str, title: str, duration: float | None, is_vertical: bool, has_any_audio: bool, tiers: tuple[QualityTier, ...])`
    - `ConflictChoice(label: str, quality_pref: str, format_pref: str)`
    - `ResolutionConflict(reason: str, message: str, choices: tuple[ConflictChoice, ...])` (`reason` in `{"mp4_incompatible", "above_1080p_only"}`)
    - `VideoPlan(tier: QualityTier, candidate: StreamCandidate, notice: str | None, summary_line: str, tier_tag: str)`
  - Функции:
    - `is_hdr_format(fmt: dict) -> bool`
    - `analyze_formats(meta: dict) -> VideoCatalog`
    - `quality_options(catalog: VideoCatalog, format_pref: str) -> list[tuple[str, str]]` (возвращает пары `(pref_key, display_label)`: `"up_to_1080p" -> "До 1080p"`, `"tier:<N>" -> "<label>"`, `"max" -> "Максимум"`)
    - `resolve_selection(catalog: VideoCatalog, quality_pref: str, format_pref: str) -> VideoPlan | ResolutionConflict`
    - `format_size(num_bytes: int | None) -> str`
    - `format_summary_line(candidate: StreamCandidate) -> str`
    - `video_folder_summary(folder: Path) -> tuple[set[str], int]` (возвращает `(occupied_filenames_casefold, count)`)
    - `format_video_count(n: int) -> str` (например `"0 видео"`, `"12 видео"`)
    - `resolve_video_filename(title: str, vid: str, ext: str, tier_tag: str, occupied: set[str]) -> tuple[str, bool]` (возвращает `(filename_with_ext, used_suffix)`)

- [ ] **Step 1: Написать падающие модульные тесты для всех правил анализа и разрешения выбора в `tests/test_video.py`**

Добавить `TestVideoSelection(unittest.TestCase)` с тестами:
1. `test_default_up_to_1080p_and_below_1080_notice`: ролик только до `720p · 30` (H.264 + AAC) → `resolve_selection(cat, "up_to_1080p", "mp4")` возвращает `VideoPlan` с `720p`, `notice` содержит `"720p"`, `summary_line == "MP4 · 1280 × 720 · 30 кадр/с · ≈ 45 МБ"`.
2. `test_shorts_vertical_classification_and_dimensions`: ролик `1080 × 1920 @ 60` (H.264 + AAC) → `short_side == 1080`, `is_vertical == True`, попадает в `"up_to_1080p"`, подпись ступени содержит `"1080 × 1920 · 60 кадр/с"`, `summary_line` содержит `"1080 × 1920"`.
3. `test_mp4_4k_conflict_offers_1080p_and_mkv_4k`: есть `1080p` H.264, `2160p` VP9/AV1, AAC и Opus → `resolve_selection(cat, "max", "mp4")` возвращает `ResolutionConflict(reason="mp4_incompatible")` с кнопками `("MP4 в 1080p", "tier:1080", "mp4")` и `("MKV в 4K", "max", "mkv")` (или `"tier:2160"`).
4. `test_mp4_conflict_never_exceeds_selected_tier`: есть `480p` H.264, `720p` VP9 (без H.264), `1080p` H.264 → `resolve_selection(cat, "tier:720", "mp4")` предлагает `MP4 в 480p` и `MKV в 720p`, НЕ `1080p`.
5. `test_up_to_1080p_when_only_above_1080_available_requires_consent`: у ролика есть только `1440p` VP9 + Opus → `resolve_selection(cat, "up_to_1080p", "mp4")` возвращает `ResolutionConflict(reason="above_1080p_only")` и не выбирает `1440p` автоматически.
6. `test_hdr_detection_and_sdr_preference`:
   - `vp09.02.10` с `dynamic_range="SDR"` или без `dynamic_range`/`color_transfer` → `is_hdr == False`.
   - `dynamic_range="HDR10"` или `color_transfer="smpte2084"` → `is_hdr == True`.
   - При наличии SDR и HDR на 1080p выбирается SDR (`"HDR"` нет в `summary_line`); при наличии только HDR на 2160p выбирается HDR и `"HDR"` есть в `summary_line`.
7. `test_muxed_fallback_without_separate_audio`: у ролика нет раздельных аудиодорожек, только совмещённый `format 18` (`360p`, `avc1` + `mp4a`, `mp4`) → `analyze_formats` не падает, `candidate.is_muxed == True`, `candidate.has_audio == True`, `audio_format_id is None`.
8. `test_silent_video_supported_with_warning_but_opus_only_mp4_is_conflict`:
   - Ролик вообще без аудиопотоков → `has_any_audio == False`, `plan.candidate.has_audio == False`, `"Без звука"` присутствует в `plan.summary_line`.
   - Ролик с H.264 + только Opus (нет AAC) при `format_pref == "mp4"` → `ResolutionConflict(reason="mp4_incompatible")` с предложением `MKV` со звуком (НЕ `has_audio == False`!).
9. `test_summary_line_omits_unknown_size_and_fps`: при `filesize=None`, `filesize_approx=None`, `fps=None` → `"MP4 · 1280 × 720"`.
10. `test_resolve_video_filename_collisions_long_title_and_reserved`:
    - Свободное имя → `("Title.mp4", False)`.
    - Занято `title.mp4` → `("Title (1080p).mp4", True)`.
    - Заняты оба → `("Title (2).mp4", True)`.
    - Заголовок из 250 кириллических символов + запрещённые символы `\/:*?"<>|` + зарезервированное имя `"CON"` → валидное имя Windows, не превышает лимит UTF-16 `engine.filename` вместе с суффиксом и расширением.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `.\.venv\Scripts\python.exe -m unittest tests.test_video.TestVideoSelection -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'video'`).

- [ ] **Step 3: Реализовать анализ форматов, разрешение выбора и именование в `src/video.py`**

Ключевые алгоритмические детали (зафиксированы спецификацией):
- `is_hdr_format(fmt)`: проверять `dynamic_range` (если непустая строка и `.upper() != "SDR"` → `True`) и поля `color_transfer` / `transfer_characteristics` (если в нижнем регистре содержат `smpte2084`, `pq`, `arib-std-b67`, `hlg` → `True`). Никогда не считать `vp09.02` признаком HDR.
- `analyze_formats(meta)`: при пустом или отсутствующем `meta.get("formats")` возвращает `VideoCatalog(..., tiers=())` без исключения (тогда `resolve_selection` возвращает `None`, что безопасно и для существующих GUI-тестов с упрощёнными метаданными).
- Безопасный поиск отдельного аудио: вызывать `engine.choose(formats, allowed_codecs=...)` внутри `try ... except engine.Problem: return None`.
- При группировке по `short_side`:
  - `has_any_audio = bool(best_mkv_audio or best_mp4_audio or any(muxed_audio_present))`.
  - Для каждой ступени строить `mp4` кандидата (только `h264` + AAC-пара или `h264`+`aac` muxed; либо `h264` video-only строго если `not has_any_audio`) и `mkv` кандидата (отдельная пара > muxed > video-only строго если `not has_any_audio`; ранжирование: `not is_hdr`, `fps`, приоритет кодека `av1`/`vp9` > `h264` при сопоставимом качестве/битрейте, `vbr`/`tbr`).
  - Ступени сортируются по `short_side` по возрастанию.
- `resolve_selection`:
  - При `quality_pref == "up_to_1080p"`: искать ступени с `short_side <= 1080`. Если их нет — вернуть `ResolutionConflict(reason="above_1080p_only", ...)` с кнопками согласия на минимальную доступную ступень (для `mkv` — кнопка `[MKV в <min_label>]`; для `mp4` — если на минимальной ступени есть MP4, `[MP4 в <min_label>]`, иначе `[MKV в <min_label>]`).
  - При `quality_pref == "tier:<N>"`: если ступень `<N>` отсутствует у ролика, временно разрешать как `"up_to_1080p"` (не меняя сохранённое предпочтение).
  - При `format_pref == "mp4"` и `target.mp4 is None`: искать `mp4_fallback` строго среди ступеней с `t.short_side <= target.short_side` и `t.mp4 is not None` (беря максимальную из них). Сформировать кнопки конфликта: при наличии `mp4_fallback` — `MP4 в <label>` + `MKV в <target_label>`, иначе только `MKV в <target_label>`.
- `resolve_video_filename`: очищать базовое имя (аналогично `engine.filename`), усекать базовое имя с учётом длины суффикса `" (1080×1920)"` / `" (99)"` и расширения (в байтах `utf-16-le <= 404`), проверять зарезервированные имена Windows и искать свободное имя без учёта регистра в `occupied`: `<base><ext>` → `<base> (<tier_tag>)<ext>` → `<base> (2)<ext>`, `(3)`…

- [ ] **Step 4: Запустить тесты и убедиться, что все проходят**

Run: `.\.venv\Scripts\python.exe -m unittest tests.test_video -v`
Expected: PASS.

- [ ] **Step 5: Коммит**

```powershell
git add src/video.py tests/test_video.py
git commit -m "feat(video): add format analysis, quality/conflict resolution, and safe naming"
```

---

### Task 3: Конвейер загрузки, объединения, проверки `ffprobe` и устаревших сведений в `src/video.py`

**Files:**
- Modify: `src/video.py`
- Test: `tests/test_video.py`

**Interfaces:**
- Consumes:
  - Из Task 1 (`src/engine.py`): `yt`, `read_metadata`, `ff`, `info`, `digest`, `publish`, `parse_yt_progress`, `lock`, `check_cancel`, `Cancelled`, `Problem`, `need`, `runtime`, `DATA`.
  - Из Task 2 (`src/video.py`): `analyze_formats`, `resolve_selection`, `resolve_video_filename`, `video_folder_summary`, `VideoPlan`, `ResolutionConflict`, `StreamCandidate`.
- Produces:
  - `class MetadataChanged(Problem)`: атрибуты `snapshot: tuple[float, dict]`, `message: str` (поднимается, когда снимок старше 300 с был обновлён и запланированный поток исчез или изменился — GUI перехватывает это и обновляет интерфейс вместо ошибки).
  - `STAGE_ORDER = ("video", "audio", "merge", "done")` и `format_stage_line(active_stage: str, *, has_audio_step: bool = True) -> str` (формирует строку вида `● Загрузка видео → Загрузка звука → Объединение → Готово` / `✓ Загрузка видео → ✓ Загрузка звука → ✓ Объединение → Готово`).
  - `verify_video_file(path: Path, candidate: StreamCandidate, expected_duration: float | None, *, cancel=None) -> dict` (проверяет контейнер через `engine.info`: 1 видеопоток, 1 аудиопоток при `has_audio` и 0 при `not has_audio`, соответствие семейства кодека, размеров кадра и длительности с допуском `max(3.0, duration * 0.02)`).
  - `download_video(vid: str, plan: VideoPlan, target_dir: Path, status, *, snapshot=None, quality_pref: str = "up_to_1080p", format_pref: str = "mp4", progress=None, stage=None, cancel=None) -> dict`:
    - Возвращает словарь результата: `{"file": end.name, "path": str(end), "container": candidate.container, "width": ..., "height": ..., "fps": ..., "is_hdr": ..., "has_audio": ..., "size": end.stat().st_size, "sha256": checksum}`.
    - Вызывает `stage(stage_key)` на этапах `"video"`, `"audio"` (если раздельный звук), `"merge"`, `"done"`, и `progress(0..100)` (`0→65` видео, `65→85` звук, `85→95` склейка, `95→100` проверка и сохранение).

- [ ] **Step 1: Написать падающие тесты конвейера в `tests/test_video.py`**

Добавить `TestVideoPipeline(unittest.TestCase)` с тестами:
1. `test_download_video_stages_progress_and_cleanup`: замокать `engine.runtime.server`, `engine.yt`, `engine.ff`, `engine.info`; проверить порядок вызовов `stage`: `["video", "audio", "merge", "done"]`, монотонный `progress` до `100`, создание файла в `target_dir`, очистку временного каталога кэша.
2. `test_download_video_stale_snapshot_raises_metadata_changed_on_stream_change`: передать `snapshot` с `time.monotonic() - 400`; замокать `read_metadata`, вернув метаданные, где выбранный H.264 1080p исчез → убедиться, что поднимается `video.MetadataChanged` со свежим `snapshot`, а `engine.yt` на скачивание не вызывается.
3. `test_download_video_re_resolves_filename_collision_under_lock`: во время замоканного этапа склейки создать `Title.mp4` в `target_dir` → убедиться, что `download_video` сохраняет новый файл как `Title (1080p).mp4`, не перезаписывая существующий `Title.mp4`.
4. `test_download_video_cancel_cleans_staging_and_leaves_no_output`: выставить `cancel` на этапе загрузки звука → `engine.Cancelled`, нет файлов в `target_dir`, временная папка в `cache` удалена.
5. `test_verify_video_file_checks_audio_count_for_silent_and_sound`: проверить `verify_video_file` через мок `engine.info` для `has_audio=True` (1v+1a OK, 1v+0a → `Problem`) и `has_audio=False` (1v+0a OK, 1v+1a → `Problem`), а также несоответствие кодека/разрешения/длительности.
6. `test_real_ffmpeg_mux_and_verify_mp4_and_mkv` (интеграционный тест, пропускается через `unittest.SkipTest`, только если `shutil.which("ffmpeg")` и `shutil.which("ffprobe")` отсутствуют): сгенерировать короткие синтетические потоки H.264+AAC (для MP4) и VP9+Opus (для MKV) с помощью `ffmpeg`, прогнать реальную функцию склейки и `verify_video_file` + `publish`, убедиться в отсутствии перекодирования, валидности `ffprobe` и точном `SHA-256`.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `.\.venv\Scripts\python.exe -m unittest tests.test_video.TestVideoPipeline -v`
Expected: FAIL (`AttributeError: module 'video' has no attribute 'download_video'`).

- [ ] **Step 3: Реализовать `MetadataChanged`, `verify_video_file`, `mux_video` и `download_video` в `src/video.py`**

- В `download_video`:
  - Внутри `with engine.runtime.server(status, cancel=cancel):`:
    - Если `snapshot is None` или `snapshot[1].get("id") != vid` или `time.monotonic() - snapshot[0] >= 300`:
      - Запросить свежие `meta = engine.read_metadata(vid, cancel=cancel)`, упаковать `fresh = (time.monotonic(), meta)`.
      - Пересчитать `catalog = analyze_formats(meta)` и `resolved = resolve_selection(catalog, quality_pref, format_pref)`.
      - Если `isinstance(resolved, ResolutionConflict)` или ключевые параметры `(video_format_id, audio_format_id, width, height, fps, is_hdr, has_audio, container)` отличаются от `plan.candidate` → `raise MetadataChanged(fresh, "Список доступных форматов обновился. Проверьте параметры и подтвердите скачивание.")`.
    - Выделить рабочий каталог `work = engine.DATA / "cache" / "video" / vid / uuid.uuid4().hex`.
    - Этап 1 (`stage("video")`): скачать видеопоток `yt(..., timeout=3600, show_progress=True)` с шаблоном `video.%(ext)s`, прогресс `0 → 65` (или `0 → 85` для совмещённого/беззвучного).
    - Этап 2 (`stage("audio")`, только если `not candidate.is_muxed and candidate.has_audio`): скачать аудиопоток `yt(..., timeout=3600, show_progress=True)` с шаблоном `audio.%(ext)s`, прогресс `65 → 85`.
    - Этап 3 (`stage("merge")`): вызвать `engine.ff(..., timeout=1800, cancel=cancel)` с `-c copy` (для MP4 добавить `-movflags +faststart`; для `has_audio and not is_muxed` маппинг `-map 0:v:0 -map 1:a:0`; для `is_muxed and has_audio` — `-map 0:v:0 -map 0:a:0`; для `not has_audio` — `-map 0:v:0`), получить `staged = work / ("output." + candidate.container)`.
    - Проверить `verify_video_file(staged, candidate, catalog.duration, cancel=cancel)` и посчитать `checksum = engine.digest(staged, cancel=cancel)` (прогресс `95`).
    - Под `with engine.lock(engine.DATA / "video_locks" / folder_key):` заново просканировать `occupied, _ = video_folder_summary(target_dir)` и вычислить `final_name, _ = resolve_video_filename(...)`, затем вызвать `engine.publish(staged, target_dir / final_name, checksum, prefix=".video-", cancel=cancel)`.
    - После возврата из `publish` файл уже атомарно переименован — отметить `stage("done")`, `progress(100)` и вернуть результат.
    - В `finally` удалить `work` и пустой родительский каталог `work.parent`.

- [ ] **Step 4: Запустить все тесты**

Run: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`
Expected: Все тесты (включая реальный `ffmpeg`/`ffprobe`, если установлен в системе) проходят (PASS).

- [ ] **Step 5: Коммит**

```powershell
git add src/video.py tests/test_video.py
git commit -m "feat(video): add 3-stage download, lossless merge, ffprobe verify, and stale check"
```

---

### Task 4: Независимые панели режимов (`src/panels.py`) и интеграция единого окна (`src/main.py`)

**Files:**
- Create: `src/panels.py`
- Modify: `src/main.py:36-48` (`DEFAULTS`), `src/main.py:209-795` (`Window.__init__`, `build_ui`), `src/main.py:823-1555` (`apply_theme`, `update_folder_info`, `update_preview_details`, `link_changed`, `begin_preview`, `finish_preview`), `src/main.py:1856-2140` (`state`, `job`, `add`, `poll`, `load_settings`, `main` `--smoke-test`)
- Test: `tests/test_video.py`

**Interfaces:**
- Consumes:
  - Из `src/engine.py`: `Library`, `EXTRA_FIELDS`, `suggested_tags`, `validate_field`, `preview`, `preview_summary`, `fetch_thumbnail`, `youtube_id`, `Cancelled`, `Problem`.
  - Из `src/video.py`: `FORMAT_LABELS`, `FORMAT_MKV`, `FORMAT_MP4`, `QUALITY_MAX`, `QUALITY_UP_TO_1080`, `MetadataChanged`, `ResolutionConflict`, `VideoPlan`, `analyze_formats`, `download_video`, `format_stage_line`, `format_video_count`, `quality_options`, `resolve_selection`, `resolve_video_filename`, `video_folder_summary`.
- Produces:
  - В `src/panels.py`:
    - `class AudioPanel`: инкапсулирует виджеты формы аудио (Название, Исполнитель, Поменять местами, переключатель «Дополнительные теги», Сбросить правки, Обновить теги, боковую панель доп. тегов `details`), хранит `tags`, `dirty`, `validation_errors`, методы `show()`, `hide()`, `set_locked(locked, ready, busy)`, `fill_from_meta(meta)`, `clear_for_new_video()`, `reset_edits()`.
    - `class VideoPanel`: инкапсулирует виджеты формы видео (Качество `Combobox`, Формат `Combobox`, подсказку `notice_lbl`, блок конфликта с динамическими кнопками выбора `conflict_frame`, итоговую строку `summary_lbl`), раздельно хранит **предпочтения** (`saved_quality`, `saved_format` → пишутся в `settings.json` только при выборе пользователем в `Combobox`) и **временный выбор на текущий ролик** (`override_quality`, `override_format` → выставляются кнопками конфликта и сбрасываются при смене ссылки). Предоставляет `set_catalog(catalog)`, `clear_video()`, `current_resolution() -> VideoPlan | ResolutionConflict | None`, `effective_prefs() -> tuple[str, str]`, `set_locked(locked)`, `show()`, `hide()`.
  - В `src/main.py`:
    - Новые ключи `DEFAULTS` и санитайзер в `load_settings()`: `media_mode="audio"`, `video_dir=""`, `video_recent=[]`, `video_quality="up_to_1080p"`, `video_format="mp4"`.
    - Методы `Window`: `set_media_mode(mode)`, `open_last_video()`, `primary_action()` (единая точка для главной кнопки и `Ctrl+Return`), `video_button_state() -> tuple[str, bool]`, обработка `kind == "video_done"` и `kind == "video_refresh"` (от `MetadataChanged`) в `poll()`.

- [ ] **Step 1: Написать падающие GUI-тесты в `tests/test_video.py`**

Добавить `TestVideoGUI(unittest.TestCase)` (с тем же паттерном мокинга `prepare`/`mainloop`/`deiconify`/`after`, что и `TestApp.test_form`):
1. `test_load_settings_sanitizes_invalid_video_keys`: при некорректных `media_mode`, `video_quality`, `video_format`, `video_recent` в `settings.json` `load_settings()` возвращает валидные дефолты.
2. `test_mode_switch_preserves_url_snapshot_cover_and_audio_edits`:
   - В режиме `audio` вставить ссылку, получить `finish_preview`, отредактировать `TITLE` и `ALBUM` (при включённом `advanced`), переключиться на `video`, проверить: URL сохранён, `snapshot` сохранён, доп. панель тегов скрыта, счётчик показывает `"N видео"`, папка переключилась на папку видео.
   - Вернуться в `audio`: отредактированные `TITLE`, `ALBUM`, `dirty` и видимость `advanced` полностью сохранены.
3. `test_video_conflict_click_is_per_video_override_not_persisted`:
   - В режиме `video` с предпочтениями `("max", "mp4")` загрузить 4K VP9 + 1080p H.264 ролик → виден конфликт с кнопками `MP4 в 1080p` и `MKV в 4K`, кнопка «Скачать видео» отключена.
   - Кликнуть `MKV в 4K` → конфликт исчез, «Скачать видео» активна, итоговая строка начинается с `MKV · 3840 × 2160`, при этом `settings["video_format"]` остался `"mp4"`.
   - Сменить ссылку на другой ролик → временный override сброшен, снова применяются предпочтения `("max", "mp4")`.
   - Явно выбрать `MKV · исходное качество` в выпадающем списке → `settings["video_format"] == "mkv"`.
4. `test_video_primary_button_four_states_and_mode_switch_restore`:
   - Пустая ссылка → `"Получить сведения"`, disabled.
   - Валидная ссылка до запроса → `"Получить сведения"`, enabled.
   - Идёт запрос (`previewing=True`) → `"Получение сведений…"`, disabled.
   - Ошибка предпросмотра (`preview_failed=True`) → `"Повторить запрос"`, enabled; переключение `video → audio → video` сохраняет `"Повторить запрос"` и enabled.
   - Успешный предпросмотр без конфликта → `"Скачать видео"`, enabled; при конфликте → `"Скачать видео"`, disabled (и сохраняется после `video → audio → video`).
5. `test_mode_switcher_locked_during_download_and_metadata_changed_refreshes_ui`:
   - При `busy=True, previewing=False` кнопки переключателя `Аудио | Видео` отключены (`disabled`).
   - При получении сообщения `("video_refresh", (vid, fresh_snapshot, msg))` в `poll()` обновляются `self.snapshot`, каталог форматов видео и статус с просьбой подтвердить загрузку.
6. `test_smoke_test_covers_both_themes_and_both_modes`: создать `Window(..., hidden=True)` для `"dark"` и `"light"`, убедиться, что переключение в `"video"` и обратно проходит без `TclError`.

- [ ] **Step 2: Запустить GUI-тесты и убедиться, что они падают**

Run: `.\.venv\Scripts\python.exe -m unittest tests.test_video.TestVideoGUI -v`
Expected: FAIL (`AttributeError` / отсутствуют новые ключи и методы).

- [ ] **Step 3: Создать `src/panels.py` с `AudioPanel` и `VideoPanel`**

- `AudioPanel`: перенести в него создание полей `TITLE`, `ARTIST`, `swap_btn`, `toggle`, `reset_tags_btn`, `refresh_btn` и боковой карточки `details` (дополнительные теги, валидация, `source` label), сохранив на `Window` все публичные атрибуты (`self.tags`, `self.dirty`, `self.advanced`, `self.toggle`, `self.entries`, `self.details`), чтобы существующие тесты в `tests/test_app.py` (`test_form`) работали без единой поломки!
- `VideoPanel`:
  - Двухколоночная сетка: «Качество» (`Combobox` readonly) и «Формат» (`Combobox` readonly).
  - Метка подсказки (`notice_lbl`, стиль `CardMuted.TLabel` / `CardWarn.TLabel`, показывается когда максимум ролика ниже 1080p или при временном откате отсутствующей ступени).
  - Карточка/строка конфликта (`conflict_frame`, стиль `CardInner.TFrame`, скрыта когда конфликта нет): текст предупреждения `CardWarn.TLabel` + ряд кнопок разрешения конфликта (`Card.Toolbutton` / `TButton`), клик по которым выставляет только `override_quality` / `override_format` и уведомляет `Window` пересчитать предпросмотр и состояние кнопки.
  - Итоговая строка (`summary_lbl`, стиль `CardField.TLabel` при готовом плане и `CardMuted.TLabel` при подсказке).
  - Поповер-списки обоих `Combobox` стилизуются в `apply_theme` так же, как `self.folder`, чтобы тёмная тема выглядела идеально.

- [ ] **Step 4: Интегрировать переключатель режима и видеорежим в `src/main.py`**

- В `DEFAULTS` и `load_settings()`: добавить и провалидировать `media_mode`, `video_dir`, `video_recent`, `video_quality`, `video_format`.
- В `Window`:
  - Хранить раздельно `self.library` (папка аудио) и `self.video_dir` (папка видео), `self.last_saved_audio` (alias `self.last_saved` для совместимости) и `self.last_saved_video`, а также `self.preview_failed = False`.
  - В `build_ui()`: добавить компактный сегментированный переключатель `Аудио | Видео` (`Segmented.TButton` / активный и неактивный стиль в обеих темах) над карточкой «Папка сохранения». В основной карточке разместить общую верхнюю часть (URL + предпросмотр) и переключение между `self.audio_panel` и `self.video_panel`.
  - В `update_folder_info()` и `change()` / `choose()` / `reset_dir`: работать с папкой и историей `recent` / `video_recent` активного режима и показывать `format_track_count` для аудио или `video.format_video_count` для видео.
  - В `update_preview_details()`: в режиме видео показывать метаданные ролика (`длительность · канал`), итоговое имя файла из `video.resolve_video_filename` и ненавязчивую пометку, если был добавлен суффикс, чтобы не перезаписать существующий файл.
  - В `link_changed()`: сбрасывать `self.preview_failed = False`, `self.video_panel.clear_video()` (обнуляя временный override конфликта, но не `settings`), сохраняя очистку аудиополей как раньше.
  - В `finish_preview()`: при ошибке выставлять `self.preview_failed = True`; при успехе передавать `video.analyze_formats(meta)` в `self.video_panel.set_catalog(...)` (независимо от того, какой режим сейчас активен — при переключении всё уже готово!).
  - В `state()`:
    - Блокировать кнопки `Аудио | Видео` при `locked = self.busy and not self.previewing`.
    - Переключать нижнюю левую кнопку: `Показать файл` (`reveal_last_file`) в аудио vs `Открыть файл` (`open_last_video`, `os.startfile`) в видео.
    - В видеорежиме задавать текст и `state` главной кнопки ровно по 4 состояниям спецификации (и `Повторить проверку`, если `not self.ready`).
  - В `primary_action()` (привязана к главной кнопке и `Ctrl+Return`): в аудио вызывает `self.add()`; в видео — если `not self.ready`, вызывает `self.prepare()`; если `self.snapshot is None`, вызывает `self.refresh_preview()`; иначе запускает `self.download_video_job()`.
  - В `download_video_job()` и `poll()`:
    - Обрабатывать события `("stage", stage_key)` для вывода строки `Загрузка видео → Загрузка звука → Объединение → Готово`.
    - При `video.MetadataChanged as exc` отправлять в очередь `("video_refresh", (vid, exc.snapshot, str(exc)))` → в `poll()` обновить `self.snapshot`, вызвать `video_panel.set_catalog(analyze_formats(fresh_meta))`, показать предупреждение и попросить подтвердить скачивание.
    - При успехе `("video_done", result)` сохранить `self.last_saved_video`, обновить счётчик видео в папке, показать `Загрузка видео → Загрузка звука → Объединение → Готово` + имя сохранённого файла.
  - В `--smoke-test`: проверять обе темы (`dark`, `light`), открытие настроек, а также переключение в режим `video` и обратно.

- [ ] **Step 5: Запустить полный набор тестов и `--smoke-test`**

Run:
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe src\main.py --smoke-test
```
Expected: Все тесты PASS, `--smoke-test` завершается с кодом `0`.

- [ ] **Step 6: Коммит**

```powershell
git add src/panels.py src/main.py tests/test_video.py
git commit -m "feat(ui): add Audio/Video switcher and modular Video download panel"
```

---

### Task 5: Документация и финальная проверка проекта

**Files:**
- Modify: `README.md`

**Interfaces:**
- Consumes: итоговое поведение из Task 1–4.
- Produces: актуальная пользовательская документация в `README.md`.

- [ ] **Step 1: Обновить `README.md`**

Описать режим «Видео»:
- Переключатель `Аудио | Видео` и сохранение ссылки/обложки/тегов при переключении.
- Раздельные папки сохранения и настройки для аудио и видео.
- Выбор качества (по умолчанию «До 1080p», Shorts по короткой стороне с фактическими размерами `W × H`, предупреждение если доступно ниже) и формата (`MP4 · совместимость` H.264 + AAC и `MKV · исходное качество` без перекодирования), явный выбор при конфликте MP4, отметка `HDR` и `Без звука`.
- Этапы загрузки (`Загрузка видео → Загрузка звука → Объединение → Готово`), «Отмена», «Открыть файл», защита от перезаписи с умными суффиксами, базовая проверка `ffprobe` и `SHA-256` при копировании.

- [ ] **Step 2: Выполнить финальную верификацию**

Run:
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe src\main.py --smoke-test
git status --short
```
Expected: Все модульные и интеграционные тесты PASS, `--smoke-test` возвращает код `0`, в репозитории нет лишних файлов из `data/`.

- [ ] **Step 3: Коммит документации**

```powershell
git add README.md
git commit -m "docs: document video download mode in README"
```
