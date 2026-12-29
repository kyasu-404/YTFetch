use super::releases::{asset, download, stable_tag};
use crate::{
    Task, data,
    media::{digest, write_json},
    process,
};
use anyhow::{Context, Result, bail, ensure};
use chrono::Utc;
use serde_json::{Value, json};
use std::{
    env, fs, io,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    path::Path,
    process::Child,
    thread,
    time::Duration,
};
use windows_sys::Win32::{
    Foundation::{ERROR_ALREADY_EXISTS, GetLastError, WAIT_OBJECT_0, WAIT_TIMEOUT},
    System::Threading::{
        CreateEventW, EVENT_MODIFY_STATE, OpenEventW, SetEvent, WaitForMultipleObjects,
        WaitForSingleObject,
    },
};

const COOLDOWN: i64 = 24 * 60 * 60;
const ATTEMPT: &str = "attempt.json";
const TAG: &str = concat!("v", env!("CARGO_PKG_VERSION"));

fn record(dir: &Path, tag: &str, status: &str, reason: &str) -> Result<()> {
    write_json(
        &dir.join(ATTEMPT),
        &json!({
            "tag": tag, "time": Utc::now().timestamp(), "status": status, "reason": reason,
        }),
    )
}

fn auto_allowed(dir: &Path, tag: &str, now: i64) -> Result<()> {
    let path = dir.join(ATTEMPT);
    if path.try_exists()? {
        let last: Value = serde_json::from_slice(&fs::read(path)?)?;
        if last["tag"] == tag
            && last["status"] != "installed"
            && let Some(time) = last["time"].as_i64()
            && (0..COOLDOWN).contains(&now.saturating_sub(time))
        {
            bail!("Повторная автоустановка {tag} отложена на сутки. Можно установить вручную.");
        }
    }
    Ok(())
}

// A session-local, one-shot event has no stale marker file to accidentally
// accept. The updater owns it until the GUI has presented a frame or exited.
fn event_name(pid: u32) -> Vec<u16> {
    format!("Local\\YTFetch-ready-{pid}\0")
        .encode_utf16()
        .collect()
}

pub struct GuiStartup(OwnedHandle);

impl GuiStartup {
    pub fn open(parent: u32) -> Result<Self> {
        // SAFETY: name is NUL-terminated and the successful handle is owned once.
        unsafe {
            let event = OpenEventW(EVENT_MODIFY_STATE, 0, event_name(parent).as_ptr());
            if event.is_null() {
                return Err(io::Error::last_os_error().into());
            }
            Ok(Self(OwnedHandle::from_raw_handle(event)))
        }
    }

    pub fn ready(self) -> bool {
        // SAFETY: self owns this event for the entire call.
        unsafe { SetEvent(self.0.as_raw_handle()) != 0 }
    }
}

fn create_event(pid: u32) -> Result<OwnedHandle> {
    // SAFETY: default security, NUL-terminated name, non-inheritable handle.
    unsafe {
        let event = CreateEventW(std::ptr::null(), 0, 0, event_name(pid).as_ptr());
        if event.is_null() {
            return Err(io::Error::last_os_error().into());
        }
        let event = OwnedHandle::from_raw_handle(event);
        ensure!(
            GetLastError() != ERROR_ALREADY_EXISTS,
            "Проверка запуска уже выполняется."
        );
        Ok(event)
    }
}

fn wait_gui(child: &mut Child, ready: &OwnedHandle, timeout_ms: u32) -> Result<()> {
    let handles = [child.as_raw_handle(), ready.as_raw_handle()];
    // SAFETY: both handles remain owned and open throughout the waits.
    let signal = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, timeout_ms) };
    if signal == WAIT_OBJECT_0 + 1
        && unsafe { WaitForSingleObject(handles[0], 750) } == WAIT_TIMEOUT
    {
        return Ok(());
    }
    // Windows cannot replace a running executable, including a hung GUI.
    let _ = child.kill();
    let _ = child.wait();
    if signal == WAIT_TIMEOUT {
        bail!("Новая версия не успела открыть окно YTFetch.");
    }
    bail!("Сбой запуска окна новой версии YTFetch.");
}

