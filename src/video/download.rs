use super::{
    FORMAT_MP4, Resolution, StreamCandidate, VideoPlan, analyze_formats, audio_codec, dimensions,
    media, resolve_selection, resolve_video_filename, text, video_codec, video_folder_summary,
};
use crate::{Task, media::Snapshot, runtime::Runtime};
use anyhow::{Context, Result, ensure};
use serde_json::Value as V;
use std::{
    fs,
    path::{Path, PathBuf},
};

#[derive(Debug)]
pub enum VideoResult {
    Saved {
        path: PathBuf,
        message: String,
        size: u64,
    },
    Refresh {
        snapshot: Snapshot,
        message: String,
    },
}

pub fn download_video(
    rt: &mut Runtime,
    vid: &str,
    plan: &VideoPlan,
    target_dir: &Path,
    snapshot: Option<&Snapshot>,
    prefs: (&str, &str),
    task: &Task,
) -> Result<VideoResult> {
    task.check()?;
    ensure!(media::youtube_id(vid)? == vid, "Некорректный ID видео.");
    ensure!(
        target_dir.is_dir(),
        "Папка сохранения недоступна: {}",
        target_dir.display()
    );
    let target = std::path::absolute(target_dir)?;
    let _server = rt.server(task)?;
    let job = Job {
        rt,
        vid,
        plan,
        target: &target,
        data: &crate::data(),
        task,
    };
    job.run(
        snapshot,
        prefs,
        || media::read_metadata(rt, vid, 600, task),
        |args, range| media::yt(rt, vid, args, Some(range), 3600, task).map(|_| ()),
    )
}

struct Job<'a> {
    rt: &'a Runtime,
    task: &'a Task,
    data: &'a Path,
    vid: &'a str,
    plan: &'a VideoPlan,
    target: &'a Path,
}

