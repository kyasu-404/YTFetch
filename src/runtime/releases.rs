use crate::{
    Task, data,
    media::{digest, write_json},
};
use anyhow::{Context, Result, bail, ensure};
use chrono::{Local, TimeZone};
use regex::Regex;
use reqwest::{blocking::Client, header::HeaderMap, redirect::Policy};
use serde_json::{Value, json};
use std::{
    env, fmt,
    io::{Read, Write},
    path::Path,
    sync::{LazyLock, mpsc},
    time::Duration,
};
use url::Url;

pub(super) const REPO: &str = "kyasu-404/YTFetch";
const AGENT: &str = concat!("YTFetch/", env!("CARGO_PKG_VERSION"));

// Component tags follow different schemes. Only YTFetch uses exact stable tags.
pub(super) fn stable_tag(release: &Value) -> Option<&str> {
    static STABLE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$").unwrap()
    });
    let tag = release["tag_name"].as_str()?;
    (release["draft"] != true && release["prerelease"] != true && STABLE.is_match(tag))
        .then_some(tag)
}

pub(super) fn version(s: &str) -> Result<Vec<u64>> {
    static RE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^v?([0-9]+(?:\.[0-9]+){1,3})(?:$|[+\-.\s_])").unwrap());
    let captures = RE
        .captures(s.trim())
        .with_context(|| format!("Неизвестная версия: {:.32}", s))?;
    let mut parts = captures[1]
        .split('.')
        .map(str::parse)
        .collect::<Result<Vec<_>, _>>()?;
    while parts.len() > 1 && parts.last() == Some(&0) {
        parts.pop();
    }
    Ok(parts)
}

#[derive(Debug)]
pub(super) struct RateLimited {
    until: i64,
    code: u16,
}

impl fmt::Display for RateLimited {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let when = Local
            .timestamp_opt(self.until, 0)
            .single()
            .unwrap_or_else(Local::now);
        write!(
            f,
            "Исчерпан лимит запросов GitHub (HTTP {}). Повторите проверку после {}.",
            self.code,
            when.format("%d.%m %H:%M:%S")
        )
    }
}
impl std::error::Error for RateLimited {}

fn retry_time(code: u16, h: &HeaderMap, now: i64) -> Option<i64> {
    let exhausted = h.get("x-ratelimit-remaining").is_some_and(|s| s == "0");
    if code != 429 && !(code == 403 && (exhausted || h.contains_key("retry-after"))) {
        return None;
    }
    let number = |key: &str| h.get(key)?.to_str().ok()?.parse::<i64>().ok();
    let reset = if exhausted {
        number("x-ratelimit-reset")
    } else {
        None
    };
    let retry = number("retry-after").and_then(|seconds| now.checked_add(seconds));
    Some(
        [reset, retry]
            .into_iter()
            .flatten()
            .filter(|t| now < *t && *t <= now + 86400)
            .max()
            .unwrap_or(now + 60),
    )
}

fn check_cache(path: &Path, now: i64) -> Result<()> {
    let state: Value = super::read(path);
    if let (Some(code @ (403 | 429)), Some(until)) =
        (state["code"].as_u64(), state["until"].as_i64())
        && now < until
        && until <= now + 86400
    {
        return Err(RateLimited {
            until,
            code: code as u16,
        }
        .into());
    }
    Ok(())
}

// A stalled blocking socket must not hold the setup lock or a staging file
// after cancellation. Only the network reader may outlive the operation.
fn receive<T>(rx: &mpsc::Receiver<T>, task: &Task) -> Result<T> {
    loop {
        task.check()?;
        match rx.recv_timeout(Duration::from_millis(75)) {
            Ok(value) => {
                task.check()?;
                return Ok(value);
            }
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
            Err(mpsc::RecvTimeoutError::Disconnected) => bail!("Загрузка прервана."),
        }
    }
}

fn request<T: Send + 'static>(
    task: &Task,
    work: impl FnOnce() -> reqwest::Result<T> + Send + 'static,
) -> Result<T> {
    task.check()?;
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(work());
    });
    Ok(receive(&rx, task)?.map_err(reqwest::Error::without_url)?)
}

