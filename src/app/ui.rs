use super::{widgets::*, *};
use egui::{Align, Button, ComboBox, Frame, Key, Layout, RichText, Ui, vec2};

pub(super) fn fit_rect(old: egui::Rect, work: egui::Rect, requested: egui::Vec2) -> egui::Rect {
    let size = requested.min(work.size());
    let position = (old.center() - size * 0.5).clamp(work.min, work.max - size);
    egui::Rect::from_min_size(position, size)
}

fn work_area(center: egui::Pos2, scale: f32) -> Option<egui::Rect> {
    use windows_sys::Win32::{Foundation::POINT, Graphics::Gdi::*};
    let point = POINT {
        x: (center.x * scale).round() as i32,
        y: (center.y * scale).round() as i32,
    };
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: MonitorFromPoint returns a borrowed monitor handle. The initialized
    // MONITORINFO is writable for the duration of this synchronous call.
    unsafe {
        let monitor = MonitorFromPoint(point, MONITOR_DEFAULTTONEAREST);
        if GetMonitorInfoW(monitor, &mut info) == 0 {
            return None;
        }
    }
    let area = info.rcWork;
    Some(egui::Rect::from_min_max(
        egui::pos2(area.left as f32, area.top as f32) / scale,
        egui::pos2(area.right as f32, area.bottom as f32) / scale,
    ))
}

fn fit_window(ctx: &Context, requested: Option<egui::Vec2>, previous_min: &mut Option<egui::Vec2>) {
    let (outer, inner, maximized) = ctx.input(|i| {
        let v = i.viewport();
        (v.outer_rect, v.inner_rect, v.maximized.unwrap_or(false))
    });
    if let (Some(old), Some(client)) = (outer, inner)
        && let Some(work) = work_area(old.center(), ctx.pixels_per_point())
    {
        let borders = (old.size() - client.size()).max(egui::Vec2::ZERO);
        let minimum = MIN_SIZE.min(work.size() - borders).floor();
        let changed = *previous_min != Some(minimum);
        if changed {
            ctx.send_viewport_cmd(ViewportCommand::MinInnerSize(minimum));
            *previous_min = Some(minimum);
        }
        if maximized || (!changed && requested.is_none()) {
            return;
        }
        let size = requested.unwrap_or(client.size()).max(minimum);
        let rect = fit_rect(old, work, size + borders);
        ctx.send_viewport_cmd(ViewportCommand::OuterPosition(rect.min));
        ctx.send_viewport_cmd(ViewportCommand::InnerSize(rect.size() - borders));
    } else if let Some(requested) = requested
        && !maximized
    {
        ctx.send_viewport_cmd(ViewportCommand::InnerSize(requested));
    }
}