impl Job<'_> {
    fn run(
        &self,
        snapshot: Option<&Snapshot>,
        prefs: (&str, &str),
        refresh: impl Fn() -> Result<V>,
        fetch: impl Fn(&[&str], (u8, u8)) -> Result<()>,
    ) -> Result<VideoResult> {
        self.task.check()?;
        let fresh;
        let meta = if let Some(s) = snapshot.filter(|s| s.fresh(self.vid)) {
            &s.meta
        } else {
            self.task.status("Обновляю список доступных потоков…");
            fresh = refresh()?;
            let catalog = analyze_formats(&fresh);
            let unchanged = match resolve_selection(&catalog, prefs.0, prefs.1) {
                Some(Resolution::Plan(mut updated)) => {
                    // A revised size estimate alone does not change the selected streams.
                    updated.candidate.approx_bytes = self.plan.candidate.approx_bytes;
                    updated.candidate == self.plan.candidate
                }
                _ => false,
            };
            if !unchanged {
                return Ok(VideoResult::Refresh {
                    snapshot: Snapshot::new(fresh),
                    message: concat!(
                        "Список доступных форматов обновился. ",
                        "Проверьте параметры и подтвердите скачивание."
                    )
                    .into(),
                });
            }
            self.task.updates.lock().unwrap().refreshed = Some(Snapshot::new(fresh.clone()));
            &fresh
        };
        let parent = self.data.join("cache/video").join(self.vid);
        fs::create_dir_all(&parent)?;
        let result = tempfile::tempdir_in(&parent)
            .map_err(anyhow::Error::from)
            .and_then(|work| self.save(work.path(), meta, fetch));
        // TempDir has removed only our files. Keep the parent if another job is active.
        let _ = fs::remove_dir(&parent);
        match result {
            Ok(saved) => Ok(saved),
            Err(error) => {
                self.task.check()?;
                let unavailable = error.to_string().contains("Выбранный поток недоступен");
                if !unavailable {
                    return Err(error);
                }
                self.task
                    .status("Выбранный поток недоступен — обновляю список форматов…");
                Ok(VideoResult::Refresh {
                    snapshot: Snapshot::new(refresh()?),
                    message: concat!(
                        "Выбранный поток стал недоступен. Список доступных форматов обновлён — ",
                        "проверьте параметры и повторите скачивание."
                    )
                    .into(),
                })
            }
        }
    }

    fn save(
        &self,
        work: &Path,
        meta: &V,
        fetch: impl Fn(&[&str], (u8, u8)) -> Result<()>,
    ) -> Result<VideoResult> {
        let candidate = &self.plan.candidate;
        let separate = candidate.audio_format_id.is_some();
        let task = self.task;
        let stream = |id: &str, subdir: &str, stage: &str, range: (u8, u8)| -> Result<PathBuf> {
            task.check()?;
            task.status(stage);
            task.progress(range.0);
            download_stream(&work.join(subdir), id, range, task, &fetch)
        };
        let video = stream(
            &candidate.video_format_id,
            "v",
            "Загрузка видео…",
            (2, if separate { 63 } else { 83 }),
        )?;
        let audio = candidate
            .audio_format_id
            .as_deref()
            .map(|id| stream(id, "a", "Загрузка звука…", (65, 20)))
            .transpose()?;
        task.status(if separate {
            "Объединение видео и звука…"
        } else {
            "Упаковка видео…"
        });
        task.progress(85);
        let staged = work.join(format!("output.{}", candidate.container));
        mux(self.rt, &video, audio.as_deref(), &staged, candidate, task)?;
        task.status("Проверка видео…");
        task.progress(92);
        let probe = media::info(self.rt, &staged, task)?;
        verify(&probe, candidate)?;
        super::timing::check(self.rt, &staged, &probe, meta, candidate, task)?;
        let size = staged.metadata()?.len();
        let checksum = media::digest(&staged, task)?;
        task.status("Сохранение файла…");
        task.progress(95);
        let lock_dir = self
            .data
            .join("video_locks")
            .join(media::folder_key(self.target));
        let _lock = media::lock(&lock_dir)?;
        let (occupied, _) = video_folder_summary(self.target);
        let (file, _) = resolve_video_filename(
            text(&meta["title"]),
            self.vid,
            candidate.container,
            &self.plan.tier_tag,
            &occupied,
        );
        let path = self.target.join(&file);
        media::publish(&staged, &path, &checksum, ".video-", task)?;
        // A successful rename commits the job, even if cancellation arrives now.
        task.progress(100);
        let details = candidate.summary(Some(size));
        Ok(VideoResult::Saved {
            path,
            size,
            message: format!("Сохранено · {file}  ({details})"),
        })
    }
}

fn download_stream(
    dir: &Path,
    id: &str,
    range: (u8, u8),
    task: &Task,
    fetch: &impl Fn(&[&str], (u8, u8)) -> Result<()>,
) -> Result<PathBuf> {
    fs::create_dir(dir)?;
    let template = format!(
        "{}/stream.%(ext)s",
        dir.to_string_lossy().replace('%', "%%")
    );
    fetch(
        &[
            "--no-simulate",
            "--continue",
            "--part",
            "--no-overwrites",
            "--abort-on-unavailable-fragments",
            "--fixup",
            "never",
            "-f",
            id,
            "-o",
            &template,
        ],
        range,
    )?;
    task.check()?;
    let mut largest = None;
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let path = entry.path();
        if !entry.file_type()?.is_file()
            || path.file_stem().is_none_or(|s| s != "stream")
            || path.extension().is_none_or(|s| s == "part" || s == "ytdl")
        {
            continue;
        }
        let len = entry.metadata()?.len();
        if len > 0 && largest.as_ref().is_none_or(|(size, _)| len > *size) {
            largest = Some((len, path));
        }
    }
    largest
        .map(|(_, file)| file)
        .context("Не удалось получить поток целиком.")
}

