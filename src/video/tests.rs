use super::*;
use serde_json::json;

fn video(id: &str, codec: &str, width: u32, height: u32) -> V {
    json!({"format_id": id, "vcodec": codec, "acodec":"none", "width":width, "height":height})
}

fn aac() -> V {
    json!({"format_id":"140", "vcodec":"none","acodec":"mp4a.40.2","ext":"m4a","abr":128, "filesize":5242880})
}

fn opus() -> V {
    json!({"format_id":"251", "vcodec":"none", "acodec":"opus", "ext":"webm","abr":160})
}

fn catalog(formats: &[V]) -> VideoCatalog {
    analyze_formats(&json!({"formats":formats}))
}

fn plan(cat: &VideoCatalog, quality: &str, format: &str) -> VideoPlan {
    match resolve_selection(cat, quality, format) {
        Some(Resolution::Plan(plan)) => plan,
        other => panic!("expected plan, got {other:?}"),
    }
}

fn conflict(cat: &VideoCatalog, quality: &str) -> Vec<ConflictChoice> {
    match resolve_selection(cat, quality, "mp4") {
        Some(Resolution::Conflict(problem)) => problem.choices,
        other => panic!("expected conflict, got {other:?}"),
    }
}

#[test]
fn malformed_drm_and_storyboard_entries_are_excluded() {
    let mut drm = video("137", "h264", 1280, 720);
    drm["has_drm"] = json!(true);
    let mut unconfirmed = video("298", "h264", 1280, 720);
    unconfirmed["has_drm"] = json!("maybe");
    let mut storyboard = video("sb", "images", 640, 320);
    storyboard["ext"] = json!("mhtml");
    let cat = catalog(&[
        json!(null),
        drm,
        unconfirmed,
        storyboard,
        video("137+140", "h264", 1280, 720),
        video("3", "av1", 0, 0),
        aac(),
    ]);
    assert!(cat.tiers.is_empty());
    assert!(resolve_selection(&cat, "max", "mkv").is_none());
    assert_eq!(quality_options(None, "mp4").len(), 2);
}

#[test]
fn malformed_video_codec_is_not_a_standalone_audio_track() {
    let mut broken = video("18", "h264", 640, 360);
    broken["vcodec"] = json!(42);
    broken["acodec"] = json!("aac");
    let cat = catalog(&[broken, video("137", "h264", 1920, 1080)]);
    assert!(plan(&cat, "max", "mp4").summary_line.contains("Без звука"));
}

#[test]
fn missing_saved_tier_uses_cap_with_notice_and_sums_known_sizes_only() {
    let mut v = video("136", "avc1.4d401f", 1280, 720);
    v["filesize_approx"] = json!(41943040);
    v["fps"] = json!(29.97);
    let cat = catalog(&[v, aac(), opus()]);
    let mp4 = plan(&cat, "tier:2160", "mp4");
    assert!(mp4.notice.unwrap().contains("720p"));
    assert_eq!(mp4.summary_line, "MP4 · 1280 × 720 · 30 кадр/с · ≈ 45 МБ");
    assert_eq!(mp4.candidate.audio_format_id.as_deref(), Some("140"));
    let mkv = plan(&cat, "max", "mkv");
    assert_eq!(mkv.summary_line, "MKV · 1280 × 720 · 30 кадр/с");
    assert_eq!(mkv.candidate.audio_format_id.as_deref(), Some("251"));
}

#[test]
fn vertical_shorts_are_capped_by_short_side_and_display_real_dimensions() {
    let cat = catalog(&[
        video("1", "avc3", 1080, 1920),
        video("2", "av1", 2160, 3840),
    ]);
    let p = plan(&cat, QUALITY_UP_TO_1080, "mp4");
    assert_eq!(p.tier_tag, "1080×1920");
    assert_eq!(p.summary_line, "MP4 · 1080 × 1920 · Без звука");
    assert!(p.notice.is_none());
    let options = quality_options(Some(&cat), "mp4");
    assert_eq!(options[1], ("tier:1080".into(), "1080 × 1920".into()));
    assert_eq!(options[2].1, "2160 × 3840");
    assert_eq!(options.last().unwrap().0, "max");
}

