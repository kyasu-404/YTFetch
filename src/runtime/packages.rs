use super::releases::{asset, download, latest, version};
use crate::{Task, data, media::digest, process};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashSet},
    fs,
    io::{Read, Write},
    path::{Path, PathBuf},
};
use tempfile::{Builder, TempDir};
use zip::ZipArchive;

pub(super) type Db = BTreeMap<String, Value>;
pub(super) const BG: &str = "Brainicism/bgutil-ytdlp-pot-provider";
pub(super) const PAIR: &str = "2.0.2";
pub(super) const PLUGIN: &str = "bgutil-ytdlp-pot-provider.zip";
pub(super) const PLUGIN_HASH: &str =
    "a26b980bf6d8e8400d8f21445daa4d8381bf6183d20f0be309391f86b31e27ef";
const SERVER_HASH: &str = "df68ee6210e4960757bceae298927fb2ebd4d5cd9d390f9ff3a8287b0d2d1054";
pub(super) const REPOS: [(&str, &str); 4] = [
    ("deno", "denoland/deno"),
    ("yt-dlp", "yt-dlp/yt-dlp"),
    ("ffmpeg", "GyanD/codexffmpeg"),
    ("server", BG),
];

pub(super) fn files(key: &str) -> &'static [&'static str] {
    match key {
        "deno" => &["deno.exe"],
        "yt-dlp" => &["yt-dlp.exe"],
        "ffmpeg" => &["ffmpeg.exe", "ffprobe.exe"],
        "plugin" => &[PLUGIN],
        "server" => &[
            "src/main.ts",
            "src/utils.ts",
            "src/session_manager.ts",
            "package.json",
            "deno.lock",
            "deno.json",
        ],
        _ => unreachable!(),
    }
}

pub(super) fn verified(root: &Path, key: &str, entry: &Value, task: &Task) -> Option<PathBuf> {
    let dir = root.join(entry["path"].as_str()?);
    let canonical = dir.canonicalize().ok()?;
    if !canonical.starts_with(root.canonicalize().ok()?)
        || (matches!(key, "plugin" | "server") && entry["version"] != PAIR)
    {
        return None;
    }
    for &file in files(key) {
        let path = dir.join(file);
        if !path.canonicalize().ok()?.starts_with(&canonical)
            || digest(&path, task).ok()? != entry["hashes"][file].as_str()?
        {
            return None;
        }
    }
    Some(dir)
}

pub(super) fn prune(root: &Path, active: &Db, previous: &Db) {
    let Ok(real_root) = root.canonicalize() else {
        return;
    };
    let keep: HashSet<_> = active
        .values()
        .chain(previous.values())
        .filter_map(|entry| root.join(entry["path"].as_str()?).canonicalize().ok())
        .collect();
    for dir in ["bin", "plugins", "bgutil"] {
        let parent = root.join(dir);
        if parent.canonicalize().ok().as_deref() != Some(&real_root.join(dir)) {
            continue;
        }
        let Ok(entries) = fs::read_dir(parent) else {
            continue;
        };
        for item in entries.flatten() {
            if item.file_type().is_ok_and(|f| f.is_dir())
                && let Ok(real) = item.path().canonicalize()
                && real.parent() == Some(&real_root.join(dir))
                && !keep.contains(&real)
            {
                let _ = fs::remove_dir_all(item.path());
            }
        }
    }
}

// Archive names are never used as destination paths. Only copy the fixed set above.
fn extract(path: &Path, key: &str, folder: &Path, task: &Task) -> Result<()> {
    let mut archive = ZipArchive::new(fs::File::open(path)?)?;
    let mut buf = vec![0; 128 * 1024];
    for &file in files(key) {
        let server_path = format!("bgutil-ytdlp-pot-provider-{PAIR}/server/{file}");
        let matches: Vec<_> = archive
            .file_names()
            .filter(|name| {
                if key == "server" {
                    *name == server_path
                } else {
                    !name.ends_with('/') && Path::new(name).file_name() == Some(file.as_ref())
                }
            })
            .take(2)
            .map(str::to_owned)
            .collect();
        let [src] = matches.as_slice() else {
            bail!("Ошибка архива: {file}")
        };
        let mut source = archive.by_name(src)?;
        let dest = folder.join(file);
        fs::create_dir_all(dest.parent().unwrap())?;
        let mut f = fs::File::create_new(dest)?;
        loop {
            task.check()?;
            let n = source.read(&mut buf)?;
            if n == 0 {
                break;
            }
            f.write_all(&buf[..n])?;
        }
    }
    Ok(())
}

fn install_server(folder: &Path, deno: &Path, task: &Task) -> Result<()> {
    let package = folder.join("bgutil.zip");
    download(
        (
            format!("https://codeload.github.com/{BG}/zip/refs/tags/{PAIR}"),
            SERVER_HASH.to_owned(),
        ),
        &package,
        task,
    )?;
    extract(&package, "server", folder, task)?;
    fs::remove_file(package)?;
    task.status("bgutil · установка модулей Deno…");
    let output = process::run(
        process::command(deno).current_dir(folder).args([
            "install",
            "--prod",
            "--node-modules-linker=hoisted",
            "--allow-scripts=npm:canvas",
            "--frozen",
        ]),
        420,
        task,
    )?;
    if !output.status.success() {
        let log = [output.stdout, output.stderr].concat();
        let _ = fs::write(
            data().join("logs/bgutil-install.log"),
            String::from_utf8_lossy(&log[log.len().saturating_sub(16384)..]).as_bytes(),
        );
        bail!("Не удалось установить модули bgutil. Проверьте доступ к npm и GitHub.")
    }
    Ok(())
}