impl App {
    pub(super) fn draw(&mut self, ctx: &Context) {
        if self.applied_theme.is_none() {
            self.dpi = ctx.native_pixels_per_point().unwrap_or(self.dpi);
        }
        self.poll(ctx);
        let theme = &self
            .dialog
            .as_ref()
            .map(|d| &d.draft)
            .unwrap_or(&self.settings)
            .theme;
        let dark = options::ui_dark(ctx, theme);
        let system = theme == "system";
        if self.applied_theme != Some((dark, system)) {
            style(ctx, dark);
            self.applied_theme = Some((dark, system));
            ctx.send_viewport_cmd(ViewportCommand::SetTheme(if system {
                egui::SystemTheme::SystemDefault
            } else if dark {
                egui::SystemTheme::Dark
            } else {
                egui::SystemTheme::Light
            }));
        }
        if ctx.input(|i| i.viewport().close_requested()) && self.busy() {
            ctx.send_viewport_cmd(ViewportCommand::CancelClose);
            self.note(
                Tone::Warn,
                if self.cancellable() {
                    "Дождитесь окончания или нажмите «Отмена»."
                } else {
                    "Дождитесь окончания текущей операции."
                },
            );
        }
        if self.dialog.is_none() {
            if ctx.input(|i| i.key_pressed(Key::Escape)) {
                self.cancel();
            }
            if ctx.input_mut(|i| i.consume_key(egui::Modifiers::CTRL, Key::Enter)) {
                self.submit();
            }
        }
        if !self.smoke {
            let size = self
                .fit
                .then(|| window_size(self.settings.video(), self.form.advanced));
            fit_window(ctx, size, &mut self.min_size);
            self.fit = false;
        }
        const CONTENT_WIDTH: f32 = 564.;
        let narrow = ctx.content_rect().width() < CONTENT_WIDTH + 32.;
        if !narrow {
            egui::TopBottomPanel::bottom("actions")
                .frame(
                    Frame::new()
                        .fill(ctx.style().visuals.panel_fill)
                        .inner_margin(egui::Margin {
                            left: 16,
                            right: 16,
                            top: 6,
                            bottom: 12,
                        }),
                )
                .show(ctx, |ui| self.footer(ui));
        }
        egui::CentralPanel::default()
            .frame(
                Frame::central_panel(&ctx.style()).inner_margin(egui::Margin {
                    left: 16,
                    right: 16,
                    top: 12,
                    bottom: 6,
                }),
            )
            .show(ctx, |ui| {
                egui::ScrollArea::new([narrow, true])
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        ui.set_min_width(CONTENT_WIDTH);
                        self.header(ui);
                        ui.add_space(2.);
                        ui.add_enabled_ui(!self.locked(), |ui| {
                            if let Some(idx) = segmented(ui, ["Аудио", "Видео"], self.index())
                            {
                                self.switch(idx == 1);
                            }
                        });
                        ui.add_space(2.);
                        card(ui, |ui| self.destination(ui));
                        ui.add_space(2.);
                        let extra = !self.settings.video() && self.form.advanced;
                        let enabled = !self.locked() || self.job() == Some(Job::Setup);
                        ui.add_enabled_ui(enabled, |ui| {
                            if extra && ui.available_width() >= 995. {
                                ui.columns(2, |cols| {
                                    card(&mut cols[0], |ui| self.source(ui));
                                    card(&mut cols[1], |ui| self.extra(ui));
                                });
                            } else {
                                card(ui, |ui| self.source(ui));
                                if extra {
                                    card(ui, |ui| self.extra(ui));
                                }
                            }
                        });
                        if narrow {
                            self.footer(ui);
                        }
                    });
            });
        if self.dialog.is_some() {
            self.options(ctx);
        }
    }

    fn header(&mut self, ui: &mut Ui) {
        ui.horizontal(|ui| {
            ui.image((self.logo.id(), vec2(34., 34.)));
            ui.heading("YTFetch");
            let (label, tone) = match self.job() {
                Some(Job::Setup) => ("Подготовка", Tone::Normal),
                Some(Job::Restart) => ("Обновление…", Tone::Normal),
                Some(Job::Preview) => ("Получаю сведения…", Tone::Normal),
                Some(Job::Audio | Job::Video) => ("В работе", Tone::Normal),
                None if self.runtime.is_some() => ("Готово", Tone::Good),
                None => ("Нужна проверка", Tone::Warn),
            };
            badge(ui, label, tone);
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if ui.button("⚙  Настройки").clicked() {
                    self.dialog = Some(options::Dialog::new(&self.settings));
                }
                let dark = ui.visuals().dark_mode;
                if ui
                    .button(RichText::new(if dark { "☀" } else { "🌙" }).size(18.))
                    .on_hover_text("Переключить тему")
                    .clicked()
                {
                    self.settings.theme = if dark { "light" } else { "dark" }.into();
                    self.settings.dark = !dark;
                    self.save();
                    ui.ctx().request_repaint();
                }
            });
        });
    }

    fn destination(&mut self, ui: &mut Ui) {
        ui.horizontal(|ui| {
            ui.strong("Папка сохранения");
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if self.settings.video() {
                    ui.weak(video::format_video_count(self.videos.1));
                } else if self.csv_pending {
                    ui.colored_label(
                        color(ui, Tone::Warn),
                        "Закройте tracks.csv для обновления таблицы.",
                    );
                }
            });
        });
        let path = self.folder().to_string_lossy().to_string();
        let mut selected = None;
        ui.add_enabled_ui(!self.busy(), |ui| {
            ui.horizontal(|ui| {
                let width = (ui.available_width() - 202.).max(200.);
                // ComboBox::width is a minimum. Bound the text before laying out the buttons.
                ui.allocate_ui(vec2(width, 31.), |ui| {
                    ComboBox::from_id_salt("folder")
                        .width(width)
                        .truncate()
                        .selected_text(&path)
                        .show_ui(ui, |ui| {
                            ui.set_max_width(width);
                            ui.selectable_label(true, &path).on_hover_text(&path);
                            for name in self
                                .settings
                                .recent_dirs()
                                .iter()
                                .filter(|n| n.as_str() != path && Path::new(n).is_dir())
                                .take(4)
                            {
                                if ui
                                    .selectable_label(false, name)
                                    .on_hover_text(name)
                                    .clicked()
                                {
                                    selected = Some(PathBuf::from(name));
                                }
                            }
                        })
                        .response
                        .on_hover_text(&path);
                });
                if ui.button("Выбрать…").clicked() {
                    selected = rfd::FileDialog::new()
                        .set_title("Папка сохранения")
                        .set_directory(self.folder())
                        .pick_folder();
                }
                if ui
                    .button("Сбросить")
                    .on_hover_text(self.default_dir.display().to_string())
                    .clicked()
                {
                    selected = Some(self.default_dir.clone());
                }
            })
        });
        if let Some(folder) = selected {
            self.change(folder);
        }
    }

    fn source(&mut self, ui: &mut Ui) {
        ui.strong("Ссылка на YouTube или YouTube Music");
        ui.horizontal(|ui| {
            let invalid = !self.form.url.trim().is_empty() && self.form.vid.is_empty();
            let (changed, enter) = entry(
                ui,
                "url",
                &mut self.form.url,
                ui.available_width() - 144.,
                invalid,
                &mut self.focus,
            );
            if changed {
                self.link_changed();
            }
            if enter {
                if self.settings.video() {
                    self.submit();
                } else {
                    self.focus = Some("TITLE");
                }
            }
            if ui.button("×").on_hover_text("Очистить ссылку").clicked() {
                self.form.url.clear();
                self.link_changed();
                self.focus = Some("url");
            }
            if ui.button("Вставить").clicked() {
                if let Some(value) = clipboard() {
                    self.form.url = value.trim().to_owned();
                    self.link_changed();
                    if !self.settings.video() {
                        self.focus = Some("TITLE");
                    }
                } else {
                    self.note(Tone::Warn, "В буфере обмена нет текста.");
                }
            }
        });
        self.preview_strip(ui);
        ui.separator();
        if self.settings.video() {
            self.video_panel(ui);
        } else {
            self.audio_panel(ui);
        }
    }

    fn preview_strip(&self, ui: &mut Ui) {
        let f = &self.form;
        let video = self.settings.video();
        let title = f
            .snapshot
            .as_ref()
            .and_then(|s| s.meta["title"].as_str())
            .unwrap_or_default();
        let description = if f.vid.is_empty() {
            if video {
                "Вставьте ссылку, чтобы увидеть обложку и доступные качества видео."
            } else {
                "Вставьте ссылку, чтобы загрузить обложку и параметры аудио."
            }
            .into()
        } else if f.snapshot.is_some() {
            [
                if video { title } else { &f.summary.format },
                &f.summary.duration,
                &f.summary.channel,
            ]
            .into_iter()
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("  ·  ")
        } else if self.pending.is_some() || self.job() == Some(Job::Preview) {
            "Загружаю сведения и обложку с YouTube…".into()
        } else if f.failed {
            "Не удалось получить сведения с YouTube.".into()
        } else {
            format!("Видео YouTube · {}", f.vid)
        };
        let (file, warn) = if video {
            if let Some(Resolution::Plan(plan)) = f.resolve(&self.settings) {
                let (name, suffix) = video::resolve_video_filename(
                    title,
                    &f.vid,
                    &format!(".{}", plan.candidate.container),
                    &plan.tier_tag,
                    &self.videos.0,
                );
                (
                    name,
                    suffix.then(|| "Файл с таким именем уже есть. Добавится суффикс.".to_owned()),
                )
            } else {
                (String::new(), None)
            }
        } else if let Some(file) = &f.added_file {
            // The just-saved file is the preview, not a new naming collision.
            (file.clone(), None)
        } else {
            let ext = if f.summary.ext.is_empty() {
                ".opus"
            } else {
                f.summary.ext
            };
            let (name, warn) = audio::preview_filename(
                f.value("TITLE"),
                f.value("ARTIST"),
                ext,
                &self.library.stems,
            );
            let dup = self
                .library
                .by_vid
                .get(&f.vid)
                .map(|name| format!("Уже есть в этой папке: {name}"));
            (name, dup.or(warn))
        };
        ui.horizontal(|ui| {
            let (rect, _) = ui.allocate_exact_size(vec2(72., 72.), egui::Sense::hover());
            if let Some(cover) = &self.cover {
                let size = cover.size_vec2();
                // Match ImageOps.fit in 1.x. Only crop the displayed thumbnail.
                let uv = egui::Rect::from_center_size(
                    egui::pos2(0.5, 0.5),
                    egui::Vec2::splat(size.min_elem()) / size,
                );
                egui::Image::new(cover)
                    .uv(uv)
                    .corner_radius(10)
                    .paint_at(ui, rect);
            } else {
                ui.painter()
                    .rect_filled(rect, 10, ui.visuals().faint_bg_color);
                ui.painter().text(
                    rect.center(),
                    egui::Align2::CENTER_CENTER,
                    if video { "▶" } else { "♫" },
                    egui::FontId::proportional(27.),
                    ui.visuals().weak_text_color(),
                );
            }
            ui.add_space(3.);
            ui.vertical(|ui| {
                ui.set_max_width(ui.available_width());
                ui.add(egui::Label::new(RichText::new(description).weak()).wrap());
                if !file.is_empty() {
                    ui.add(egui::Label::new(format!("Файл: {file}")).wrap());
                }
                if let Some(warn) = warn {
                    ui.colored_label(color(ui, Tone::Warn), warn);
                }
            });
        });
    }

    fn tag_label(&self, ui: &mut Ui, k: &str, label: &str) {
        if self.form.dirty.contains(k) && !self.form.vid.is_empty() {
            ui.colored_label(accent(ui), format!("{label} •"));
        } else {
            ui.label(label);
        }
    }
    fn tag_field(&mut self, ui: &mut Ui, k: &'static str, extra: bool) {
        let mut value = self.form.value(k).to_string();
        let invalid = extra && audio::validate_field(k, &value).is_some();
        let (changed, enter) = entry(
            ui,
            k,
            &mut value,
            ui.available_width(),
            invalid,
            &mut self.focus,
        );
        if changed {
            self.form.edit(k, &value);
        }
        if enter {
            if k == "TITLE" {
                self.focus = Some("ARTIST");
            } else {
                self.submit();
            }
        }
    }
    fn audio_panel(&mut self, ui: &mut Ui) {
        ui.horizontal(|ui| {
            self.tag_label(ui, "TITLE", "Название трека");
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if ui.small_button("↕  Поменять местами").clicked() {
                    let title = self.form.value("TITLE").to_owned();
                    let artist = self.form.value("ARTIST").to_owned();
                    if !title.is_empty() || !artist.is_empty() {
                        self.form.edit("TITLE", &artist);
                        self.form.edit("ARTIST", &title);
                    }
                }
            });
        });
        self.tag_field(ui, "TITLE", false);
        self.tag_label(ui, "ARTIST", "Исполнитель");
        self.tag_field(ui, "ARTIST", false);
        ui.horizontal_wrapped(|ui| {
            if checkbox(ui, &mut self.form.advanced, "Дополнительные теги").changed()
            {
                self.fit = true;
            }
            if ui
                .add_enabled(!self.form.dirty.is_empty(), Button::new("Сбросить правки"))
                .clicked()
            {
                self.form.reset_edits();
                self.note(Tone::Normal, "Ручные правки сброшены.");
            }
            if ui
                .add_enabled(
                    !self.busy() && self.runtime.is_some(),
                    Button::new("Обновить теги"),
                )
                .clicked()
            {
                self.refresh();
            }
        });
    }
    fn extra(&mut self, ui: &mut Ui) {
        ui.strong("Дополнительные теги");
        for pair in audio::EXTRA_FIELDS.chunks(2) {
            ui.columns(2, |cols| {
                for (col, &(k, label)) in cols.iter_mut().zip(pair) {
                    self.tag_label(col, k, label);
                    self.tag_field(col, k, true);
                }
            });
        }
        if let Err(e) = self.form.edits() {
            ui.colored_label(color(ui, Tone::Error), e.to_string());
        }
        ui.weak(format!(
            "ID YouTube · {}",
            if self.form.vid.is_empty() {
                "—"
            } else {
                &self.form.vid
            }
        ));
    }
    fn video_panel(&mut self, ui: &mut Ui) {
        let (q, f) = self.form.prefs(&self.settings);
        let quality = video::quality_options(self.form.catalog.as_ref(), f);
        let mut chosen = None;
        let mut format = None;
        ui.columns(2, |cols| {
            let left = &mut cols[0];
            left.label("Качество");
            let text = &quality
                .iter()
                .find(|(code, _)| code == q)
                .unwrap_or(&quality[0])
                .1;
            ComboBox::from_id_salt("quality")
                .width(left.available_width())
                .truncate()
                .selected_text(text)
                .show_ui(left, |ui| {
                    for (code, label) in &quality {
                        if ui.selectable_label(code == q, label).clicked() {
                            chosen = Some(code.clone());
                        }
                    }
                });
            let right = &mut cols[1];
            right.label("Формат");
            let text = video::FORMAT_LABELS
                .iter()
                .find(|(id, _)| *id == f)
                .unwrap()
                .1;
            ComboBox::from_id_salt("format")
                .width(right.available_width())
                .truncate()
                .selected_text(text)
                .show_ui(right, |ui| {
                    for (code, label) in video::FORMAT_LABELS {
                        if ui.selectable_label(code == f, label).clicked() {
                            format = Some(code.to_owned());
                        }
                    }
                });
        });
        if let Some(q) = chosen {
            self.settings.video_quality = q;
            self.form.quality = None;
            self.save();
        }
        if let Some(f) = format {
            self.settings.video_format = f;
            self.form.format = None;
            self.save();
        }
        let warning = color(ui, Tone::Warn);
        match self.form.resolve(&self.settings) {
            Some(Resolution::Conflict(conflict)) => {
                ui.colored_label(warning, conflict.message);
                ui.horizontal_wrapped(|ui| {
                    for c in conflict.choices {
                        if ui.button(&c.label).clicked() {
                            self.form.choose(&c);
                        }
                    }
                });
            }
            Some(Resolution::Plan(plan)) => {
                if let Some(notice) = plan.notice {
                    ui.colored_label(warning, notice);
                }
                ui.strong(plan.summary_line);
            }
            None if self.form.snapshot.is_some() => {
                ui.colored_label(
                    color(ui, Tone::Error),
                    "Для этого ролика не найдено доступных видеопотоков.",
                );
            }
            None => {
                ui.weak("Вставьте ссылку, чтобы увидеть доступные качества и размер.");
            }
        }
        if ui
            .add_enabled(
                !self.busy() && !self.form.vid.is_empty() && self.runtime.is_some(),
                Button::new("Обновить сведения"),
            )
            .clicked()
        {
            self.refresh();
        }
    }
}

