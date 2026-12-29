use super::*;
use crate::media::{digest, ff, write_json};

pub(super) fn runtime() -> Runtime {
    let mut rt = Runtime::default();
    for name in ["ffmpeg", "ffprobe"] {
        rt.paths.insert(name.into(), name.into());
    }
    rt
}

fn library(dir: &Path) -> Library {
    Library {
        music: dir.to_owned(),
        state: dir.join("state"),
    }
}

#[test]
fn preview_uses_existing_files_only_and_warns_on_second_collision() -> Result<()> {
    let folder = tempfile::tempdir()?;
    let lib = library(folder.path());
    fs::write(lib.music.join("Straße.opus"), b"")?;
    fs::create_dir(lib.music.join("folder.mp3"))?;
    fs::create_dir_all(&lib.state)?;
    write_json(
        &lib.state.join("manifest.json"),
        &json!({"items":[
            {"youtube_id":"00000000000","file":"Straße.opus"},
            {"youtube_id":"11111111111","file":"Deleted.m4a"}
        ]}),
    )?;
    let summary = lib.folder_summary()?;
    assert!(!summary.stems.contains("folder"));
    assert_eq!(summary.by_vid["00000000000"], "Straße.opus");
    assert!(!summary.by_vid.contains_key("11111111111"));
    assert_eq!(
        preview_filename("STRASSE", "歌手", ".opus", &summary.stems),
        ("STRASSE [歌手].opus".into(), None)
    );
    fs::write(lib.music.join("Straße [歌手].wav"), b"")?;
    assert!(
        preview_filename("STRASSE", "歌手", ".opus", &lib.folder_summary()?.stems)
            .1
            .is_some()
    );
    let task = Task::default();
    task.cancel();
    assert!(
        lib.add(
            &mut runtime(),
            "22222222222",
            "A",
            "B",
            &Tags::new(),
            None,
            &task
        )
        .is_err()
    );
    Ok(())
}

#[test]
fn csv_has_bom_and_escapes_spreadsheet_formulas() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    fs::create_dir_all(&lib.state)?;
    lib.save_manifest(&[json!({"file":"A.opus","title":" =CMD()","artist":"\t+1"})])?;
    lib.export_csv()?;
    let doc: V = serde_json::from_slice(&fs::read(lib.state.join("manifest.json"))?)?;
    assert!(doc.get("count").is_none());
    let csv = fs::read_to_string(lib.state.join("tracks.csv"))?;
    assert!(csv.starts_with("\u{feff}Файл;Название"));
    assert!(csv.contains("A.opus;' =CMD();'\t+1;"));
    Ok(())
}

#[test]
fn csv_failure_keeps_verified_track_and_manifest_and_can_be_retried() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let csv = lib.state.join("tracks.csv");
    let manifest = lib.state.join("manifest.json");
    // A directory at the destination forces a persist error on Windows too.
    fs::create_dir_all(&csv)?;
    let task = Task::default();
    let result = lib.import(
        &mut runtime(),
        Track {
            url: "00000000000",
            title: "Трек",
            artist: "Группа",
            edits: &Tags::new(),
        },
        &task,
        fixture,
    )?;
    assert!(!result.csv_ok);
    assert!(result.summary.csv_pending);
    assert!(lib.folder_summary()?.csv_pending);
    assert!(
        task.updates
            .lock()
            .unwrap()
            .status
            .as_deref()
            .unwrap()
            .contains("Повторите экспорт")
    );
    let original = fs::read(&manifest)?;
    let path = lib.music.join(&result.file);
    let rows = lib.manifest()?.unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["verified"], true);
    assert_eq!(rows[0]["sha256"], digest(&path, &task)?);
    fs::remove_dir(&csv)?;
    lib.export_csv()?;
    assert!(!lib.folder_summary()?.csv_pending);
    assert!(fs::read_to_string(csv)?.contains(&result.file));
    assert_eq!(fs::read(&manifest)?, original);
    assert_eq!(rows[0]["sha256"], digest(&path, &task)?);
    Ok(())
}

#[test]
fn locked_csv_survives_and_an_excel_save_does_not_clear_the_pending_export() -> Result<()> {
    use std::os::windows::fs::OpenOptionsExt;
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    lib.save_manifest(&[json!({"file":"A.opus"})])?;
    let csv = lib.state.join("tracks.csv");
    fs::write(&csv, "old")?;
    let lock = fs::File::options().read(true).share_mode(0).open(&csv)?;
    assert!(lib.export_csv().is_err());
    drop(lock);
    assert_eq!(fs::read(&csv)?, b"old");
    fs::write(&csv, "saved by editor")?;
    assert!(lib.folder_summary()?.csv_pending);
    lib.export_csv()?;
    assert!(!lib.folder_summary()?.csv_pending);
    assert!(fs::read_to_string(csv)?.contains("A.opus"));
    Ok(())
}