// The caller commits the TempDir only after the installed tools pass their probes.
pub(super) fn install(
    key: &str,
    deno: Option<&Path>,
    release: Option<&Value>,
    task: &Task,
) -> Result<(TempDir, Value)> {
    task.check()?;
    task.status(format!("Установка · {key}"));
    let base = match key {
        "server" => "bgutil",
        "plugin" => "plugins",
        _ => "bin",
    };
    let parent = data().join(base);
    fs::create_dir_all(&parent)?;
    ensure!(
        parent.canonicalize()?.starts_with(data().canonicalize()?),
        "Неверный путь установки."
    );
    let dir = Builder::new()
        .prefix(&format!("{key}-"))
        .rand_bytes(10)
        .tempdir_in(parent)?;
    let folder = dir.path();
    let mut tag = PAIR.to_owned();
    match key {
        "plugin" => download(
            (
                format!("https://github.com/{BG}/releases/download/{PAIR}/{PLUGIN}"),
                PLUGIN_HASH.to_owned(),
            ),
            &folder.join(PLUGIN),
            task,
        )?,
        "server" => install_server(
            folder,
            deno.context("Для установки bgutil требуется Deno.")?,
            task,
        )?,
        _ => {
            let rel = match release {
                Some(rel) => rel,
                None => &latest(REPOS.iter().find(|r| r.0 == key).unwrap().1, task)?,
            };
            tag = rel["tag_name"]
                .as_str()
                .with_context(|| format!("Некорректный ответ GitHub для {key}"))?
                .trim_start_matches('v')
                .to_owned();
            version(&tag)?;
            ensure!(
                tag.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".-+_".contains(&c)),
                "Некорректный тег релиза."
            );
            let name = match key {
                "yt-dlp" => "yt-dlp.exe".to_owned(),
                "deno" => "deno-x86_64-pc-windows-msvc.zip".to_owned(),
                "ffmpeg" => format!("ffmpeg-{tag}-essentials_build.zip"),
                _ => unreachable!(),
            };
            let package = folder.join(&name);
            download(asset(rel, &name)?, &package, task)?;
            if name.ends_with(".zip") {
                extract(&package, key, folder, task)?;
                fs::remove_file(package)?;
            }
        }
    }
    let mut hashes = BTreeMap::new();
    for &file in files(key) {
        hashes.insert(file, digest(&folder.join(file), task)?);
    }
    let path = folder
        .strip_prefix(data())?
        .to_string_lossy()
        .replace('\\', "/");
    Ok((dir, json!({"path":path,"version":tag,"hashes":hashes})))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn hashes_and_location_are_checked_before_reuse() -> Result<()> {
        let t = tempfile::tempdir()?;
        let root = t.path().join("data");
        let p = root.join("bin/deno-current");
        fs::create_dir_all(&p)?;
        let task = Task::default();
        fs::write(p.join("deno.exe"), b"abc")?;
        let mut entry = json!({"path":"bin/deno-current","hashes":{"deno.exe":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}});
        assert_eq!(verified(&root, "deno", &entry, &task), Some(p.clone()));
        fs::write(p.join("deno.exe"), b"bad")?;
        assert!(verified(&root, "deno", &entry, &task).is_none());
        fs::write(t.path().join("deno.exe"), b"abc")?;
        entry["path"] = "..".into();
        assert!(verified(&root, "deno", &entry, &task).is_none());
        Ok(())
    }

    #[test]
    fn prune_retains_active_and_previous_generations() -> Result<()> {
        let t = tempfile::tempdir()?;
        let root = t.path();
        for path in ["bin/keep", "bin/old", "bin/stale", "logs/test"] {
            fs::create_dir_all(root.join(path))?;
        }
        let active = Db::from_iter([("deno".into(), json!({"path":"bin/keep"}))]);
        let old = Db::from_iter([("deno".into(), json!({"path":"bin/old"}))]);
        prune(root, &active, &old);
        assert!(root.join("bin/keep").exists());
        assert!(root.join("bin/old").exists());
        assert!(root.join("logs/test").exists());
        assert!(!root.join("bin/stale").exists());
        Ok(())
    }

    #[test]
    fn extract_only_expected_filenames_and_reject_duplicates() -> Result<()> {
        let t = tempfile::tempdir()?;
        let path = t.path().join("pkg.zip");
        let mut zip = zip::ZipWriter::new(fs::File::create(&path)?);
        use std::io::Write;
        for file in [
            "dir/deno.exe",
            "dir/yt-dlp.exe",
            "other/yt-dlp.exe",
            "ignored",
        ] {
            zip.start_file(file, zip::write::SimpleFileOptions::default())?;
            zip.write_all(b"fixture")?;
        }
        drop(zip.finish()?);
        extract(&path, "deno", t.path(), &Task::default())?;
        assert_eq!(fs::read(t.path().join("deno.exe"))?, b"fixture");
        assert!(!t.path().join("ignored").exists());
        assert!(extract(&path, "yt-dlp", t.path(), &Task::default()).is_err());
        Ok(())
    }
}
