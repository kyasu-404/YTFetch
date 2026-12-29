//! egui has no Windows font linking. Resolve only the characters the UI uses.
use eframe::egui::{Context, FontData, FontDefinitions, FontFamily, Shape};
use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    sync::mpsc,
};
use ttf_parser::{Face, Tag, cmap, fonts_in_collection, name_id};

pub(super) struct Fallback {
    seen: HashSet<char>,
    request: mpsc::Sender<Vec<char>>,
}

impl Fallback {
    pub(super) fn new(ctx: &Context) -> Self {
        let (request, incoming) = mpsc::channel::<Vec<char>>();
        if let Some(windows) = std::env::var_os("WINDIR") {
            let mut catalog = Catalog::new(PathBuf::from(windows).join("Fonts"));
            ctx.set_fonts(catalog.definitions.clone());
            let ctx = ctx.clone();
            std::thread::spawn(move || {
                while let Ok(mut chars) = incoming.recv() {
                    chars.extend(incoming.try_iter().flatten());
                    if catalog.resolve(chars) {
                        ctx.set_fonts(catalog.definitions.clone());
                        ctx.request_repaint();
                    }
                }
            });
        }
        Self {
            seen: HashSet::new(),
            request,
        }
    }

    // Include editable fields, paths, tooltips and diagnostics. Inspect the
    // original text, since a galley may already contain replacement glyphs.
    pub(super) fn observe(&mut self, ctx: &Context) {
        let layers = ctx.memory(|m| m.layer_ids().collect::<Vec<_>>());
        let mut chars = Vec::new();
        ctx.graphics(|graphics| {
            for id in layers {
                if let Some(paint) = graphics.get(id) {
                    for entry in paint.all_entries() {
                        if let Shape::Text(text) = &entry.shape {
                            chars.extend(text.galley.text().chars().filter(|&c| {
                                !c.is_ascii() && !c.is_whitespace() && self.seen.insert(c)
                            }));
                        }
                    }
                }
            }
        });
        if !chars.is_empty() {
            let _ = self.request.send(chars);
        }
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Script {
    Text,
    Cjk,
    ExtendedHan,
    Korean,
    Symbol,
    Emoji,
}
use Script::*;

fn script(c: char) -> Script {
    match c as u32 {
        0x1100..=0x11ff | 0x3130..=0x318f | 0xa960..=0xa97f | 0xac00..=0xd7ff | 0xffa0..=0xffdc => {
            Korean
        }
        0x2e80..=0x9fff
        | 0xf900..=0xfaff
        | 0xfe10..=0xfe4f
        | 0xff01..=0xffef
        | 0x1b000..=0x1b16f => Cjk,
        0x20000..=0x323af => ExtendedHan,
        0x1f000..=0x1faff => Emoji,
        0x2000..=0x2bff | 0x1d000..=0x1d7ff => Symbol,
        _ => Text,
    }
}

// The order also applies when a higher-priority face is loaded later.
// Shared ideographs and full-width punctuation should favor Japanese.
const FACES: &[(&str, &str, Script)] = &[
    ("seguiemj.ttf", "Segoe UI Emoji", Emoji),
    ("seguisym.ttf", "Segoe UI Symbol", Symbol),
    ("YuGothM.ttc", "Yu Gothic UI", Cjk),
    ("YuGothR.ttc", "Yu Gothic", Cjk),
    ("meiryo.ttc", "Meiryo UI", Cjk),
    ("msgothic.ttc", "MS UI Gothic", Cjk),
    ("msyh.ttc", "Microsoft YaHei UI", Cjk),
    ("msjh.ttc", "Microsoft JhengHei UI", Cjk),
    ("simsun.ttc", "SimSun", Cjk),
    ("mingliu.ttc", "MingLiU", Cjk),
    ("simsunb.ttf", "SimSun-ExtB", ExtendedHan),
    ("mingliub.ttc", "MingLiU-ExtB", ExtendedHan),
    ("SimsunExtG.ttf", "SimSun-ExtG", ExtendedHan),
    ("malgun.ttf", "Malgun Gothic", Korean),
    ("gulim.ttc", "Gulim", Korean),
    ("batang.ttc", "Batang", Korean),
    ("arial.ttf", "Arial", Text),
    ("tahoma.ttf", "Tahoma", Text),
    ("calibri.ttf", "Calibri", Text),
    ("cambria.ttc", "Cambria Math", Symbol),
];

fn ink_center(face: &Face<'_>, c: char) -> Option<f32> {
    let bounds = face.glyph_bounding_box(face.glyph_index(c)?)?;
    // epaint centers the fallback's line box inside the primary line.
    // Compare ink centers in em units so DPI and point size remain egui's job.
    let baseline = face.ascender() as f32 + face.descender() as f32 - face.line_gap() as f32;
    Some((baseline - bounds.y_max as f32 - bounds.y_min as f32) / (2. * face.units_per_em() as f32))
}

fn read_font(path: &Path, family: &str, sample: char, chars: &[char]) -> Option<(FontData, f32)> {
    let bytes = std::fs::read(path).ok()?;
    let count = fonts_in_collection(&bytes).unwrap_or(1);
    let (_, index, ink) = (0..count)
        .filter_map(|index| {
            let face = Face::parse(&bytes, index).ok()?;
            let matching = face.names().into_iter().any(|name| {
                name.name_id == name_id::FAMILY && name.to_string().as_deref() == Some(family)
            });
            let ink = ink_center(&face, sample).or_else(|| ink_center(&face, 'H'))?;
            let coverage = chars
                .iter()
                .filter(|&&c| face.glyph_index(c).is_some())
                .count();
            let rank = (coverage, matching, !face.is_italic(), !face.is_bold());
            Some((rank, index, ink))
        })
        .max_by_key(|&(rank, _, _)| rank)?;
    let mut font = FontData::from_owned(bytes);
    font.index = index;
    Some((font, ink))
}

struct Catalog {
    dir: PathBuf,
    definitions: FontDefinitions,
    // Keep only the character map of unused faces, not a second cache of
    // multi-megabyte collections. Empty maps record missing/invalid files.
    inactive: HashMap<&'static str, Vec<u8>>,
    center: f32,
}

impl Catalog {
    fn new(dir: PathBuf) -> Self {
        let mut definitions = FontDefinitions::default();
        let mut center = 0.;
        if let Some((font, ink)) = read_font(&dir.join("segoeui.ttf"), "Segoe UI", 'H', &[]) {
            center = ink;
            definitions
                .font_data
                .insert("segoeui.ttf".into(), font.into());
            definitions
                .families
                .entry(FontFamily::Proportional)
                .or_default()
                .insert(0, "segoeui.ttf".into());
        }
        Self {
            dir,
            definitions,
            inactive: HashMap::new(),
            center,
        }
    }

    fn candidate(
        &mut self,
        file: &'static str,
        family: &str,
        group: Script,
        chars: &[char],
    ) -> Option<FontData> {
        if let Some(map) = self.inactive.get(file) {
            let mut tables = cmap::Table::parse(map)?.subtables.into_iter();
            if !tables
                .any(|t| t.is_unicode() && chars.iter().any(|&c| t.glyph_index(c as u32).is_some()))
            {
                return None;
            }
        }
        let sample = match group {
            Cjk => '日',
            ExtendedHan => '𠀀',
            Korean => '한',
            Emoji => '😀',
            Symbol => '★',
            Text => 'H',
        };
        let Some((mut font, ink)) = read_font(&self.dir.join(file), family, sample, chars) else {
            self.inactive.insert(file, Vec::new());
            return None;
        };
        font.tweak.y_offset_factor = self.center - ink;
        Some(font)
    }

    fn resolve(&mut self, mut chars: Vec<char>) -> bool {
        let mut changed = false;
        let mut position = 0;
        if let Some(primary) = self.definitions.font_data.get("segoeui.ttf") {
            remove_covered(primary, &mut chars);
            position += 1;
        }
        for &(file, family, group) in FACES {
            if chars.is_empty() {
                break;
            }
            if let Some(data) = self.definitions.font_data.get(file) {
                remove_covered(data, &mut chars);
                position += 1;
                continue;
            }
            if !chars.iter().any(|&c| {
                script(c) == group || matches!((group, script(c)), (Symbol, Emoji) | (Korean, Cjk))
            }) {
                continue;
            }
            // Both weights of Yu Gothic have the same coverage.
            if file == "YuGothR.ttc" && self.definitions.font_data.contains_key("YuGothM.ttc") {
                continue;
            }
            let Some(data) = self.candidate(file, family, group, &chars) else {
                continue;
            };
            let before = chars.len();
            let Some(face) = remove_covered(&data, &mut chars) else {
                continue;
            };
            if before == chars.len() {
                let map = face
                    .raw_face()
                    .table(Tag::from_bytes(b"cmap"))
                    .unwrap_or_default();
                self.inactive.insert(file, map.to_vec());
                continue;
            }
            self.inactive.remove(file);
            self.definitions.font_data.insert(file.into(), data.into());
            self.definitions
                .families
                .entry(FontFamily::Proportional)
                .or_default()
                .insert(position, file.into());
            changed = true;
            position += 1;
        }
        changed
    }
}

fn remove_covered<'a>(data: &'a FontData, chars: &mut Vec<char>) -> Option<Face<'a>> {
    let face = Face::parse(&data.font, data.index).ok()?;
    chars.retain(|&c| {
        face.glyph_index(c)
            .and_then(|id| face.glyph_bounding_box(id))
            .is_none()
    });
    Some(face)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::widgets;
    use eframe::egui::{self, FontId, RawInput, Rect};

