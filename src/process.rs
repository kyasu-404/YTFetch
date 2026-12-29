//! Windows subprocess lifetime, pipe draining and cancellation.
use crate::{Task, data};
use anyhow::{Result, anyhow, bail};
use std::{
    io::{BufRead, BufReader, Read},
    os::windows::{
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::Path,
    process::{Child, ChildStdout, Command, ExitStatus, Output, Stdio},
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::System::{JobObjects::*, Threading::CREATE_NO_WINDOW};

pub fn command(path: &Path) -> Command {
    let mut cmd = Command::new(path);
    let no_proxy = std::env::var("NO_PROXY").unwrap_or_default();
    let mut exceptions: Vec<_> = no_proxy
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    for host in ["127.0.0.1", "localhost"] {
        if !exceptions.contains(&host) {
            exceptions.push(host);
        }
    }
    cmd.creation_flags(CREATE_NO_WINDOW)
        .env_remove("GH_TOKEN")
        .env_remove("GITHUB_TOKEN")
        .stdin(Stdio::null())
        .env("DENO_DIR", data().join("cache/deno"))
        .env("DENO_NO_UPDATE_CHECK", "1")
        .env("DENO_NO_PROMPT", "1")
        .env("npm_config_cache", data().join("cache/npm"))
        .env("NO_COLOR", "1")
        .env("NO_PROXY", exceptions.join(","));
    cmd
}

fn attach(child: &Child) -> Option<OwnedHandle> {
    // SAFETY: the unnamed job is owned exactly once, and the borrowed child
    // handle and fully initialized limits live through the synchronous calls.
    unsafe {
        let raw = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if raw.is_null() {
            return None;
        }
        let handle = OwnedHandle::from_raw_handle(raw);
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            (&raw const info).cast(),
            size_of_val(&info) as u32,
        ) == 0
            || AssignProcessToJobObject(raw, child.as_raw_handle()) == 0
        {
            return None;
        }
        Some(handle)
    }
}

pub struct Managed {
    pub child: Child,
    job: Option<OwnedHandle>,
}
impl Managed {
    pub fn spawn(cmd: &mut Command) -> Result<Self> {
        let child = cmd.spawn()?;
        let job = attach(&child);
        Ok(Self { child, job })
    }
    fn wait(&mut self, tool: &str, seconds: u64, task: &Task) -> Result<ExitStatus> {
        let start = Instant::now();
        loop {
            task.check()?;
            if let Some(code) = self.child.try_wait()? {
                return Ok(code);
            }
            if start.elapsed() >= Duration::from_secs(seconds) {
                bail!("Превышено время ожидания {tool}. Повторите попытку.");
            }
            thread::sleep(Duration::from_millis(40));
        }
    }
}

impl Drop for Managed {
    fn drop(&mut self) {
        if let Some(job) = self.job.take() {
            drop(job);
        } else if matches!(self.child.try_wait(), Ok(None)) {
            let _ = command(Path::new("taskkill.exe"))
                .args(["/F", "/T", "/PID", &self.child.id().to_string()])
                .output();
        }
        if !matches!(self.child.try_wait(), Ok(Some(_))) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

fn capture<T: Send>(
    cmd: &mut Command,
    seconds: u64,
    task: &Task,
    reader: impl FnOnce(ChildStdout) -> Result<T> + Send,
    progress: Option<&(dyn Fn(&str) + Sync)>,
) -> Result<(ExitStatus, T, Vec<u8>)> {
    task.check()?;
    let tool = Path::new(cmd.get_program())
        .file_stem()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned();
    let mut proc = Managed::spawn(cmd.stdout(Stdio::piped()).stderr(Stdio::piped()))?;
    let stdout = proc.child.stdout.take().unwrap();
    let stderr = proc.child.stderr.take().unwrap();
    thread::scope(|scope| {
        let out = scope.spawn(move || reader(stdout));
        let err = scope.spawn(move || read_pipe(stderr, progress));
        let status = proc.wait(&tool, seconds, task);
        // Close the job before joining readers, including on timeout.
        drop(proc);
        let status = status?;
        let bytes = err.join().map_err(|_| anyhow!("Ошибка чтения stderr."))??;
        let result = out.join().map_err(|_| anyhow!("Ошибка чтения stdout."))??;
        task.check()?;
        Ok((status, result, bytes))
    })
}

fn read_pipe(pipe: impl Read, progress: Option<&(dyn Fn(&str) + Sync)>) -> Result<Vec<u8>> {
    let mut input = BufReader::new(pipe);
    let mut bytes = Vec::new();
    if let Some(on_line) = progress {
        loop {
            let start = bytes.len();
            if input.read_until(b'\n', &mut bytes)? == 0 {
                break;
            }
            for line in String::from_utf8_lossy(&bytes[start..]).split('\r') {
                on_line(line);
            }
        }
    } else {
        input.read_to_end(&mut bytes)?;
    }
    Ok(bytes)
}

pub fn run(cmd: &mut Command, seconds: u64, task: &Task) -> Result<Output> {
    let (status, stdout, stderr) = capture(cmd, seconds, task, |s| read_pipe(s, None), None)?;
    Ok(Output {
        status,
        stdout,
        stderr,
    })
}

pub fn stream<T: Send>(
    cmd: &mut Command,
    seconds: u64,
    task: &Task,
    reader: impl FnOnce(ChildStdout) -> Result<T> + Send,
) -> Result<T> {
    checked(cmd, seconds, task, reader, None)
}

pub fn with_progress(
    cmd: &mut Command,
    seconds: u64,
    task: &Task,
    notify: impl Fn(&str) + Sync,
) -> Result<Vec<u8>> {
    checked(
        cmd,
        seconds,
        task,
        |s| read_pipe(s, Some(&notify)),
        Some(&notify),
    )
}

fn checked<T: Send>(
    cmd: &mut Command,
    seconds: u64,
    task: &Task,
    reader: impl FnOnce(ChildStdout) -> Result<T> + Send,
    progress: Option<&(dyn Fn(&str) + Sync)>,
) -> Result<T> {
    let (status, output, stderr) = capture(cmd, seconds, task, reader, progress)?;
    // ffprobe can return success after reporting a corrupt packet at -v error.
    let probe_error = Path::new(cmd.get_program())
        .file_stem()
        .is_some_and(|s| s.eq_ignore_ascii_case("ffprobe"))
        && !stderr.is_empty();
    if probe_error {
        bail!("FFprobe сообщил об ошибке чтения медиафайла.");
    }
    if !status.success() {
        // Never show raw tool errors containing stream URLs or credentials.
        let error = String::from_utf8_lossy(&stderr).to_lowercase();
        for (marker, message) in [
            (
                "429",
                "YouTube ограничил частоту запросов. Повторите позже.",
            ),
            (
                "sign in",
                "YouTube требует входа. Используйте общедоступный ролик.",
            ),
            (
                "403",
                "YouTube отклонил запрос (403). Проверьте настройки yt-dlp и bgutil.",
            ),
            ("private video", "Это закрытое видео."),
            ("video unavailable", "Видео недоступно."),
            (
                "requested format",
                "Выбранный поток недоступен. Повторите попытку.",
            ),
            ("no space", "На диске закончилось место."),
            ("timed out", "Нет ответа от сервера. Повторите попытку."),
        ] {
            if error.contains(marker) {
                bail!("{message}");
            }
        }
        let name = Path::new(cmd.get_program())
            .file_stem()
            .unwrap_or_default()
            .to_string_lossy();
        bail!("{name} завершился с ошибкой {status}. Проверьте доступность видео и программы.");
    }
    Ok(output)
}
