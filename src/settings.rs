use crate::{data, media};
use anyhow::Result;
use serde::Serialize;
use serde_json::Value;
use std::path::{Path, PathBuf};

#[derive(Clone, Debug, Serialize)]
pub struct Settings {
    pub mode: String,
    pub theme: String,
    pub dark: bool,
    pub updates: bool,
    pub auto_install: bool,
    pub remember_dir: bool,
    pub last_dir: String,
    pub recent: Vec<String>,
    pub last: f64,
    pub media_mode: String,
    pub video_dir: String,
    pub video_recent: Vec<String>,
    pub video_quality: String,
    pub video_format: String,
}

impl Settings {
    pub fn from_json(raw: Value) -> Self {
        let text = |k: &str| {
            raw[k]
                .as_str()
                .filter(|s| !s.contains('\0'))
                .unwrap_or_default()
        };
        let choice = |k: &str, options: &[&str]| {
            let value = text(k);
            if options.contains(&value) {
                value.to_owned()
            } else {
                options[0].to_owned()
            }
        };
        let recent = |key: &str| {
            raw[key]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .filter(|s| !s.is_empty() && !s.contains('\0'))
                .map(str::to_owned)
                .collect()
        };
        let dark = raw["dark"].as_bool().unwrap_or(false);
        let theme = if raw.get("theme").is_none() && raw.get("dark").is_some() {
            if dark { "dark" } else { "light" }.to_owned()
        } else {
            choice("theme", &["system", "dark", "light"])
        };
        let quality = text("video_quality");
        let tier = quality.strip_prefix("tier:").is_some_and(|s| {
            (2..=5).contains(&s.len())
                && !s.starts_with('0')
                && s.bytes().all(|c| c.is_ascii_digit())
        });
        Self {
            theme,
            dark,
            mode: choice("mode", &["auto", "local", "system"]),
            updates: raw["updates"].as_bool().unwrap_or(true),
            auto_install: raw["auto_install"].as_bool().unwrap_or(false),
            remember_dir: raw["remember_dir"].as_bool().unwrap_or(true),
            last_dir: text("last_dir").into(),
            recent: recent("recent"),
            last: raw["last"].as_f64().unwrap_or_default(),
            media_mode: choice("media_mode", &["audio", "video"]),
            video_dir: text("video_dir").into(),
            video_recent: recent("video_recent"),
            video_quality: if tier || quality == "max" {
                quality
            } else {
                "up_to_1080p"
            }
            .into(),
            video_format: choice("video_format", &["mp4", "mkv"]),
        }
    }

    pub fn load() -> Self {
        let raw = std::fs::read_to_string(data().join("settings.json")).unwrap_or_default();
        Self::from_json(
            serde_json::from_str(raw.trim_start_matches('\u{feff}')).unwrap_or_default(),
        )
    }
    pub fn save(&self) -> Result<()> {
        media::write_json(&data().join("settings.json"), self)
    }
    pub fn video(&self) -> bool {
        self.media_mode == "video"
    }
    pub fn folders(&self, override_dir: Option<&Path>) -> [PathBuf; 2] {
        [&self.last_dir, &self.video_dir].map(|saved| {
            if let Some(dir) = override_dir {
                return dir.to_owned();
            }
            if self.remember_dir && !saved.is_empty() && Path::new(saved).is_dir() {
                saved.into()
            } else {
                crate::root()
            }
        })
    }
    pub fn recent_dirs(&self) -> &[String] {
        if self.video() {
            &self.video_recent
        } else {
            &self.recent
        }
    }
    pub fn remember(&mut self, path: &Path) {
        let dir = path.to_string_lossy().to_string();
        let (last, recent) = if self.video() {
            (&mut self.video_dir, &mut self.video_recent)
        } else {
            (&mut self.last_dir, &mut self.recent)
        };
        recent.retain(|d| *d != dir && Path::new(d).is_dir());
        if self.remember_dir {
            *last = dir.clone();
        }
        recent.insert(0, dir);
        recent.truncate(5);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn separate_history_and_explicit_directory() {
        let folder = tempfile::tempdir().unwrap();
        let mut s = Settings::from_json(Value::Null);
        let audio = folder.path().join("audio");
        std::fs::create_dir(&audio).unwrap();
        s.remember(&audio);
        s.media_mode = "video".into();
        for n in 0..7 {
            let path = folder.path().join(n.to_string());
            std::fs::create_dir(&path).unwrap();
            s.remember(&path);
        }
        let video = folder.path().join("6");
        assert_eq!(s.video_recent.len(), 5);
        assert_eq!(s.recent.len(), 1);
        assert_eq!(s.folders(None), [audio.clone(), video]);
        assert_eq!(s.folders(Some(&audio)), [audio.clone(), audio]);
        s.remember_dir = false;
        assert_eq!(s.folders(None), [crate::root(), crate::root()]);
    }
}