fn launch_gui(exe: &Path) -> Result<()> {
    let pid = std::process::id();
    let ready = create_event(pid)?;
    let mut child = process::command(exe)
        .current_dir(exe.parent().unwrap())
        .arg("--update-parent")
        .arg(pid.to_string())
        .spawn()?;
    wait_gui(&mut child, &ready, 45_000)
}

fn named(path: &Path, name: &str) -> bool {
    path.file_name()
        .and_then(|s| s.to_str())
        .is_some_and(|s| s.eq_ignore_ascii_case(name))
}

fn launch(exe: &Path, args: &[&str]) -> Result<()> {
    // Must outlive this process, so do not attach the new instance to our job.
    process::command(exe)
        .current_dir(exe.parent().unwrap())
        .env("PYINSTALLER_RESET_ENVIRONMENT", "1")
        .args(args)
        .spawn()?;
    Ok(())
}

fn check(exe: &Path, task: &Task) -> bool {
    process::run(
        process::command(exe)
            .current_dir(exe.parent().unwrap())
            .arg("--smoke-test"),
        45,
        task,
    )
    .is_ok_and(|o| o.status.success())
}

fn cleanup(dir: &Path) {
    for name in ["next.exe", "verified.tmp"] {
        let _ = fs::remove_file(dir.join(name));
    }
}

pub fn cleanup_stale() {
    cleanup(&data().join("updates"));
}

pub(super) fn stage_auto(release: &Value, task: &Task) -> Result<()> {
    // Also cover legacy callers and failures to persist the attempt itself.
    ensure!(
        !env::args_os().any(|arg| arg == "--rolled-back"),
        "Автоустановка приостановлена после отката."
    );
    let tag = stable_tag(release).context("Ожидается стабильный выпуск YTFetch.")?;
    auto_allowed(&data().join("updates"), tag, Utc::now().timestamp())?;
    stage(release, task)
}

pub fn stage(release: &Value, task: &Task) -> Result<()> {
    ensure!(
        named(&env::current_exe()?, "YTFetch.exe"),
        "Для обновления используйте сборку с именем YTFetch.exe."
    );
    let dir = data().join("updates");
    fs::create_dir_all(&dir)?;
    let tag = stable_tag(release).context("Ожидается стабильный выпуск YTFetch.")?;
    let result = stage_in(&dir, release, tag, task);
    if let Err(e) = &result
        && !task.cancelled()
    {
        let _ = record(&dir, tag, "failed", &crate::friendly(e));
    }
    result
}

fn stage_in(dir: &Path, release: &Value, tag: &str, task: &Task) -> Result<()> {
    let next = dir.join("next.exe");
    let _ = fs::remove_file(&next);
    download(asset(release, "YTFetch.exe")?, &next, task)?;
    if !check(&next, task) {
        let _ = fs::remove_file(&next);
        task.check()?;
        bail!("Новая сборка не прошла проверку запуска.");
    }
    task.seal()?;
    record(dir, tag, "pending", "")?;
    launch(&next, &["--apply-update"])
}

fn replace(src: &Path, dst: &Path, attempts: usize) -> io::Result<()> {
    for _ in 1..attempts {
        match fs::rename(src, dst) {
            Err(e) if matches!(e.raw_os_error(), Some(5 | 32 | 33)) => {
                thread::sleep(Duration::from_millis(200))
            }
            result => return result,
        }
    }
    fs::rename(src, dst)
}

pub fn apply() -> Result<()> {
    apply_from(&env::current_exe()?, 150, launch_gui, launch)
}

