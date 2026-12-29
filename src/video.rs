//! YouTube video format selection, safe file naming and lossless remuxing.
mod download;
mod names;
mod timing;
pub use download::{VideoResult, download_video};
pub use names::{format_video_count, resolve_video_filename, video_folder_summary};

use crate::media;
use serde_json::Value as V;
use std::collections::BTreeMap;

pub const QUALITY_UP_TO_1080: &str = "up_to_1080p";
pub const QUALITY_MAX: &str = "max";
pub const FORMAT_MP4: &str = "mp4";
pub const FORMAT_MKV: &str = "mkv";
pub const FORMAT_LABELS: [(&str, &str); 2] = [
    (FORMAT_MP4, "MP4 · совместимость"),
    (FORMAT_MKV, "MKV · исходное качество"),
];

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct StreamCandidate {
    pub container: &'static str,
    video_format_id: String,
    audio_format_id: Option<String>,
    width: u32,
    height: u32,
    fps: Option<u32>,
    vcodec: &'static str,
    acodec: Option<&'static str>,
    is_hdr: bool,
    approx_bytes: Option<u64>,
}

#[derive(Clone, Debug)]
pub struct QualityTier {
    pub short_side: u32,
    mp4: Option<StreamCandidate>,
    mkv: StreamCandidate,
}

#[derive(Clone, Debug, Default)]
pub struct VideoCatalog {
    pub tiers: Vec<QualityTier>,
}

#[derive(Clone, Debug)]
pub struct ConflictChoice {
    pub label: String,
    pub quality_pref: String,
    pub format_pref: String,
}

#[derive(Clone, Debug)]
pub struct ResolutionConflict {
    pub message: String,
    pub choices: Vec<ConflictChoice>,
}

#[derive(Clone, Debug)]
pub struct VideoPlan {
    pub candidate: StreamCandidate,
    pub notice: Option<String>,
    pub summary_line: String,
    pub tier_tag: String,
}

#[derive(Clone, Debug)]
pub enum Resolution {
    Plan(VideoPlan),
    Conflict(ResolutionConflict),
}

fn text(value: &V) -> &str {
    value.as_str().unwrap_or_default()
}

fn video_codec(value: &V) -> &'static str {
    let name = text(value).trim().to_ascii_lowercase();
    if name.starts_with("avc1") || name.starts_with("avc3") || name.starts_with("h264") {
        "h264"
    } else if name.starts_with("vp9") || name.starts_with("vp09") {
        "vp9"
    } else if name.starts_with("av01") || name.starts_with("av1") {
        "av1"
    } else {
        "other"
    }
}

fn audio_codec(value: &V) -> &'static str {
    let name = text(value).trim().to_ascii_lowercase();
    if name.starts_with("mp4a") || name.starts_with("aac") {
        "aac"
    } else if name == "opus" {
        "opus"
    } else {
        "other"
    }
}

fn hdr(f: &V) -> bool {
    let range = text(&f["dynamic_range"]).trim();
    if !range.is_empty() {
        return !range.eq_ignore_ascii_case("sdr");
    }
    // A ten-bit VP9 profile alone doesn't establish HDR.
    ["color_transfer", "transfer_characteristics"]
        .iter()
        .any(|key| {
            let value = text(&f[*key]).to_ascii_lowercase();
            ["smpte2084", "pq", "arib-std-b67", "hlg"]
                .iter()
                .any(|s| value.contains(s))
        })
}

fn dimensions(f: &V) -> Option<(u32, u32)> {
    let w = f["width"].as_f64()? as u32;
    let h = f["height"].as_f64()? as u32;
    (w > 0 && h > 0).then_some((w, h))
}

fn positive(value: &V) -> Option<f64> {
    value.as_f64().filter(|n| n.is_finite() && *n > 0.0)
}

fn bytes(n: f64) -> Option<u64> {
    // u64::MAX rounds up to 2^64 as f64. Reject saturating casts.
    (1.0..u64::MAX as f64)
        .contains(&n)
        .then(|| n.round() as u64)
}

