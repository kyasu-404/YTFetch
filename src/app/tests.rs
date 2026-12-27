use super::*;
use serde_json::json;

fn sample() -> Snapshot {
    Snapshot::new(
        json!({"id":"0123456789a","title":"Test","artist":"Mock","album":"2026",
        "formats":[{"format_id":"x","vcodec":"vp9","acodec":"none","width":3840,"height":2160,"fps":60},
            {"format_id":"y","vcodec":"avc1.123","acodec":"none","width":1920,"height":1080}]}),
    )
}

#[test]
fn refresh_and_mode_switch_keep_manual_values() {
    let mut form = Form::default();
    let mut s = Settings::from_json(Value::Null);
    form.url = "youtu.be/0123456789a".into();
    form.link_changed();
    form.fill(sample());
    form.edit("ARTIST", "Другой автор");
    form.edit("ALBUM", "");
    form.advanced = true;
    s.media_mode = "video".into();
    assert!(matches!(form.resolve(&s), Some(Resolution::Plan(_))));
    form.fill(sample());
    s.media_mode = "audio".into();
    assert_eq!(form.value("ARTIST"), "Другой автор");
    assert_eq!(form.edits().unwrap()["ALBUM"], "");
    form.edit("DATE", "06");
    assert!(form.edits().is_err());
    form.advanced = false;
    assert!(form.edits().unwrap().is_empty());
    form.reset_edits();
    assert_eq!(form.value("ARTIST"), "Mock");
    assert_eq!(form.value("ALBUM"), "2026");
}

#[test]
fn temporary_choice_never_replaces_preferences() {
    let s = Settings::from_json(json!({"video_quality":"max","video_format":"mp4"}));
    let mut form = Form {
        url: "0123456789a".into(),
        ..Default::default()
    };
    form.link_changed();
    form.fill(sample());
    let Some(Resolution::Conflict(conflict)) = form.resolve(&s) else {
        panic!("expected conflict")
    };
    let choice = conflict
        .choices
        .iter()
        .find(|c| c.format_pref == "mkv")
        .unwrap();
    form.choose(choice);
    assert_eq!(form.prefs(&s).1, "mkv");
    assert_eq!(s.video_format, "mp4");
    form.url = "0123456789b".into();
    form.link_changed();
    assert_eq!(form.prefs(&s).1, "mp4");
    assert!(form.snapshot.is_none());
    assert_eq!(form.value("TITLE"), "");
    form.fill(sample());
    assert!(
        form.snapshot.is_none(),
        "stale preview replaced current video"
    );
}

#[test]
fn track_count_plural_rules() {
    for (count, label) in [
        (0, "0 треков"),
        (1, "1 трек"),
        (11, "11 треков"),
        (22, "22 трека"),
        (114, "114 треков"),
    ] {
        assert_eq!(track_count(count), label);
    }
}

#[test]
fn existing_window_expands_within_work_area() {
    let area = egui::Rect::from_min_max(egui::pos2(-1024., 32.), egui::pos2(0., 720.));
    let old = egui::Rect::from_min_size(egui::pos2(-700., 60.), egui::vec2(680., 560.));
    let rect = ui::fit_rect(old, area, egui::vec2(1120., 760.));
    assert!(area.contains_rect(rect));
    assert!(rect.width() > 980.);
    assert!(rect.height() > 620.);
}

#[test]
fn switching_is_allowed_during_preview_but_locked_during_import() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    let task = Task::default();
    let (tx, result) = mpsc::channel();
    app.worker = Some(Worker {
        task: task.clone(),
        job: Job::Preview,
        result,
    });
    app.form.url = "0123456789a".into();
    app.form.link_changed();
    app.switch(true);
    assert!(app.settings.video());
    app.form.url = "0123456789b".into();
    app.link_changed();
    assert!(task.cancelled());
    tx.send(Ok(Outcome::Preview(sample(), None))).unwrap();
    app.poll(&ctx);
    assert!(app.form.snapshot.is_none());
    assert!(app.pending.is_some());
    let (_tx, result) = mpsc::channel();
    app.worker = Some(Worker {
        task: Task::default(),
        job: Job::Video,
        result,
    });
    app.switch(false);
    assert!(app.settings.video());
    app.cancel();
    assert!(!app.cancellable());
}

