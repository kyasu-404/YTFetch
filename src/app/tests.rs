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
    let mut snap = sample();
    snap.meta["formats"][0]["filesize"] = json!(1048576);
    form.fill(snap);
    let Some(Resolution::Conflict(conflict)) = form.resolve(&s) else {
        panic!("expected conflict")
    };
    let choice = conflict
        .choices
        .iter()
        .find(|c| c.format_pref == "mkv")
        .unwrap();
    form.choose(choice);
    let line = |form: &Form| match form.resolve(&s).unwrap() {
        Resolution::Plan(p) => p.summary_line,
        _ => panic!("missing plan"),
    };
    assert!(line(&form).ends_with("≈ 1,0 МБ"));
    let mut fresh = sample();
    fresh.meta["formats"][0]["filesize"] = json!(2097152);
    form.refresh_streams(fresh);
    assert!(line(&form).ends_with("≈ 2,0 МБ"));
    form.actual_bytes = Some(3 * 1024 * 1024);
    assert!(line(&form).ends_with("· 3,0 МБ"));
    assert!(!line(&form).contains('≈'));
    assert_eq!(form.prefs(&s).1, "mkv");
    assert_eq!(s.video_format, "mp4");
    form.url = "0123456789b".into();
    form.link_changed();
    assert_eq!(form.prefs(&s).1, "mp4");
    assert!(form.actual_bytes.is_none());
    assert!(form.snapshot.is_none());
    assert_eq!(form.value("TITLE"), "");
    form.fill(sample());
    assert!(
        form.snapshot.is_none(),
        "stale preview replaced current video"
    );
}

#[test]
fn audio_shows_quality_and_keeps_link_and_preview_after_success() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    let url = "https://youtu.be/0123456789a?si=example";
    app.form.url = url.into();
    app.form.link_changed();
    app.form.fill(sample());
    app.form.edit("TITLE", "Тест");
    app.cover = Some(app.logo.clone());
    let task = Task::default();
    let (tx, result) = mpsc::channel();
    app.worker = Some(Worker {
        task: task.clone(),
        job: Job::Audio,
        result,
    });
    for stage in [
        "Загрузка аудио и обложки…",
        "Запись тегов…",
        "Сохранение трека…",
    ] {
        task.status(stage);
        app.poll(&ctx);
        assert_eq!(app.message, stage);
        assert!(app.tone == Tone::Normal);
    }
    tx.send(Ok(Outcome::Added(audio::Imported {
        file: "Тест.opus".into(),
        codec: "OPUS".into(),
        bitrate: 128_740,
        summary: audio::Summary {
            csv_pending: false,
            stems: ["тест".into()].into(),
            by_vid: [("0123456789a".into(), "Тест.opus".into())].into(),
        },
        csv_ok: true,
    })))
    .unwrap();
    app.poll(&ctx);
    assert_eq!(app.form.url, url);
    assert_eq!(app.form.value("TITLE"), "Тест");
    assert!(app.form.snapshot.is_some() && app.cover.is_some());
    assert!(app.pending.is_none());
    assert_eq!(app.message, "Добавлено · Тест.opus  (OPUS · 129 kbps)");
    assert!(app.tone == Tone::Good);
    assert_eq!(app.saved[0], Some(app.folder().join("Тест.opus")));
    let out = ctx.run(Default::default(), |ctx| app.draw(ctx));
    let labels: Vec<_> = out
        .shapes
        .iter()
        .filter_map(|s| match &s.shape {
            egui::Shape::Text(t) => Some(t.galley.text()),
            _ => None,
        })
        .collect();
    assert!(labels.contains(&"Файл: Тест.opus"));
    assert!(
        !labels
            .iter()
            .any(|s| s.ends_with(" треков") || s.starts_with("Уже есть"))
    );
    app.switch(true);
    assert_eq!(app.form.url, url);
    assert!(app.form.catalog.is_some());
    app.switch(false);
    assert_eq!(app.form.added_file.as_deref(), Some("Тест.opus"));
    app.form.url.clear();
    app.link_changed();
    assert!(app.form.added_file.is_none() && app.cover.is_none());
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
fn setup_cancellation_discards_late_success_and_commit_wins_over_cancel() -> Result<()> {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    let (tx, result) = mpsc::channel();
    let task = Task::default();
    app.worker = Some(Worker {
        task: task.clone(),
        job: Job::Setup,
        result,
    });
    assert!(app.cancellable());
    app.cancel();
    assert!(task.seal().is_err());
    for mode in ["auto", "local", "system"] {
        assert!(Runtime::resolve(mode, false, &task).is_err());
    }
    tx.send(Ok(Outcome::Ready(Box::default(), None))).unwrap();
    app.poll(&ctx);
    assert!(app.runtime.is_none() && !app.busy());
    assert_eq!(app.button(), ("Повторить проверку", true));
    assert!(app.message.contains("отменена"));
    let task = Task::default();
    task.seal()?;
    task.cancel();
    assert!(!task.cancellable() && !task.cancelled());
    Ok(())
}