#[test]
fn missing_corrupt_and_unreadable_manifests_are_distinct_and_never_emptied() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let rt = runtime();
    let task = Task::default();
    let manifest = lib.state.join("manifest.json");
    let csv = lib.state.join("tracks.csv");
    assert!(lib.manifest()?.is_none());
    assert!(lib.export_csv().is_err());
    fs::write(&csv, b"old csv")?;
    fs::create_dir(&manifest)?;
    let error = lib.index(&rt, &task).unwrap_err();
    assert!(error.to_string().contains("прочитать журнал"));
    assert!(manifest.is_dir());
    assert!(lib.folder_summary().is_err());
    fs::remove_dir(&manifest)?;
    for data in [r#"{"items":["#, r#"{"items":{}}"#, "null", ""] {
        fs::write(&manifest, data)?;
        assert!(
            lib.folder_summary()
                .unwrap_err()
                .to_string()
                .contains("повреждён")
        );
        assert!(lib.export_csv().is_err());
        assert!(lib.index(&rt, &task)?.0.is_empty());
        assert_eq!(fs::read_to_string(&manifest)?, data);
        assert_eq!(fs::read(&csv)?, b"old csv");
    }
    let old = "\u{feff}{\"items\":[{\"file\":\"old.opus\"}]}";
    fs::write(&manifest, old)?;
    assert_eq!(lib.manifest()?.unwrap()[0]["file"], "old.opus");
    assert!(lib.index(&rt, &task)?.0.is_empty());
    assert_eq!(fs::read_to_string(&manifest)?, old);
    assert_eq!(fs::read(&csv)?, b"old csv");
    Ok(())
}

#[test]
fn damaged_journal_is_backed_up_before_rebuilding_from_media() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    fs::create_dir_all(&lib.state)?;
    let rt = runtime();
    let task = Task::default();
    let manifest = lib.state.join("manifest.json");
    let damaged = b"\xef\xbb\xbf{\"items\":[";
    fs::write(&manifest, damaged)?;
    let clip = lib.music.join("clip.webm");
    fs::write(&clip, "cannot decode")?;
    assert!(lib.index(&rt, &task).is_err());
    assert_eq!(fs::read(&manifest)?, damaged);
    fs::remove_file(&clip)?;
    ff(
        &rt,
        &[
            "-f",
            "lavfi",
            "-i",
            "sine=duration=0.1",
            "-c:a",
            "libopus",
            &clip.to_string_lossy(),
        ],
        &task,
    )?;
    lib.index(&rt, &task)?;
    let rows = lib.manifest()?.unwrap();
    assert_eq!(rows[0]["sha256"], digest(&clip, &task)?);
    let backup = fs::read_dir(&lib.state)?
        .flatten()
        .find(|f| {
            f.file_name()
                .to_string_lossy()
                .starts_with("manifest-corrupt-")
        })
        .unwrap();
    assert_eq!(fs::read(backup.path())?, damaged);
    Ok(())
}

#[test]
fn index_recovers_partial_manifest_and_tolerates_corrupt_media() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let rt = runtime();
    let task = Task::default();
    let clip = lib.music.join("clip.webm");
    ff(
        &rt,
        &[
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.6",
            "-c:a",
            "libopus",
            &clip.to_string_lossy(),
        ],
        &task,
    )?;
    fs::write(lib.music.join("broken.opus"), b"")?;
    fs::write(lib.music.join("broken.m4a"), b"not-an-mp4")?;
    fs::create_dir_all(&lib.state)?;
    write_json(
        &lib.state.join("manifest.json"),
        &json!({"items":[
            null, {"file":"clip.webm","youtube_id":"33333333333","sha256":digest(&clip,&task)?}
        ]}),
    )?;
    let (rows, _) = lib.index(&rt, &task)?;
    assert_eq!(rows.len(), 3);
    assert_eq!(rows[0]["unreadable"], true);
    assert_eq!(rows[1]["unreadable"], true);
    assert_eq!(rows[2]["codec"], "opus");
    assert_eq!(rows[2]["youtube_id"], "33333333333");
    assert_eq!(rows[2]["pcm_sha256"].as_str().unwrap().len(), 64);
    // Repack the same stream with different metadata and no ID. Its old
    // association must survive a changed filename and byte hash.
    let repacked = lib.music.join("retagged.webm");
    ff(
        &rt,
        &[
            "-i",
            &clip.to_string_lossy(),
            "-c",
            "copy",
            "-metadata",
            "title=Changed",
            &repacked.to_string_lossy(),
        ],
        &task,
    )?;
    fs::remove_file(clip)?;
    let (after, _) = lib.index(&rt, &task)?;
    assert_ne!(after[2]["sha256"], rows[2]["sha256"]);
    assert_eq!(after[2]["title"], "Changed");
    assert_eq!(after[2]["pcm_sha256"], rows[2]["pcm_sha256"]);
    assert_eq!(after[2]["youtube_id"], "33333333333");
    Ok(())
}

