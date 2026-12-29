//! Resolve one coherent set of tools before publishing its manifest.
mod packages;
mod releases;
mod server;
mod updater;

use crate::{
    Task, data,
    media::{digest, write_json},
    process,
};
use anyhow::{Context, Result, bail, ensure};
use packages::{Db, PAIR, PLUGIN, PLUGIN_HASH, REPOS, files, install, prune, verified};
use releases::{REPO, RateLimited, latest, version};
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use server::PORT;
use std::{
    collections::{BTreeMap, HashSet},
    env, fs,
    path::{Path, PathBuf},
};
pub use updater::{GuiStartup, apply, cleanup_stale, stage};

pub const MODES: [(&str, &str); 3] = [
    ("auto", "Автоматический"),
    ("local", "Полностью автономный"),
    ("system", "Только системные"),
];

#[derive(Default, Clone, Debug)]
pub struct Runtime {
    pub mode: String,
    pub paths: BTreeMap<String, PathBuf>,
    pub report: BTreeMap<String, String>,
    pub notes: Vec<String>,
    pub rate_limited: bool,
    pub port: u16,
}

#[derive(Default, Clone, Debug)]
pub struct AppUpdate {
    pub release: Option<Value>,
    pub checked: bool,
    pub restart: bool,
}

#[derive(Debug, PartialEq, Eq)]
enum Source {
    Active,
    Previous,
    System,
    Install,
}

fn source_order(mode: &str) -> Result<&'static [Source]> {
    use Source::*;
    Ok(match mode {
        "auto" => &[Active, Previous, System, Install],
        "local" => &[Active, Previous, Install],
        "system" => &[System],
        _ => bail!("Неизвестный режим зависимостей."),
    })
}

fn read<T: DeserializeOwned + Default>(path: &Path) -> T {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str(s.trim_start_matches('\u{feff}')).ok())
        .unwrap_or_default()
}

fn search(key: &str) -> Vec<PathBuf> {
    let mut dirs: Vec<_> = env::split_paths(&env::var_os("PATH").unwrap_or_default())
        .map(|p| PathBuf::from(p.to_string_lossy().trim().trim_matches('"').trim()))
        .filter(|p| p.is_absolute())
        .collect();
    if key == "deno"
        && let Some(home) = env::home_dir()
    {
        dirs.push(home.join(".deno/bin"));
    }
    let mut seen = HashSet::new();
    dirs.retain(|d| {
        let p = d.join(format!("{key}.exe"));
        p.is_file()
            && seen.insert(
                p.canonicalize()
                    .unwrap_or(p)
                    .to_string_lossy()
                    .to_lowercase(),
            )
    });
    dirs
}

fn probe_line(tool: &str, stdout: &str) -> Option<String> {
    let (prefix, min) = match tool {
        "deno" => ("deno ", "2.6"),
        "yt-dlp" => ("", "2026.3.17"),
        "ffmpeg" => ("ffmpeg version ", "6.0"),
        "ffprobe" => ("ffprobe version ", "6.0"),
        _ => return None,
    };
    let value = stdout
        .lines()
        .next()?
        .strip_prefix(prefix)?
        .split_whitespace()
        .next()?
        .trim_start_matches('n');
    (version(value).ok()? >= version(min).ok()?).then(|| value.to_owned())
}

fn probe(tool: &str, path: &Path, task: &Task) -> Result<Option<String>> {
    if !path.is_file() {
        return Ok(None);
    }
    let args: &[&str] = match tool {
        "yt-dlp" => &["--ignore-config", "--no-plugin-dirs", "--version"],
        "deno" => &["--version"],
        _ => &["-version"],
    };
    let output = process::run(
        process::command(path).args(args).current_dir(data()),
        20,
        task,
    )?;
    if !output.status.success() {
        return Ok(None);
    }
    Ok(probe_line(tool, &String::from_utf8_lossy(&output.stdout)))
}

fn stack_ok(debug: &str) -> bool {
    debug.lines().any(|l| {
        l.split_once("Plugin directories: ")
            .is_some_and(|(_, dirs)| dirs.contains("bgutil"))
    }) && debug.contains("JS runtimes: deno-")
        && debug.contains("yt_dlp_ejs-")
        && !debug.contains("Error while importing")
}