fn reported_size(f: &V) -> Option<u64> {
    for key in ["filesize", "filesize_approx"] {
        let value = &f[key];
        if let Some(size) = value
            .as_u64()
            .filter(|&n| n > 0)
            .or_else(|| bytes(positive(value)?))
        {
            return Some(size);
        }
    }
    None
}

// HLS BANDWIDTH may cover the whole variant, including its audio group.
// yt-dlp can copy it into both tbr and vbr for a video-only playlist. Use
// a matching direct rendition as a size reference, never as a replacement.
fn hls_video_size(f: &V, variants: &[&V]) -> Option<u64> {
    let fps = positive(&f["fps"])?;
    let mut sizes = variants
        .iter()
        .copied()
        .filter(|other| {
            matches!(
                text(&other["protocol"]),
                "https" | "http" | "http_dash_segments"
            ) && !has_audio(other)
                && dimensions(other) == dimensions(f)
                && positive(&other["fps"]) == Some(fps)
                && text(&other["vcodec"]).eq_ignore_ascii_case(text(&f["vcodec"]))
                && hdr(other) == hdr(f)
                && other["quality"].as_f64() == f["quality"].as_f64()
                && other["source_preference"].as_f64() == f["source_preference"].as_f64()
        })
        .filter_map(reported_size);
    let size = sizes.next()?;
    sizes.all(|n| n == size).then_some(size)
}

fn stream_size(f: &V, duration: Option<f64>, variants: &[&V]) -> Option<u64> {
    if let Some(size) = reported_size(f) {
        return Some(size);
    }
    if matches!(text(&f["protocol"]), "m3u8" | "m3u8_native")
        && !has_audio(f)
        && positive(&f["vbr"]).is_none_or(|vbr| Some(vbr) == positive(&f["tbr"]))
    {
        return hls_video_size(f, variants);
    }
    let seconds = positive(&f["duration"]).or(duration)?;
    let estimate = |kbps: f64| bytes(kbps * (1000.0 / 8.0) * seconds);
    let rate = |key: &str| positive(&f[key]).and_then(estimate);
    // yt-dlp reports decimal kbit/s. A muxed tbr already includes audio.
    if matches!(text(&f["vcodec"]), "" | "none") {
        rate("abr").or_else(|| rate("tbr"))
    } else if has_audio(f) {
        rate("tbr").or_else(|| estimate(positive(&f["vbr"])? + positive(&f["abr"])?))
    } else {
        rate("vbr").or_else(|| rate("tbr"))
    }
}

fn has_audio(f: &V) -> bool {
    !matches!(text(&f["acodec"]), "" | "none")
}

fn select_stream(
    variants: &[&V],
    container: &'static str,
    separate: Option<&V>,
    any_audio: bool,
    duration: Option<f64>,
) -> Option<StreamCandidate> {
    let mut best = None;
    for &f in variants {
        let vcodec = video_codec(&f["vcodec"]);
        let muxed = has_audio(f);
        let audio = if muxed { Some(f) } else { separate };
        let acodec = audio.map(|a| audio_codec(&a["acodec"]));
        if any_audio && audio.is_none() {
            continue;
        }
        if container == FORMAT_MP4 && (vcodec != "h264" || acodec.is_some_and(|c| c != "aac")) {
            continue;
        }
        let is_hdr = hdr(f);
        let fps = f["fps"]
            .as_f64()
            .map(|n| n.round_ties_even() as u32)
            .filter(|n| *n > 0);
        let rank = match vcodec {
            "av1" => 3,
            "vp9" => 2,
            "h264" => 1,
            _ => 0,
        };
        let rate = f["vbr"]
            .as_f64()
            .filter(|&v| v > 0.0)
            .or_else(|| f["tbr"].as_f64())
            .unwrap_or_default();
        // Prefer SDR even when an HDR stream has more frames or a separate audio track.
        let key = (!is_hdr, !muxed, fps, rank, rate);
        if best.as_ref().is_some_and(|(prev, _)| key <= *prev) {
            continue;
        }
        let extra = if muxed { None } else { separate };
        let approx_bytes = stream_size(f, duration, variants).and_then(|v| match extra {
            Some(a) => v.checked_add(stream_size(a, duration, &[])?),
            None => Some(v),
        });
        let (width, height) = dimensions(f)?;
        best = Some((
            key,
            StreamCandidate {
                container,
                video_format_id: text(&f["format_id"]).into(),
                audio_format_id: extra.map(|a| text(&a["format_id"]).into()),
                width,
                height,
                fps,
                vcodec,
                acodec,
                is_hdr,
                approx_bytes,
            },
        ));
    }
    best.map(|(_, cand)| cand)
}

