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
    assert_eq!(mp4.summary_line, "MP4 · 1280 × 720 · 30 кадр/с · ≈ 45,0 МБ");
    assert_eq!(mp4.candidate.audio_format_id.as_deref(), Some("140"));
    let mkv = plan(&cat, "max", "mkv");
    assert_eq!(
        mkv.summary_line,
        "MKV · 1280 × 720 · 30 кадр/с · Размер неизвестен"
    );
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
    assert_eq!(
        p.summary_line,
        "MP4 · 1080 × 1920 · Без звука · Размер неизвестен"
    );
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
    assert_eq!(mkv.summary_line, "MKV · 1920 × 1080 · Размер неизвестен");
}

#[test]
fn exact_and_approximate_bytes_take_priority_and_mix_with_bitrate() {
    let mut v = video("137", "h264", 1920, 1080);
    v["filesize"] = json!(1048576);
    v["filesize_approx"] = json!(2097152);
    v["vbr"] = json!(8_000);
    let size = |v: &V, a: V| {
        plan(
            &analyze_formats(&json!({"duration":8,"formats":[v,a]})),
            "max",
            "mp4",
        )
    };
    let exact = size(&v, aac());
    assert_eq!(exact.candidate.approx_bytes, Some(6 * 1024 * 1024));
    assert!(exact.summary_line.ends_with("≈ 6,0 МБ"));
    let mut a = aac();
    a["filesize"] = V::Null;
    assert_eq!(
        size(&v, a.clone()).candidate.approx_bytes,
        Some(1048576 + 128000)
    );
    v["filesize"] = json!(-1);
    assert_eq!(size(&v, a).candidate.approx_bytes, Some(2097152 + 128000));
    v["filesize_approx"] = json!("invalid");
    assert_eq!(
        size(&v, aac()).candidate.approx_bytes,
        Some(8_000_000 + 5_242_880)
    );
}

#[test]
fn calculated_sizes_follow_container_codec_quality_and_per_track_duration() {
    let mut v = video("137", "avc1", 1080, 1920);
    v["vbr"] = json!(1600.5);
    v["tbr"] = json!(5000);
    let mut av1 = video("399", "av01", 1080, 1920);
    av1["tbr"] = json!(1200);
    let mut vp9 = video("247", "vp09", 720, 1280);
    vp9["vbr"] = json!(800);
    let mut a = aac();
    a["filesize"] = V::Null;
    a["tbr"] = json!(192);
    let mut o = opus();
    o["abr"] = json!(0);
    o["tbr"] = json!(160);
    o["duration"] = json!(7.5);
    let cat = analyze_formats(&json!({"duration":8,"formats":[v,av1,vp9,a,o]}));
    for (q, fmt, id, size) in [
        ("max", "mp4", "137", 1_728_500),
        ("max", "mkv", "399", 1_350_000),
        ("tier:720", "mkv", "247", 950_000),
        ("max", "mp4", "137", 1_728_500),
    ] {
        let p = plan(&cat, q, fmt);
        assert_eq!(p.candidate.video_format_id, id);
        assert_eq!(p.candidate.approx_bytes, Some(size));
    }
}

#[test]
fn muxed_uses_total_or_both_rates_and_silent_shorts_need_only_video() {
    let mut v = video("18", "avc1", 360, 640);
    v["duration"] = json!(2.5);
    v["vbr"] = json!(1600);
    v["abr"] = json!(128);
    let silent = plan(&catalog(&[v.clone()]), "max", "mp4");
    assert_eq!(silent.candidate.approx_bytes, Some(500000));
    assert!(silent.summary_line.contains("Без звука · ≈ 488,3 КБ"));
    v["acodec"] = json!("aac");
    let size = |v: &V| {
        plan(&catalog(&[v.clone(), aac(), opus()]), "max", "mkv")
            .candidate
            .approx_bytes
    };
    assert_eq!(size(&v), Some(540000));
    v["tbr"] = json!(2000);
    assert_eq!(size(&v), Some(625000));
    v["tbr"] = json!(0);
    v["abr"] = V::Null;
    assert_eq!(size(&v), None);
}

