use crate::{
    audio::{self, Tags},
    media::{self, Snapshot},
    settings::Settings,
    video::{self, Resolution},
};
use anyhow::{Result, bail};
use serde_json::Value;
use std::collections::HashSet;
#[cfg(test)]
mod tests;

#[derive(Default)]
struct Form {
    url: String,
    vid: String,
    snapshot: Option<Snapshot>,
    summary: media::Summary,
    catalog: Option<video::VideoCatalog>,
    tags: Tags,
    dirty: HashSet<String>,
    advanced: bool,
    added_file: Option<String>,
    actual_bytes: Option<u64>,
    quality: Option<String>,
    format: Option<String>,
    failed: bool,
}
impl Form {
    fn link_changed(&mut self) -> bool {
        let id = media::youtube_id(&self.url).unwrap_or_default();
        if self.vid == id {
            return false;
        }
        if !self.vid.is_empty() {
            self.tags.clear();
            self.dirty.clear();
        }
        self.vid = id;
        self.clear_metadata();
        true
    }
    fn clear_metadata(&mut self) {
        self.actual_bytes = None;
        self.added_file = None;
        self.snapshot = None;
        self.summary = Default::default();
        self.catalog = None;
        self.quality = None;
        self.format = None;
        self.failed = false;
    }
    fn fill(&mut self, snap: Snapshot) {
        if snap.meta["id"] != self.vid {
            return;
        }
        self.clear_metadata();
        self.refresh_streams(snap);
        self.update_tags();
    }
    fn update_tags(&mut self) {
        if let Some(snap) = &self.snapshot {
            let mut tags = audio::suggested_tags(&snap.meta);
            for k in &self.dirty {
                tags.insert(k.clone(), self.value(k).into());
            }
            self.tags = tags;
        }
    }
    // The worker has confirmed the same stream IDs. Keep this clip's temporary choice.
    fn refresh_streams(&mut self, snap: Snapshot) {
        if snap.meta["id"] == self.vid {
            self.summary = media::summary(&snap.meta);
            self.catalog = Some(video::analyze_formats(&snap.meta));
            self.snapshot = Some(snap);
        }
    }
    fn value(&self, k: &str) -> &str {
        self.tags.get(k).map(String::as_str).unwrap_or_default()
    }
    fn edit(&mut self, k: &str, value: &str) {
        if matches!(k, "TITLE" | "ARTIST") {
            self.added_file = None;
        }
        self.tags.insert(k.into(), value.into());
        self.dirty.insert(k.into());
    }
    fn reset_edits(&mut self) {
        self.added_file = None;
        self.dirty.clear();
        self.update_tags();
    }
    fn edits(&self) -> Result<Tags> {
        let mut edits = Tags::new();
        if self.advanced {
            for (key, _) in audio::EXTRA_FIELDS {
                let value = self.value(key);
                if let Some(msg) = audio::validate_field(key, value) {
                    bail!("{msg}");
                }
                if self.dirty.contains(key) {
                    edits.insert(key.into(), value.into());
                }
            }
        }
        Ok(edits)
    }
    fn choose(&mut self, choice: &video::ConflictChoice) {
        self.actual_bytes = None;
        self.quality = Some(choice.quality_pref.clone());
        self.format = Some(choice.format_pref.clone());
    }
    fn prefs<'a>(&'a self, s: &'a Settings) -> (&'a str, &'a str) {
        (
            self.quality.as_deref().unwrap_or(&s.video_quality),
            self.format.as_deref().unwrap_or(&s.video_format),
        )
    }
    fn resolve(&self, s: &Settings) -> Option<Resolution> {
        let (q, f) = self.prefs(s);
        let mut resolution = video::resolve_selection(self.catalog.as_ref()?, q, f)?;
        if let Resolution::Plan(plan) = &mut resolution
            && self.actual_bytes.is_some()
        {
            plan.summary_line = plan.candidate.summary(self.actual_bytes);
        }
        Some(resolution)
    }
}