fn fixture(rt: &mut Runtime, vid: &str, cache: &Path, task: &Task) -> Result<Source> {
    let aac = vid.starts_with('a');
    let folder = cache.join(vid).join("1_0");
    fs::create_dir_all(&folder)?;
    let audio = folder.join(if aac { "input.m4a" } else { "input.webm" });
    let cover = folder.join(if aac { "pic.jpg" } else { "pic.webp" });
    // Vary the pixels so the PNG and resulting OpusTags span several Ogg pages.
    let mut state = 0x1234_5678u32;
    image::RgbImage::from_fn(320, 180, |_, _| {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        let [a, b, c, _] = state.to_le_bytes();
        image::Rgb([a, b, c])
    })
    .save(&cover)?;
    ff(
        rt,
        &[
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.37",
            "-c:a",
            if aac { "aac" } else { "libopus" },
            &audio.to_string_lossy(),
        ],
        task,
    )?;
    Ok(Source {
        meta: json!({"id":vid,"duration":1.37}),
        format: json!({"format_id":"1", "acodec":if aac {"mp4a.40.2"} else {"opus"}}),
        audio,
        cover,
    })
}

#[test]
fn verified_opus_and_aac_preserve_custom_tags_and_block_duplicates() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let mut rt = runtime();
    let task = Task::default();
    let edits = Tags::from([
        ("ALBUM".into(), "Запись".into()),
        ("ALBUMARTIST".into(), "Группа".into()),
        ("COMPOSER".into(), "Автор".into()),
        ("GENRE".into(), "Jazz".into()),
        ("TRACKNUMBER".into(), "02".into()),
        ("DISCNUMBER".into(), "1".into()),
        ("DATE".into(), "2024".into()),
        ("YOUTUBE_UPLOAD_DATE".into(), "20240229".into()),
        ("ORIGINAL_TITLE".into(), "Original".into()),
        ("COMMENT".into(), "Тест".into()),
    ]);
    let mut import = |url, title, artist| {
        lib.import(
            &mut rt,
            Track {
                url,
                title,
                artist,
                edits: &edits,
            },
            &task,
            fixture,
        )
    };
    let imported = import("00000000000", "Аудио", "Test")?;
    assert!(imported.csv_ok);
    assert_eq!(imported.summary.by_vid["00000000000"], imported.file);
    assert_eq!(
        task.updates.lock().unwrap().status.as_deref(),
        Some("Сохранение трека…")
    );
    let first = &lib.manifest()?.unwrap()[0];
    assert_eq!(imported.codec, "OPUS");
    assert_eq!(first["bitrate"], imported.bitrate);
    assert_eq!(first["codec"], "opus");
    assert_eq!(first["file"], "Аудио.opus");
    assert_eq!(first["cover"], "320×180");
    // The test artwork is much larger than the audio. It must not inflate the bitrate.
    assert!((10_000..200_000).contains(&first["bitrate"].as_u64().unwrap()));
    assert_eq!(first["tags"]["TRACKNUMBER"], "2");
    assert_eq!(first["verified"], true);
    assert!(!lib.state.join("cache/00000000000").exists());
    let probe = media::info(&runtime(), &lib.music.join("Аудио.opus"), &task)?;
    let tags = &probe["streams"][0]["tags"];
    assert_eq!(tags["track"], "2");
    assert_eq!(tags["ALBUM"], "Запись");
    assert_eq!(tags["COMMENT"], "Тест");
    assert_eq!(
        first["sha256"],
        digest(&lib.music.join("Аудио.opus"), &task)?
    );
    assert!(
        import("00000000000", "X", "Y")
            .unwrap_err()
            .to_string()
            .contains("Этот ролик")
    );
    assert!(
        import("22222222222", "АУДИО", "tEST")
            .unwrap_err()
            .to_string()
            .contains("другой версии")
    );
    assert!(
        import("11111111111", "X", "Y")
            .unwrap_err()
            .to_string()
            .contains("Такая запись")
    );
    let other = import("aaaaaaaaaaa", "Аудио", "歌手")?;
    assert!(other.csv_ok);
    assert_eq!(other.codec, "AAC");
    assert!((10_000..200_000).contains(&other.bitrate));
    assert_eq!(other.file, "Аудио [歌手].m4a");
    let from_disk = lib.folder_summary()?;
    assert_eq!(other.summary.by_vid, from_disk.by_vid);
    assert_eq!(other.summary.stems, from_disk.stems);
    let tag = mp4ameta::Tag::read_from_path(lib.music.join("Аудио [歌手].m4a"))?;
    assert_eq!(tag.album(), Some("Запись"));
    assert_eq!(tag.track_number(), Some(2));
    assert_eq!(tag.disc_number(), Some(1));
    fs::rename(lib.music.join("Аудио.opus"), lib.music.join("new.opus"))?;
    assert!(
        import("00000000000", "X", "Y")
            .unwrap_err()
            .to_string()
            .contains("new.opus")
    );
    fs::remove_file(lib.state.join("manifest.json"))?;
    let (rows, _) = lib.index(&rt, &task)?;
    assert_eq!(rows[0]["youtube_id"], "00000000000");
    assert_eq!(rows[1]["youtube_id"], "aaaaaaaaaaa");
    // Older rows can already have a trustworthy hash but lack credits/ID.
    let mut partial = rows[0].clone();
    partial.as_object_mut().unwrap().remove("youtube_id");
    partial.as_object_mut().unwrap().remove("title");
    lib.save_manifest(&[partial, rows[1].clone()])?;
    let (rebuilt, _) = lib.index(&rt, &task)?;
    assert_eq!(rebuilt[0]["youtube_id"], "00000000000");
    assert_eq!(rebuilt[0]["title"], "Аудио");
    Ok(())
}