impl Runtime {
    pub fn flags(&self) -> Vec<String> {
        vec![
            "--ignore-config".into(),
            "--no-plugin-dirs".into(),
            "--plugin-dirs".into(),
            self.paths["plugin"].display().to_string(),
            "--no-js-runtimes".into(),
            "--js-runtimes".into(),
            format!("deno:{}", self.paths["deno"].display()),
            "--ffmpeg-location".into(),
            self.paths["ffmpeg"].parent().unwrap().display().to_string(),
            "--cache-dir".into(),
            data().join("cache/yt-dlp").display().to_string(),
            "--extractor-args".into(),
            format!(
                "youtubepot-bgutilhttp:base_url=http://127.0.0.1:{}",
                self.port
            ),
        ]
    }

    fn check_stack(&self, task: &Task) -> Result<()> {
        // With no URL, yt-dlp returns usage failure after printing its diagnostics.
        let output = process::run(
            process::command(&self.paths["yt-dlp"])
                .current_dir(data())
                .args(self.flags())
                .args(["-v", "--simulate"]),
            35,
            task,
        )?;
        ensure!(
            stack_ok(&String::from_utf8_lossy(&output.stderr)),
            "yt-dlp не видит плагин bgutil, EJS или Deno. Попробуйте автономный режим."
        );
        Ok(())
    }

    fn record(&mut self, key: &str, path: &Path, version: &str) {
        let source = if path.starts_with(data()) {
            "Локально"
        } else {
            "В системе"
        };
        self.paths.insert(key.into(), path.into());
        self.report.insert(
            key.into(),
            format!("{version}  ·  {source}  ·  {}", path.display()),
        );
    }

    fn system_dirs(&self, key: &str) -> Vec<PathBuf> {
        let mut dirs = Vec::new();
        match key {
            "plugin" => {
                dirs.push(
                    self.paths["yt-dlp"]
                        .parent()
                        .unwrap()
                        .join("yt-dlp-plugins"),
                );
                dirs.extend(search("yt-dlp").iter().map(|d| d.join("yt-dlp-plugins")));
                if let Some(home) = env::home_dir() {
                    dirs.push(home.join(".config/yt-dlp/plugins"));
                }
                if let Some(app) = env::var_os("APPDATA")
                    .map(PathBuf::from)
                    .or_else(env::home_dir)
                {
                    dirs.push(app.join("yt-dlp/plugins"));
                }
            }
            "server" => {
                if let Some(home) = env::home_dir() {
                    dirs.push(home.join("bgutil-ytdlp-pot-provider/server"));
                }
            }
            _ => return search(key),
        }
        dirs
    }

    fn accept(&mut self, key: &str, folder: &Path, task: &Task) -> Result<bool> {
        task.check()?;
        match key {
            "plugin" => {
                let path = folder.join(PLUGIN);
                if !path.is_file() || digest(&path, task)? != PLUGIN_HASH {
                    return Ok(false);
                }
                self.record(key, folder, PAIR);
            }
            "server" => {
                if !folder.join("src/main.ts").is_file()
                    || !folder.join("node_modules").is_dir()
                    || read::<Value>(&folder.join("package.json"))["version"] != PAIR
                {
                    return Ok(false);
                }
                self.paths.insert(key.into(), folder.into());
                drop(self.server(task)?);
                self.record(key, folder, PAIR);
            }
            _ => {
                let mut found = Vec::new();
                for &file in files(key) {
                    let name = file.trim_end_matches(".exe");
                    let path = folder.join(file);
                    let Some(v) = probe(name, &path, task)? else {
                        return Ok(false);
                    };
                    found.push((name, path, v));
                }
                for (name, path, v) in found {
                    self.record(name, &path, &v);
                }
            }
        }
        Ok(true)
    }

    fn select(
        &mut self,
        key: &str,
        active: &Db,
        previous: &Db,
        task: &Task,
    ) -> Result<Option<Value>> {
        let cached = |db: &Db| verified(&data(), key, db.get(key)?, task);
        let installed = if self.mode != "system" {
            cached(active)
        } else {
            None
        };
        if key == "server"
            && self.mode != "local"
            && !installed
                .as_ref()
                .is_some_and(|p| p.join("node_modules").is_dir())
            && server::available()
        {
            self.report.insert(
                key.into(),
                format!("{PAIR}  ·  Внешний сервер  ·  127.0.0.1:{PORT}"),
            );
            return Ok(None);
        }
        for source in source_order(&self.mode)? {
            task.check()?;
            match source {
                Source::Active | Source::Previous => {
                    let (folder, db) = if *source == Source::Active {
                        (installed.clone(), active)
                    } else {
                        (cached(previous), previous)
                    };
                    if let Some(folder) = folder
                        && self.accept(key, &folder, task).unwrap_or(false)
                    {
                        return Ok(db.get(key).cloned());
                    }
                }
                Source::System => {
                    for folder in self.system_dirs(key) {
                        if self.accept(key, &folder, task).unwrap_or(false) {
                            return Ok(None);
                        }
                        task.check()?;
                    }
                }
                Source::Install => {
                    let (dir, entry) = install(
                        key,
                        self.paths.get("deno").map(PathBuf::as_path),
                        None,
                        task,
                    )?;
                    if self.accept(key, dir.path(), task)? {
                        let _ = dir.keep();
                        return Ok(Some(entry));
                    }
                }
            }
        }
        task.check()?;
        bail!(
            "Не найден совместимый компонент {key}. Проверьте PATH или выберите автоматический режим."
        );
    }