mod folders;
mod fonts;
mod options;
mod ui;
mod widgets;
use crate::{
    Task, VERSION, data, friendly, root,
    runtime::{self, Runtime},
};
use eframe::egui::{self, Context, TextureHandle, ViewportCommand};
use std::{
    path::{Path, PathBuf},
    sync::mpsc::{self, Receiver},
    time::{Duration, Instant},
};
use video::VideoResult;

enum Outcome {
    Ready(Box<Runtime>, Option<Option<Value>>),
    Restart,
    Preview(Snapshot, Option<image::RgbaImage>),
    Added(audio::Imported),
    Exported,
    Video(VideoResult),
}
#[derive(Clone, Copy, PartialEq, Eq)]
enum Job {
    Setup,
    Preview,
    Audio,
    Export,
    Video,
    Restart,
}
struct Worker {
    task: Task,
    job: Job,
    result: Receiver<Result<Outcome>>,
}
#[derive(Clone, Copy, PartialEq)]
enum Tone {
    Normal,
    Good,
    Warn,
    Error,
}
#[derive(Clone, Copy, PartialEq)]
enum Setup {
    Start,
    Repair,
    Update,
}

struct App {
    settings: Settings,
    dialog: Option<options::Dialog>,
    form: Form,
    runtime: Option<Runtime>,
    release: Option<Value>,
    folders: [PathBuf; 2],
    default_dir: PathBuf,
    saved: [Option<PathBuf>; 2],
    library: audio::Summary,
    csv_pending: bool,
    videos: (HashSet<String>, usize),
    files: folders::Background,
    pending: Option<Instant>,
    worker: Option<Worker>,
    message: String,
    tone: Tone,
    percent: u8,
    diagnostics: String,
    fonts: fonts::Fallback,
    logo: TextureHandle,
    cover: Option<TextureHandle>,
    dpi: f32,
    focus: Option<&'static str>,
    smoke: bool,
    applied_theme: Option<(bool, bool)>,
    fit: bool,
    min_size: Option<egui::Vec2>,
    startup: Option<runtime::GuiStartup>,
}

fn texture(ctx: &Context, name: &str, img: image::RgbaImage) -> TextureHandle {
    let size = [img.width() as usize, img.height() as usize];
    ctx.load_texture(
        name,
        egui::ColorImage::from_rgba_unmultiplied(size, &img),
        Default::default(),
    )
}
fn now() -> f64 {
    chrono::Utc::now().timestamp_millis() as f64 / 1000.0
}

