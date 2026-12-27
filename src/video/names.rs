use regex::Regex;
use std::{collections::HashSet, fs, path::Path, sync::LazyLock};
use unicode_casefold::UnicodeCaseFold;
use unicode_normalization::UnicodeNormalization;

const VIDEO_FORMATS: [&str; 5] = ["mp4", "mkv", "webm", "mov", "m4v"];
static RESERVED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\s*\.|$)").unwrap()
});
static CONTROLS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\x00-\x1f]+").unwrap());

pub fn video_folder_summary(folder: &Path) -> (HashSet<String>, usize) {
    let mut occupied = HashSet::new();
    let mut count = 0;
    if let Ok(entries) = fs::read_dir(folder) {
        for entry in entries.flatten() {
            let Ok(kind) = entry.file_type() else {
                continue;
            };
            if !kind.is_file() && !(kind.is_symlink() && entry.path().is_file()) {
                continue;
            }
            let name: String = entry.file_name().to_string_lossy().case_fold().collect();
            if let Some(ext) = Path::new(&name).extension().and_then(|s| s.to_str())
                && VIDEO_FORMATS.contains(&ext)
            {
                count += 1;
            }
            occupied.insert(name);
        }
    }
    (occupied, count)
}

pub fn format_video_count(count: usize) -> String {
    format!("{count} видео")
}

fn sanitize(title: &str, vid: &str) -> String {
    let text: String = title.trim().nfc().collect();
    let text = CONTROLS.replace_all(&text, " ");
    let mut name = String::new();
    // Reserve room for a possible suffix and extension, measured in UTF-16 code units.
    let mut used = 0;
    for ch in text.trim().chars() {
        used += ch.len_utf16();
        if used > 180 {
            break;
        }
        name.push(match ch {
            '\\' => '＼',
            '/' => '／',
            ':' => '：',
            '*' => '＊',
            '?' => '？',
            '"' => '＂',
            '<' => '＜',
            '>' => '＞',
            '|' => '｜',
            _ => ch,
        });
    }
    let name = name.trim_end_matches(['.', ' ']).trim();
    if name.is_empty() {
        if vid.is_empty() {
            "video".into()
        } else {
            format!("video_{vid}")
        }
    } else if RESERVED.is_match(name) {
        format!("_{name}")
    } else {
        name.to_owned()
    }
}

/// Uses the case-folded names from video_folder_summary, including non-video files.
pub fn resolve_video_filename(
    title: &str,
    vid: &str,
    ext: &str,
    tier_tag: &str,
    occupied: &HashSet<String>,
) -> (String, bool) {
    let base = sanitize(title, vid);
    let ext = ext.trim_start_matches('.');
    let available = |name: &str| !occupied.contains(&name.case_fold().collect::<String>());
    let plain = format!("{base}.{ext}");
    if available(&plain) {
        return (plain, false);
    }
    if !tier_tag.is_empty() {
        let tagged = format!("{base} ({tier_tag}).{ext}");
        if available(&tagged) {
            return (tagged, true);
        }
    }
    let mut n = 2;
    loop {
        let numbered = format!("{base} ({n}).{ext}");
        if available(&numbered) {
            return (numbered, true);
        }
        n += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scan_and_collision_fallback_ignore_case_and_skip_directories() -> std::io::Result<()> {
        let tmp = tempfile::tempdir()?;
        let folder = tmp.path();
        for name in [
            "STRASSE.MP4",
            "clip.MOV",
            "a.webm",
            "b.m4v",
            "c.mkv",
            "note.txt",
        ] {
            fs::write(folder.join(name), [])?;
        }
        fs::create_dir(folder.join("folder.mp4"))?;
        let (names, count) = video_folder_summary(folder);
        assert_eq!(count, 5);
        assert!(names.contains("note.txt"));
        let pick =
            |taken| resolve_video_filename("Straße", "0123456789a", ".mp4", "1080×1920", taken);
        assert_eq!(pick(&names), ("Straße (1080×1920).mp4".into(), true));
        fs::write(folder.join("Straße (1080×1920).mp4"), [])?;
        fs::write(folder.join("Straße (2).mp4"), [])?;
        assert_eq!(
            pick(&video_folder_summary(folder).0),
            ("Straße (3).mp4".into(), true)
        );
        Ok(())
    }

    #[test]
    fn windows_reserved_names_controls_and_normalization() {
        for (raw, expected) in [
            ("CON", "_CON.mp4"),
            ("  lPt¹ .txt...", "_lPt¹ .txt.mp4"),
            (" . .  ", "video_0123456789a.mp4"),
            (
                "e\u{301}\n\rtitle: /\\*?\"<>|. ",
                "é title： ／＼＊？＂＜＞｜.mp4",
            ),
        ] {
            assert_eq!(
                resolve_video_filename(raw, "0123456789a", "mp4", "720p", &HashSet::new()),
                (expected.into(), false)
            );
        }
    }

    #[test]
    fn utf16_limit_leaves_room_for_suffix_and_never_splits_emoji() {
        let long = format!("A{}", "😺".repeat(150));
        let (plain, _) = resolve_video_filename(&long, "id", ".mkv", "720p", &HashSet::new());
        assert_eq!(plain, format!("A{}.mkv", "😺".repeat(89)));
        let (name, _) = resolve_video_filename(
            &long,
            "id",
            ".mkv",
            "720p",
            &HashSet::from([plain.to_lowercase()]),
        );
        assert!(name.ends_with(" (720p).mkv"));
        assert!(name.encode_utf16().count() <= 202);
    }
}
