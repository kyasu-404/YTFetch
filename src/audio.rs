//! Audio import, validation, duplicate detection and library journals.
mod ogg;
mod pipeline;
mod tags;
#[cfg(test)]
mod tests;

use crate::{
    Task, data,
    media::{self, Snapshot, digest, publish, write_json, youtube_id},
    runtime::Runtime,
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{ErrorKind, Write},
    path::{Path, PathBuf},
    time::{Duration, UNIX_EPOCH},
};
pub use tags::{EXTRA_FIELDS, Tags, field, filename, suggested_tags, validate_field};
use unicode_casefold::UnicodeCaseFold;

#[derive(Clone, Debug, Default)]
pub struct Summary {
    pub stems: HashSet<String>,
    pub by_vid: HashMap<String, String>,
}

#[derive(Debug)]
pub struct Imported {
    pub file: String,
    pub codec: String,
    pub bitrate: u64,
    pub summary: Summary,
    pub csv_ok: bool,
}

#[derive(Clone, Debug)]
pub struct Library {
    pub music: PathBuf,
    state: PathBuf,
}

struct Track<'a> {
    url: &'a str,
    title: &'a str,
    artist: &'a str,
    edits: &'a Tags,
}

struct Source {
    meta: V,
    format: V,
    audio: PathBuf,
    cover: PathBuf,
}

type View = HashMap<String, [u64; 2]>;

fn folded(value: &str) -> String {
    value.case_fold().collect()
}

fn stem(name: &str) -> String {
    folded(
        &Path::new(name)
            .file_stem()
            .unwrap_or_default()
            .to_string_lossy(),
    )
}

fn choose_name(title: &str, artist: &str, occupied: &HashSet<String>) -> Result<String> {
    let mut name = filename(title)?;
    if occupied.contains(&folded(&name)) && !artist.is_empty() {
        name = filename(&format!("{title} [{artist}]"))?;
    }
    Ok(name)
}

pub fn preview_filename(
    title: &str,
    artist: &str,
    ext: &str,
    occupied: &HashSet<String>,
) -> (String, Option<String>) {
    if title.trim().is_empty() {
        return (String::new(), None);
    }
    match choose_name(title.trim(), artist.trim(), occupied) {
        Ok(name) => {
            let warning = occupied
                .contains(&folded(&name))
                .then(|| "Такое имя файла уже занято. Уточните название.".into());
            (format!("{name}{ext}"), warning)
        }
        Err(e) => (String::new(), Some(e.to_string())),
    }
}

fn stamp(path: &Path) -> Result<[u64; 2]> {
    let stat = fs::metadata(path)?;
    let ns = stat
        .modified()?
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    Ok([stat.len(), u64::try_from(ns)?])
}

fn text(value: &V) -> &str {
    value.as_str().unwrap_or_default()
}

fn csv_cell(value: &V) -> String {
    match value {
        V::Null => String::new(),
        V::String(s)
            if s.starts_with(['\t', '\n', '\r'])
                || s.trim_start_matches([' ', '\t', '\n', '\r'])
                    .starts_with(['=', '+', '-', '@']) =>
        {
            format!("'{s}")
        }
        V::String(s) => s.clone(),
        other => other.to_string(),
    }
}

impl Library {
    pub fn new(folder: impl AsRef<Path>) -> Self {
        let music = std::path::absolute(&folder).unwrap_or_else(|_| folder.as_ref().to_owned());
        let state = data().join("libraries").join(media::folder_key(&music));
        Self { music, state }
    }