    pub fn resolve(mode: &str, updates: bool, task: &Task) -> Result<Self> {
        source_order(mode)?;
        task.check()?;
        let mut rt = Self {
            mode: mode.into(),
            port: PORT,
            ..Self::default()
        };
        fs::create_dir_all(data().join("logs"))?;
        let db_path = data().join("installed.json");
        let prev_path = data().join("previous.json");
        let (active, mut previous): (Db, Db) = if mode == "system" {
            Default::default()
        } else {
            (read(&db_path), read(&prev_path))
        };
        let mut checkpoint = active.clone();
        let mut selected = active.clone();
        for key in ["deno", "yt-dlp", "ffmpeg", "plugin", "server"] {
            task.check()?;
            task.status(format!("Проверка · {key}"));
            if let Some(entry) = rt.select(key, &active, &previous, task)? {
                // Preserve completed first-time installs if later downloads fail.
                if !active.contains_key(key) {
                    checkpoint.insert(key.into(), entry.clone());
                    write_json(&db_path, &checkpoint)?;
                }
                selected.insert(key.into(), entry);
            } else {
                selected.remove(key);
            }
        }
        if let Err(e) = rt.check_stack(task) {
            task.check()?;
            if mode == "system" {
                return Err(e);
            }
            // Some otherwise compatible system builds do not ship EJS.
            let key = "yt-dlp";
            if let Some(entry) = previous.get(key)
                && Some(entry) != selected.get(key)
                && let Some(dir) = verified(&data(), key, entry, task)
                && rt.accept(key, &dir, task).unwrap_or(false)
            {
                selected.insert(key.into(), entry.clone());
                rt.check_stack(task)?;
            } else {
                let (dir, entry) = install(key, None, None, task)?;
                ensure!(
                    rt.accept(key, dir.path(), task)?,
                    "Загруженный yt-dlp не запускается."
                );
                rt.check_stack(task)?;
                let _ = dir.keep();
                selected.insert(key.into(), entry);
            }
        }
        task.check()?;
        if mode != "system" {
            if selected != active {
                if !active.is_empty() {
                    write_json(&prev_path, &active)?;
                    previous = active;
                }
                write_json(&db_path, &selected)?;
            }
            if updates {
                rt.update(&mut selected, &mut previous, task)?;
            }
            task.check()?;
            prune(&data(), &selected, &previous);
        }
        task.check()?;
        rt.save_diagnostics()?;
        Ok(rt)
    }

    fn save_diagnostics(&self) -> Result<()> {
        write_json(
            &data().join("logs/diagnostics.json"),
            &json!({"mode":self.mode,"components":self.report,"notes":self.notes}),
        )
    }

    fn update(&mut self, active: &mut Db, previous: &mut Db, task: &Task) -> Result<()> {
        let baseline = active.clone();
        for (key, repo) in REPOS {
            task.check()?;
            task.status(format!("Проверяю обновления · {key}"));
            let mut step = || -> Result<()> {
                let release = latest(repo, task)?;
                let Some(tag) = release["tag_name"].as_str() else {
                    return Ok(());
                };
                let current = self.report[key]
                    .split_whitespace()
                    .next()
                    .context("Нет версии компонента.")?;
                if version(tag)? <= version(current)? {
                    return Ok(());
                }
                if key == "server"
                    || !active.contains_key(key)
                    || !self.paths[key].starts_with(data())
                {
                    let policy = if key == "server" {
                        "обновляется с YTFetch"
                    } else {
                        "системный"
                    };
                    self.notes.push(format!("{key} {tag} доступен · {policy}"));
                    return Ok(());
                }
                let (dir, entry) = install(key, Some(&self.paths["deno"]), Some(&release), task)?;
                let mut candidate = self.clone();
                ensure!(candidate.accept(key, dir.path(), task)?, "Ошибка версии");
                candidate.check_stack(task)?;
                if key == "deno" {
                    drop(candidate.server(task)?);
                }
                task.check()?;
                if *active == baseline {
                    write_json(&data().join("previous.json"), &baseline)?;
                    previous.clone_from(&baseline);
                }
                let mut updated = active.clone();
                updated.insert(key.into(), entry);
                write_json(&data().join("installed.json"), &updated)?;
                let _ = dir.keep();
                *active = updated;
                *self = candidate;
                self.notes.push(format!("{key} обновлён до {tag}"));
                Ok(())
            };
            if let Err(e) = step() {
                task.check()?;
                if e.is::<RateLimited>() {
                    self.rate_limited = true;
                    self.notes.push(e.to_string());
                    break;
                }
                self.notes
                    .push(format!("{key} · обновление пропущено ({e})"));
            }
        }
        Ok(())
    }