pub fn analyze_formats(meta: &V) -> VideoCatalog {
    let duration = positive(&meta["duration"]);
    let formats = &meta["formats"];
    let mkv_audio = media::choose(formats, false).ok();
    let mp4_audio = media::choose(formats, true).ok();
    let mut grouped = BTreeMap::<u32, Vec<&V>>::new();
    let mut any_audio = false;
    for f in formats.as_array().into_iter().flatten() {
        if !f.is_object()
            || !matches!(f["has_drm"], V::Null | V::Bool(false))
            || !matches!(f["vcodec"], V::Null | V::String(_))
        {
            continue;
        }
        if matches!(text(&f["vcodec"]), "" | "none") {
            // Unsupported audio still counts: do not present a silent fallback.
            any_audio |= has_audio(f);
            continue;
        }
        let id = text(&f["format_id"]);
        if text(&f["ext"]).eq_ignore_ascii_case("mhtml")
            || id.is_empty()
            || !id
                .chars()
                .all(|c| c.is_alphanumeric() || matches!(c, '_' | '.' | '-'))
        {
            continue;
        }
        let Some((w, h)) = dimensions(f) else {
            continue;
        };
        any_audio |= has_audio(f);
        grouped.entry(w.min(h)).or_default().push(f);
    }
    let tiers = grouped
        .into_iter()
        .filter_map(|(short_side, variants)| {
            let mkv = select_stream(&variants, FORMAT_MKV, mkv_audio, any_audio, duration)?;
            let mp4 = select_stream(&variants, FORMAT_MP4, mp4_audio, any_audio, duration);
            Some(QualityTier {
                short_side,
                mp4,
                mkv,
            })
        })
        .collect();
    VideoCatalog { tiers }
}

impl QualityTier {
    fn code(&self) -> String {
        format!("tier:{}", self.short_side)
    }

    fn label(&self, format: &str, dropdown: bool) -> String {
        let c = if format == FORMAT_MP4 {
            self.mp4.as_ref().unwrap_or(&self.mkv)
        } else {
            &self.mkv
        };
        let mut label = if c.height > c.width {
            format!("{} × {}", c.width, c.height)
        } else {
            match (self.short_side, dropdown) {
                (2160, true) => "2160p (4K)".into(),
                (4320, true) => "4320p (8K)".into(),
                (2160, false) => "4K".into(),
                (4320, false) => "8K".into(),
                (n, _) => format!("{n}p"),
            }
        };
        if dropdown && let Some(fps) = c.fps {
            label.push_str(&format!(" · {fps} кадр/с"));
        }
        label
    }

    fn choice(&self, format: &str, keep_max: bool) -> ConflictChoice {
        ConflictChoice {
            label: format!(
                "{} в {}",
                format.to_ascii_uppercase(),
                self.label(format, false)
            ),
            quality_pref: if keep_max {
                QUALITY_MAX.into()
            } else {
                self.code()
            },
            format_pref: format.into(),
        }
    }
}

pub fn quality_options(catalog: Option<&VideoCatalog>, format: &str) -> Vec<(String, String)> {
    let mut options = vec![(QUALITY_UP_TO_1080.into(), "До 1080p".into())];
    if let Some(cat) = catalog {
        options.extend(cat.tiers.iter().map(|t| (t.code(), t.label(format, true))));
    }
    options.push((QUALITY_MAX.into(), "Максимум".into()));
    options
}

fn format_size(bytes: u64) -> String {
    let mb = bytes as f64 / (1024.0 * 1024.0);
    let (value, unit) = if mb >= 1024.0 {
        (mb / 1024.0, "ГБ")
    } else if mb >= 1.0 {
        (mb, "МБ")
    } else {
        ((bytes as f64 / 1024.0).max(0.1), "КБ")
    };
    format!("{value:.1} {unit}").replace('.', ",")
}