fn apply_from(
    me: &Path,
    unlock_attempts: usize,
    launch_gui: impl FnOnce(&Path) -> Result<()>,
    mut launch: impl FnMut(&Path, &[&str]) -> Result<()>,
) -> Result<()> {
    let bad = "Неверный путь обновления YTFetch.";
    let dir = me.parent().context(bad)?;
    let data = dir.parent().context(bad)?;
    ensure!(
        named(me, "next.exe") && named(dir, "updates") && named(data, "data"),
        bad
    );
    let target = data.parent().context(bad)?.join("YTFetch.exe");
    let backup = dir.join("previous.exe");
    let candidate = dir.join("verified.tmp");
    let task = Task::default();
    let prepare = || -> Result<()> {
        // 1.3.1 starts next.exe directly, without writing any attempt state.
        record(dir, TAG, "pending", "")?;
        if candidate.try_exists()? {
            fs::remove_file(&candidate)?;
        }
        fs::copy(me, &candidate)?;
        ensure!(
            digest(me, &task)? == digest(&candidate, &task)?,
            "Ошибка проверки новой версии."
        );
        replace(&target, &backup, unlock_attempts)?;
        Ok(())
    };
    if let Err(e) = prepare() {
        let _ = fs::remove_file(&candidate);
        let _ = record(dir, TAG, "failed", &crate::friendly(&e));
        if target.is_file() {
            // Older versions cannot read attempt.json, but --rolled-back
            // suppresses their otherwise immediate automatic retry.
            let _ = launch(&target, &["--rolled-back"]);
        }
        return Err(e);
    }
    let activate = || -> Result<()> {
        replace(&candidate, &target, 60)?;
        launch_gui(&target)
    };
    if let Err(e) = activate() {
        let _ = fs::remove_file(&candidate);
        let _ = record(dir, TAG, "failed", &crate::friendly(&e));
        replace(&backup, &target, 100).context(
            "Не удалось восстановить YTFetch. Предыдущая сборка сохранена в data/updates/previous.exe.",
        )?;
        launch(&target, &["--rolled-back"])?;
        return Err(e);
    }
    let _ = record(dir, TAG, "installed", "");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(windows)]
    #[test]
    fn retry_survives_a_transient_windows_lock() -> Result<()> {
        use std::os::windows::fs::OpenOptionsExt;
        let t = tempfile::tempdir()?;
        let src = t.path().join("candidate");
        let dst = t.path().join("installed");
        fs::write(&src, b"new")?;
        fs::write(&dst, b"old")?;
        let lock = fs::File::options().read(true).share_mode(0).open(&src)?;
        assert!(replace(&src, &dst, 1).is_err());
        assert_eq!(fs::read(&dst)?, b"old");
        let unlock = thread::spawn(move || {
            thread::sleep(Duration::from_millis(75));
            drop(lock);
        });
        replace(&src, &dst, 15)?;
        unlock.join().unwrap();
        assert_eq!(fs::read(&dst)?, b"new");
        Ok(())
    }

    #[test]
    fn gui_is_launched_once_or_the_original_is_restored() -> Result<()> {
        for success in [true, false] {
            let t = tempfile::tempdir()?;
            let dir = t.path().join("Data/Updates");
            fs::create_dir_all(&dir)?;
            let target = t.path().join("YTFetch.exe");
            let me = dir.join("Next.exe");
            fs::write(&target, b"old")?;
            fs::write(&me, b"new")?;
            let settings = dir.parent().unwrap().join("settings.json");
            let legacy = br#"{"auto_install":true,"dark":true,"mode":"local","last":1}"#;
            fs::write(&settings, legacy)?;
            let mut launches = Vec::new();
            let mut tried = false;
            let result = apply_from(
                &me,
                1,
                |exe| {
                    tried = true;
                    assert_eq!(fs::read(exe)?, b"new");
                    ensure!(success, "GUI failed");
                    Ok(())
                },
                |exe, args| {
                    launches.push((fs::read(exe)?, args.join(" ")));
                    Ok(())
                },
            );
            assert!(tried);
            assert_eq!(result.is_ok(), success);
            assert!(!dir.join("verified.tmp").exists());
            assert_eq!(fs::read(settings)?, legacy);
            assert_eq!(fs::read(&target)?, if success { b"new" } else { b"old" });
            if success {
                assert!(launches.is_empty());
                assert_eq!(fs::read(dir.join("previous.exe"))?, b"old");
            } else {
                assert_eq!(launches, [(b"old".to_vec(), "--rolled-back".to_owned())]);
            }
            fs::write(dir.join("verified.tmp"), b"stale")?;
            cleanup(&dir);
            assert!(!me.exists() && !dir.join("verified.tmp").exists());
            assert_eq!(
                auto_allowed(&dir, TAG, Utc::now().timestamp()).is_ok(),
                success
            );
        }
        Ok(())
    }

    #[test]
    fn failed_replacement_suppresses_legacy_restart_loop_and_expires() -> Result<()> {
        use std::os::windows::fs::OpenOptionsExt;
        let t = tempfile::tempdir()?;
        let dir = t.path().join("data/updates");
        fs::create_dir_all(&dir)?;
        let target = t.path().join("YTFetch.exe");
        let me = dir.join("next.exe");
        fs::write(&target, b"old")?;
        fs::write(&me, b"new")?;
        let lock = fs::File::options().read(true).share_mode(0).open(&target)?;
        let mut relaunched = false;
        let result = apply_from(
            &me,
            1,
            |_| panic!(),
            |exe, args| {
                assert_eq!(exe, target);
                assert_eq!(args, ["--rolled-back"]);
                relaunched = true;
                Ok(())
            },
        );
        drop(lock);
        assert!(result.is_err() && relaunched);
        assert_eq!(fs::read(&target)?, b"old");
        let attempt: Value = serde_json::from_slice(&fs::read(dir.join(ATTEMPT))?)?;
        assert_eq!(attempt["status"], "failed");
        let now = attempt["time"].as_i64().unwrap();
        assert!(auto_allowed(&dir, TAG, now + COOLDOWN - 1).is_err());
        auto_allowed(&dir, TAG, now + COOLDOWN)?;
        auto_allowed(&dir, "v99.0.0", now)?;
        record(&dir, TAG, "pending", "")?;
        assert!(auto_allowed(&dir, TAG, Utc::now().timestamp()).is_err());
        Ok(())
    }

    #[test]
    fn simulated_gui_child() {
        let Ok(mode) = env::var("YTFETCH_TEST_GUI") else {
            return;
        };
        if mode == "ready" || mode == "crash" {
            let parent = env::var("YTFETCH_TEST_PARENT").unwrap().parse().unwrap();
            assert!(GuiStartup::open(parent).unwrap().ready());
        }
        if mode == "hang" || mode == "ready" {
            thread::sleep(Duration::from_secs(30));
        }
        std::process::exit(1);
    }

    #[test]
    fn native_handshake_rejects_context_error_crash_and_timeout() -> Result<()> {
        let pid = std::process::id();
        for mode in ["corrupt", "context", "crash", "hang", "ready"] {
            let t = tempfile::tempdir()?;
            let dir = t.path().join("data/updates");
            fs::create_dir_all(&dir)?;
            let target = t.path().join("YTFetch.exe");
            let me = dir.join("next.exe");
            fs::write(&target, b"old")?;
            fs::write(&me, b"new")?;
            let probe = |exe: &Path| {
                if mode == "corrupt" {
                    return launch_gui(exe);
                }
                let event = create_event(pid)?;
                let mut child = process::command(&env::current_exe()?)
                    .args(["--exact", "runtime::updater::tests::simulated_gui_child"])
                    .env("YTFETCH_TEST_GUI", mode)
                    .env("YTFETCH_TEST_PARENT", pid.to_string())
                    .spawn()?;
                let result = wait_gui(&mut child, &event, if mode == "hang" { 200 } else { 5000 });
                let alive = child.try_wait()?.is_none();
                if alive {
                    child.kill()?;
                    child.wait()?;
                }
                assert_eq!(alive, mode == "ready", "{mode}");
                result
            };
            let result = apply_from(&me, 1, probe, |_, _| Ok(()));
            assert_eq!(result.is_ok(), mode == "ready", "{mode}: {result:?}");
            assert_eq!(
                fs::read(&target)?,
                if mode == "ready" { b"new" } else { b"old" }
            );
            if mode == "hang" {
                assert!(result.unwrap_err().to_string().contains("не успела"));
            }
        }
        Ok(())
    }

    #[test]
    fn apply_requires_the_staged_location() -> Result<()> {
        let t = tempfile::tempdir()?;
        let me = t.path().join("next.exe");
        fs::write(&me, b"fake")?;
        assert!(apply_from(&me, 1, |_| panic!(), |_, _| panic!()).is_err());
        Ok(())
    }
}