pub(super) fn latest(repo: &str, task: &Task) -> Result<Value> {
    task.check()?;
    let token = ["GITHUB_TOKEN", "GH_TOKEN"]
        .into_iter()
        .filter_map(|k| env::var(k).ok())
        .find(|s| !s.is_empty());
    let cache = data().join("cache").join(if token.is_some() {
        "github-auth.json"
    } else {
        "github-public.json"
    });
    check_cache(&cache, Local::now().timestamp())?;
    // Only the API request may include credentials. Never forward them to asset hosts.
    let client = Client::builder()
        .user_agent(AGENT)
        .timeout(Duration::from_secs(10))
        .redirect(Policy::none())
        .build()?;
    let mut req = client.get(format!(
        "https://api.github.com/repos/{repo}/releases/latest"
    ));
    if let Some(token) = token {
        req = req.bearer_auth(token);
    }
    let response = request(task, move || req.send())?;
    let code = response.status().as_u16();
    if let Some(until) = retry_time(code, response.headers(), Local::now().timestamp()) {
        let _ = write_json(&cache, &json!({"until":until,"code":code}));
        return Err(RateLimited { until, code }.into());
    }
    if code == 404 && repo == REPO {
        return Ok(Value::Null);
    }
    ensure!(response.status().is_success(), "HTTP {code}");
    let release: Value = request(task, move || response.json())?;
    ensure!(release.is_object(), "Некорректный ответ GitHub API.");
    Ok(release)
}

pub(super) fn asset(release: &Value, name: &str) -> Result<(String, String)> {
    let items = release["assets"]
        .as_array()
        .context("Некорректное описание релиза.")?;
    for item in items {
        if item["name"] != name {
            continue;
        }
        let digest = item["digest"]
            .as_str()
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase();
        if let (Some(hash), Some(url)) = (
            digest.strip_prefix("sha256:"),
            item["browser_download_url"].as_str(),
        ) && hash.len() == 64
            && hash.bytes().all(|c| c.is_ascii_hexdigit())
        {
            return Ok((url.to_owned(), hash.to_owned()));
        }
    }
    bail!("Нет проверяемого файла релиза: {name}")
}

fn allowed(url: &Url, redirect: bool) -> bool {
    let host = url.host_str().unwrap_or_default();
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && (matches!(host, "github.com" | "codeload.github.com")
            || (redirect && host.ends_with(".githubusercontent.com")))
}

pub(super) fn download((url, sha): (String, String), path: &Path, task: &Task) -> Result<()> {
    task.check()?;
    let url = Url::parse(&url)?;
    ensure!(allowed(&url, false), "Неизвестный источник файла.");
    let policy = Policy::custom(|hop| {
        if hop.previous().len() >= 10 || !allowed(hop.url(), true) {
            hop.error("Недопустимый редирект при загрузке файла.")
        } else {
            hop.follow()
        }
    });
    let client = Client::builder()
        .user_agent(AGENT)
        .redirect(policy)
        .connect_timeout(Duration::from_secs(30))
        .timeout(Duration::from_secs(30))
        .build()?;
    let response = request(task, move || client.get(url).send())?;
    ensure!(
        allowed(response.url(), true),
        "Неизвестный источник файла после перенаправления."
    );
    ensure!(
        response.status().is_success(),
        "HTTP {}",
        response.status().as_u16()
    );
    let size = response.content_length();
    save(response, size, &sha, path, task)
}

