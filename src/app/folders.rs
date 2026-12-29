//! The UI owns cached results. Replacing a receiver invalidates all older replies,
//! even after a rapid A → B → A switch or a completed import.
use super::*;
use std::thread;

enum Contents {
    Audio(audio::Summary),
    Video((HashSet<String>, usize)),
}

struct Scan {
    contents: Contents,
    missing_saved: bool,
}

#[derive(Default)]
pub(super) struct Background {
    scan: Option<Receiver<Result<Scan>>>,
    picker: Option<Receiver<Option<PathBuf>>>,
    opening: Option<Receiver<bool>>,
    writer: Option<Writer>,
    pub error: Option<String>,
}

struct Writer {
    send: Option<mpsc::Sender<Settings>>,
    errors: Receiver<String>,
    handle: Option<thread::JoinHandle<()>>,
}

impl Drop for Writer {
    fn drop(&mut self) {
        // Flush the last settings when leaving the application, never during a frame.
        self.send.take();
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

fn background<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Receiver<T> {
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let _ = send.send(work());
    });
    receive
}

impl Background {
    pub fn save(&mut self, settings: Settings) {
        let writer = self.writer.get_or_insert_with(|| {
            let (send, changes) = mpsc::channel::<Settings>();
            let (report, errors) = mpsc::channel();
            let handle = thread::spawn(move || {
                while let Ok(settings) = changes.recv() {
                    let latest = changes.try_iter().last().unwrap_or(settings);
                    if let Err(e) = latest.save() {
                        let _ = report.send(friendly(&e));
                    }
                }
            });
            Writer {
                send: Some(send),
                errors,
                handle: Some(handle),
            }
        });
        let _ = writer.send.as_ref().unwrap().send(settings);
    }

    pub fn picking(&self) -> bool {
        self.picker.is_some()
    }

    pub fn invalidate_scan(&mut self) {
        self.scan = None;
        self.error = None;
    }
}

impl App {
    pub(super) fn scan(&mut self) {
        self.files.invalidate_scan();
        self.files.picker = None;
        self.files.opening = None;
        if self.smoke {
            return;
        }
        let folder = self.folder().to_owned();
        let video = self.settings.video();
        let saved = self.saved[self.index()].clone();
        self.files.scan = Some(background(move || {
            anyhow::ensure!(folder.is_dir(), "Папка сохранения недоступна.");
            let contents = if video {
                Contents::Video(video::video_folder_summary(&folder))
            } else {
                Contents::Audio(audio::Library::new(&folder).folder_summary()?)
            };
            Ok(Scan {
                contents,
                missing_saved: saved.is_some_and(|p| !p.is_file()),
            })
        }));
    }

    pub(super) fn pick_folder(&mut self) {
        let folder = self.folder().to_owned();
        self.files.picker = Some(background(move || {
            rfd::FileDialog::new()
                .set_title("Папка сохранения")
                .set_directory(folder)
                .pick_folder()
        }));
    }

    pub(super) fn open(&mut self, file: bool) {
        let folder = self.folder().to_owned();
        let saved = self.saved[self.index()].clone();
        let video = self.settings.video();
        self.files.opening = Some(background(move || {
            let mut cmd = crate::process::command(Path::new("explorer.exe"));
            if file {
                let Some(path) = saved.filter(|p| p.is_file()) else {
                    return false;
                };
                if !video {
                    cmd.arg("/select,");
                }
                cmd.arg(path);
            } else if folder.is_dir() {
                cmd.arg(folder);
            } else {
                return false;
            }
            cmd.spawn().is_ok()
        }));
    }

    pub(super) fn export_csv(&mut self) {
        let folder = self.folder().to_owned();
        self.note(Tone::Normal, "Обновляю tracks.csv…");
        self.start(Job::Export, move |task| {
            task.check()?;
            audio::Library::new(folder).export_csv()?;
            Ok(Outcome::Exported)
        });
    }

