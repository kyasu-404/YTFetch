//! Fetch one selected audio format, copy it without transcoding, and verify it.
use super::{Source, Tags, Track, ogg, tags};
use crate::{
    Task, data,
    media::{Snapshot, choose, digest, ff, info, read_metadata, youtube_id, yt},
    process,
    runtime::Runtime,
};
use anyhow::{Context, Result, ensure};
use mp4ameta::{Data, DataIdent, Fourcc, Tag};
use serde_json::{Value as V, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
};

pub(super) fn fetch(
    rt: &mut Runtime,
    vid: &str,
    cache: &Path,
    snapshot: Option<&Snapshot>,
    task: &Task,
) -> Result<Source> {
    task.check()?;
    let _server = rt.server(task)?;
    download(
        vid,
        cache,
        snapshot,
        task,
        || read_metadata(rt, vid, 600, task),
        |args| yt(rt, vid, args, Some((15, 55)), 600, task).map(|_| ()),
    )
}

fn download(
    vid: &str,
    cache: &Path,
    snapshot: Option<&Snapshot>,
    task: &Task,
    refresh: impl FnOnce() -> Result<V>,
    mut transfer: impl FnMut(&[&str]) -> Result<()>,
) -> Result<Source> {
    task.check()?;
    task.status("Выбор аудиопотока…");
    task.progress(12);
    let meta = match snapshot.filter(|s| s.fresh(vid)) {
        Some(s) => s.meta.clone(),
        None => refresh()?,
    };
    task.check()?;
    let format = choose(&meta["formats"], false)?.clone();
    let ext = format["ext"]
        .as_str()
        .context("Неподдерживаемый контейнер аудио.")?;
    let code = format["format_id"]
        .as_str()
        .context("Не определён аудиопоток.")?;
    let size = format["filesize"].as_u64().unwrap_or(0);
    let dir = cache.join(vid).join(format!("{code}_{size}"));
    fs::create_dir_all(&dir)?;
    ensure!(
        dir.canonicalize()?.starts_with(cache.canonicalize()?),
        "Неверная папка кэша."
    );
    let template = format!(
        "{}/source.%(ext)s",
        dir.to_string_lossy().replace('%', "%%")
    );
    let audio = dir.join(format!("source.{ext}"));
    task.status("Загрузка аудио и обложки…");
    task.progress(15);
    for attempt in 0..2 {
        task.check()?;
        transfer(&[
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
            &template,
        ])?;
        if audio
            .metadata()
            .is_ok_and(|m| m.is_file() && m.len() > 0 && (size == 0 || size == m.len()))
        {
            break;
        }
        if audio.is_file() {
            let discarded = tempfile::Builder::new()
                .prefix("incomplete-")
                .suffix(&format!(".{ext}"))
                .tempfile_in(&dir)?;
            let (_, path) = discarded.keep()?;
            fs::rename(&audio, path)?;
        }
        ensure!(attempt == 0, "Не удалось получить аудиофайл целиком.");
    }
    let cover = ["webp", "jpg", "png", "jpeg", "avif"]
        .into_iter()
        .map(|ext| dir.join(format!("source.{ext}")))
        .find(|path| path.metadata().is_ok_and(|m| m.is_file() && m.len() > 0))
        .context("Не получена обложка ролика. Файл в библиотеку не добавлен.")?;
    task.progress(70);
    Ok(Source {
        meta,
        format,
        audio,
        cover,
    })
}

fn audio_stream(probe: &V) -> Result<&V> {
    let mut audio = probe["streams"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|s| s["codec_type"] == "audio");
    let stream = audio.next().context("Ожидалась одна аудиодорожка.")?;
    ensure!(audio.next().is_none(), "Ожидалась одна аудиодорожка.");
    Ok(stream)
}

fn packets(rt: &Runtime, path: &Path, task: &Task) -> Result<String> {
    let result = ff(
        rt,
        &[
            "-i",
            &path.to_string_lossy(),
            "-map",
            "0:a:0",
            "-c:a",
            "copy",
            "-f",
            "hash",
            "-",
        ],
        task,
    )?;
    let hash = std::str::from_utf8(&result)?
        .trim()
        .strip_prefix("SHA256=")
        .filter(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
        .context("Не удалось проверить аудиопакеты.")?;
    Ok(hash.to_owned())
}

fn pcm(rt: &Runtime, path: &Path, channels: u64, task: &Task) -> Result<(u64, String)> {
    task.check()?;
    let mut cmd = process::command(rt.paths.get("ffmpeg").context("Не найден ffmpeg.")?);
    if data().is_dir() {
        cmd.current_dir(data());
    }
    cmd.args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path)
        .args(["-map", "0:a:0", "-f", "s16le", "-"]);
    process::stream(&mut cmd, 600, task, |mut stdout| {
        let mut hash = Sha256::new();
        let mut buffer = vec![0; 262144];
        let mut size = 0u64;
        loop {
            let len = stdout.read(&mut buffer)?;
            if len == 0 {
                break;
            }
            size += len as u64;
            hash.update(&buffer[..len]);
        }
        let frame = channels
            .checked_mul(2)
            .filter(|n| *n > 0)
            .context("Не определено число каналов.")?;
        ensure!(
            size > 0 && size.is_multiple_of(frame),
            "Ошибка декодирования аудио."
        );
        Ok((size / frame, format!("{:x}", hash.finalize())))
    })
}