impl StreamCandidate {
    pub fn summary(&self, actual: Option<u64>) -> String {
        let mut parts = vec![
            self.container.to_ascii_uppercase(),
            format!("{} × {}", self.width, self.height),
        ];
        if let Some(fps) = self.fps {
            parts.push(format!("{fps} кадр/с"));
        }
        if self.is_hdr {
            parts.push("HDR".into());
        }
        if self.acodec.is_none() {
            parts.push("Без звука".into());
        }
        parts.push(match (actual, self.approx_bytes) {
            (Some(size), _) => format_size(size),
            (_, Some(size)) => format!("≈ {}", format_size(size)),
            _ => "Размер неизвестен".into(),
        });
        parts.join(" · ")
    }
}

pub fn resolve_selection(
    catalog: &VideoCatalog,
    quality: &str,
    format: &str,
) -> Option<Resolution> {
    let tiers = &catalog.tiers;
    let highest = tiers.last()?;
    let format = if format == FORMAT_MKV {
        FORMAT_MKV
    } else {
        FORMAT_MP4
    };
    let explicit = if quality == QUALITY_MAX {
        Some(highest)
    } else {
        quality
            .strip_prefix("tier:")
            .and_then(|n| n.parse::<u32>().ok())
            .and_then(|n| tiers.iter().find(|t| t.short_side == n))
    };
    let missing = quality.strip_prefix("tier:").filter(|_| explicit.is_none());
    let mut notice = None;
    let target = if let Some(tier) = explicit {
        tier
    } else if let Some(capped) = tiers.iter().rfind(|t| t.short_side <= 1080) {
        if let Some(saved) = missing {
            notice = Some(format!(
                "Сохранённое качество {saved}p недоступно. Временно выбрано {}.",
                capped.label(format, false)
            ));
        } else if highest.short_side < 1080 {
            notice = Some(format!(
                "Для этого ролика доступно максимум {}.",
                capped.label(format, false)
            ));
        }
        capped
    } else {
        let min = &tiers[0];
        let mut choices = Vec::new();
        if format == FORMAT_MP4 && min.mp4.is_some() {
            choices.push(min.choice(FORMAT_MP4, false));
        }
        choices.push(min.choice(FORMAT_MKV, false));
        let label = min.label(format, false);
        let prefix = missing
            .map(|n| format!("Сохранённое качество {n}p недоступно. "))
            .unwrap_or_default();
        return Some(Resolution::Conflict(ResolutionConflict {
            message: format!(
                "{prefix}У ролика нет вариантов до 1080p. Минимальный доступный: {label}."
            ),
            choices,
        }));
    };
    let selected = if format == FORMAT_MKV {
        &target.mkv
    } else if let Some(mp4) = target.mp4.as_ref() {
        mp4
    } else {
        let mut choices = Vec::new();
        let label = target.label(FORMAT_MKV, false);
        let message = if let Some(lower) = tiers
            .iter()
            .rfind(|t| t.short_side < target.short_side && t.mp4.is_some())
        {
            choices.push(lower.choice(FORMAT_MP4, false));
            format!("Для {label} нет совместимого потока MP4 (H.264 + AAC). Выберите вариант:")
        } else {
            format!("Для этого ролика нет совместимого MP4 (H.264 + AAC). Доступен MKV в {label}:")
        };
        choices.push(target.choice(FORMAT_MKV, quality == QUALITY_MAX));
        return Some(Resolution::Conflict(ResolutionConflict {
            message: if missing.is_some() {
                format!("{} {message}", notice.unwrap_or_default())
            } else {
                message
            },
            choices,
        }));
    };
    let tier_tag = if selected.height > selected.width {
        format!("{}×{}", selected.width, selected.height)
    } else {
        format!("{}p", target.short_side)
    };
    Some(Resolution::Plan(VideoPlan {
        candidate: selected.clone(),
        summary_line: selected.summary(None),
        tier_tag,
        notice,
    }))
}

#[cfg(test)]
mod tests;
