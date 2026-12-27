use super::*;
use egui::{
    Button, Color32 as Color, Frame, RichText, Stroke, TextBuffer, TextEdit, Ui, Vec2,
    text::{CCursor, CCursorRange},
};

pub(super) fn rgb(n: u32) -> Color {
    Color::from_rgb((n >> 16) as u8, (n >> 8) as u8, n as u8)
}
pub(super) fn color(ui: &Ui, tone: Tone) -> Color {
    let dark = ui.visuals().dark_mode;
    match tone {
        Tone::Error => rgb(if dark { 0xff99a4 } else { 0xb92638 }),
        Tone::Warn => rgb(if dark { 0xffcf74 } else { 0x925000 }),
        Tone::Good => rgb(if dark { 0x70deba } else { 0x08745c }),
        Tone::Normal => ui.visuals().text_color(),
    }
}
pub(super) fn accent(ui: &Ui) -> Color {
    rgb(if ui.visuals().dark_mode {
        0x64ceff
    } else {
        0x005fb8
    })
}

pub(super) fn style(ctx: &Context, dark: bool) {
    let theme = if dark {
        egui::Theme::Dark
    } else {
        egui::Theme::Light
    };
    ctx.set_theme(theme);
    ctx.style_mut_of(theme, |s| {
        s.spacing.item_spacing = egui::vec2(8., 7.);
        s.spacing.button_padding = egui::vec2(12., 6.);
        s.spacing.interact_size.y = 30.;
        s.spacing.combo_width = 100.;
        for (text, size) in [
            (egui::TextStyle::Small, 12.),
            (egui::TextStyle::Body, 14.),
            (egui::TextStyle::Button, 14.),
            (egui::TextStyle::Heading, 23.),
        ] {
            s.text_styles.insert(text, egui::FontId::proportional(size));
        }
        let v = &mut s.visuals;
        let c = |light, d| rgb(if dark { d } else { light });
        let edge = Stroke::new(1_f32, c(0xd6dce2, 0x44484e));
        v.panel_fill = c(0xf3f5f7, 0x1b1d21);
        v.window_fill = c(0xffffff, 0x25282d);
        v.extreme_bg_color = c(0xffffff, 0x1e2025);
        v.faint_bg_color = c(0xeff3f7, 0x30353b);
        v.widgets.noninteractive.bg_stroke = Stroke::new(1_f32, c(0xdfe4ea, 0x393d43));
        v.widgets.noninteractive.fg_stroke.color = c(0x192331, 0xf2f5f8);
        v.widgets.inactive.fg_stroke.color = c(0x202c3b, 0xf0f3f6);
        v.widgets.inactive.weak_bg_fill = c(0xfafbfc, 0x31343a);
        v.widgets.inactive.bg_fill = c(0xf5f7fa, 0x31343a);
        v.widgets.inactive.bg_stroke = edge;
        v.widgets.hovered.weak_bg_fill = c(0xeaf2fb, 0x3c4652);
        v.widgets.hovered.bg_stroke = Stroke::new(1_f32, c(0x88afda, 0x7197bb));
        v.widgets.active.bg_stroke = Stroke::new(1_f32, c(0x005fb8, 0x64ceff));
        v.selection.bg_fill = c(0xc5e4ff, 0x224f70);
        v.selection.stroke = Stroke::new(1_f32, c(0x004b95, 0xb7e5ff));
        v.window_stroke = edge;
        v.weak_text_color = Some(c(0x596777, 0xb1bdc9));
    });
}
pub(super) fn card(ui: &mut Ui, body: impl FnOnce(&mut Ui)) {
    Frame::new()
        .fill(ui.visuals().window_fill)
        .stroke(ui.visuals().widgets.noninteractive.bg_stroke)
        .corner_radius(10)
        .inner_margin(egui::Margin::symmetric(14, 12))
        .show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            body(ui);
        });
}
pub(super) fn primary(ui: &Ui, text: &str) -> Button<'static> {
    let ink = if ui.visuals().dark_mode {
        rgb(0x071c2b)
    } else {
        Color::WHITE
    };
    Button::new(RichText::new(text.to_owned()).strong().color(ink))
        .fill(accent(ui))
        .stroke(Stroke::NONE)
        .min_size(egui::vec2(145., 34.))
        .corner_radius(6)
}
pub(super) fn badge(ui: &mut Ui, text: &str, tone: Tone) {
    let ink = if tone == Tone::Normal {
        accent(ui)
    } else {
        color(ui, tone)
    };
    Frame::new()
        .fill(ink.gamma_multiply(0.10))
        .inner_margin(egui::Margin::symmetric(9, 4))
        .corner_radius(10)
        .show(ui, |ui| {
            ui.label(RichText::new(text).size(12.5).color(ink));
        });
}
pub(super) fn clipboard() -> Option<String> {
    arboard::Clipboard::new().ok()?.get_text().ok()
}

