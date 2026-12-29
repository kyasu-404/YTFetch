use super::*;
use anyhow::Result;
use serde_json::json;
use std::{
    fs,
    path::Path,
    time::{Duration, Instant},
};

#[test]
fn single_video_links_only() {
    for s in [
        "youtu.be/0123456789a",
        "music.youtube.com/watch?v=0123456789a&list=x",
        "https://m.youtube.com/shorts/0123456789a",
        "<www.youtube-nocookie.com/embed/0123456789a>",
        "0123456789a",
    ] {
        assert_eq!(media::youtube_id(s).unwrap(), "0123456789a");
    }
    for s in [
        "abcабвabcab",
        "https://evil.example/watch?v=0123456789a",
        "youtube.com/playlist?list=x",
        "https://evil@youtube.com/watch?v=0123456789a",
        "https://youtube.com/watch?v=0123456789a%26",
    ] {
        assert!(media::youtube_id(s).is_err());
    }
}

#[test]
fn original_stereo_precedes_drc_and_dub() {
    let formats = json!([
        {"vcodec":"none","acodec":"opus","format_id":"251-drc","abr":190},
        {"vcodec":"none","acodec":"opus","format_id":"251","abr":131},
        {"vcodec":"none","acodec":"mp4a.40.2","format_id":"140","abr":128},
        {"vcodec":"none","acodec":"mp4a","format_id":"dub","abr":256,"format_note":"dubbed"},
        {"vcodec":"none","acodec":"mp4a","format_id":"../bad","abr":999}
    ]);
    assert_eq!(media::choose(&formats, false).unwrap()["format_id"], "251");
    assert_eq!(media::choose(&formats, true).unwrap()["format_id"], "140");
    let mut premium = formats.clone();
    premium[2]["abr"] = json!(256);
    assert_eq!(media::choose(&premium, false).unwrap()["format_id"], "140");
    premium[1]["language_preference"] = json!(10);
    assert_eq!(media::choose(&premium, false).unwrap()["format_id"], "251");
}

#[test]
fn preview_duration_thumbnail_and_progress() {
    let meta = json!({"duration":3725, "thumbnails":[
        {"url":"http://i.ytimg.com/bad","width":240},
        {"url":"https://evil.example/bad","width":240},
        {"url":"https://i.ytimg.com:444/bad","width":240},
        {"url":"https://i.ytimg.com/good","width":320},
        {"url":"https://i.ytimg.com/large","width":1280}
    ]});
    assert_eq!(media::summary(&meta).duration, "1:02:05");
    assert_eq!(
        media::thumbnail_url(&meta).unwrap().as_str(),
        "https://i.ytimg.com/good"
    );
    assert_eq!(
        media::parse_progress("YTFETCH_PCT:50:NA:200:99%"),
        Some(0.25)
    );
    assert_eq!(
        media::parse_progress(">> YTFETCH_PCT:NA:NA:NA: 12.5%"),
        Some(0.125)
    );
    assert_eq!(media::parse_progress("NA"), None);
}

#[test]
fn atomic_copy_is_verified_before_publication() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let src = dir.path().join("src");
    let end = dir.path().join("dst");
    fs::write(&src, b"abc")?;
    let t = Task::default();
    let hash = media::digest(&src, &t)?;
    assert_eq!(
        hash,
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    assert!(media::publish(&src, &end, "wrong", ".video-", &t).is_err());
    assert!(!end.exists());
    media::publish(&src, &end, &hash, ".video-", &t)?;
    fs::write(&end, b"protected")?;
    assert!(media::publish(&src, &end, &hash, ".music-", &t).is_err());
    assert_eq!(fs::read(&end)?, b"protected");
    assert!(!t.cancellable());
    let t = Task::default();
    t.cancel();
    assert!(media::digest(&src, &t).is_err());
    assert!(media::publish(&src, &dir.path().join("other"), &hash, ".music-", &t).is_err());
    assert_eq!(dir.path().read_dir()?.count(), 2);
    Ok(())
}

#[test]
fn cancellation_terminates_running_command() {
    let task = Task::default();
    let signal = task.clone();
    let start = Instant::now();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(150));
        signal.cancel()
    });
    let err = process::run(
        process::command(Path::new("ping.exe")).args(["-n", "10", "127.0.0.1"]),
        20,
        &task,
    )
    .unwrap_err();
    assert!(err.to_string().contains("отменена"));
    assert!(start.elapsed() < Duration::from_secs(5));
}

#[test]
fn tools_never_inherit_github_tokens() {
    let cmd = process::command(Path::new("yt-dlp.exe"));
    for key in ["GH_TOKEN", "GITHUB_TOKEN"] {
        assert!(
            cmd.get_envs()
                .any(|(name, value)| name == key && value.is_none())
        );
    }
}

#[test]
fn settings_migrate_legacy_dark_and_sanitize_fields() {
    let s = settings::Settings::from_json(
        json!({"dark":true,"mode":"invalid","recent":["C:\\Test",4,"bad\u{0}path"],"video_quality":"tier:0","video_format":"flv","video_dir":false}),
    );
    assert_eq!(s.theme, "dark");
    assert_eq!(s.mode, "auto");
    assert_eq!(s.recent, ["C:\\Test"]);
    assert_eq!(s.video_quality, "up_to_1080p");
    assert_eq!(s.video_format, "mp4");
    assert_eq!(s.video_dir, "");
}

#[test]
fn uncertain_drm_is_not_an_available_stream() {
    let formats = json!([{"format_id":"251","acodec":"opus","vcodec":"none","has_drm":"maybe"}]);
    assert!(media::choose(&formats, false).is_err());
}