#[test]
fn missing_saved_quality_is_visible_and_not_persisted_as_cap() {
    let settings = Settings::from_json(json!({"video_quality":"tier:1440"}));
    let mut form = Form {
        vid: "0123456789a".into(),
        ..Default::default()
    };
    form.fill(sample());
    let Some(Resolution::Plan(plan)) = form.resolve(&settings) else {
        panic!("missing plan")
    };
    let notice = plan.notice.unwrap();
    assert!(notice.contains("1440p") && notice.contains("Временно") && notice.contains("1080p"));
    assert_eq!(form.prefs(&settings).0, "tier:1440");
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
    for stage in [
        "Загрузка видео…",
        "Загрузка звука…",
        "Объединение видео и звука…",
    ] {
        task.status(stage);
        app.poll(&ctx);
        assert_eq!(app.message, stage);
        assert!(app.tone == Tone::Normal);
    }
    let path = PathBuf::from("Готово.mp4");
    let saved = "Сохранено · Готово.mp4  (MP4 · 1920 × 1080)";
    tx.send(Ok(Outcome::Video(VideoResult::Saved {
        size: 2048,
        path: path.clone(),
        message: saved.into(),
    })))
    .unwrap();
    task.cancel();
    app.poll(&ctx);
    assert_eq!(app.saved[1], Some(path));
    assert_eq!(app.message, saved);
    assert!(app.tone == Tone::Good);
}

const TITLES: [&str; 2] = [
    "Yukopi - 将棋一番！ (feat.歌愛ユキ)",
    "【Vocaloid Original】Copycat【GUMI English】",
];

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

#[test]
fn switching_media_does_not_request_a_window_resize() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    app.fit = false; // Initial window layout has finished.
    for advanced in [false, true] {
        app.form.advanced = advanced;
        for video in [true, false] {
            app.switch(video);
            assert_eq!(app.settings.video(), video);
            assert!(!app.fit);
        }
    }
}

fn settings_frame(
    app: &mut App,
    ctx: &Context,
    width: f32,
    scale: f32,
    pointer: egui::Pos2,
) -> egui::FullOutput {
    let mut input = egui::RawInput {
        predicted_dt: 0.1,
        ..Default::default()
    };
    input
        .viewports
        .get_mut(&egui::ViewportId::ROOT)
        .unwrap()
        .native_pixels_per_point = Some(scale);
    input.screen_rect = Some(egui::Rect::from_min_size(
        egui::Pos2::ZERO,
        egui::vec2(width, 760.),
    ));
    input.events.push(egui::Event::PointerMoved(pointer));
    // Let the modal finish sizing and centering.
    for _ in 0..4 {
        let _ = ctx.run(input.clone(), |ctx| app.draw(ctx));
    }
    ctx.run(input, |ctx| app.draw(ctx))
}

fn button_rect<'a>(output: &'a egui::FullOutput, label: &str) -> &'a egui::epaint::RectShape {
    let center = output
        .shapes
        .iter()
        .rev()
        .find_map(|s| match &s.shape {
            egui::Shape::Text(t) if t.galley.text() == label => Some(t.pos + t.galley.size() * 0.5),
            _ => None,
        })
        .unwrap_or_else(|| panic!("Missing {label}"));
    output
        .shapes
        .iter()
        .rev()
        .find_map(|s| match &s.shape {
            egui::Shape::Rect(r) if r.rect.contains(center) && r.rect.height() < 45. => Some(r),
            _ => None,
        })
        .unwrap_or_else(|| panic!("Missing frame for {label}"))
}