fn save(
    mut source: impl Read + Send + 'static,
    size: Option<u64>,
    expected: &str,
    path: &Path,
    task: &Task,
) -> Result<()> {
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let mut file =
        tempfile::NamedTempFile::new_in(path.parent().context("Нет каталога для загрузки.")?)?;
    let (tx, rx) = mpsc::sync_channel(2);
    std::thread::spawn(move || {
        loop {
            let mut buffer = vec![0; 64 * 1024];
            let chunk = source.read(&mut buffer).map(|n| {
                buffer.truncate(n);
                buffer
            });
            let eof = !chunk.as_ref().is_ok_and(|buf| !buf.is_empty());
            if tx.send(chunk).is_err() || eof {
                break;
            }
        }
    });
    let mut seen = None;
    let mut bytes = 0u64;
    loop {
        let buffer = receive(&rx, task)??;
        if buffer.is_empty() {
            break;
        }
        file.write_all(&buffer)?;
        bytes += buffer.len() as u64;
        if let Some(total) = size.filter(|t| *t > 0) {
            let percent = (bytes.saturating_mul(100) / total).min(100);
            if seen != Some(percent) {
                task.status(format!("Загрузка {name} · {percent}%"));
                seen = Some(percent);
            }
        }
    }
    file.flush()?;
    ensure!(
        digest(file.path(), task)?.eq_ignore_ascii_case(expected),
        "SHA-256 не совпадает: {name}"
    );
    task.check()?;
    file.persist_noclobber(path)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, io};

    #[test]
    fn app_updates_only_accept_exact_stable_tags() {
        for tag in ["v2.0.0-rc.1", "v2.0.1+build", "v02.1.0", "v1.2", "2.0.0"] {
            assert!(stable_tag(&json!({"tag_name": tag})).is_none());
        }
        let mut release = json!({"tag_name": "v2.0.1"});
        assert_eq!(stable_tag(&release), Some("v2.0.1"));
        for field in ["draft", "prerelease"] {
            release[field] = true.into();
            assert!(stable_tag(&release).is_none());
            release[field] = false.into();
        }
    }

    #[test]
    fn versions_ignore_trailing_zeros_and_build_labels() -> Result<()> {
        assert_eq!(version(" v1.2.0+build ")?, [1, 2]);
        assert_eq!(version("6.0-full_build")?, version("6.0.0")?);
        assert!(version("2026.03.17")? > version("2026.2.28")?);
        assert!(version("6.1")? > version("6.0.99")?);
        for bad in [".", "1", "unknown", "1.2rc3"] {
            assert!(version(bad).is_err());
        }
        Ok(())
    }

    #[test]
    fn retry_after_and_rate_limit_reset_share_a_bounded_deadline() {
        let mut h = HeaderMap::new();
        assert_eq!(retry_time(403, &h, 1000), None);
        assert_eq!(retry_time(429, &h, 1000), Some(1060));
        h.insert("Retry-After", "120".parse().unwrap());
        assert_eq!(retry_time(429, &h, 1000), Some(1120));
        h.insert("X-RateLimit-Remaining", "0".parse().unwrap());
        h.insert("X-RateLimit-Reset", "1500".parse().unwrap());
        assert_eq!(retry_time(403, &h, 1000), Some(1500));
        assert_eq!(retry_time(500, &h, 1000), None);
        h.insert("X-RateLimit-Reset", "999999".parse().unwrap());
        assert_eq!(retry_time(403, &h, 1000), Some(1120));
    }

    #[test]
    fn cache_pauses_public_checks_until_reset() -> Result<()> {
        let t = tempfile::tempdir()?;
        let p = t.path().join("github-public.json");
        fs::write(&p, r#"{"until":1500,"code":403}"#)?;
        assert!(
            check_cache(&p, 1000)
                .unwrap_err()
                .to_string()
                .contains("HTTP 403")
        );
        check_cache(&p, 1500)?;
        fs::write(&p, "\u{feff}{\"until\":1500,\"code\":429}")?;
        assert!(check_cache(&p, 1000).unwrap_err().is::<RateLimited>());
        fs::write(&p, "[1,2,3]")?;
        check_cache(&p, 1000)?;
        Ok(())
    }

    #[test]
    fn files_require_a_digest_and_an_allowed_origin_at_each_hop() -> Result<()> {
        for url in [
            "http://github.com/x",
            "https://github.com.invalid/x",
            "https://user@github.com/x",
            "https://evilgithubusercontent.com/x",
        ] {
            assert!(!allowed(&Url::parse(url)?, true));
        }
        let redirect = Url::parse("https://objects.githubusercontent.com/x")?;
        assert!(allowed(&redirect, true));
        assert!(!allowed(&redirect, false));
        assert!(allowed(&Url::parse("https://github.com/x")?, false));
        let mut release =
            json!({"assets":[{"name":"test","browser_download_url":"https://github.com/x"}]});
        assert!(asset(&release, "test").is_err());
        release["assets"][0]["digest"] = format!("sha256:{}", "a".repeat(64)).into();
        assert_eq!(asset(&release, "test")?.1, "a".repeat(64));
        Ok(())
    }

    #[test]
    fn setup_cancel_drops_staging_even_while_network_read_is_stalled() -> Result<()> {
        struct Stalled(Task, mpsc::Receiver<()>);
        impl Read for Stalled {
            fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
                self.0.cancel();
                let _ = self.1.recv_timeout(Duration::from_secs(5));
                Ok(0)
            }
        }
        let dir = tempfile::tempdir()?;
        let task = Task::default();
        let (resume, wait) = mpsc::channel();
        let path = dir.path().join("package.zip");
        let err = save(Stalled(task.clone(), wait), None, "", &path, &task).unwrap_err();
        assert!(err.to_string().contains("отменена"));
        assert_eq!(fs::read_dir(dir.path())?.count(), 0);
        resume.send(())?;
        Ok(())
    }

    #[test]
    fn only_a_complete_verified_download_is_published() -> Result<()> {
        struct Broken;
        impl io::Read for Broken {
            fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
                Err(io::Error::other("dropped"))
            }
        }
        let t = tempfile::tempdir()?;
        let path = t.path().join("test.zip");
        let sha = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
        let task = Task::default();
        assert!(save(Broken, None, sha, &path, &task).is_err());
        assert!(save(&b"bad"[..], Some(3), sha, &path, &task).is_err());
        assert_eq!(fs::read_dir(t.path())?.count(), 0);
        save(&b"abc"[..], Some(3), sha, &path, &task)?;
        assert_eq!(fs::read(&path)?, b"abc");
        assert!(save(&b"abc"[..], None, sha, &path, &task).is_err());
        assert_eq!(fs::read(&path)?, b"abc");
        Ok(())
    }
}