#[test]
fn conflicts_offer_only_compatible_or_lower_mp4_and_matching_mkv() {
    let cat = catalog(&[
        video("x", "vp9", 3840, 2160),
        video("y", "h264", 1920, 1080),
        video("z", "av01", 1280, 720),
        aac(),
    ]);
    let choices = conflict(&cat, "max");
    assert_eq!(choices[0].label, "MP4 в 1080p");
    assert_eq!(choices[0].quality_pref, "tier:1080");
    assert_eq!(choices[1].label, "MKV в 4K");
    assert_eq!(choices[1].quality_pref, "max");
    assert_eq!(choices[1].format_pref, "mkv");
    let lower = conflict(&cat, "tier:720");
    assert_eq!(lower.len(), 1);
    assert_eq!(lower[0].label, "MKV в 720p");
}

#[test]
fn require_confirmation_before_exceeding_cap_even_for_compatible_mp4() {
    let cat = catalog(&[
        video("1", "h264", 3840, 2160),
        video("2", "av1", 7680, 4320),
    ]);
    let choices = conflict(&cat, QUALITY_UP_TO_1080);
    assert_eq!(choices.len(), 2);
    assert_eq!(choices[0].label, "MP4 в 4K");
    assert_eq!(choices[1].label, "MKV в 4K");
    assert_eq!(choices[1].quality_pref, "tier:2160");
}

#[test]
fn hdr_uses_explicit_signals_and_loses_to_sdr_even_if_muxed() {
    let mut combined = video("18", "h264", 640, 360);
    combined["acodec"] = json!("mp4a.40.2");
    let mut hdr = video("60", "avc1", 640, 360);
    hdr["fps"] = json!(60);
    hdr["color_transfer"] = json!("smpte2084");
    let cat = catalog(&[combined, hdr.clone(), aac()]);
    for fmt in ["mp4", "mkv"] {
        let p = plan(&cat, "max", fmt);
        assert_eq!(p.candidate.video_format_id, "18");
        assert!(p.candidate.audio_format_id.is_none());
        assert!(!p.summary_line.contains("Без звука"));
    }
    let only = plan(&catalog(&[hdr.clone()]), "max", "mp4");
    assert!(only.summary_line.contains("HDR"));
    hdr["dynamic_range"] = json!("SDR");
    assert!(!plan(&catalog(&[hdr]), "max", "mp4").candidate.is_hdr);
    let vp9 = video("5", "vp09.02", 640, 360);
    assert!(!plan(&catalog(&[vp9]), "max", "mkv").candidate.is_hdr);
}

#[test]
fn separate_streams_and_mkv_ranking_prefer_fps_then_codec_then_rate() {
    let mut combined = video("18", "h264", 640, 360);
    combined["acodec"] = json!("aac");
    combined["fps"] = json!(60);
    let mut fast = video("3", "vp9", 640, 360);
    fast["fps"] = json!(30);
    let mut av1 = video("4", "av01", 640, 360);
    av1["fps"] = json!(30);
    let mut higher = av1.clone();
    higher["format_id"] = json!("5");
    higher["vbr"] = json!(5000);
    let cat = catalog(&[
        combined,
        video("2", "h264", 640, 360),
        fast,
        av1,
        higher,
        aac(),
    ]);
    assert_eq!(plan(&cat, "max", "mkv").candidate.video_format_id, "5");
    assert_eq!(plan(&cat, "max", "mp4").candidate.video_format_id, "2");
}

#[test]
fn never_silently_drop_audio() {
    let v = video("137", "h264", 1920, 1080);
    let mut other = opus();
    other["acodec"] = json!("vorbis");
    assert!(catalog(&[v.clone(), other]).tiers.is_empty());
    let with_opus = catalog(&[v, opus()]);
    assert_eq!(conflict(&with_opus, "max")[0].label, "MKV в 1080p");
    let mkv = plan(&with_opus, "max", "mkv");
    assert_eq!(mkv.candidate.acodec, Some("opus"));
    assert_eq!(mkv.summary_line, "MKV · 1920 × 1080");
}