impl App {
    fn new(ctx: &Context, settings: Settings, dir: Option<PathBuf>, smoke: bool) -> Self {
        let fonts = fonts::Fallback::new(ctx);
        let logo = image::load_from_memory(include_bytes!("logo.png"))
            .expect("logo.png")
            .into_rgba8();
        let mut app = Self {
            folders: settings.folders(dir.as_deref()),
            default_dir: dir.unwrap_or_else(root),
            form: Form::default(),
            settings,
            dialog: None,
            runtime: None,
            release: None,
            saved: [None, None],
            library: Default::default(),
            csv_pending: false,
            videos: Default::default(),
            files: Default::default(),
            pending: None,
            worker: None,
            message: "Подготовка приложения…".into(),
            tone: Tone::Normal,
            percent: 0,
            diagnostics: "Проверка ещё не завершена.".into(),
            fonts,
            logo: texture(ctx, "logo", logo),
            cover: None,
            dpi: ctx.native_pixels_per_point().unwrap_or(1.0),
            focus: Some("url"),
            smoke,
            applied_theme: None,
            fit: true,
            min_size: None,
            startup: None,
        };
        if !smoke {
            app.scan();
            app.prepare(Setup::Start);
        }
        app
    }
    fn save(&mut self) {
        if !self.smoke {
            self.files.save(self.settings.clone());
        }
    }
    fn note(&mut self, tone: Tone, msg: impl Into<String>) {
        self.tone = tone;
        self.message = msg.into();
    }
    fn index(&self) -> usize {
        self.settings.video() as usize
    }
    fn folder(&self) -> &Path {
        &self.folders[self.index()]
    }
    fn change(&mut self, path: PathBuf) {
        self.settings.remember(&path);
        let idx = self.index();
        if self.folders[idx] != path {
            self.saved[idx] = None;
            if self.settings.video() {
                self.videos = Default::default();
                self.form.actual_bytes = None;
            } else {
                self.library = Default::default();
                self.csv_pending = false;
                self.form.added_file = None;
            }
        }
        self.folders[idx] = path;
        self.save();
        self.scan();
    }
    fn switch(&mut self, video: bool) {
        if self.settings.video() == video || self.locked() {
            return;
        }
        self.settings.media_mode = if video { "video" } else { "audio" }.into();
        self.save();
        self.scan();
    }
    fn busy(&self) -> bool {
        self.worker.is_some()
    }
    fn job(&self) -> Option<Job> {
        self.worker.as_ref().map(|w| w.job)
    }
    fn locked(&self) -> bool {
        self.busy() && self.job() != Some(Job::Preview)
    }
    fn cancellable(&self) -> bool {
        self.worker.as_ref().is_some_and(|w| w.task.cancellable())
    }
    fn cancel(&mut self) {
        if self.cancellable() {
            self.worker.as_ref().unwrap().task.cancel();
            self.note(Tone::Warn, "Отмена операции…");
        }
    }
    fn start(&mut self, job: Job, work: impl FnOnce(&Task) -> Result<Outcome> + Send + 'static) {
        if self.busy() || self.smoke {
            return;
        }
        let task = Task::default();
        let (sender, result) = mpsc::channel();
        self.worker = Some(Worker {
            task: task.clone(),
            job,
            result,
        });
        self.tone = Tone::Normal;
        self.percent = 0;
        std::thread::spawn(move || {
            let _ = sender.send(work(&task));
        });
    }
    fn prepare(&mut self, action: Setup) {
        let s = self.settings.clone();
        let check = action == Setup::Update
            || (action != Setup::Repair && s.updates && now() - s.last > 86400.0);
        self.runtime = None;
        self.diagnostics = "Идёт проверка компонентов…".into();
        self.message.clone_from(&self.diagnostics);
        self.start(Job::Setup, move |task| {
            task.check()?;
            let _guard = media::lock(&data())?;
            let mut rt = Runtime::resolve(&s.mode, check, task)?;
            let mut checked = None;
            if check && !rt.rate_limited {
                let app = rt.check_app(s.auto_install, task)?;
                if app.restart {
                    return Ok(Outcome::Restart);
                }
                if app.checked {
                    checked = Some(app.release);
                }
            }
            task.check()?;
            Ok(Outcome::Ready(Box::new(rt), checked))
        });
    }
    fn install(&mut self) {
        if let Some(release) = self.release.clone() {
            self.start(Job::Restart, move |task| {
                let _guard = media::lock(&data())?;
                runtime::stage(&release, task)?;
                Ok(Outcome::Restart)
            });
        }
    }
    fn link_changed(&mut self) {
        if self.form.link_changed() {
            if self.job() == Some(Job::Preview) {
                self.cancel();
            }
            self.cover = None;
            self.pending =
                (!self.form.vid.is_empty()).then(|| Instant::now() + Duration::from_millis(450));
        }
    }
    fn refresh(&mut self) {
        if self.busy() {
            return;
        }
        if self.form.vid.is_empty() {
            self.note(Tone::Warn, "Вставьте ссылку на одно видео YouTube.");
            return;
        }
        let Some(mut rt) = self.runtime.clone() else {
            return;
        };
        self.pending = None;
        self.form.clear_metadata();
        let vid = self.form.vid.clone();
        self.message = if self.settings.video() {
            "Получаю сведения о видео и доступные качества…"
        } else {
            "Получаю название, исполнителя, обложку и теги…"
        }
        .into();
        self.start(Job::Preview, move |task| {
            let snap = media::preview(&mut rt, &vid, task)?;
            let cover = media::thumbnail(&snap.meta, task);
            task.check()?;
            Ok(Outcome::Preview(snap, cover))
        });
    }
    fn submit(&mut self) {
        if self.busy() || self.dialog.is_some() {
            return;
        }
        let Some(mut rt) = self.runtime.clone() else {
            self.prepare(Setup::Start);
            return;
        };
        let form = &self.form;
        let folder = self.folder().to_owned();
        if self.settings.video() {
            if form.snapshot.is_none() || form.catalog.as_ref().is_none_or(|c| c.tiers.is_empty()) {
                self.refresh();
                return;
            }
            let Some(Resolution::Plan(plan)) = form.resolve(&self.settings) else {
                self.note(
                    Tone::Warn,
                    "Выберите подходящий формат или качество перед скачиванием.",
                );
                return;
            };
            let (q, f) = form.prefs(&self.settings);
            let (q, f) = (q.to_owned(), f.to_owned());
            let vid = form.vid.clone();
            let snap = form.snapshot.clone();
            self.form.actual_bytes = None;
            self.note(Tone::Normal, "Подготовка загрузки…");
            self.start(Job::Video, move |task| {
                video::download_video(&mut rt, &vid, &plan, &folder, snap.as_ref(), (&q, &f), task)
                    .map(Outcome::Video)
            });
        } else {
            let url = form.url.clone();
            let title = form.value("TITLE").to_owned();
            let artist = form.value("ARTIST").to_owned();
            if [&url, &title, &artist].iter().any(|s| s.trim().is_empty()) {
                self.note(Tone::Warn, "Нужны ссылка, название и исполнитель.");
                return;
            }
            let edits = match form.edits() {
                Ok(edits) => edits,
                Err(e) => {
                    self.note(Tone::Error, e.to_string());
                    return;
                }
            };
            let snap = form.snapshot.clone();
            self.pending = None;
            self.note(Tone::Normal, "Подготовка загрузки…");
            self.start(Job::Audio, move |task| {
                audio::Library::new(&folder)
                    .add(&mut rt, &url, &title, &artist, &edits, snap.as_ref(), task)
                    .map(Outcome::Added)
            });
        }
    }