fn mpkey(key: &str) -> DataIdent {
    let code = match key {
        "TITLE" => b"\xa9nam",
        "ARTIST" => b"\xa9ART",
        "ALBUM" => b"\xa9alb",
        "ALBUMARTIST" => b"aART",
        "DATE" => b"\xa9day",
        "GENRE" => b"\xa9gen",
        "COMPOSER" => b"\xa9wrt",
        "COMMENT" => b"\xa9cmt",
        _ => {
            return DataIdent::Freeform {
                mean: "com.apple.iTunes".into(),
                name: key.to_owned().into(),
            };
        }
    };
    Fourcc(*code).into()
}

fn tag_m4a(path: &Path, tags: &Tags, cover: &[u8]) -> Result<()> {
    let mut tag = Tag::read_from_path(path)?;
    for (key, value) in tags {
        match key.as_str() {
            "TRACKNUMBER" => tag.set_track_number(value.parse()?),
            "DISCNUMBER" => tag.set_disc_number(value.parse()?),
            _ => tag.set_data(mpkey(key), Data::Utf8(value.clone())),
        }
    }
    let picture = if cover.starts_with(&[0xff, 0xd8]) {
        mp4ameta::Img::jpeg(cover)
    } else {
        mp4ameta::Img::png(cover)
    };
    tag.set_artwork(picture);
    tag.write_to_path(path)?;
    let check = Tag::read_from_path(path)?;
    for (key, value) in tags {
        let ok = match key.as_str() {
            "TRACKNUMBER" => check.track_number() == Some(value.parse()?),
            "DISCNUMBER" => check.disc_number() == Some(value.parse()?),
            _ => check.strings_of(&mpkey(key)).next() == Some(value.as_str()),
        };
        ensure!(ok, "Ошибка записи тега {key}");
    }
    ensure!(
        check.artwork().is_some_and(|pic| pic.data == cover),
        "Не удалось проверить обложку M4A."
    );
    Ok(())
}

fn num(value: &V) -> u64 {
    value
        .as_u64()
        .or_else(|| value.as_str()?.parse().ok())
        .unwrap_or_default()
}

fn seconds(value: &V) -> Option<f64> {
    value
        .as_f64()
        .or_else(|| value.as_str()?.parse().ok())
        .filter(|n| n.is_finite() && *n > 0.0)
}

fn bitrate(probe: &V, audio: &V) -> u64 {
    let rate = num(&audio["bit_rate"]);
    if rate == 0 {
        num(&probe["format"]["bit_rate"])
    } else {
        rate
    }
}

fn pictures(probe: &V) -> impl Iterator<Item = &V> {
    probe["streams"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|s| num(&s["disposition"]["attached_pic"]) > 0)
}

// FFmpeg translates a few Vorbis field names to generic metadata keys.
fn verify_opus_tags(stream: &V, tags: &Tags) -> Result<()> {
    let fields = stream["tags"]
        .as_object()
        .context("Не найдены теги Opus.")?;
    for (key, value) in tags {
        let alias = match key.as_str() {
            "ALBUMARTIST" => "album_artist",
            "DISCNUMBER" => "disc",
            "TRACKNUMBER" => "track",
            _ => key,
        };
        ensure!(
            fields.iter().any(|(name, actual)| {
                (name.eq_ignore_ascii_case(key) || name.eq_ignore_ascii_case(alias))
                    && actual.as_str() == Some(value)
            }),
            "Ошибка записи тега Opus {key}."
        );
    }
    Ok(())
}

