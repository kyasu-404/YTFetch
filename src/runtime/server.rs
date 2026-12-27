use super::{Runtime, packages::PAIR};
use crate::{
    Task, data,
    process::{Managed, command},
};
use anyhow::{Result, bail};
use reqwest::{blocking::Client, redirect::Policy};
use serde_json::Value;
use std::{
    fs,
    io::{Read, Seek},
    net::{SocketAddr, TcpListener, TcpStream},
    process::Stdio,
    thread,
    time::Duration,
};

pub(super) const PORT: u16 = 4416;

fn client() -> Result<Client> {
    Ok(Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .timeout(Duration::from_millis(650))
        .build()?)
}

fn ping(client: &Client, port: u16) -> bool {
    let Ok(r) = client.get(format!("http://127.0.0.1:{port}/ping")).send() else {
        return false;
    };
    r.status() == 200
        && serde_json::from_reader::<_, Value>(r.take(2048))
            .is_ok_and(|v| v["version"] == PAIR && v.get("server_uptime").is_some())
}

fn occupied() -> bool {
    TcpStream::connect_timeout(
        &SocketAddr::from(([127, 0, 0, 1], PORT)),
        Duration::from_millis(300),
    )
    .is_ok()
}

pub(super) fn available() -> bool {
    occupied() && client().is_ok_and(|c| ping(&c, PORT))
}

/// Dropping the guard terminates only a child owned by this application.
#[must_use]
pub struct Server {
    _process: Option<Managed>,
}

impl Runtime {
    pub fn server(&mut self, task: &Task) -> Result<Server> {
        task.check()?;
        let Some(dir) = self.paths.get("server") else {
            if self.mode != "local" && available() {
                self.port = PORT;
                return Ok(Server { _process: None });
            }
            bail!("Внешний bgutil остановлен. Повторите проверку компонентов.");
        };
        let client = client()?;
        for attempt in 0..3 {
            task.check()?;
            self.port = if attempt > 0 || occupied() {
                TcpListener::bind(("127.0.0.1", 0))?.local_addr()?.port()
            } else {
                PORT
            };
            task.status(format!("Запускаю bgutil · 127.0.0.1:{}", self.port));
            // A file keeps stderr draining even while this guard outlives startup.
            let mut err = tempfile::tempfile()?;
            let mut process = Managed::spawn(
                command(&self.paths["deno"])
                    .current_dir(dir.join("node_modules"))
                    .args([
                        "run",
                        "--cached-only",
                        "--node-modules-dir=manual",
                        "--allow-env",
                        "--allow-net",
                        "--allow-ffi=.",
                        "--allow-read=.",
                        "../src/main.ts",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        &self.port.to_string(),
                    ])
                    .stdout(Stdio::null())
                    .stderr(err.try_clone()?),
            )?;
            let mut exited = false;
            for _ in 0..80 {
                task.check()?;
                if process.child.try_wait()?.is_some() {
                    exited = true;
                    break;
                }
                if ping(&client, self.port) && process.child.try_wait()?.is_none() {
                    task.check()?;
                    return Ok(Server {
                        _process: Some(process),
                    });
                }
                thread::sleep(Duration::from_millis(200));
            }
            drop(process);
            if exited && attempt < 2 {
                continue;
            }
            let mut msg = Vec::new();
            if err.rewind().is_ok()
                && err.take(8192).read_to_end(&mut msg).is_ok()
                && !msg.is_empty()
            {
                let _ = fs::write(
                    data().join("logs/bgutil.log"),
                    String::from_utf8_lossy(&msg).as_bytes(),
                );
            }
            if exited {
                bail!("bgutil завершился при запуске.");
            }
            bail!("Нет ответа от bgutil.");
        }
        unreachable!()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Write};
    #[test]
    fn ping_rejects_an_unrelated_local_service() -> Result<()> {
        for (msg, ok) in [
            (r#"{"version":"2.0.2","server_uptime":0}"#, true),
            (r#"{"version":"2.0.2"}"#, false),
            (r#"{"version":"2.0.1","server_uptime":10}"#, false),
        ] {
            let socket = TcpListener::bind(("127.0.0.1", 0))?;
            let port = socket.local_addr()?.port();
            let server = thread::spawn(move || -> std::io::Result<()> {
                let (mut client, _) = socket.accept()?;
                let mut lines = BufReader::new(&client).lines();
                let first = lines.next().transpose()?.unwrap_or_default();
                assert!(first.starts_with("GET /ping "));
                for line in lines {
                    if line?.is_empty() {
                        break;
                    }
                }
                write!(
                    client,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{msg}",
                    msg.len()
                )
            });
            assert_eq!(ping(&client()?, port), ok);
            server.join().unwrap()?;
        }
        Ok(())
    }
}
