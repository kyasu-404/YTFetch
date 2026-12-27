use anyhow::{Result, anyhow, ensure};
use chrono::NaiveDate;
use regex::Regex;
use serde_json::Value;
use std::{collections::BTreeMap, sync::LazyLock};
use unicode_normalization::UnicodeNormalization;

pub type Tags = BTreeMap<String, String>;

pub const EXTRA_FIELDS: [(&str, &str); 10] = [
    ("ALBUM", "Альбом"),
    ("ALBUMARTIST", "Исполнитель альбома"),
    ("GENRE", "Жанр"),
    ("COMPOSER", "Композитор"),
    ("TRACKNUMBER", "Номер трека"),
    ("DISCNUMBER", "Номер диска"),
    ("DATE", "Год"),
    ("YOUTUBE_UPLOAD_DATE", "Загрузка (ГГГГММДД)"),
    ("ORIGINAL_TITLE", "Исходное название"),
    ("COMMENT", "Комментарий"),
];

pub fn field(raw: &str) -> Result<String> {
    let value: String = raw.trim().nfc().collect();
    ensure!(
        !value.is_empty() && !value.bytes().any(|b| b < 32),
        "Заполните название и исполнителя без переноса строк."
    );
    Ok(value)
}

pub fn filename(raw: &str) -> Result<String> {
    static RESERVED: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i)^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\s*\..*)?$").unwrap()
    });
    let mut name: String = raw
        .trim_end_matches(['.', ' '])
        .chars()
        .map(|c| {
            if "\\/:*?\"<>|".contains(c) {
                // Replace Windows-forbidden ASCII symbols by their full-width forms.
                char::from_u32(c as u32 + 0xfee0).unwrap()
            } else {
                c
            }
        })
        .collect();
    ensure!(
        !name.is_empty() && name.encode_utf16().count() <= 202,
        "Сократите название для имени файла Windows."
    );
    if RESERVED.is_match(&name) {
        name.insert(0, '_');
    }
    Ok(name)
}

fn digits(value: &str, count: usize) -> bool {
    value.len() == count && value.bytes().all(|n| n.is_ascii_digit())
}

fn number(value: &str) -> Option<u16> {
    if value.len() > 5 || !value.bytes().all(|n| n.is_ascii_digit()) {
        return None;
    }
    value.parse().ok().filter(|n| *n > 0)
}

fn valid_year(value: &str) -> bool {
    digits(value, 4) && value != "0000"
}

fn edit(key: &str, raw: &str) -> Result<String> {
    let (_, label) = EXTRA_FIELDS
        .iter()
        .find(|(k, _)| *k == key)
        .ok_or_else(|| anyhow!("Это поле определяется ссылкой на видео."))?;
    let value = raw.trim();
    ensure!(
        !value.bytes().any(|b| b < 32),
        "{label} содержит управляющий символ."
    );
    if !value.is_empty() {
        match key {
            "DATE" => ensure!(valid_year(value), "Укажите год четырьмя цифрами."),
            "DISCNUMBER" | "TRACKNUMBER" => {
                let n =
                    number(value).ok_or_else(|| anyhow!("{label} должен быть от 1 до 65535."))?;
                return Ok(n.to_string());
            }
            "YOUTUBE_UPLOAD_DATE" => ensure!(
                digits(value, 8)
                    && !value.starts_with("0000")
                    && NaiveDate::parse_from_str(value, "%Y%m%d").is_ok(),
                "Укажите дату загрузки в формате ГГГГММДД."
            ),
            _ => {}
        }
    }
    Ok(value.to_owned())
}

pub fn validate_field(key: &str, raw: &str) -> Option<String> {
    edit(key, raw).err().map(|e| e.to_string())
}

pub(super) fn validate_edits(edits: &Tags) -> Result<Tags> {
    edits
        .iter()
        .map(|(key, raw)| Ok((key.clone(), edit(key, raw)?)))
        .collect()
}

fn one_line(value: &str) -> String {
    static BREAK: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\u0085\u2028\u2029]").unwrap());
    BREAK.replace_all(value.trim(), " ").into_owned()
}

fn suggested_text(meta: &Value, keys: &[&str]) -> String {
    for &key in keys {
        let value = match &meta[key] {
            Value::String(s) => one_line(s),
            Value::Array(values) => values
                .iter()
                .filter_map(Value::as_str)
                .map(one_line)
                .filter(|s| !s.is_empty())
                .collect::<Vec<_>>()
                .join(", "),
            _ => continue,
        };
        if !value.is_empty() {
            return value;
        }
    }
    String::new()
}

pub fn suggested_tags(meta: &Value) -> Tags {
    base_tags(
        meta,
        &suggested_text(meta, &["track", "title"]),
        &suggested_text(
            meta,
            &["artists", "artist", "creator", "channel", "uploader"],
        ),
    )
}

fn scalar(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Number(n) if n.as_i64() != Some(0) => n.to_string(),
        _ => String::new(),
    }
}