impl App {
    pub(super) fn button(&self) -> (&'static str, bool) {
        if self.runtime.is_none() && !self.busy() {
            return ("Повторить проверку", true);
        }
        if !self.settings.video() {
            return ("Добавить трек", !self.busy());
        }
        if self.job() == Some(Job::Preview) {
            return ("Получение сведений…", false);
        }
        if self.busy() {
            return ("Скачать видео", false);
        }
        if self.form.vid.is_empty() {
            return ("Получить сведения", false);
        }
        if self.form.snapshot.is_none() {
            return (
                if self.form.failed {
                    "Повторить запрос"
                } else {
                    "Получить сведения"
                },
                true,
            );
        }
        if self
            .form
            .catalog
            .as_ref()
            .is_none_or(|c| c.tiers.is_empty())
        {
            return ("Повторить запрос", true);
        }
        (
            "Скачать видео",
            matches!(self.form.resolve(&self.settings), Some(Resolution::Plan(_))),
        )
    }
    fn open(&mut self, file: bool) {
        let saved = self.saved[self.index()]
            .as_deref()
            .filter(|p| file && p.is_file());
        if let Some(path) = saved {
            if self.settings.video() {
                if open_default(path) {
                    return;
                }
            } else if std::process::Command::new("explorer.exe")
                .arg("/select,")
                .arg(path)
                .spawn()
                .is_ok()
            {
                return;
            }
        }
        if !open_default(self.folder()) {
            self.note(Tone::Error, "Папка недоступна.");
        }
    }
    fn footer(&mut self, ui: &mut Ui) {
        let determinate = matches!(self.job(), Some(Job::Audio | Job::Video));
        let progress = if determinate {
            self.percent as f32 / 100.
        } else if self.busy() {
            0.42
        } else {
            0.
        };
        ui.horizontal(|ui| {
            let width = ui.available_width() - if determinate { 55. } else { 0. };
            ui.add(
                egui::ProgressBar::new(progress)
                    .animate(self.busy() && !determinate)
                    .desired_width(width)
                    .desired_height(5.)
                    .fill(if progress > 0. {
                        accent(ui)
                    } else {
                        egui::Color32::TRANSPARENT
                    }),
            );
            if determinate {
                ui.label(format!("{}%", self.percent));
            }
        });
        egui::ScrollArea::vertical()
            .id_salt("message")
            .max_height(52.)
            .show(ui, |ui| {
                ui.add(
                    egui::Label::new(RichText::new(&self.message).color(color(ui, self.tone)))
                        .wrap(),
                );
            });
        ui.add_space(3.);
        ui.horizontal(|ui| {
            if ui.button("Открыть папку").clicked() {
                self.open(false);
            }
            let has_file = self.saved[self.index()]
                .as_ref()
                .is_some_and(|p| p.is_file());
            let text = if self.settings.video() {
                "Открыть файл"
            } else {
                "Показать файл"
            };
            if ui.add_enabled(has_file, Button::new(text)).clicked() {
                self.open(true);
            }
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                let (label, enabled) = self.button();
                if primary(ui, enabled, label)
                    .on_hover_text("Ctrl+Enter")
                    .clicked()
                {
                    self.submit();
                }
                if ui
                    .add_enabled(self.cancellable(), Button::new("Отмена"))
                    .on_hover_text("Esc")
                    .clicked()
                {
                    self.cancel();
                }
            });
        });
    }
}

fn open_default(path: &Path) -> bool {
    use std::{
        os::windows::ffi::OsStrExt,
        ptr::{null, null_mut},
    };
    use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};
    let wide: Vec<_> = path.as_os_str().encode_wide().chain([0]).collect();
    // SAFETY: the UTF-16 path is NUL-terminated and remains alive throughout
    // the call. Windows chooses the user's default handler for the file.
    unsafe {
        ShellExecuteW(
            null_mut(),
            null(),
            wide.as_ptr(),
            null(),
            null(),
            SW_SHOWNORMAL,
        ) as isize
            > 32
    }
}