    pub fn check_app(&mut self, auto_install: bool, task: &Task) -> Result<AppUpdate> {
        let mut result = AppUpdate::default();
        if self.rate_limited {
            return Ok(result);
        }
        task.status("Проверяю версию YTFetch…");
        let before = self.notes.len();
        let available = || -> Result<Option<Value>> {
            let release = latest(REPO, task)?;
            if let Some(tag) = releases::stable_tag(&release)
                && version(tag)? > version(env!("CARGO_PKG_VERSION"))?
            {
                return Ok(Some(release));
            }
            Ok(None)
        };
        match available() {
            Ok(release) => {
                result.checked = true;
                if auto_install && let Some(rel) = release.as_ref() {
                    match updater::stage_auto(rel, task) {
                        Ok(()) => result.restart = true,
                        Err(e) => self
                            .notes
                            .push(format!("Обновление YTFetch отложено ({e})")),
                    }
                }
                result.release = release;
            }
            Err(e) if e.is::<RateLimited>() => {
                self.rate_limited = true;
                self.notes.push(e.to_string());
            }
            Err(e) => self
                .notes
                .push(format!("Проверка YTFetch недоступна ({e})")),
        }
        if !result.restart {
            task.check()?;
        }
        if self.notes.len() != before {
            self.save_diagnostics()?;
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn source_order_prevents_unrequested_downloads_and_system_fallbacks() -> Result<()> {
        use Source::*;
        assert_eq!(source_order("system")?, [System]);
        assert_eq!(source_order("local")?, [Active, Previous, Install]);
        assert_eq!(source_order("auto")?, [Active, Previous, System, Install]);
        assert!(source_order("bad").is_err());
        Ok(())
    }

    #[test]
    fn probes_validate_the_tool_and_minimum_version() {
        assert_eq!(
            probe_line("ffmpeg", "ffmpeg version n7.1.1-full_build").as_deref(),
            Some("7.1.1-full_build")
        );
        assert!(probe_line("ffprobe", "ffmpeg version 9.0").is_none());
        assert!(probe_line("deno", "deno 2.5.8").is_none());
        assert!(probe_line("deno", "deno 2.6.0 (stable)").is_some());
        assert!(probe_line("yt-dlp", "2026.03.16").is_none());
        assert!(probe_line("yt-dlp", "2026.03.17").is_some());
    }

    #[test]
    fn ejs_and_bgutil_are_required_together() {
        let diagnostic =
            "Plugin directories: plugin.zip/bgutil\nJS runtimes: deno-2.6\nyt_dlp_ejs-0.8";
        assert!(stack_ok(diagnostic));
        for part in ["bgutil", "deno-2.6", "yt_dlp_ejs"] {
            assert!(!stack_ok(&diagnostic.replace(part, "")));
        }
        assert!(!stack_ok(&format!("{diagnostic}\nError while importing")));
    }

    #[test]
    fn selected_port_is_given_to_the_plugin() {
        let rt = Runtime {
            port: 4500,
            paths: BTreeMap::from([
                ("deno".into(), "d/deno.exe".into()),
                ("ffmpeg".into(), "f/ffmpeg.exe".into()),
                ("plugin".into(), "p".into()),
            ]),
            ..Runtime::default()
        };
        let flags = rt.flags();
        assert!(
            flags
                .iter()
                .any(|f| f == "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4500")
        );
        assert!(flags.windows(2).any(|p| p == ["--ffmpeg-location", "f"]));
        assert!(
            flags
                .windows(2)
                .any(|p| p == ["--js-runtimes", "deno:d/deno.exe"])
        );
    }
}