#[test]
fn buttons_require_current_selection_and_support_retry() {
    let ctx = Context::default();
    let mut app = App::new(
        &ctx,
        Settings::from_json(json!({"media_mode":"video"})),
        None,
        true,
    );
    assert_eq!(app.button(), ("Повторить проверку", true));
    app.runtime = Some(Runtime::default());
    assert_eq!(app.button(), ("Получить сведения", false));
    app.form.url = "0123456789a".into();
    app.form.link_changed();
    assert_eq!(app.button(), ("Получить сведения", true));
    app.form.failed = true;
    assert_eq!(app.button(), ("Повторить запрос", true));
    app.form.fill(sample());
    assert_eq!(app.button(), ("Скачать видео", true));
    app.settings.video_quality = "max".into();
    assert_eq!(app.button(), ("Скачать видео", false));
}

#[test]
fn smoke_covers_both_themes_modes_and_settings() -> Result<()> {
    smoke_test()
}

#[test]
fn keyboard_paste_and_cancel_run_through_egui() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    let frame = |app: &mut App, events: Vec<egui::Event>| {
        let input = egui::RawInput {
            events,
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                window_size(false, false),
            )),
            ..Default::default()
        };
        let _ = ctx.run(input, |ctx| app.draw(ctx));
    };
    frame(&mut app, Vec::new());
    frame(
        &mut app,
        vec![egui::Event::Paste("https://youtu.be/0123456789a".into())],
    );
    assert_eq!(app.form.vid, "0123456789a");
    assert!(app.pending.is_some());
    let key = |key| egui::Event::Key {
        key,
        physical_key: Some(key),
        pressed: true,
        repeat: false,
        modifiers: Default::default(),
    };
    frame(&mut app, vec![key(egui::Key::Enter)]);
    frame(&mut app, vec![egui::Event::Text("Введено вручную".into())]);
    assert_eq!(app.form.value("TITLE"), "Введено вручную");
    assert!(app.form.dirty.contains("TITLE"));
    let task = Task::default();
    let (_tx, result) = mpsc::channel();
    app.worker = Some(Worker {
        task: task.clone(),
        job: Job::Preview,
        result,
    });
    frame(&mut app, vec![key(egui::Key::Escape)]);
    assert!(task.cancelled());
}

#[test]
fn committed_video_is_reported_even_if_cancel_arrives_after_rename() {
    let ctx = Context::default();
    let mut app = App::new(
        &ctx,
        Settings::from_json(json!({"media_mode":"video"})),
        None,
        true,
    );
    let task = Task::default();
    let (tx, result) = mpsc::channel();
    app.worker = Some(Worker {
        task: task.clone(),
        job: Job::Video,
        result,
    });
    let path = PathBuf::from("Готово.mp4");
    tx.send(Ok(Outcome::Video(VideoResult::Saved {
        path: path.clone(),
        message: "Готово".into(),
    })))
    .unwrap();
    task.cancel();
    app.poll(&ctx);
    assert_eq!(app.saved[1], Some(path));
    assert!(app.tone == Tone::Good);
}

const TITLES: [&str; 2] = [
    "Yukopi - 将棋一番！ (feat.歌愛ユキ)",
    "【Vocaloid Original】Copycat【GUMI English】",
];

