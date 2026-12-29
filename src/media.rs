//! Shared extraction, selection and verified publication for audio and video.
use crate::{Task, VERSION, data, process, runtime::Runtime};
use anyhow::{Context, Result, ensure};
use serde_json::Value as V;
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{Read, Write},
    path::Path,
    process::Command,
    time::{Duration, Instant},
};
use tempfile::{Builder, NamedTempFile};
use url::Url;

pub fn lock(folder: &Path) -> Result<File> {
    fs::create_dir_all(folder)?;
    let f = File::options()
        .create(true)
        .append(true)
        .read(true)
        .open(folder.join("import.lock"))?;
    f.try_lock()
        .context("Уже выполняется операция. Дождитесь её окончания.")?;
    Ok(f)
}

pub fn folder_key(folder: &Path) -> String {
    let path = folder
        .canonicalize()
        .or_else(|_| std::path::absolute(folder))
        .unwrap_or_else(|_| folder.into());
    let path = path.to_string_lossy().replace('/', r"\");
    let clean = if let Some(rest) = path.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else {
        path.trim_start_matches(r"\\?\").to_string()
    };
    format!("{:x}", Sha256::digest(clean.to_lowercase().as_bytes()))[..24].to_string()
}

pub fn write_json(path: &Path, v: &impl serde::Serialize) -> Result<()> {
    let dir = path.parent().context("Не указана папка")?;
    fs::create_dir_all(dir)?;
    let mut temp = NamedTempFile::new_in(dir)?;
    temp.write_all(&serde_json::to_vec_pretty(v)?)?;
    temp.as_file_mut().sync_all()?;
    for retry in 0..=20 {
        match temp.persist(path) {
            Ok(_) => break,
            Err(e) if retry < 20 => {
                temp = e.file;
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(e) => return Err(e.error.into()),
        }
    }
    Ok(())
}

fn chunks(path: &Path, task: &Task, mut consume: impl FnMut(&[u8]) -> Result<()>) -> Result<()> {
    task.check()?;
    let mut file = File::open(path)?;
    let mut buffer = vec![0; 1024 * 1024];
    loop {
        let n = file.read(&mut buffer)?;
        task.check()?;
        if n == 0 {
            return Ok(());
        }
        consume(&buffer[..n])?;
    }
}

pub fn digest(p: &Path, task: &Task) -> Result<String> {
    let mut h = Sha256::new();
    chunks(p, task, |bytes| {
        h.update(bytes);
        Ok(())
    })?;
    Ok(format!("{:x}", h.finalize()))
}

pub fn publish(tmp: &Path, end: &Path, checksum: &str, prefix: &str, task: &Task) -> Result<()> {
    task.check()?;
    // Stage on the destination volume. Never replace a file created by
    // someone else between the last directory scan and this rename.
    let mut partial = Builder::new()
        .prefix(prefix)
        .suffix(".part")
        .tempfile_in(end.parent().context("Папка сохранения недоступна.")?)?;
    chunks(tmp, task, |bytes| Ok(partial.write_all(bytes)?))?;
    partial.as_file_mut().sync_all()?;
    ensure!(
        digest(partial.path(), task)? == checksum,
        "Копия не прошла проверку. Повторите сохранение."
    );
    task.seal()?;
    partial.persist_noclobber(end).map_err(|e| e.error)?;
    Ok(())
}

pub fn youtube_id(raw: &str) -> Result<String> {
    fn valid(s: &str) -> bool {
        s.len() == 11
            && s.bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
    }
    let raw = raw.trim().trim_matches(['<', '>', '"']);
    if valid(raw) {
        return Ok(raw.to_owned());
    }
    let s = if raw.contains("://") {
        raw.to_owned()
    } else {
        format!("https://{raw}")
    };
    let u = Url::parse(&s).context("Не удалось прочитать ссылку.")?;
    let invalid = "Вставьте ссылку на одно видео YouTube.";
    ensure!(
        matches!(u.scheme(), "http" | "https") && u.username().is_empty() && u.password().is_none(),
        invalid
    );
    let mut parts = u.path().trim_matches('/').split('/');
    let first = parts.next().unwrap_or_default();
    let id = match u.host_str().unwrap_or_default() {
        "youtu.be" | "www.youtu.be" => Some(first.into()),
        "youtube.com"
        | "www.youtube.com"
        | "music.youtube.com"
        | "m.youtube.com"
        | "youtube-nocookie.com"
        | "www.youtube-nocookie.com" => match first {
            "watch" => u
                .query_pairs()
                .find(|(k, v)| k == "v" && !v.is_empty())
                .map(|(_, v)| v.into_owned()),
            "shorts" | "embed" | "live" | "v" => parts.next().map(String::from),
            _ => None,
        },
        _ => None,
    };
    id.filter(|s| valid(s)).context(invalid)
}

fn num(v: &V) -> f64 {
    v.as_f64().unwrap_or_default()
}

pub(crate) fn rate(f: &V) -> f64 {
    if num(&f["abr"]) > 0.0 {
        num(&f["abr"])
    } else {
        num(&f["tbr"])
    }
}

pub fn choose(formats: &V, aac_only: bool) -> Result<&V> {
    let mut best = None;
    for f in formats.as_array().into_iter().flatten() {
        let codec = f["acodec"].as_str().unwrap_or_default();
        let opus = codec == "opus";
        let id = f["format_id"].as_str().unwrap_or_default();
        if f["vcodec"] != "none"
            || !matches!(f["has_drm"], V::Null | V::Bool(false))
            || !(opus && !aac_only || codec.starts_with("aac") || codec.starts_with("mp4a"))
            || (!f["ext"].is_null()
                && !matches!(
                    f["ext"].as_str(),
                    Some("webm" | "m4a" | "mp4" | "ogg" | "opus" | "aac")
                ))
            || id.is_empty()
            || !id
                .chars()
                .all(|c| c.is_alphanumeric() || matches!(c, '_' | '-' | '.'))
        {
            continue;
        }
        let note = f["format_note"].as_str().unwrap_or_default().to_lowercase();
        let lang = num(&f["language_preference"]);
        let channels = f["audio_channels"].as_u64().filter(|n| *n > 0).unwrap_or(2);
        let sample = num(&f["asr"]);
        let weighted = rate(f) * if opus { 1.12 } else { 1.0 };
        let key = (
            note.contains("original") || lang >= 10.0,
            !note.contains("descriptive") && !note.contains("dubbed"),
            !id.contains("drc") && !note.contains("drc"),
            channels == 2,
            channels.min(2),
            sample == 0.0 || sample >= 44100.0,
            weighted >= 200.0,
            weighted >= 115.0,
            f["quality"].as_f64().unwrap_or(-1.0),
            weighted,
            sample,
            lang,
        );
        if best.as_ref().is_none_or(|(prev, _)| key > *prev) {
            best = Some((key, f));
        }
    }
    best.map(|(_, f)| f)
        .context("Нет доступной отдельной дорожки Opus или AAC. Видеопоток не загружен.")
}

pub(crate) fn tool(rt: &Runtime, name: &str) -> Result<Command> {
    let mut command = process::command(
        rt.paths
            .get(name)
            .with_context(|| format!("Не найден {name}."))?,
    );
    if data().is_dir() {
        command.current_dir(data());
    }
    Ok(command)
}

fn bytes(mut pipe: std::process::ChildStdout) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    pipe.read_to_end(&mut out)?;
    Ok(out)
}

pub fn ff(rt: &Runtime, args: &[&str], task: &Task) -> Result<Vec<u8>> {
    ff_timeout(rt, args, 600, task)
}
pub fn ff_timeout(rt: &Runtime, args: &[&str], seconds: u64, task: &Task) -> Result<Vec<u8>> {
    process::stream(
        tool(rt, "ffmpeg")?
            .args(["-nostdin", "-v", "error", "-xerror"])
            .args(args),
        seconds,
        task,
        bytes,
    )
}

pub fn info(rt: &Runtime, p: &Path, task: &Task) -> Result<V> {
    let out = process::stream(
        tool(rt, "ffprobe")?
            .args([
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
            ])
            .arg(p),
        180,
        task,
        bytes,
    )?;
    Ok(serde_json::from_slice(&out)?)
}

pub fn parse_progress(line: &str) -> Option<f64> {
    let mut parts = line.split_once("YTFETCH_PCT:")?.1.splitn(4, ':');
    let done = parts.next()?.parse::<u64>().ok();
    let total = parts.next()?.parse::<u64>().ok().filter(|x| *x > 0);
    let estimate = parts.next()?.parse::<u64>().ok().filter(|x| *x > 0);
    if let (Some(n), Some(total)) = (done, total.or(estimate)) {
        return Some((n as f64 / total as f64).min(1.0));
    }
    let raw = parts.next()?.split_once('%')?.0;
    let pct = raw
        .rsplit(|c: char| !c.is_ascii_digit() && c != '.')
        .next()?
        .parse::<f64>()
        .ok()?;
    Some((pct / 100.0).clamp(0.0, 1.0))
}

pub fn yt(
    rt: &Runtime,
    vid: &str,
    params: &[&str],
    progress: Option<(u8, u8)>,
    timeout: u64,
    task: &Task,
) -> Result<Vec<u8>> {
    let mut cmd = tool(rt, "yt-dlp")?;
    cmd.args(rt.flags()).arg("--no-playlist");
    if progress.is_some() {
        cmd.args(["--progress","--newline","--progress-template",
            "download:YTFETCH_PCT:%(progress.downloaded_bytes)s:%(progress.total_bytes)s:%(progress.total_bytes_estimate)s:%(progress._percent_str)s"]);
    } else {
        cmd.arg("--no-progress");
    }
    cmd.args([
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
    ])
    .args(params)
    .arg(format!("https://www.youtube.com/watch?v={vid}"));
    if let Some((start, span)) = progress {
        process::with_progress(&mut cmd, timeout, task, |line| {
            if let Some(f) = parse_progress(line) {
                task.progress(start + (f * span as f64).round() as u8);
            }
        })
    } else {
        process::stream(&mut cmd, timeout, task, bytes)
    }
}

pub fn read_metadata(rt: &Runtime, vid: &str, seconds: u64, task: &Task) -> Result<V> {
    let raw = yt(
        rt,
        vid,
        &[
            "--simulate",
            "--skip-download",
            "--dump-single-json",
            "--no-write-thumbnail",
        ],
        None,
        seconds,
        task,
    )?;
    let meta: V = serde_json::from_slice(&raw).context("Не удалось прочитать сведения YouTube.")?;
    ensure!(
        meta["id"] == vid
            && meta["is_live"] != true
            && !matches!(
                meta["live_status"].as_str(),
                Some("is_live" | "is_upcoming")
            ),
        "Для добавления нужен завершённый ролик с этим ID."
    );
    Ok(meta)
}

#[derive(Clone, Debug)]
pub struct Snapshot {
    pub meta: V,
    pub at: Instant,
}
impl Snapshot {
    pub fn new(meta: V) -> Self {
        Self {
            meta,
            at: Instant::now(),
        }
    }
    pub fn fresh(&self, vid: &str) -> bool {
        self.meta["id"] == vid && self.at.elapsed() < Duration::from_secs(300)
    }
}

pub fn preview(rt: &mut Runtime, vid: &str, task: &Task) -> Result<Snapshot> {
    task.check()?;
    let _server = rt.server(task)?;
    Ok(Snapshot::new(read_metadata(rt, vid, 45, task)?))
}

#[derive(Default)]
pub struct Summary {
    pub duration: String,
    pub channel: String,
    pub format: String,
    pub ext: &'static str,
}

pub fn summary(meta: &V) -> Summary {
    let seconds = num(&meta["duration"]).round_ties_even() as u64;
    let duration = match seconds {
        0 => String::new(),
        1..3600 => format!("{}:{:02}", seconds / 60, seconds % 60),
        _ => format!(
            "{}:{:02}:{:02}",
            seconds / 3600,
            seconds / 60 % 60,
            seconds % 60
        ),
    };
    let channel = ["channel", "uploader"]
        .into_iter()
        .filter_map(|k| meta[k].as_str())
        .find(|s| !s.is_empty())
        .unwrap_or_default()
        .trim()
        .into();
    let mut summary = Summary {
        duration,
        channel,
        ext: ".opus",
        ..Default::default()
    };
    if let Ok(f) = choose(&meta["formats"], false) {
        let mut label = String::from(if f["acodec"] == "opus" {
            "OPUS"
        } else {
            summary.ext = ".m4a";
            "M4A · AAC"
        });
        let rate = rate(f).round_ties_even() as u64;
        if rate > 0 {
            label.push_str(&format!(" · {rate} kbps"));
        }
        summary.format = label;
    }
    summary
}

fn allowed(url: &Url) -> bool {
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && url.host_str().is_some_and(|h| {
            h == "img.youtube.com"
                || [".ytimg.com", ".googleusercontent.com", ".ggpht.com"]
                    .iter()
                    .any(|suffix| h.ends_with(suffix))
        })
}

pub fn thumbnail_url(meta: &V) -> Option<Url> {
    let url = |s: &V| Url::parse(s.as_str()?.trim()).ok().filter(allowed);
    meta["thumbnails"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|t| {
            let width = t["width"].as_u64().unwrap_or(320);
            Some((
                (
                    width.abs_diff(240),
                    std::cmp::Reverse(t["height"].as_u64().unwrap_or_default()),
                ),
                url(&t["url"])?,
            ))
        })
        .min_by_key(|(key, _)| *key)
        .map(|(_, url)| url)
        .or_else(|| url(&meta["thumbnail"]))
}

pub fn thumbnail(meta: &V, task: &Task) -> Option<image::RgbaImage> {
    let url = thumbnail_url(meta)?;
    task.check().ok()?;
    let client = reqwest::blocking::Client::builder()
        .user_agent(format!("YTFetch/{VERSION}"))
        .timeout(Duration::from_secs(8))
        .redirect(reqwest::redirect::Policy::custom(|r| {
            if r.previous().len() < 8 && allowed(r.url()) {
                r.follow()
            } else {
                r.stop()
            }
        }))
        .build()
        .ok()?;
    let response = client.get(url).send().ok()?;
    if !response.status().is_success() || !allowed(response.url()) {
        return None;
    }
    const LIMIT: u64 = 2 * 1024 * 1024;
    let mut raw = Vec::new();
    response.take(LIMIT + 1).read_to_end(&mut raw).ok()?;
    if raw.len() as u64 > LIMIT || task.cancelled() {
        return None;
    }
    let mut reader = image::ImageReader::new(std::io::Cursor::new(raw))
        .with_guessed_format()
        .ok()?;
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(8192);
    limits.max_image_height = Some(8192);
    limits.max_alloc = Some(128 * 1024 * 1024);
    reader.limits(limits);
    Some(reader.decode().ok()?.thumbnail(320, 320).into_rgba8())
}