    fn manifest(&self) -> Vec<V> {
        let raw = fs::read(self.state.join("manifest.json")).unwrap_or_default();
        let mut doc =
            serde_json::from_slice::<V>(raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&raw))
                .unwrap_or_default();
        match doc.get_mut("items").map(V::take) {
            Some(V::Array(items)) => items,
            _ => Vec::new(),
        }
    }

    fn files(&self) -> Result<HashSet<String>> {
        let mut files = HashSet::new();
        for entry in fs::read_dir(&self.music)
            .with_context(|| format!("Папка библиотеки не найдена: {}", self.music.display()))?
        {
            let entry = entry?;
            let path = entry.path();
            let ext = path
                .extension()
                .unwrap_or_default()
                .to_string_lossy()
                .to_ascii_lowercase();
            if matches!(
                ext.as_str(),
                "opus" | "m4a" | "mp3" | "flac" | "ogg" | "wav" | "aac" | "webm"
            ) && (entry.file_type()?.is_file() || path.is_file())
            {
                files.insert(entry.file_name().to_string_lossy().into_owned());
            }
        }
        Ok(files)
    }

    fn snapshot(&self) -> Result<View> {
        self.files()?
            .into_iter()
            .map(|name| {
                let st = stamp(&self.music.join(&name))?;
                Ok((name, st))
            })
            .collect()
    }

    pub fn folder_summary(&self) -> Summary {
        let Ok(files) = self.files() else {
            return Summary::default();
        };
        let mut summary = Summary {
            stems: files.iter().map(|name| stem(name)).collect(),
            ..Summary::default()
        };
        for row in self.manifest() {
            let id = text(&row["youtube_id"]);
            let name = text(&row["file"]);
            if !id.is_empty() && files.contains(name) {
                summary.by_vid.insert(id.into(), name.into());
            }
        }
        summary
    }

    fn save(&self, rows: &[V]) -> Result<bool> {
        write_json(
            &self.state.join("manifest.json"),
            &json!({"library":self.music,"items":rows}),
        )?;
        let mut temp = tempfile::NamedTempFile::new_in(&self.state)?;
        temp.write_all(b"\xef\xbb\xbf")?;
        {
            let mut writer = csv::WriterBuilder::new()
                .delimiter(b';')
                .terminator(csv::Terminator::CRLF)
                .from_writer(&mut temp);
            writer.write_record([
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
            ])?;
            for row in rows {
                writer.write_record(
                    [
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
                    ]
                    .map(|key| csv_cell(&row[key])),
                )?;
            }
            writer.flush()?;
        }
        let dest = self.state.join("tracks.csv");
        for retry in 0..=20 {
            match temp.persist(&dest) {
                Ok(_) => return Ok(true),
                Err(e)
                    if e.error.kind() == ErrorKind::PermissionDenied
                        || e.error.raw_os_error() == Some(32) =>
                {
                    if retry == 20 {
                        return Ok(false);
                    }
                    temp = e.file;
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(e) => return Err(e.error.into()),
            }
        }
        unreachable!()
    }

    fn index(&self, rt: &Runtime, task: &Task) -> Result<(Vec<V>, View)> {
        task.check()?;
        fs::create_dir_all(&self.state)?;
        task.status("Проверка дубликатов…");
        let view = self.snapshot()?;
        let old = self.manifest();
        let mut by_name = HashMap::new();
        let mut by_hash = HashMap::new();
        let mut by_pcm = HashMap::new();
        for row in &old {
            let name = text(&row["file"]);
            let hash = text(&row["sha256"]);
            if !name.is_empty() && !hash.is_empty() {
                by_name.insert(name, row);
                by_hash.insert(hash, row);
                let pcm = text(&row["pcm_sha256"]);
                let id = text(&row["youtube_id"]);
                if !pcm.is_empty() && !id.is_empty() {
                    by_pcm.insert(pcm, id);
                }
            }
        }
        let mut names: Vec<_> = view.keys().collect();
        names.sort_by_cached_key(|name| folded(name));
        let mut rows = Vec::with_capacity(names.len());
        for name in names {
            task.check()?;
            let path = self.music.join(name);
            let st = json!(view[name]);
            let old = by_name
                .get(name.as_str())
                .filter(|row| row["stamp"] == st)
                .copied();
            let checksum = match old {
                Some(row) => text(&row["sha256"]).to_owned(),
                None => digest(&path, task)?,
            };
            let mut row = old
                .or_else(|| by_hash.get(checksum.as_str()).copied())
                .cloned()
                .unwrap_or_else(|| json!({}));
            let incomplete = text(&row["codec"]).is_empty()
                || text(&row["pcm_sha256"]).is_empty()
                || ["title", "artist", "youtube_id"]
                    .iter()
                    .any(|&key| !row[key].is_string());
            if row["unreadable"] != true && incomplete {
                match pipeline::scan(rt, &path, task) {
                    Ok(scanned) => {
                        // Keep verified details and user-entered tags in legacy rows.
                        for (key, value) in scanned.as_object().unwrap() {
                            if row[key].is_null()
                                || row[key] == ""
                                || (value.is_string() && !row[key].is_string())
                            {
                                row[key] = value.clone();
                            }
                        }
                    }
                    Err(_) => {
                        task.check()?;
                        row["unreadable"] = true.into();
                    }
                }
            }
            if text(&row["youtube_id"]).is_empty()
                && let Some(id) = by_pcm.get(text(&row["pcm_sha256"]))
            {
                row["youtube_id"] = json!(id);
            }
            row["file"] = json!(name);
            row["stamp"] = st;
            row["sha256"] = checksum.into();
            let id = text(&row["youtube_id"]);
            if !id.is_empty() {
                row["url"] = format!("https://www.youtube.com/watch?v={id}").into();
            }
            rows.push(row);
        }
        task.check()?;
        self.save(&rows)?;
        Ok((rows, view))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn add(
        &self,
        rt: &mut Runtime,
        url: &str,
        title: &str,
        artist: &str,
        edits: &Tags,
        snapshot: Option<&Snapshot>,
        task: &Task,
    ) -> Result<Imported> {
        self.import(
            rt,
            Track {
                url,
                title,
                artist,
                edits,
            },
            task,
            |rt, vid, cache, task| pipeline::fetch(rt, vid, cache, snapshot, task),
        )
    }

    fn import(
        &self,
        rt: &mut Runtime,
        input: Track<'_>,
        task: &Task,
        fetch: impl FnOnce(&mut Runtime, &str, &Path, &Task) -> Result<Source>,
    ) -> Result<Imported> {
        task.check()?;
        task.progress(3);
        let vid = youtube_id(input.url)?;
        let edits = tags::validate_edits(input.edits)?;
        let title = field(input.title)?;
        let artist = field(input.artist)?;
        filename(&title)?;
        let _lock = media::lock(&self.state)?;
        let (mut rows, view) = self.index(rt, task)?;
        task.progress(10);
        let mut summary = Summary {
            stems: view.keys().map(|name| stem(name)).collect(),
            ..Summary::default()
        };
        let title_key = folded(&title);
        let artist_key = folded(&artist);
        for row in &rows {
            let file = text(&row["file"]);
            let id = text(&row["youtube_id"]);
            if !id.is_empty() {
                summary.by_vid.insert(id.into(), file.into());
            }
            ensure!(
                row["youtube_id"] != vid,
                "Этот ролик уже есть в библиотеке — {file}"
            );
            ensure!(
                title_key != folded(text(&row["title"]))
                    || artist_key != folded(text(&row["artist"])),
                "Уже есть {file}. Для другой версии уточните название."
            );
        }
        let name = choose_name(&title, &artist, &summary.stems)?;
        ensure!(
            !summary.stems.contains(&folded(&name)),
            "Такое имя файла уже занято. Уточните название версии."
        );
        let cache = self.state.join("cache");
        let source = fetch(rt, &vid, &cache, task)?;
        let folder = source.audio.parent().context("Неверная папка кэша.")?;
        ensure!(
            folder.canonicalize()?.starts_with(cache.canonicalize()?),
            "Неверная папка кэша."
        );
        let stage = tempfile::tempdir_in(folder)?;
        let track = Track {
            title: &title,
            artist: &artist,
            edits: &edits,
            ..input
        };
        let (tmp, mut row) = pipeline::prepare(rt, &source, &track, stage.path(), task)?;
        task.check()?;
        task.status("Проверка совпадений по звуку…");
        for item in &rows {
            ensure!(
                item["pcm_sha256"] != row["pcm_sha256"],
                "Такая запись уже есть — {}",
                text(&item["file"])
            );
        }
        let file = format!(
            "{name}.{}",
            tmp.extension()
                .context("Неизвестный контейнер.")?
                .to_string_lossy()
        );
        let end = self.music.join(&file);
        ensure!(
            self.snapshot()? == view && !end.exists(),
            "Содержимое папки изменилось. Повторите добавление."
        );
        task.status("Сохранение трека…");
        task.progress(95);
        row["file"] = json!(file);
        row["stamp"] = json!(stamp(&tmp)?);
        write_json(&stage.path().join("verified.json"), &row)?;
        let checksum = text(&row["sha256"]).to_owned();
        publish(&tmp, &end, &checksum, ".music-", task)?;
        // After the atomic rename, cancellation must never delete a completed track.
        let committed = Task::default();
        ensure!(
            digest(&end, &committed)? == checksum,
            "Контрольная сумма после переноса изменилась."
        );
        row["stamp"] = json!(stamp(&end)?);
        let codec = text(&row["codec"]).to_ascii_uppercase();
        let bitrate = row["bitrate"].as_u64().unwrap_or_default();
        rows.push(row);
        let csv_ok = match self.save(&rows) {
            Ok(ok) => ok,
            Err(error) => {
                if tmp.is_file() && digest(&end, &committed).is_ok_and(|hash| hash == checksum) {
                    let _ = fs::remove_file(&end);
                }
                return Err(error);
            }
        };
        drop(stage);
        if let Ok(root) = cache.canonicalize() {
            for path in [&source.audio, &source.cover] {
                if path.canonicalize().is_ok_and(|p| p.starts_with(&root)) {
                    let _ = fs::remove_file(path);
                }
            }
            if folder.canonicalize().is_ok_and(|p| p.starts_with(&root)) {
                for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
                    if entry
                        .file_name()
                        .to_string_lossy()
                        .starts_with("incomplete-")
                    {
                        let _ = fs::remove_file(entry.path());
                    }
                }
                let _ = fs::remove_dir(folder);
                let _ = fs::remove_dir(cache.join(&vid));
            }
        }
        task.progress(100);
        summary.stems.insert(stem(&file));
        summary.by_vid.insert(vid, file.clone());
        Ok(Imported {
            file,
            codec,
            bitrate,
            summary,
            csv_ok,
        })
    }
}