fn mux(
    rt: &Runtime,
    video: &Path,
    audio: Option<&Path>,
    out: &Path,
    candidate: &StreamCandidate,
    task: &Task,
) -> Result<()> {
    let video = video.to_string_lossy();
    let audio = audio.map(Path::to_string_lossy);
    let out = out.to_string_lossy();
    let mut args = vec!["-i", video.as_ref()];
    if let Some(a) = audio.as_deref() {
        args.extend(["-i", a, "-map", "0:v:0", "-map", "1:a:0"]);
    } else {
        args.extend(["-map", "0:v:0"]);
        if candidate.acodec.is_some() {
            args.extend(["-map", "0:a:0"]);
        }
    }
    args.extend(["-c", "copy"]);
    if candidate.container == FORMAT_MP4 {
        args.extend(["-movflags", "+faststart"]);
    }
    args.extend(["-n", out.as_ref()]);
    media::ff_timeout(rt, &args, 1800, task)?;
    Ok(())
}

fn verify(probe: &V, candidate: &StreamCandidate) -> Result<()> {
    let streams = probe["streams"].as_array().into_iter().flatten();
    let mut videos = streams.clone().filter(|s| {
        s["codec_type"] == "video"
            && s["disposition"]["attached_pic"] != 1
            && s["disposition"]["attached_pic"] != true
    });
    let mut audios = streams.filter(|s| s["codec_type"] == "audio");
    let video_error = "В итоговом файле ожидалась одна видеодорожка.";
    let video = videos.next().context(video_error)?;
    ensure!(videos.next().is_none(), video_error);
    let audio = audios.next();
    ensure!(
        audio.is_some() == candidate.acodec.is_some() && audios.next().is_none(),
        "Число аудиодорожек в итоговом файле не соответствует выбранным параметрам."
    );
    ensure!(
        candidate.vcodec == "other" || video_codec(&video["codec_name"]) == candidate.vcodec,
        "Видеокодек итогового файла не соответствует выбранному потоку."
    );
    if let (Some(a), Some(codec)) = (audio, candidate.acodec) {
        ensure!(
            codec == "other" || audio_codec(&a["codec_name"]) == codec,
            "Аудиокодек итогового файла не соответствует выбранному потоку."
        );
    }
    if let Some(size) = dimensions(video) {
        ensure!(
            size == (candidate.width, candidate.height),
            "Разрешение итогового видео не соответствует выбранному потоку."
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::video::{Resolution, analyze_formats, resolve_selection};
    use serde_json::json;
    use std::{env, time::Duration};

    const VID: &str = "0123456789a";

    fn sample() -> V {
        json!({"title":"Demo Video","id":VID,"duration":1,"formats":[
            {"format_id":"299","vcodec":"avc1.64002a","acodec":"none","width":320,"height":240,"fps":24},
            {"format_id":"140","vcodec":"none","acodec":"aac","ext":"m4a","abr":128},
            {"format_id":"251","vcodec":"none","acodec":"opus","ext":"webm","abr":160},
        ]})
    }

    fn plan(meta: &V, format: &str) -> VideoPlan {
        let Some(Resolution::Plan(plan)) = resolve_selection(&analyze_formats(meta), "max", format)
        else {
            panic!("Expected valid test stream")
        };
        plan
    }

    #[test]
    fn verify_checks_stream_counts_codecs_and_dimensions() {
        let candidate = plan(&sample(), "mp4").candidate;
        let good = json!({"format":{"duration":"10.0"},"streams":[
            {"codec_type":"video","codec_name":"h264","width":320,"height":240},
            {"codec_type":"audio","codec_name":"aac"},
            {"codec_type":"video","disposition":{"attached_pic":1}}
        ]});
        assert!(verify(&good, &candidate).is_ok());
        for (index, key, value) in [
            (0, "codec_name", json!("av1")),
            (0, "width", json!(480)),
            (1, "codec_type", json!("data")),
            (1, "codec_name", json!("opus")),
            (2, "disposition", json!({})),
        ] {
            let mut probe = good.clone();
            probe["streams"][index][key] = value;
            assert!(verify(&probe, &candidate).is_err(), "{probe}");
        }
    }

    #[test]
    fn expired_snapshot_requires_reconfirmation_when_codec_or_id_changes() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let mut snapshot = Snapshot::new(sample());
        snapshot.at -= Duration::from_secs(301);
        let rt = Runtime::default();
        let task = Task::default();
        let plan = plan(&snapshot.meta, "mkv");
        let job = Job {
            rt: &rt,
            task: &task,
            vid: VID,
            plan: &plan,
            target: dir.path(),
            data: dir.path(),
        };
        for (key, value) in [("format_id", "303"), ("vcodec", "av01")] {
            let mut refreshed = sample();
            refreshed["formats"][0][key] = json!(value);
            let result = job.run(
                Some(&snapshot),
                ("max", "mkv"),
                || Ok(refreshed.clone()),
                |_, _| panic!("must not start download"),
            )?;
            let VideoResult::Refresh { snapshot, message } = result else {
                panic!("expected refresh")
            };
            assert_eq!(snapshot.meta, refreshed);
            assert!(!message.is_empty());
        }
        assert!(fs::read_dir(dir.path())?.next().is_none());
        Ok(())
    }

    #[test]
    fn unavailable_stream_refreshes_even_fresh_snapshot_and_cleans_staging() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let snapshot = Snapshot::new(sample());
        let rt = Runtime::default();
        let task = Task::default();
        let plan = plan(&snapshot.meta, "mp4");
        let job = Job {
            rt: &rt,
            task: &task,
            vid: VID,
            plan: &plan,
            target: dir.path(),
            data: dir.path(),
        };
        let result = job.run(
            Some(&snapshot),
            ("max", "mp4"),
            || Ok(json!({"id":VID,"formats":[]})),
            |_, _| anyhow::bail!("Выбранный поток недоступен. Повторите попытку."),
        )?;
        let VideoResult::Refresh { snapshot, .. } = result else {
            panic!("expected refresh")
        };
        assert_eq!(snapshot.meta["formats"], json!([]));
        assert!(!dir.path().join("cache/video").join(VID).exists());
        Ok(())
    }

    fn output_path(args: &[&str], ext: &str) -> PathBuf {
        let template = args[args.iter().position(|&s| s == "-o").unwrap() + 1];
        PathBuf::from(template.replace("%%", "%").replace("%(ext)s", ext))
    }

    #[test]
    fn fragments_and_empty_files_are_never_passed_to_mux() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let result = download_stream(
            &dir.path().join("v"),
            "299",
            (2, 63),
            &Task::default(),
            &|args, _| {
                assert!(args.contains(&"--abort-on-unavailable-fragments"));
                fs::write(output_path(args, "mp4.part"), b"partial")?;
                fs::write(output_path(args, "mp4.ytdl"), b"fragment info")?;
                fs::write(output_path(args, "mp4"), [])?;
                Ok(())
            },
        );
        assert!(result.unwrap_err().to_string().contains("поток целиком"));
        Ok(())
    }

    #[test]
    fn cancellation_cleans_partial_streams_and_never_publishes() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let snapshot = Snapshot::new(sample());
        let rt = Runtime::default();
        let task = Task::default();
        let plan = plan(&snapshot.meta, "mp4");
        let job = Job {
            rt: &rt,
            task: &task,
            vid: VID,
            plan: &plan,
            target: dir.path(),
            data: dir.path(),
        };
        let result = job.run(
            Some(&snapshot),
            ("max", "mp4"),
            || panic!("unexpected refresh"),
            |args, _| {
                fs::write(output_path(args, "mp4.part"), b"incomplete")?;
                task.cancel();
                task.check()
            },
        );
        assert!(task.cancelled());
        assert!(result.is_err());
        assert!(!dir.path().join("cache/video").join(VID).exists());
        assert!(!dir.path().join("Demo Video.mp4").exists());
        Ok(())
    }

    fn tools() -> Option<Runtime> {
        let mut rt = Runtime::default();
        for name in ["ffmpeg", "ffprobe"] {
            let exe = env::split_paths(&env::var_os("PATH")?)
                .map(|dir| dir.join(format!("{name}.exe")))
                .find(|p| p.is_file())?;
            rt.paths.insert(name.into(), exe);
        }
        Some(rt)
    }

    #[test]
    fn full_container_with_short_audio_or_video_is_never_published() -> Result<()> {
        let Some(rt) = tools() else {
            return Ok(());
        };
        let dir = tempfile::tempdir()?;
        let root = dir.path();
        let mut meta = sample();
        meta["duration"] = json!(5);
        let snap = Snapshot::new(meta);
        for (fmt, short_video, codec, ext) in [
            ("mp4", false, "aac", "m4a"),
            ("mkv", true, "libopus", "opus"),
        ] {
            let task = Task::default();
            let plan = plan(&snap.meta, fmt);
            let job = Job {
                rt: &rt,
                task: &task,
                vid: VID,
                plan: &plan,
                target: root,
                data: root,
            };
            let result = job.run(
                Some(&snap),
                ("max", fmt),
                || unreachable!(),
                |args, range| {
                    let video = range.0 == 2;
                    let duration = if video == short_video { 1 } else { 5 };
                    let (filter, encoder, suffix) = if video {
                        (
                            format!("color=c=red:s=320x240:r=24:d={duration}"),
                            "libx264",
                            "mp4",
                        )
                    } else {
                        (
                            format!("sine=frequency=440:duration={duration}"),
                            codec,
                            ext,
                        )
                    };
                    media::ff(
                        &rt,
                        &[
                            "-f",
                            "lavfi",
                            "-i",
                            &filter,
                            "-c",
                            encoder,
                            "-n",
                            output_path(args, suffix).to_str().unwrap(),
                        ],
                        &task,
                    )?;
                    Ok(())
                },
            );
            let error = result.unwrap_err();
            assert!(
                error.to_string().contains("Длительность дорожки"),
                "{error}"
            );
            assert!(!root.join(format!("Demo Video.{fmt}")).exists());
        }
        Ok(())
    }

    #[test]
    fn single_stream_skips_audio_stage_and_keeps_only_expected_tracks() -> Result<()> {
        let Some(rt) = tools() else {
            eprintln!("FFmpeg and FFprobe are required for the video integration test");
            return Ok(());
        };
        let dir = tempfile::tempdir()?;
        let task = Task::default();
        let source = dir.path().join("source.mp4");
        media::ff(
            &rt,
            &[
                "-f",
                "lavfi",
                "-i",
                "color=c=green:s=320x240:r=24:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=340:duration=1",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-n",
                source.to_str().unwrap(),
            ],
            &task,
        )?;
        for (codec, expected_tracks) in [("none", 1), ("aac", 2)] {
            let mut meta = sample();
            meta["formats"].as_array_mut().unwrap().truncate(1);
            meta["formats"][0]["acodec"] = json!(codec);
            let plan = plan(&meta, "mp4");
            meta["formats"][0]["filesize"] = json!(10000);
            meta["title"] = json!(codec);
            let job = Job {
                rt: &rt,
                task: &task,
                vid: VID,
                plan: &plan,
                target: dir.path(),
                data: dir.path(),
            };
            let saved = job.run(
                None,
                ("max", "mp4"),
                || Ok(meta.clone()),
                |args, pct| {
                    assert_eq!(pct, (2, 83));
                    assert_eq!(
                        task.updates.lock().unwrap().status.as_deref(),
                        Some("Загрузка видео…")
                    );
                    fs::copy(&source, output_path(args, "mp4"))?;
                    Ok(())
                },
            )?;
            let VideoResult::Saved {
                path,
                message,
                size,
            } = saved
            else {
                panic!("expected saved file")
            };
            assert_eq!(size, path.metadata()?.len());
            assert!(!message.contains('≈'));
            assert!(message.contains(&super::super::format_size(size)));
            assert!(task.updates.lock().unwrap().refreshed.is_some());
            assert_eq!(path, dir.path().join(format!("{codec}.mp4")));
            assert!(message.starts_with(&format!("Сохранено · {codec}.mp4 ")));
            assert_eq!(message.lines().count(), 1);
            assert_eq!(message.contains("Без звука"), codec == "none");
            let probe = media::info(&rt, &path, &task)?;
            assert_eq!(probe["streams"].as_array().unwrap().len(), expected_tracks);
        }
        Ok(())
    }

    #[test]
    fn real_mux_publish_preserves_packets_and_resolves_collisions() -> Result<()> {
        let Some(rt) = tools() else {
            eprintln!("FFmpeg and FFprobe are required for the video integration test");
            return Ok(());
        };
        let dir = tempfile::tempdir()?;
        let root = dir.path();
        let data = root.join("Кэш 100%");
        let task = Task::default();
        let v = root.join("v.mp4");
        let a = root.join("a.m4a");
        let o = root.join("a.opus");
        for (path, filter, codec) in [
            (&v, "color=c=blue:s=320x240:r=24:d=1", "libx264"),
            (&a, "sine=frequency=440:duration=1", "aac"),
            (&o, "sine=frequency=440:duration=1", "libopus"),
        ] {
            media::ff(
                &rt,
                &[
                    "-f",
                    "lavfi",
                    "-i",
                    filter,
                    "-c",
                    codec,
                    "-n",
                    path.to_str().unwrap(),
                ],
                &task,
            )?;
        }
        let packets = |file: &Path, track: &str| {
            media::ff(
                &rt,
                &[
                    "-i",
                    file.to_str().unwrap(),
                    "-map",
                    track,
                    "-c",
                    "copy",
                    "-f",
                    "hash",
                    "-",
                ],
                &task,
            )
        };
        let snapshot = Snapshot::new(sample());
        let old = root.join("Demo Video.mp4");
        fs::write(&old, b"original video")?;
        for (format, audio, expected) in [
            ("mp4", &a, "Demo Video (240p).mp4"),
            ("mkv", &o, "Demo Video.mkv"),
        ] {
            let plan = plan(&snapshot.meta, format);
            let job = Job {
                rt: &rt,
                task: &task,
                vid: VID,
                plan: &plan,
                target: root,
                data: &data,
            };
            let result = job.run(
                Some(&snapshot),
                ("max", format),
                || panic!("unexpected refresh"),
                |args, pct| {
                    let id = args[args.iter().position(|&s| s == "-f").unwrap() + 1];
                    let (source, status) = match (id, pct) {
                        ("299", (2, 63)) => (&v, "Загрузка видео…"),
                        ("140", (65, 20)) => (&a, "Загрузка звука…"),
                        ("251", (65, 20)) => (&o, "Загрузка звука…"),
                        _ => panic!("unexpected stream or stage"),
                    };
                    assert_eq!(task.updates.lock().unwrap().status.as_deref(), Some(status));
                    assert!(args.iter().any(|arg| arg.contains("100%%")));
                    fs::copy(
                        source,
                        output_path(args, source.extension().unwrap().to_str().unwrap()),
                    )?;
                    Ok(())
                },
            )?;
            let VideoResult::Saved {
                path,
                message,
                size,
            } = result
            else {
                panic!("expected saved file")
            };
            assert_eq!(size, path.metadata()?.len());
            assert!(!message.contains('≈'));
            assert_eq!(path, root.join(expected));
            assert!(message.starts_with(&format!("Сохранено · {expected} ")));
            assert_eq!(message.lines().count(), 1);
            assert!(!message.contains('→'));
            assert_eq!(packets(&path, "0:v:0")?, packets(&v, "0:v:0")?);
            assert_eq!(packets(&path, "0:a:0")?, packets(audio, "0:a:0")?);
            assert!(!data.join("cache/video").join(VID).exists());
        }
        assert_eq!(fs::read(&old)?, b"original video");
        Ok(())
    }
}
