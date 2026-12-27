use super::{widgets::*, *};
use egui::{RichText, Ui};

pub(super) struct Dialog {
    pub draft: Settings,
    pub tab: usize,
    copied: bool,
}
impl Dialog {
    pub fn new(s: &Settings) -> Self {
        Self {
            draft: s.clone(),
            tab: 0,
            copied: false,
        }
    }
}
#[derive(Clone, Copy)]
enum Action {
    Cancel,
    Save,
    Repair,
    Update,
    Install,
}

impl App {
    fn report(&self) -> String {
        let mut lines = vec![format!(
            "YTFetch {VERSION}\nРежим: {}\nТема: {}\nМасштаб интерфейса при запуске: {:.0}% ({:.0} DPI, egui)\n",
            self.settings.mode,
            self.settings.theme,
            self.dpi * 100.,
            self.dpi * 96.
        )];
        if let Some(rt) = &self.runtime {
            for (name, row) in &rt.report {
                lines.push(format!("{name:<10} {row}"));
            }
            lines.extend(rt.notes.iter().cloned());
        } else {
            lines.push(self.diagnostics.clone());
        }
        lines.join("\n")
    }

    pub(super) fn options(&mut self, ctx: &Context) {
        let Some(mut dialog) = self.dialog.take() else {
            return;
        };
        let mut action = None;
        let size = ctx.content_rect().size();
        let id = egui::Id::new(("settings", dialog.tab));
        let response = egui::Modal::new(id)
            .area(egui::Modal::default_area(id).default_size(size))
            .frame(egui::Frame::window(&ctx.style()).inner_margin(16))
            .show(ctx, |ui| {
                let width = (size.x - 64.).clamp(250., 670.);
                const MIN_CONTENT_WIDTH: f32 = 510.;
                ui.set_width(width);
                ui.set_max_height((size.y - 64.).max(100.));
                egui::ScrollArea::new([width < MIN_CONTENT_WIDTH, true])
                    .auto_shrink([false, true])
                    .max_height((size.y - 64.).max(100.))
                    .show(ui, |ui| {
                        ui.set_min_width(MIN_CONTENT_WIDTH);
                        ui.horizontal(|ui| {
                            ui.heading("Настройки");
                            ui.weak(format!("YTFetch {VERSION}"));
                        });
                        ui.add_space(6.);
                        if let Some(tab) =
                            segmented(ui, ["Основные", "Компоненты и диагностика"], dialog.tab)
                        {
                            dialog.tab = tab;
                        }
                        ui.add_space(6.);
                        if dialog.tab == 0 {
                            let draft = &mut dialog.draft;
                            ui.strong("Тема оформления");
                            ui.horizontal_wrapped(|ui| {
                                for (code, name) in [
                                    ("system", "Как в Windows"),
                                    ("light", "Светлая"),
                                    ("dark", "Тёмная"),
                                ] {
                                    radio(ui, &mut draft.theme, code, name);
                                }
                            });
                            ui.separator();
                            ui.strong("Поведение и обновления");
                            checkbox(
                                ui,
                                &mut draft.remember_dir,
                                "Запоминать последнюю папку сохранения",
                            );
                            checkbox(
                                ui,
                                &mut draft.updates,
                                "Ежедневно проверять версии и обновлять локальные компоненты",
                            );
                            checkbox(
                                ui,
                                &mut draft.auto_install,
                                "Автоматически устанавливать новые версии YTFetch",
                            );
                            ui.horizontal_wrapped(|ui| {
                                if ui.button("Проверить обновления").clicked() {
                                    action = Some(Action::Update);
                                }
                                if let Some(rel) = &self.release
                                    && ui
                                        .button(format!(
                                            "Установить YTFetch {}",
                                            rel["tag_name"].as_str().unwrap_or_default()
                                        ))
                                        .clicked()
                                {
                                    action = Some(Action::Install);
                                }
                            });
                        } else {
                            action = self.components(ui, &mut dialog);
                        }
                        if self.busy() {
                            ui.colored_label(
                                color(ui, Tone::Warn),
                                "Сохранить настройки можно после завершения текущей операции.",
                            );
                        }
                        ui.add_space(6.);
                        ui.separator();
                        ui.horizontal(|ui| {
                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                if primary(ui, !self.busy(), "Сохранить").clicked() {
                                    action = Some(Action::Save);
                                }
                                if ui.button("Отмена").clicked() {
                                    action = Some(Action::Cancel);
                                }
                            })
                        });
                    });
            });
        if response.should_close() || matches!(action, Some(Action::Cancel)) {
            return;
        }
        if let Some(action) = action.filter(|_| !self.busy()) {
            let changed = dialog.draft.mode != self.settings.mode;
            dialog.draft.last = self.settings.last;
            dialog.draft.dark = ui_dark(ctx, &dialog.draft.theme);
            self.settings = dialog.draft;
            self.save();
            match action {
                Action::Install => self.install(),
                Action::Update => self.prepare(Setup::Update),
                Action::Repair => self.prepare(Setup::Repair),
                _ if changed => self.prepare(Setup::Start),
                _ => {}
            }
        } else {
            self.dialog = Some(dialog);
        }
    }

    fn components(&self, ui: &mut Ui, d: &mut Dialog) -> Option<Action> {
        ui.strong("Источники компонентов");
        ui.horizontal_wrapped(|ui| {
            for (code, label) in runtime::MODES {
                radio(ui, &mut d.draft.mode, code, label);
            }
        });
        ui.weak("Авто · локальные → системные → установка рядом с EXE");
        ui.separator();
        if let Some(rt) = &self.runtime {
            let path_width = (ui.available_width() - 318.).clamp(140., 240.);
            egui::Grid::new("diagnostics")
                .striped(true)
                .min_col_width(74.)
                .spacing([14., 8.])
                .show(ui, |ui| {
                    for label in ["Компонент", "Версия", "Источник", "Расположение"]
                    {
                        ui.strong(label);
                    }
                    ui.end_row();
                    for (name, row) in &rt.report {
                        let mut parts = row.splitn(3, '·').map(str::trim);
                        let version = parts.next().unwrap_or_default();
                        let source = parts.next().unwrap_or_default();
                        let path = parts.next().unwrap_or_default();
                        ui.label(name);
                        ui.label(version.split("-essentials").next().unwrap_or(version))
                            .on_hover_text(version);
                        ui.label(source);
                        ui.add_sized([path_width, 22.], egui::Label::new(path).truncate())
                            .on_hover_text(path);
                        ui.end_row();
                    }
                });
            for note in &rt.notes {
                ui.colored_label(color(ui, Tone::Warn), note);
            }
        } else {
            ui.label(&self.diagnostics);
        }
        ui.label(
            RichText::new(if d.copied {
                "Отчёт диагностики скопирован в буфер обмена."
            } else {
                "Подробности: data/logs/diagnostics.json"
            })
            .weak(),
        );
        ui.horizontal_wrapped(|ui| {
            if ui.button("Копировать диагностику").clicked() {
                ui.ctx().copy_text(self.report());
                d.copied = true;
            }
            ui.add_enabled(!self.busy(), egui::Button::new("Проверить и восстановить"))
                .clicked()
                .then_some(Action::Repair)
        })
        .inner
    }
}
pub(super) fn ui_dark(ctx: &Context, theme: &str) -> bool {
    match theme {
        "dark" => true,
        "light" => false,
        _ => ctx.system_theme() == Some(egui::Theme::Dark),
    }
}