    #[test]
    fn no_language_packs_or_invalid_system_files_keep_builtin_fonts() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("YuGothM.ttc"), b"broken").unwrap();
        let mut catalog = Catalog::new(dir.path().to_owned());
        assert!(!catalog.resolve("日本語【】汉字韓한😀".chars().collect()));
        assert_eq!(catalog.definitions, FontDefinitions::default());
        assert!(catalog.inactive["YuGothM.ttc"].is_empty());
        let ctx = Context::default();
        ctx.set_fonts(catalog.definitions);
        let _ = ctx.run(Default::default(), |ctx| {
            assert!(ctx.fonts_mut(|f| f.has_glyphs(&FontId::proportional(14.), "YTFetch Аудио")));
        });
    }

    #[test]
    fn requests_only_new_chars_in_visible_text() {
        let (request, incoming) = mpsc::channel();
        let mut fallback = Fallback {
            seen: HashSet::new(),
            request,
        };
        let ctx = Context::default();
        for _ in 0..3 {
            let _ = ctx.run(Default::default(), |ctx| {
                egui::CentralPanel::default().show(ctx, |ui| {
                    ui.label("YTFetch【日日】");
                    ui.text_edit_singleline(&mut "音楽".to_owned());
                });
                fallback.observe(ctx);
            });
        }
        assert_eq!(
            incoming.try_recv().unwrap(),
            vec!['【', '日', '】', '音', '楽']
        );
        assert!(incoming.try_recv().is_err());
    }

    #[test]
    fn late_japanese_fallback_keeps_priority_over_chinese_without_dropping_glyphs() {
        let Some(windows) = std::env::var_os("WINDIR") else {
            return;
        };
        let dir = PathBuf::from(windows).join("Fonts");
        if !dir.join("YuGothM.ttc").is_file() || !dir.join("msyh.ttc").is_file() {
            return;
        }
        let mut catalog = Catalog::new(dir);
        assert!(catalog.resolve(vec!['汉']));
        if catalog.definitions.font_data.contains_key("YuGothM.ttc") {
            // Some future release may add simplified Han to Yu Gothic.
            return;
        }
        assert!(!catalog.inactive["YuGothM.ttc"].is_empty());
        assert!(catalog.resolve(vec!['【', '日', '】']));
        let family = &catalog.definitions.families[&FontFamily::Proportional];
        let position = |file: &str| family.iter().position(|name| name == file).unwrap();
        assert!(position("YuGothM.ttc") < position("msyh.ttc"));
        assert!(!catalog.resolve(vec!['汉', '日']));
    }

    #[test]
    fn windows_mixed_titles_and_ttc_face_metrics_at_native_dpi() {
        let Some(windows) = std::env::var_os("WINDIR") else {
            return;
        };
        let dir = PathBuf::from(windows).join("Fonts");
        let mut catalog = Catalog::new(dir.clone());
        let family = FontFamily::Proportional;
        if dir.join("segoeui.ttf").exists() {
            assert_eq!(catalog.definitions.families[&family][0], "segoeui.ttf");
        }
        assert!(catalog.inactive.is_empty());
        let mut title = "HАБВ Éléonore Łódź Δ".to_owned();
        for (files, sample) in [
            (&["malgun.ttf"][..], " 한국어"),
            (&["msyh.ttc", "msjh.ttc"][..], " 简体汉字 繁體中文 臺灣"),
            (
                &["YuGothM.ttc", "YuGothR.ttc", "meiryo.ttc", "msgothic.ttc"][..],
                " Yukopi - 将棋一番！ (feat.歌愛ユキ) 【Vocaloid Original】Copycat【GUMI English】",
            ),
            (&["seguisym.ttf"][..], " ♫★⚙"),
            (&["seguiemj.ttf"][..], " 😀"),
        ] {
            if files.iter().any(|file| dir.join(file).exists()) {
                title.push_str(sample);
                catalog.resolve(sample.chars().collect());
            }
        }
        catalog.resolve(title.chars().collect());
        assert!(!catalog.resolve(title.chars().collect()));
        if let Some(data) = catalog.definitions.font_data.get("YuGothM.ttc") {
            let face = Face::parse(&data.font, data.index).unwrap();
            assert!(
                face.names()
                    .into_iter()
                    .any(|name| name.name_id == name_id::FAMILY
                        && name.to_string().as_deref() == Some("Yu Gothic UI"))
            );
        }
        let ctx = Context::default();
        ctx.set_fonts(catalog.definitions);
        widgets::style(&ctx, true);
        for scale in [1., 1.25, 1.5, 2.] {
            let mut input = RawInput {
                screen_rect: Some(Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(1500., 80.),
                )),
                ..Default::default()
            };
            input
                .viewports
                .get_mut(&egui::ViewportId::ROOT)
                .unwrap()
                .native_pixels_per_point = Some(scale);
            let result = ctx.run(input, |ctx| {
                let id = FontId::proportional(14.);
                ctx.fonts_mut(|f| {
                    let missing: String = title.chars().filter(|&c| !f.has_glyph(&id, c)).collect();
                    assert!(missing.is_empty(), "Missing glyphs in {title}: {missing}");
                });
                egui::CentralPanel::default().show(ctx, |ui| {
                    widgets::entry(ui, "TITLE", &mut title.clone(), 1450., false, &mut None);
                });
            });
            assert_eq!(result.pixels_per_point, scale);
            let (clip, text) = result
                .shapes
                .iter()
                .find_map(|s| {
                    if let Shape::Text(t) = &s.shape
                        && t.galley.text() == title
                    {
                        Some((s.clip_rect, t))
                    } else {
                        None
                    }
                })
                .expect("visible title field");
            let mut reference = 0.;
            for glyph in &text.galley.rows[0].glyphs {
                if glyph.chr.is_whitespace() {
                    continue;
                }
                let ink = Rect::from_min_size(
                    text.pos + glyph.pos.to_vec2() + glyph.uv_rect.offset,
                    glyph.uv_rect.size,
                );
                assert!(ink.is_positive(), "Empty glyph {}", glyph.chr);
                assert!(
                    clip.contains_rect(ink),
                    "Clipping at {scale}x: {} {ink:?}, clip {clip:?}",
                    glyph.chr
                );
                if glyph.chr == 'H' {
                    reference = ink.center().y;
                }
                if "【】将漢汉한愛😀".contains(glyph.chr) {
                    assert!(
                        (ink.center().y - reference).abs() <= 1.5,
                        "Misaligned at {scale}x: {} {ink:?}, H center {reference}",
                        glyph.chr
                    );
                }
            }
        }
    }
}