    fn poll(&mut self, ctx: &Context) {
        self.poll_files(ctx);
        if let Some(worker) = &self.worker {
            let updates = std::mem::take(&mut *worker.task.updates.lock().unwrap());
            if let Some(snapshot) = updates.refreshed {
                self.form.refresh_streams(snapshot);
            }
            if let Some(text) = updates.status
                && !worker.task.cancelled()
            {
                self.message = text;
            }
            if let Some(pct) = updates.progress {
                self.percent = pct;
            }
            let result = match worker.result.try_recv() {
                Ok(result) => Some(result),
                Err(mpsc::TryRecvError::Disconnected) => {
                    Some(Err(anyhow::anyhow!("Фоновая операция прервана.")))
                }
                Err(mpsc::TryRecvError::Empty) => None,
            };
            if let Some(result) = result {
                let w = self.worker.take().unwrap();
                if let Some(snapshot) = w.task.updates.lock().unwrap().refreshed.take() {
                    self.form.refresh_streams(snapshot);
                }
                // Replacing a URL during a request invalidates even a queued result.
                if w.job == Job::Preview && w.task.cancelled() {
                    self.note(Tone::Warn, "Получение сведений отменено.");
                } else if w.job == Job::Setup && w.task.cancelled() {
                    self.diagnostics = "Подготовка отменена. Проверку можно повторить.".into();
                    self.note(Tone::Warn, self.diagnostics.clone());
                } else {
                    match result {
                        Ok(outcome) => self.finish(ctx, outcome),
                        Err(_) if w.task.cancelled() => self.note(Tone::Warn, "Операция отменена."),
                        Err(e) => {
                            let mut msg = friendly(&e);
                            if w.job == Job::Setup {
                                self.diagnostics = format!("Проверка не завершена.\n{msg}");
                            }
                            if w.job == Job::Preview {
                                self.form.failed = true;
                                self.cover = None;
                                if !self.settings.video() {
                                    msg = format!(
                                        "Автозаполнение недоступно. {msg} Можно заполнить поля вручную."
                                    );
                                }
                            }
                            self.note(Tone::Error, msg);
                        }
                    }
                }
            }
        }
        if self.runtime.is_some()
            && !self.busy()
            && let Some(due) = self.pending
        {
            if due <= Instant::now() {
                self.refresh();
            } else {
                ctx.request_repaint_after(due.saturating_duration_since(Instant::now()));
            }
        }
        if self.busy() {
            ctx.request_repaint_after(Duration::from_millis(50));
        }
    }