    pub(super) fn poll_files(&mut self, ctx: &Context) {
        if let Some(w) = &self.files.writer
            && let Ok(error) = w.errors.try_recv()
        {
            self.note(Tone::Warn, format!("Настройки не сохранены. {error}"));
        }
        if let Some(rx) = &self.files.scan {
            match rx.try_recv() {
                Ok(Ok(scan)) => {
                    self.files.scan = None;
                    if scan.missing_saved {
                        let idx = self.index();
                        self.saved[idx] = None;
                        if idx == 1 {
                            self.form.actual_bytes = None;
                        } else {
                            self.form.added_file = None;
                        }
                    }
                    match scan.contents {
                        Contents::Video(summary) => self.videos = summary,
                        Contents::Audio(summary) => {
                            self.csv_pending = summary.csv_pending;
                            self.library = summary;
                        }
                    }
                }
                Ok(Err(e)) => {
                    self.files.scan = None;
                    self.files.error = Some(e.to_string());
                }
                Err(mpsc::TryRecvError::Disconnected) => {
                    self.files.scan = None;
                    self.files.error = Some("Проверка папки прервана.".into());
                }
                _ => {}
            }
        }
        if !self.busy()
            && let Some(rx) = &self.files.picker
            && let Ok(path) = rx.try_recv()
        {
            self.files.picker = None;
            if let Some(path) = path {
                self.change(path);
            }
        }
        if let Some(rx) = &self.files.opening
            && let Ok(opened) = rx.try_recv()
        {
            self.files.opening = None;
            if !opened {
                self.note(Tone::Warn, "Файл или папка недоступны.");
                self.scan();
            }
        }
        if self.files.scan.is_some() || self.files.picking() || self.files.opening.is_some() {
            ctx.request_repaint_after(Duration::from_millis(100));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stalled_scan_allows_input_resize_and_escape_and_cannot_replace_newer_results() {
        let ctx = Context::default();
        let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
        // Hold the worker at a deterministic barrier, like a blocked network drive.
        let (resume, wait) = mpsc::channel();
        let (done, finished) = mpsc::channel();
        app.files.scan = Some(background(move || {
            wait.recv_timeout(Duration::from_secs(10)).unwrap();
            done.send(()).unwrap();
            Ok(Scan {
                contents: Contents::Video((HashSet::new(), 99)),
                missing_saved: false,
            })
        }));
        let (tx, result) = mpsc::channel();
        let task = Task::default();
        app.worker = Some(Worker {
            task: task.clone(),
            job: Job::Setup,
            result,
        });
        for (width, events) in [
            (628., vec![]),
            (
                950.,
                vec![egui::Event::Paste("https://youtu.be/0123456789a".into())],
            ),
            (
                700.,
                vec![egui::Event::Key {
                    key: egui::Key::Escape,
                    physical_key: None,
                    pressed: true,
                    repeat: false,
                    modifiers: Default::default(),
                }],
            ),
        ] {
            let input = egui::RawInput {
                events,
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(width, 670.),
                )),
                ..Default::default()
            };
            let output = ctx.run(input, |ctx| app.draw(ctx));
            assert!(!output.shapes.is_empty());
        }
        assert_eq!(app.form.vid, "0123456789a");
        assert!(task.cancelled());
        drop(tx);
        app.poll(&ctx);
        app.switch(true);
        app.change(PathBuf::from(r"Z:\offline"));
        app.videos.1 = 2;
        resume.send(()).unwrap();
        finished.recv_timeout(Duration::from_secs(2)).unwrap();
        app.poll(&ctx);
        assert_eq!(app.videos.1, 2);
        assert!(app.files.scan.is_none());
    }

    #[test]
    fn disconnected_directory_reports_error_in_background() {
        let ctx = Context::default();
        let root = tempfile::tempdir().unwrap();
        let mut app = App::new(
            &ctx,
            Settings::from_json(Value::Null),
            Some(root.path().join("unmounted")),
            true,
        );
        app.smoke = false;
        app.scan();
        let deadline = Instant::now() + Duration::from_secs(3);
        while app.files.scan.is_some() && Instant::now() < deadline {
            app.poll_files(&ctx);
            thread::sleep(Duration::from_millis(5));
        }
        assert!(app.files.error.as_deref().unwrap().contains("недоступна"));
        assert!(!app.busy());
    }
}