pub(super) fn scan(rt: &Runtime, path: &Path, task: &Task) -> Result<V> {
    let probe = info(rt, path, task)?;
    let audio = audio_stream(&probe)?;
    let channels = num(&audio["channels"]);
    let mut fields = Tags::new();
    for tags in [&probe["format"]["tags"], &audio["tags"]] {
        for (k, v) in tags.as_object().into_iter().flatten() {
            if let Some(text) = v.as_str() {
                fields.insert(k.to_ascii_lowercase(), text.to_owned());
            }
        }
    }
    let mut id = ["youtube_id", "purl", "website", "comment"]
        .iter()
        .find_map(|&key| youtube_id(fields.get(key)?).ok());
    if id.is_none()
        && path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("m4a"))
        && let Ok(tag) = Tag::read_from_path(path)
    {
        id = tag
            .strings_of(&mpkey("YOUTUBE_ID"))
            .find_map(|value| youtube_id(value).ok());
    }
    let cover = pictures(&probe)
        .next()
        .map(|pic| format!("{}×{}", pic["width"], pic["height"]))
        .unwrap_or_default();
    let duration = seconds(&audio["duration"])
        .or_else(|| seconds(&probe["format"]["duration"]))
        .unwrap_or_default();
    Ok(json!({
        "pcm_sha256":pcm(rt,path,channels,task)?.1, "youtube_id":id.unwrap_or_default(),
        "title":fields.get("title").map(String::as_str).unwrap_or_default(),
        "artist":fields.get("artist").map(String::as_str).unwrap_or_default(),
        "codec":audio["codec_name"], "duration":duration, "channels":channels,
        "sample_rate":num(&audio["sample_rate"]), "bitrate":bitrate(&probe,audio), "cover":cover
    }))
}

fn image(rt: &Runtime, path: &Path, stage: &Path, task: &Task) -> Result<(Vec<u8>, (u32, u32))> {
    let mut raw = fs::read(path)?;
    if !matches!(
        image::guess_format(&raw),
        Ok(image::ImageFormat::Png | image::ImageFormat::Jpeg)
    ) || image::load_from_memory(&raw).is_err()
    {
        let png = stage.join("cover.png");
        ff(
            rt,
            &[
                "-i",
                &path.to_string_lossy(),
                "-frames:v",
                "1",
                "-pix_fmt",
                "rgb24",
                "-n",
                &png.to_string_lossy(),
            ],
            task,
        )?;
        raw = fs::read(png)?;
    }
    let image = image::load_from_memory(&raw).context("Обложка не читается.")?;
    ensure!(
        image.width() > 0 && image.height() > 0,
        "Обложка не читается."
    );
    Ok((raw, (image.width(), image.height())))
}