    fn finish(&mut self, ctx: &Context, out: Outcome) {
        match out {
            Outcome::Restart => ctx.send_viewport_cmd(ViewportCommand::Close),
            Outcome::Ready(rt, checked) => {
                if let Some(release) = checked {
                    self.release = release;
                    self.settings.last = now();
                    self.save();
                }
                if let Some(rel) = &self.release {
                    self.note(
                        Tone::Warn,
                        format!(
                            "Доступен YTFetch {} · откройте настройки для установки.",
                            rel["tag_name"].as_str().unwrap_or_default()
                        ),
                    );
                } else if rt.notes.is_empty() {
                    self.note(
                        Tone::Good,
                        "Все компоненты готовы. Звук сохраняется без перекодирования.",
                    );
                } else {
                    self.note(
                        Tone::Normal,
                        "Компоненты готовы. Подробности обновлений — в настройках.",
                    );
                }
                self.runtime = Some(*rt);
            }
            Outcome::Preview(snap, cover) => {
                if snap.meta["id"] != self.form.vid {
                    return;
                }
                let fallback = !["artist", "artists", "creator"]
                    .iter()
                    .any(|k| !snap.meta[k].is_null())
                    && !self.form.dirty.contains("ARTIST");
                self.form.fill(snap);
                self.cover = cover.map(|img| texture(ctx, "cover", img));
                if self.settings.video() {
                    if matches!(
                        self.form.resolve(&self.settings),
                        Some(Resolution::Conflict(_))
                    ) {
                        self.note(
                            Tone::Warn,
                            "Выберите подходящий формат или качество перед скачиванием.",
                        );
                    } else {
                        self.note(
                            Tone::Normal,
                            "Сведения получены. Проверьте параметры и нажмите «Скачать видео».",
                        );
                    }
                } else if fallback {
                    self.note(
                        Tone::Normal,
                        if self.form.value("ARTIST").is_empty() {
                            "YouTube не указал исполнителя. Введите его вручную."
                        } else {
                            "YouTube не указал исполнителя. Подставлено название канала."
                        },
                    );
                } else {
                    self.note(
                        Tone::Normal,
                        "Данные получены с YouTube. Перед добавлением их можно изменить.",
                    );
                }
            }
            Outcome::Added(imported) => {
                self.files.invalidate_scan();
                self.saved[0] = Some(self.folders[0].join(&imported.file));
                self.library = imported.summary;
                self.csv_pending = !imported.csv_ok;
                let mut quality = imported.codec;
                let kbps = (imported.bitrate as f64 / 1000.).round() as u64;
                if kbps > 0 {
                    quality.push_str(&format!(" · {kbps} kbps"));
                }
                let message = format!("Добавлено · {}  ({quality})", imported.file);
                if imported.csv_ok {
                    self.note(Tone::Good, message);
                } else {
                    self.note(
                        Tone::Warn,
                        format!(
                            "{message}. Не удалось обновить tracks.csv. Повторите экспорт CSV."
                        ),
                    );
                }
                self.form.added_file = Some(imported.file);
            }
            Outcome::Exported => {
                self.files.invalidate_scan();
                self.csv_pending = false;
                self.library.csv_pending = false;
                self.note(Tone::Good, "Таблица tracks.csv обновлена.");
            }
            Outcome::Video(VideoResult::Saved {
                path,
                message,
                size,
            }) => {
                self.form.actual_bytes = Some(size);
                self.saved[1] = Some(path);
                self.scan();
                self.note(Tone::Good, message);
            }
            Outcome::Video(VideoResult::Refresh { snapshot, message }) => {
                self.form.fill(snapshot);
                self.note(Tone::Warn, message);
            }
        }
    }
}