#[test]
fn title_glyphs_include_japanese_and_full_width_brackets() {
    // The optional Windows language fonts may be absent from a minimal CI image.
    let dir = PathBuf::from(std::env::var_os("WINDIR").unwrap()).join("Fonts");
    if !["YuGothM.ttc", "YuGothR.ttc", "meiryo.ttc", "msgothic.ttc"]
        .iter()
        .any(|name| dir.join(name).is_file())
    {
        return;
    }
    let ctx = Context::default();
    widgets::fonts(&ctx);
    let _ = ctx.run(Default::default(), |ctx| {
        let font = egui::FontId::proportional(14.);
        for title in TITLES {
            let missing: String =
                ctx.fonts_mut(|f| title.chars().filter(|&c| !f.has_glyph(&font, c)).collect());
            assert!(missing.is_empty(), "Missing glyphs in {title}: {missing}");
        }
    });
}

#[test]
fn dark_palette_matches_original() {
    let ctx = Context::default();
    widgets::style(&ctx, true);
    let visuals = &ctx.style().visuals;
    assert_eq!(visuals.panel_fill, widgets::rgb(0x1c1c1c));
    assert_eq!(visuals.window_fill, widgets::rgb(0x242424));
    assert_eq!(visuals.text_edit_bg_color, Some(widgets::rgb(0x2b2b2b)));
}

#[test]
fn minimum_window_keeps_controls_visible() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    app.runtime = Some(Runtime::default());
    app.form.url = "0123456789a".into();
    app.form.link_changed();
    app.note(
        Tone::Normal,
        "YouTube не указал исполнителя. Подставлено название канала.",
    );
    app.folders = std::array::from_fn(|_| PathBuf::from("Папка с длинным именем ".repeat(9)));
    for scale in [1., 1.25, 1.5, 2.] {
        for title in TITLES {
            let mut snapshot = sample();
            snapshot.meta["title"] = title.into();
            app.form.fill(snapshot);
            for video in [false, true] {
                app.switch(video);
                let mut input = egui::RawInput::default();
                input
                    .viewports
                    .get_mut(&egui::ViewportId::ROOT)
                    .unwrap()
                    .native_pixels_per_point = Some(scale);
                input.screen_rect = Some(egui::Rect::from_min_size(egui::Pos2::ZERO, MIN_SIZE));
                let _ = ctx.run(input.clone(), |ctx| app.draw(ctx));
                let output = ctx.run(input, |ctx| app.draw(ctx));
                let mut required = vec![
                    "⚙  Настройки",
                    "Аудио",
                    "Видео",
                    "Выбрать…",
                    "Сбросить",
                    "Вставить",
                    "Открыть папку",
                    "Отмена",
                    app.button().0,
                ];
                if !video {
                    required.extend([title, "Обновить теги"]);
                }
                for clipped in output.shapes {
                    if let egui::Shape::Text(text) = clipped.shape {
                        let rect = egui::Rect::from_min_size(text.pos, text.galley.size());
                        if clipped.clip_rect.expand(1.).contains_rect(rect) {
                            required.retain(|&s| s != text.galley.text());
                        }
                    }
                }
                assert!(
                    required.is_empty(),
                    "clipped at {scale}x video={video}: {required:?}"
                );
            }
        }
    }
}

#[test]
fn preview_fills_the_square_without_stretching() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    for (width, height) in [(160, 90), (90, 160), (80, 80)] {
        let cover = texture(&ctx, "cover", image::RgbaImage::new(width, height));
        let id = cover.id();
        app.cover = Some(cover);
        let output = ctx.run(Default::default(), |ctx| app.draw(ctx));
        let (rect, uv) = output
            .shapes
            .iter()
            .find_map(|s| {
                let egui::Shape::Rect(shape) = &s.shape else {
                    return None;
                };
                let brush = shape.brush.as_ref()?;
                (brush.fill_texture_id == id).then_some((shape.rect, brush.uv))
            })
            .expect("cover visible");
        assert_eq!(rect.size(), egui::Vec2::splat(72.));
        assert_eq!(uv.center(), egui::pos2(0.5, 0.5));
        assert_eq!(
            uv.size() * egui::vec2(width as f32, height as f32),
            egui::Vec2::splat(width.min(height) as f32)
        );
    }
}