pub(super) fn entry(
    ui: &mut Ui,
    key: &'static str,
    text: &mut String,
    width: f32,
    invalid: bool,
    focus: &mut Option<&'static str>,
) -> (bool, bool) {
    let mut out = TextEdit::singleline(text)
        .id_salt(key)
        .desired_width(width - 16.)
        .min_size(Vec2::new(width, 31.))
        .margin(egui::Margin::symmetric(8, 6))
        .show(ui);
    let response = &out.response;
    if invalid {
        ui.painter().rect_stroke(
            response.rect,
            4,
            Stroke::new(1_f32, color(ui, Tone::Error)),
            egui::StrokeKind::Inside,
        );
    }
    if *focus == Some(key) && ui.is_enabled() {
        response.request_focus();
        *focus = None;
    }
    let enter = response.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
    let mut changed = response.changed();
    if ui.is_enabled() {
        let mut action = None;
        response.context_menu(|ui| {
            for label in ["Вставить", "Копировать", "Вырезать", "Выделить всё"]
            {
                if ui.button(label).clicked() {
                    action = Some(label);
                    ui.close();
                }
            }
        });
        if let Some(action) = action {
            let range = out
                .state
                .cursor
                .char_range()
                .unwrap_or_else(|| CCursorRange::one(out.galley.end()));
            let mut cursor = range;
            if action == "Выделить всё" {
                cursor = CCursorRange::select_all(&out.galley);
            }
            if matches!(action, "Копировать" | "Вырезать") && !range.is_empty() {
                ui.ctx().copy_text(range.slice_str(text).to_string());
            }
            let insert = match action {
                "Вырезать" if !range.is_empty() => Some(String::new()),
                "Вставить" => clipboard().map(|s| s.replace(['\r', '\n'], " ")),
                _ => None,
            };
            if let Some(s) = insert {
                let selected = range.as_sorted_char_range();
                text.delete_char_range(selected.clone());
                let n = text.insert_text(&s, selected.start);
                cursor = CCursorRange::one(CCursor::new(selected.start + n));
                changed = true;
            }
            response.request_focus();
            out.state.cursor.set_char_range(Some(cursor));
            out.state.store(ui.ctx(), response.id);
        }
    }
    (changed, enter)
}

pub(super) fn segmented(ui: &mut Ui, labels: [&str; 2], current: usize) -> Option<usize> {
    let mut clicked = None;
    ui.columns(2, |cols| {
        for (i, col) in cols.iter_mut().enumerate() {
            let active = i == current;
            let button = if active {
                Button::new(RichText::new(labels[i]).strong().color(accent(col)))
                    .fill(col.visuals().window_fill)
                    .stroke(Stroke::new(1.3_f32, accent(col)))
            } else {
                Button::new(labels[i])
            };
            if col
                .add_sized([col.available_width(), 34.], button.corner_radius(7))
                .clicked()
            {
                clicked = Some(i);
            }
        }
    });
    clicked
}

/// Prefer the Windows UI font for Russian text. Keep the bundled fallbacks
/// for symbols and for machines with a reduced set of system fonts.
pub(super) fn fonts(ctx: &Context) {
    let Some(windows) = std::env::var_os("WINDIR") else {
        return;
    };
    let mut fonts = egui::FontDefinitions::default();
    let dir = PathBuf::from(windows).join("Fonts");
    for name in ["seguisym.ttf", "segoeui.ttf"] {
        if let Ok(bytes) = std::fs::read(dir.join(name)) {
            fonts
                .font_data
                .insert(name.into(), egui::FontData::from_owned(bytes).into());
            fonts
                .families
                .entry(egui::FontFamily::Proportional)
                .or_default()
                .insert(0, name.into());
        }
    }
    ctx.set_fonts(fonts);
}
