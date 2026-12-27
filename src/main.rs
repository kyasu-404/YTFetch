#![cfg_attr(not(test), windows_subsystem = "windows")]
mod app;
mod audio;
mod media;
mod process;
mod runtime;
mod settings;
#[cfg(test)]
mod tests;
mod video;

use anyhow::{Result, ensure};
use std::path::PathBuf;
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn root() -> PathBuf {
    std::env::current_exe()
        .expect("Не удалось определить путь программы")
        .parent()
        .unwrap()
        .to_path_buf()
}
fn data() -> PathBuf {
    root().join("data")
}

#[derive(Clone, Default)]
pub struct Task {
    stop: Arc<AtomicBool>,
    updates: Arc<Mutex<Updates>>,
    console: bool,
}

#[derive(Default)]
struct Updates {
    status: Option<String>,
    progress: Option<u8>,
}
impl Task {
    pub fn status(&self, s: impl Into<String>) {
        let s = s.into();
        if self.console {
            println!("{s}");
        }
        self.updates.lock().unwrap().status = Some(s);
    }
    pub fn progress(&self, pct: u8) {
        self.updates.lock().unwrap().progress = Some(pct.min(100));
    }
    pub fn cancel(&self) {
        self.stop.store(true, Ordering::Relaxed);
    }
    pub fn cancelled(&self) -> bool {
        self.stop.load(Ordering::Relaxed)
    }
    pub fn check(&self) -> Result<()> {
        ensure!(!self.cancelled(), "Операция отменена.");
        Ok(())
    }
}

use clap::Parser;
use settings::Settings;

#[derive(Parser, Debug)]
#[command(
    name = "YTFetch",
    version,
    about = "Сохранение аудио и видео YouTube без перекодирования"
)]
struct Options {
    #[arg(short = 'd', long)]
    directory: Option<PathBuf>,
    #[arg(long,value_parser=["auto","local","system"])]
    mode: Option<String>,
    #[arg(long)]
    diagnose: bool,
    #[arg(long, hide = true)]
    smoke_test: bool,
    #[arg(long, hide = true)]
    rolled_back: bool,
    #[arg(long, hide = true)]
    apply_update: bool,
    #[arg(value_name = "URL [НАЗВАНИЕ ИСПОЛНИТЕЛЬ]")]
    track: Vec<String>,
}

fn friendly(error: &anyhow::Error) -> String {
    if let Some(io) = error.downcast_ref::<std::io::Error>() {
        match io.kind() {
            std::io::ErrorKind::PermissionDenied => {
                return "Файл занят или закрыт для записи. Закройте его и повторите.".into();
            }
            std::io::ErrorKind::StorageFull => return "Недостаточно места на диске.".into(),
            _ => {}
        }
    }
    if let Some(http) = error.downcast_ref::<reqwest::Error>() {
        return match http.status() {
            Some(status) => {
                format!("Сервер ответил HTTP {status}. Проверьте сеть и повторите позже.")
            }
            None => "Сервер недоступен. Проверьте подключение к интернету.".into(),
        };
    }
    error.to_string()
}

fn run(options: Options) -> Result<()> {
    if options.apply_update {
        return runtime::apply();
    }
    if options.smoke_test {
        return app::smoke_test();
    }
    std::fs::create_dir_all(data())?;
    runtime::cleanup_stale();
    let mut settings = Settings::load();
    if let Some(mode) = options.mode {
        settings.mode = mode;
    }
    if options.rolled_back {
        settings.auto_install = false;
        settings.save()?;
        rfd::MessageDialog::new()
            .set_title("YTFetch")
            .set_level(rfd::MessageLevel::Warning)
            .set_description("Обновление не запустилось. Возвращена предыдущая версия.")
            .show();
    }
    let directory = options.directory.map(std::path::absolute).transpose()?;
    if options.track.is_empty() && !options.diagnose {
        return app::launch(settings, directory);
    }
    ensure!(
        matches!(options.track.len(), 0 | 1 | 3) && options.track.iter().all(|v| !v.is_empty()),
        "Укажите URL либо URL, название и исполнителя."
    );
    let task = Task {
        console: true,
        ..Default::default()
    };
    let mut rt = {
        let _lock = media::lock(&data())?;
        runtime::Runtime::resolve(&settings.mode, false, &task)?
    };
    if let [url, rest @ ..] = options.track.as_slice() {
        let mut snapshot = None;
        let (title, artist) = if let [title, artist] = rest {
            (title.clone(), artist.clone())
        } else {
            let snap = media::preview(&mut rt, &media::youtube_id(url)?, &task)?;
            let mut tags = audio::suggested_tags(&snap.meta);
            snapshot = Some(snap);
            (
                tags.remove("TITLE").unwrap_or_default(),
                tags.remove("ARTIST").unwrap_or_default(),
            )
        };
        let library = audio::Library::new(directory.unwrap_or_else(root));
        let (row, _, _) = library.add(
            &mut rt,
            url,
            &title,
            &artist,
            &Default::default(),
            snapshot.as_ref(),
            &task,
        )?;
        println!("{}", row["file"].as_str().unwrap_or_default());
    }
    Ok(())
}

fn main() -> std::process::ExitCode {
    use windows_sys::Win32::System::Console::{ATTACH_PARENT_PROCESS, AttachConsole};
    // A windowed executable can still report status in a parent console.
    if std::env::args_os().len() > 1 {
        unsafe {
            AttachConsole(ATTACH_PARENT_PROCESS);
        }
    }
    let options = Options::parse();
    let silent = options.diagnose || options.smoke_test || !options.track.is_empty();
    let smoke = options.smoke_test;
    if let Err(e) = run(options) {
        let msg = friendly(&e);
        if !smoke {
            let _ = std::fs::create_dir_all(data());
            let _ = std::fs::write(data().join("last-error.txt"), &msg);
        }
        eprintln!("{msg}");
        if !silent {
            rfd::MessageDialog::new()
                .set_title("YTFetch")
                .set_description(msg)
                .set_level(rfd::MessageLevel::Error)
                .show();
        }
        return std::process::ExitCode::FAILURE;
    }
    std::process::ExitCode::SUCCESS
}