pub(super) fn prepare(
    rt: &Runtime,
    source: &Source,
    track: &Track<'_>,
    stage: &Path,
    task: &Task,
) -> Result<(PathBuf, V)> {
    task.check()?;
    task.status("Проверка аудиопотока…");
    task.progress(74);
    let Source {
        meta,
        format,
        audio,
        cover,
    } = source;
    let probe = info(rt, audio, task)?;
    let stream = audio_stream(&probe)?;
    let codec = stream["codec_name"].as_str().unwrap_or_default();
    ensure!(
        matches!(codec, "opus" | "aac")
            && probe["streams"].as_array().is_some_and(|s| s.len() == 1),
        "Получен неожиданный формат."
    );
    let opus = codec == "opus";
    let rate = num(&stream["sample_rate"]);
    let channels = num(&stream["channels"]);
    let expected_channels = num(&format["audio_channels"]);
    ensure!(
        rate > 0
            && channels > 0
            && (format["acodec"] == "opus") == opus
            && (expected_channels == 0 || channels == expected_channels),
        "Параметры полученного аудио отличаются от выбранных."
    );
    let decoded = pcm(rt, audio, channels, task)?;
    let duration = decoded.0 as f64 / rate as f64;
    ensure!(
        seconds(&meta["duration"]).is_some_and(|s| (s - duration).abs() < 2.0),
        "Длительность не совпадает с роликом."
    );
    let tags = tags::make_tags(meta, track.title, track.artist, track.edits)?;
    task.status("Подготовка обложки…");
    let (picture, size) = image(rt, cover, stage, task)?;
    let (w, h) = size;
    task.check()?;
    task.status("Упаковка аудио без перекодирования…");
    task.progress(80);
    let target = stage.join(if opus { "track.opus" } else { "track.m4a" });
    let stream_path = if opus {
        stage.join("untagged.opus")
    } else {
        target.clone()
    };
    ff(
        rt,
        &[
            "-i",
            &audio.to_string_lossy(),
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c",
            "copy",
            "-n",
            &stream_path.to_string_lossy(),
        ],
        task,
    )?;
    task.status("Запись тегов…");
    let audio_bps = if opus {
        let bytes = ogg::package(
            &stream_path,
            &target,
            &tags,
            &picture,
            size,
            decoded.0,
            task,
        )?;
        (bytes as f64 * 8.0 / duration).round() as u64
    } else {
        tag_m4a(&target, &tags, &picture)?;
        // Use the AAC stream rate, never the size of the tagged container.
        let bps = num(&stream["bit_rate"]);
        if bps > 0 {
            bps
        } else {
            (crate::media::rate(format) * 1000.).round() as u64
        }
    };
    task.check()?;
    task.status("Проверка готового трека…");
    task.progress(88);
    let out = info(rt, &target, task)?;
    let stream = audio_stream(&out)?;
    if opus {
        verify_opus_tags(stream, &tags)?;
    }
    let container = if opus { "ogg" } else { "m4a" };
    ensure!(
        stream["codec_name"] == codec
            && num(&stream["sample_rate"]) == rate
            && num(&stream["channels"]) == channels
            && out["format"]["format_name"]
                .as_str()
                .is_some_and(|s| s.split(',').any(|fmt| fmt == container)),
        "Неверный контейнер или параметры звука."
    );
    let mut pics = pictures(&out);
    ensure!(
        pics.next()
            .is_some_and(|p| p["width"] == w && p["height"] == h)
            && pics.next().is_none(),
        "ffprobe не распознал обложку."
    );
    let extracted = ff(
        rt,
        &[
            "-i",
            &target.to_string_lossy(),
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
            "-f",
            "image2pipe",
            "-",
        ],
        task,
    )?;
    ensure!(
        extracted == picture,
        "Извлечённая обложка не совпадает с исходной."
    );
    let hash = packets(rt, audio, task)?;
    ensure!(
        packets(rt, &target, task)? == hash && pcm(rt, &target, channels, task)? == decoded,
        "Звук изменился при упаковке. Файл отклонён."
    );
    let row = json!({
        "title":track.title, "artist":track.artist, "youtube_id":meta["id"], "url":tags["PURL"],
        "tags":tags, "format_id":format["format_id"], "codec":codec,
        "duration":(duration*1e6).round_ties_even()/1e6, "sample_rate":rate, "channels":channels,
        "bitrate":audio_bps, "cover":format!("{w}×{h}"),
        "cover_sha256":format!("{:x}",Sha256::digest(picture)), "audio_packets_sha256":hash,
        "pcm_sha256":decoded.1, "sha256":digest(&target,task)?, "verified":true
    });
    Ok((target, row))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn metadata() -> V {
        json!({"id":"abcdefghijk", "formats":[
            {"format_id":"251","ext":"webm","vcodec":"none","acodec":"opus","filesize":4}
        ]})
    }

    #[test]
    fn retries_partial_source_in_escaped_cache_with_fresh_snapshot() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let cache = temp.path().join("100% music");
        let snapshot = Snapshot::new(metadata());
        let dir = cache.join("abcdefghijk/251_4");
        let mut writes = 0;
        let task = Task::default();
        let source = download(
            "abcdefghijk",
            &cache,
            Some(&snapshot),
            &task,
            || anyhow::bail!("unexpected metadata refresh"),
            |args| {
                assert_eq!(
                    task.updates.lock().unwrap().status.as_deref(),
                    Some("Загрузка аудио и обложки…")
                );
                let template = args.last().unwrap();
                assert!(template.contains("100%% music"));
                writes += 1;
                fs::write(
                    dir.join("source.webm"),
                    if writes == 1 { "X" } else { "ABCD" },
                )?;
                fs::write(dir.join("source.webp"), "")?;
                fs::write(dir.join("source.jpg"), "image")?;
                Ok(())
            },
        )?;
        assert_eq!(fs::read(source.audio)?, b"ABCD");
        assert_eq!(source.cover, dir.join("source.jpg"));
        let partial = fs::read_dir(dir)?
            .flatten()
            .find(|f| f.file_name().to_string_lossy().starts_with("incomplete-"))
            .unwrap();
        assert_eq!(fs::read(partial.path())?, b"X");
        Ok(())
    }

    #[test]
    fn refreshes_unrelated_snapshot_and_requires_cover() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let other = Snapshot::new(json!({"id":"00000000000"}));
        let error = download(
            "abcdefghijk",
            temp.path(),
            Some(&other),
            &Task::default(),
            || Ok(metadata()),
            |_| {
                fs::write(temp.path().join("abcdefghijk/251_4/source.webm"), "ABCD")?;
                Ok(())
            },
        )
        .err()
        .unwrap();
        assert!(error.to_string().contains("обложка"));
        Ok(())
    }
}