#[test]
fn hls_manifest_rate_does_not_double_mp4_estimate_for_static_video() {
    // Metadata from a 156 s square clip. The remuxed MP4 measured 2,920,469 bytes.
    let hls = json!({"format_id":"270","protocol":"m3u8_native","width":1080,"height":1080,
        "fps":25,"vcodec":"avc1.640020","acodec":"none","vbr":169.678,"tbr":169.678,
        "dynamic_range":"SDR","quality":9,"source_preference":-1});
    let mut dash = hls.clone();
    dash["format_id"] = json!("137");
    dash["protocol"] = json!("https");
    dash["quality"] = json!(9.0);
    dash["fps"] = json!(25.0);
    dash["vbr"] = json!(16.757);
    dash["tbr"] = json!(16.757);
    dash["filesize"] = json!(326764);
    let mut av1 = dash.clone();
    av1["format_id"] = json!("399");
    av1["vcodec"] = json!("av01.0.08M.08");
    av1["filesize"] = json!(379054);
    let mut audio = aac();
    audio["filesize"] = json!(2527626);
    let mut other = opus();
    other["filesize"] = json!(2433832);
    let cat = analyze_formats(&json!({"duration":156,"formats":[hls,dash,av1,audio,other]}));
    let mp4 = plan(&cat, "tier:1080", "mp4");
    assert_eq!(mp4.candidate.video_format_id, "270");
    assert_eq!(mp4.candidate.audio_format_id.as_deref(), Some("140"));
    assert_eq!(mp4.candidate.approx_bytes, Some(2_854_390));
    assert!(mp4.summary_line.ends_with("≈ 2,7 МБ"));
    assert!(mp4.candidate.summary(Some(2_920_469)).ends_with("· 2,8 МБ"));
    let mkv = plan(&cat, "tier:1080", "mkv");
    assert_eq!(mkv.candidate.video_format_id, "399");
    assert_eq!(mkv.candidate.approx_bytes, Some(2_812_886));
    assert!(mkv.summary_line.ends_with("≈ 2,7 МБ"));
}

#[test]
fn hls_requires_a_matching_video_only_rendition_or_independent_size() {
    let mut hls = json!({"format_id":"hls","protocol":"m3u8","width":1080,"height":1920,
        "fps":30,"vcodec":"avc1.640020","acodec":"none","tbr":5000,"quality":9});
    let mut direct = hls.clone();
    direct["protocol"] = json!("https");
    direct["format_id"] = json!("direct");
    direct["tbr"] = json!(1000);
    direct["filesize"] = json!(500000);
    let estimate = |h: &V, d: &V| {
        let cat = analyze_formats(&json!({"duration":10,"formats":[h,d,aac()]}));
        let selected = plan(&cat, "max", "mp4");
        assert_eq!(selected.candidate.video_format_id, "hls");
        selected.candidate.approx_bytes
    };
    assert_eq!(estimate(&hls, &direct), Some(500000 + 5242880));
    let mut conflicting = direct.clone();
    conflicting["format_id"] = json!("other");
    conflicting["filesize"] = json!(800000);
    let cat = analyze_formats(&json!({"duration":10,"formats":[hls,direct,conflicting,aac()]}));
    assert!(
        plan(&cat, "max", "mp4")
            .summary_line
            .ends_with("Размер неизвестен")
    );
    for (field, value) in [
        ("fps", json!(25)),
        ("height", json!(1080)),
        ("vcodec", json!("avc1.4D401F")),
        ("acodec", json!("mp4a.40.2")),
        ("dynamic_range", json!("HDR10")),
        ("source_preference", json!(99)),
        ("quality", json!(8)),
        ("has_drm", json!(true)),
        ("filesize", V::Null),
    ] {
        let mut mismatch = direct.clone();
        mismatch[field] = value;
        assert_eq!(estimate(&hls, &mismatch), None, "{field}");
    }
    hls["vbr"] = json!(2000);
    assert_eq!(estimate(&hls, &direct), Some(2500000 + 5242880));
    hls["vbr"] = json!(5000);
    hls["filesize_approx"] = json!(510000);
    assert_eq!(estimate(&hls, &direct), Some(510000 + 5242880));
    hls["filesize"] = json!(520000);
    assert_eq!(estimate(&hls, &direct), Some(520000 + 5242880));
}

#[test]
fn invalid_sizes_and_overflow_never_show_a_partial_or_zero_total() {
    let mut v = video("137", "h264", 1920, 1080);
    let size = |v: &V| {
        plan(&catalog(&[v.clone(), aac()]), "max", "mp4")
            .candidate
            .approx_bytes
    };
    for value in [
        V::Null,
        json!("10"),
        json!(false),
        json!(-1),
        json!(0),
        json!(1e300),
    ] {
        v["filesize"] = value.clone();
        v["filesize_approx"] = value.clone();
        v["duration"] = value.clone();
        v["vbr"] = json!(1000);
        assert_eq!(size(&v), None);
        v["duration"] = json!(10);
        v["vbr"] = value;
        assert_eq!(size(&v), None);
    }
    v["filesize"] = json!(u64::MAX);
    assert_eq!(size(&v), None);
    v["filesize"] = json!(0.1);
    v["tbr"] = json!(400);
    assert_eq!(size(&v), Some(500000 + 5242880));
    assert_eq!(bytes(f64::INFINITY), None);
    assert_eq!(bytes(f64::NAN), None);
}