fn base_tags(meta: &Value, title: &str, artist: &str) -> Tags {
    static CONTROLS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\x00-\x1f]+").unwrap());
    let id = meta["id"].as_str().unwrap_or_default();
    let url = format!("https://www.youtube.com/watch?v={id}");
    let mut tags = Tags::from([
        ("TITLE".into(), title.into()),
        ("ARTIST".into(), artist.into()),
        ("PURL".into(), url.clone()),
        ("COMMENT".into(), url),
        ("YOUTUBE_ID".into(), id.into()),
    ]);
    let fallback = |key: &str, other| {
        if meta[key].as_str().is_some_and(|s| !s.is_empty()) {
            &meta[key]
        } else {
            other
        }
    };
    for (name, value) in [
        ("ORIGINAL_TITLE", fallback("track", &meta["title"])),
        ("ALBUM", &meta["album"]),
        ("ALBUMARTIST", &meta["album_artist"]),
        ("COMPOSER", &meta["composer"]),
        ("GENRE", fallback("genre", &meta["categories"][0])),
        ("YOUTUBE_UPLOAD_DATE", &meta["upload_date"]),
    ] {
        if let Some(text) = value.as_str() {
            let text = one_line(text);
            let clean = CONTROLS.replace_all(&text, " ");
            if !clean.trim().is_empty() {
                tags.insert(name.into(), clean.trim().to_owned());
            }
        }
    }
    if let Some(date) = ["release_year", "release_date", "upload_date"]
        .iter()
        .map(|&key| scalar(&meta[key]))
        .find(|s| !s.is_empty())
        && let Some(year) = date.get(..4)
        && valid_year(year)
    {
        tags.insert("DATE".into(), year.to_owned());
    }
    for (tag, key) in [
        ("TRACKNUMBER", "track_number"),
        ("DISCNUMBER", "disc_number"),
    ] {
        if let Some(n) = number(&scalar(&meta[key])) {
            tags.insert(tag.into(), n.to_string());
        }
    }
    tags
}

pub(super) fn make_tags(meta: &Value, title: &str, artist: &str, edits: &Tags) -> Result<Tags> {
    let mut tags = base_tags(meta, title, artist);
    for (key, value) in validate_edits(edits)? {
        if value.is_empty() {
            tags.remove(&key);
        } else {
            tags.insert(key, value);
        }
    }
    Ok(tags)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn windows_names_and_normalization() {
        assert_eq!(field("  e\u{301}  ").unwrap(), "é");
        assert!(field("a\nb").is_err());
        assert!(field(" ").is_err());
        assert_eq!(filename("CON .txt").unwrap(), "_CON .txt");
        assert_eq!(filename("lpt³").unwrap(), "_lpt³");
        assert_eq!(filename("A:B/C? ...").unwrap(), "A：B／C？");
        assert!(filename("...").is_err());
        assert!(filename(&"🎵".repeat(101)).is_ok());
        assert!(filename(&"🎵".repeat(102)).is_err());
    }

    #[test]
    fn prefers_music_metadata_and_preserves_manual_edits() {
        let mut meta = json!({"id":"abcdefghijk", "title":"Video", "channel":"Channel",
            "categories":["Music"],"upload_date":"20250201"});
        let initial = suggested_tags(&meta);
        assert_eq!(initial["TITLE"], "Video");
        assert_eq!(initial["ARTIST"], "Channel");
        assert_eq!(initial["DATE"], "2025");
        assert_eq!(initial["GENRE"], "Music");
        meta["artists"] = json!(["A", " B ", "", null]);
        meta["track"] = json!("Song\r\nName");
        meta["release_date"] = json!("20230201");
        meta["album"] = json!("Album");
        let tags = suggested_tags(&meta);
        assert_eq!(tags["ARTIST"], "A, B");
        assert_eq!(tags["TITLE"], "Song Name");
        assert_eq!(tags["DATE"], "2023");
        assert_eq!(tags["ALBUM"], "Album");
        let edits = Tags::from([
            ("ALBUM".into(), "".into()),
            ("COMMENT".into(), " Note ".into()),
            ("TRACKNUMBER".into(), "01".into()),
        ]);
        let edited = make_tags(&meta, "X", "歌手", &edits).unwrap();
        assert!(!edited.contains_key("ALBUM"));
        assert_eq!(edited["TRACKNUMBER"], "1");
        assert_eq!(edited["COMMENT"], "Note");
        assert_eq!(
            edited["PURL"],
            "https://www.youtube.com/watch?v=abcdefghijk"
        );
        assert_eq!(edited["YOUTUBE_ID"], "abcdefghijk");
        assert_eq!(edited["ARTIST"], "歌手");
    }

    #[test]
    fn rejects_invalid_edits_and_sanitizes_automatic_fields() {
        for (key, value) in [
            ("TRACKNUMBER", "-1"),
            ("TRACKNUMBER", "0"),
            ("DISCNUMBER", "65536"),
            ("DATE", "24"),
            ("DATE", "0000"),
            ("YOUTUBE_UPLOAD_DATE", "20250229"),
            ("YOUTUBE_UPLOAD_DATE", "00000101"),
            ("PURL", "foo"),
            ("ALBUM", "a\0b"),
        ] {
            assert!(validate_field(key, value).is_some(), "{key} {value}");
        }
        assert!(validate_field("YOUTUBE_UPLOAD_DATE", "20240229").is_none());
        let tags = suggested_tags(&json!({"id":"01234567890", "title":"Line1\nLine2\0",
            "release_year":"²²²²", "track_number":"²"}));
        assert_eq!(tags["ORIGINAL_TITLE"], "Line1 Line2");
        assert!(!tags.contains_key("DATE"));
        assert!(!tags.contains_key("TRACKNUMBER"));
    }
}
