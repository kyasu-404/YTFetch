use super::releases::{asset, download};
use crate::{Task, data, media::digest, process};
use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use std::{env, fs, io, path::Path, thread, time::Duration};

fn named(path: &Path, name: &str) -> bool {
    path.file_name()
        .and_then(|s| s.to_str())
        .is_some_and(|s| s.eq_ignore_ascii_case(name))
}

fn launch(exe: &Path, args: &[&str]) -> Result<()> {
    // Must outlive this process, so do not attach the new instance to our job.
    process::command(exe)
        .current_dir(exe.parent().unwrap())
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

pub fn stage(release: &Value, task: &Task) -> Result<()> {
    ensure!(
        named(&env::current_exe()?, "YTFetch.exe"),
        "Для обновления используйте сборку с именем YTFetch.exe."
    );
    let dir = data().join("updates");
    fs::create_dir_all(&dir)?;
    let next = dir.join("next.exe");
    let _ = fs::remove_file(&next);
    download(asset(release, "YTFetch.exe")?, &next, task)?;
    if !check(&next, task) {
        let _ = fs::remove_file(&next);
        task.check()?;
        bail!("Новая сборка не прошла проверку запуска.");
    }
    task.check()?;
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
    apply_from(
        &env::current_exe()?,
        |path| check(path, &Task::default()),
        launch,
    )
}

fn apply_from(
    me: &Path,
    check: impl FnOnce(&Path) -> bool,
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
        if candidate.try_exists()? {
            fs::remove_file(&candidate)?;
        }
        fs::copy(me, &candidate)?;
        ensure!(
            digest(me, &task)? == digest(&candidate, &task)?,
            "Ошибка проверки новой версии."
        );
        replace(&target, &backup, 150)?;
        Ok(())
    };
    if let Err(e) = prepare() {
        let _ = fs::remove_file(&candidate);
        if target.is_file() {
            let _ = launch(&target, &[]);
        }
        return Err(e);
    }
    let activate = || -> Result<()> {
        replace(&candidate, &target, 60)?;
        ensure!(check(&target), "Сбой запуска новой версии.");
        launch(&target, &[])
    };
    if let Err(e) = activate() {
        let _ = fs::remove_file(&candidate);
        replace(&backup, &target, 100).context(
            "Не удалось восстановить YTFetch. Предыдущая сборка сохранена в data/updates/previous.exe.",
        )?;
        launch(&target, &["--rolled-back"])?;
        return Err(e);
    }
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
    fn bad_smoke_test_restores_the_original() -> Result<()> {
        for success in [true, false] {
            let t = tempfile::tempdir()?;
            let dir = t.path().join("Data/Updates");
            fs::create_dir_all(&dir)?;
            let target = t.path().join("YTFetch.exe");
            let me = dir.join("Next.exe");
            fs::write(&target, b"old")?;
            fs::write(&me, b"new")?;
            let mut launches = Vec::new();
            let result = apply_from(
                &me,
                |exe| success && fs::read(exe).unwrap() == b"new",
                |exe, args| {
                    launches.push((fs::read(exe)?, args.join(" ")));
                    Ok(())
                },
            );
            assert_eq!(result.is_ok(), success);
            assert!(!dir.join("verified.tmp").exists());
            assert_eq!(
                launches,
                [(
                    fs::read(&target)?,
                    if success {
                        "".to_owned()
                    } else {
                        "--rolled-back".to_owned()
                    }
                )]
            );
            assert_eq!(fs::read(&target)?, if success { b"new" } else { b"old" });
            if success {
                assert_eq!(fs::read(dir.join("previous.exe"))?, b"old");
            }
            fs::write(dir.join("verified.tmp"), b"stale")?;
            cleanup(&dir);
            assert!(!me.exists() && !dir.join("verified.tmp").exists());
        }
        Ok(())
    }

    #[test]
    fn apply_requires_the_staged_location() -> Result<()> {
        let t = tempfile::tempdir()?;
        let me = t.path().join("next.exe");
        fs::write(&me, b"fake")?;
        assert!(apply_from(&me, |_| panic!(), |_, _| panic!()).is_err());
        Ok(())
    }
}