const MIN_SIZE: egui::Vec2 = egui::vec2(628., 650.);

fn window_size(video: bool, advanced: bool) -> egui::Vec2 {
    if !video && advanced {
        egui::vec2(1110., 708.)
    } else {
        MIN_SIZE
    }
}

pub fn launch(
    settings: Settings,
    dir: Option<PathBuf>,
    startup: Option<runtime::GuiStartup>,
) -> Result<()> {
    let size = window_size(settings.video(), false);
    let icon = eframe::icon_data::from_png_bytes(include_bytes!("logo.png"))?;
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_icon(icon)
            .with_inner_size(size)
            .with_min_inner_size(MIN_SIZE)
            .with_clamp_size_to_monitor_size(true),
        centered: true,
        ..Default::default()
    };
    eframe::run_native(
        "YTFetch",
        options,
        Box::new(move |cc| {
            // Delay setup and settings writes until the native renderer answers.
            let mut app = App::new(&cc.egui_ctx, settings, dir, startup.is_some());
            app.startup = startup;
            Ok(Box::new(app))
        }),
    )
    .map_err(|e| anyhow::anyhow!("Ошибка запуска окна YTFetch. {e}"))
}

pub fn smoke_test() -> Result<()> {
    // Run the same view code and font tessellation even on headless CI.
    // Avoid tools, network, writes and settings from the user's directory.
    for scale in [1., 1.25, 1.5, 2.] {
        let ctx = Context::default();
        let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
        for theme in ["dark", "light"] {
            app.settings.theme = theme.into();
            for screen in 0..5 {
                app.form.advanced = screen == 1;
                app.switch(screen == 2);
                app.dialog = (screen >= 3).then(|| {
                    let mut d = options::Dialog::new(&app.settings);
                    d.tab = screen - 3;
                    d
                });
                let mut input = egui::RawInput::default();
                input
                    .viewports
                    .get_mut(&egui::ViewportId::ROOT)
                    .unwrap()
                    .native_pixels_per_point = Some(scale);
                input.screen_rect = Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    window_size(screen == 2, screen == 1).min(egui::vec2(1366., 720.) / scale),
                ));
                let result = ctx.run(input, |ctx| app.draw(ctx));
                anyhow::ensure!(
                    !ctx.tessellate(result.shapes, result.pixels_per_point)
                        .is_empty(),
                    "Пустое окно YTFetch"
                );
            }
        }
    }
    Ok(())
}

impl eframe::App for App {
    fn update(&mut self, ctx: &Context, _: &mut eframe::Frame) {
        self.draw(ctx);
        if let Some(startup) = self.startup.take() {
            // Glow queues the framebuffer readback after painting. The event
            // reaches us on a subsequent frame, after swap_buffers returned.
            let painted = ctx.input(|i| {
                i.events.iter().find_map(|event| match event {
                    egui::Event::Screenshot {
                        viewport_id: egui::ViewportId::ROOT,
                        image,
                        ..
                    } => Some(image.pixels.windows(2).any(|p| p[0] != p[1])),
                    _ => None,
                })
            });
            match painted {
                None => {
                    self.startup = Some(startup);
                    ctx.send_viewport_cmd(egui::ViewportCommand::Screenshot(Default::default()));
                    ctx.request_repaint();
                }
                Some(true) if startup.ready() => {
                    self.smoke = false;
                    self.scan();
                    self.prepare(Setup::Start);
                }
                _ => ctx.send_viewport_cmd(egui::ViewportCommand::Close),
            }
        }
    }
}