#[test]
fn theme_button_is_square_aligned_and_switches_at_native_dpi() {
    for scale in [1., 1.25, 1.5, 2.] {
        let ctx = Context::default();
        let mut app = App::new(
            &ctx,
            Settings::from_json(json!({"theme":"dark"})),
            None,
            true,
        );
        for (theme, next) in [("dark", "light"), ("light", "dark")] {
            assert_eq!(app.settings.theme, theme);
            let output = settings_frame(&mut app, &ctx, MIN_SIZE.x, scale, egui::Pos2::ZERO);
            let settings = button_rect(&output, "⚙  Настройки").rect;
            let center = settings.left_center() - egui::vec2(8. + settings.height() / 2., 0.);
            let toggle = output
                .shapes
                .iter()
                .rev()
                .find_map(|s| match &s.shape {
                    egui::Shape::Rect(r) if r.rect.contains(center) && r.rect.width() < 60. => {
                        Some(r.rect)
                    }
                    _ => None,
                })
                .expect("theme button next to settings");
            assert!((toggle.width() - toggle.height()).abs() < 1.);
            assert!((toggle.top() - settings.top()).abs() < 1.);
            assert!((toggle.bottom() - settings.bottom()).abs() < 1.);
            for pressed in [true, false] {
                let mut input = egui::RawInput {
                    screen_rect: Some(egui::Rect::from_min_size(
                        egui::Pos2::ZERO,
                        egui::vec2(MIN_SIZE.x, 760.),
                    )),
                    events: vec![
                        egui::Event::PointerMoved(center),
                        egui::Event::PointerButton {
                            pos: center,
                            button: egui::PointerButton::Primary,
                            pressed,
                            modifiers: Default::default(),
                        },
                    ],
                    ..Default::default()
                };
                input
                    .viewports
                    .get_mut(&egui::ViewportId::ROOT)
                    .unwrap()
                    .native_pixels_per_point = Some(scale);
                let _ = ctx.run(input, |ctx| app.draw(ctx));
            }
            assert_eq!(app.settings.theme, next);
        }
    }
}

#[test]
fn settings_tabs_have_hover_feedback() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    for theme in ["dark", "light"] {
        app.settings.theme = theme.into();
        app.dialog = Some(options::Dialog::new(&app.settings));
        let out = settings_frame(&mut app, &ctx, 838., 1.25, egui::Pos2::ZERO);
        for label in ["Компоненты и диагностика", "Основные"] {
            let button = button_rect(&out, label);
            let hover = settings_frame(&mut app, &ctx, 838., 1.25, button.rect.center());
            assert_ne!(
                button.fill,
                button_rect(&hover, label).fill,
                "{theme} {label}"
            );
        }
    }
}

#[test]
fn settings_actions_have_matching_corners_and_height() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    app.dialog = Some(options::Dialog::new(&app.settings));
    let out = settings_frame(&mut app, &ctx, 838., 1.25, egui::Pos2::ZERO);
    let cancel = button_rect(&out, "Отмена");
    let save = button_rect(&out, "Сохранить");
    assert_eq!(save.corner_radius, cancel.corner_radius);
    assert!((save.rect.height() - cancel.rect.height()).abs() < 1.);
}

#[test]
fn settings_fit_without_a_horizontal_bar() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    let mut rt = Runtime::default();
    rt.report.insert(
        "ffmpeg".into(),
        format!("8.1.1 · В системе · {}", "Folder".repeat(60)),
    );
    app.runtime = Some(rt);
    for tab in [0, 1] {
        let mut d = options::Dialog::new(&app.settings);
        d.tab = tab;
        app.dialog = Some(d);
        for width in [838., MIN_SIZE.x] {
            for scale in [1.25, 1., 1.5, 2.] {
                let out = settings_frame(&mut app, &ctx, width, scale, egui::Pos2::ZERO);
                let save = button_rect(&out, "Сохранить");
                for s in &out.shapes {
                    if let egui::Shape::Rect(r) = &s.shape {
                        let rect = r.rect;
                        assert!(
                            !(rect.width() > 400.
                                && rect.height() < 14.
                                && (rect.bottom() - save.rect.bottom()).abs() < 10.),
                            "bar over save {rect:?} at {width} {scale} tab {tab}"
                        );
                    }
                }
            }
        }
    }
}

#[test]
fn checked_settings_use_the_theme_accent() {
    let ctx = Context::default();
    let mut app = App::new(&ctx, Settings::from_json(Value::Null), None, true);
    for theme in ["dark", "light"] {
        app.settings.theme = theme.into();
        app.dialog = Some(options::Dialog::new(&app.settings));
        let out = settings_frame(&mut app, &ctx, 838., 1.25, egui::Pos2::ZERO);
        let blue = button_rect(&out, "Сохранить").fill;
        let checked = out
            .shapes
            .iter()
            .filter(|s| {
                matches!(&s.shape, egui::Shape::Rect(r)
                if r.fill == blue && r.rect.width() < 25. && r.rect.width() == r.rect.height())
            })
            .count();
        assert_eq!(checked, 2);
    }
}