#[test]
fn manual_journal_repair_during_download_is_preserved() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let manifest = lib.state.join("manifest.json");
    let repair = r#"{"items":[{"file":"Restored.opus"}]}"#;
    let error = lib
        .import(
            &mut runtime(),
            Track {
                url: "00000000000",
                title: "Test",
                artist: "A",
                edits: &Tags::new(),
            },
            &Task::default(),
            |rt, id, cache, task| {
                let source = fixture(rt, id, cache, task)?;
                fs::write(&manifest, repair)?;
                Ok(source)
            },
        )
        .unwrap_err();
    assert!(error.to_string().contains("manifest.json изменился"));
    assert_eq!(fs::read_to_string(manifest)?, repair);
    assert!(!lib.music.join("Test.opus").exists());
    Ok(())
}

#[test]
fn folder_change_during_import_preserves_other_writers_and_retry_cache() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let edits = Tags::new();
    let track = Track {
        url: "00000000000",
        title: "A",
        artist: "B",
        edits: &edits,
    };
    let end = lib.music.join("A.opus");
    let error = lib
        .import(
            &mut runtime(),
            track,
            &Task::default(),
            |rt, id, cache, task| {
                let source = fixture(rt, id, cache, task)?;
                fs::write(&end, b"other writer")?;
                Ok(source)
            },
        )
        .unwrap_err();
    assert!(error.to_string().contains("Содержимое папки изменилось"));
    assert_eq!(fs::read(end)?, b"other writer");
    let cache = lib.state.join("cache/00000000000/1_0");
    assert!(cache.join("input.webm").is_file());
    assert!(cache.join("pic.webp").is_file());
    assert_eq!(fs::read_dir(cache)?.count(), 2);
    assert!(lib.manifest()?.is_none());
    Ok(())
}

#[test]
fn rejects_mismatched_download_before_publication() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let lib = library(dir.path());
    let edits = Tags::new();
    let track = Track {
        url: "00000000000",
        title: "A",
        artist: "B",
        edits: &edits,
    };
    let error = lib
        .import(
            &mut runtime(),
            track,
            &Task::default(),
            |rt, id, cache, task| {
                let mut source = fixture(rt, id, cache, task)?;
                source.format["audio_channels"] = 2.into();
                Ok(source)
            },
        )
        .unwrap_err();
    assert!(error.to_string().contains("Параметры полученного аудио"));
    assert!(!lib.music.join("A.opus").exists());
    Ok(())
}
