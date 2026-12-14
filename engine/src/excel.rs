use crate::{rows, string};
use anyhow::{ensure, Context, Result};
use serde_json::Value as V;
use std::{
    env,
    io::{BufRead, BufReader, Write},
    path::Path,
    process::{Child, ChildStdout, Command, Stdio},
    sync::mpsc::{self, RecvTimeoutError, Sender},
    thread,
    time::Duration,
};

struct Session {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Session {
    fn start() -> Result<Self> {
        ensure!(
            env::var_os("INVOICE_DISABLE_EXCEL").is_none(),
            "已禁用 Excel 兼容模式，请使用标准验收单模板"
        );
        let core = env::current_exe()?;
        let mut desktop = core
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("发票整理工具.exe");
        if !desktop.is_file() {
            if let Some(root) = core
                .ancestors()
                .find(|p| p.join("desktop/InvoiceDesk.csproj").is_file())
            {
                for mode in ["Debug", "Release"] {
                    for rid in ["", "win-x64"] {
                        let path = root
                            .join("desktop/bin")
                            .join(mode)
                            .join("net8.0")
                            .join(rid)
                            .join("发票整理工具.exe");
                        if path.is_file() {
                            desktop = path
                        }
                    }
                }
            }
        }
        let mut cmd = Command::new(desktop);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000);
        }
        let mut child = cmd
            .arg("--invoice-excel-server")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .context("无法启动 Excel 打印组件")?;
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self { child, output })
    }

    fn print(&mut self, bytes: &[u8]) -> Result<()> {
        let sent = self.child.stdin.as_mut().unwrap().write_all(bytes);
        let mut line = String::new();
        self.output.read_line(&mut line)?;
        let response: V = serde_json::from_str(&line).context("Excel 打印组件意外退出，请重试")?;
        ensure!(
            response["ok"] == true,
            "Excel：{}",
            string(&response["error"])
        );
        sent?;
        Ok(())
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        // EOF asks only our private STA to quit its own Excel instance.
        self.child.stdin.take();
        let _ = self.child.wait();
    }
}

enum Request {
    Prepare,
    Print(Vec<u8>, Sender<Result<()>>),
}

#[derive(Default)]
pub struct Excel {
    queue: Option<Sender<Request>>,
}

impl Excel {
    // Keep startup and shutdown off the engine request loop. After an error
    // discard the entire session so the next job starts with a clean workbook.
    fn send(&mut self, request: Request) -> Result<()> {
        if self.queue.is_none() {
            let (tx, rx) = mpsc::channel();
            thread::Builder::new().name("excel".into()).spawn(move || {
                let mut session: Option<Session> = None;
                loop {
                    match rx.recv_timeout(Duration::from_secs(90)) {
                        Ok(Request::Prepare) => {
                            if session.is_none() {
                                session = Session::start().ok();
                            }
                        }
                        Ok(Request::Print(bytes, reply)) => {
                            let result = (|| {
                                if session.is_none() {
                                    session = Some(Session::start()?);
                                }
                                session.as_mut().unwrap().print(&bytes)
                            })();
                            let failed = result.is_err();
                            let _ = reply.send(result);
                            if failed {
                                session = None;
                            }
                        }
                        Err(RecvTimeoutError::Timeout) => session = None,
                        Err(RecvTimeoutError::Disconnected) => break,
                    }
                }
            })?;
            self.queue = Some(tx);
        }
        self.queue
            .as_ref()
            .unwrap()
            .send(request)
            .map_err(|_| anyhow::anyhow!("打印任务已停止"))
    }

    pub fn prepare(&mut self, data: &V) {
        if matches!(data["current_step"].as_i64(), Some(4 | 5))
            && rows(data, "reimbursement_forms").iter().any(|form| {
                let prior = &data["previews"][string(&form["id"])];
                !rows(form, "invoice_ids").is_empty()
                    && (prior["revision"] != data["revision"]
                        || prior["rule_version"] != crate::export::RULE
                        || !Path::new(string(&prior["pdf"])).is_file())
            })
        {
            // Standard projects never launch Excel, even during navigation.
            if std::fs::read(string(&data["template"]))
                .is_ok_and(|bytes| !crate::acceptance::supported(&bytes))
            {
                let _ = self.send(Request::Prepare);
            }
        }
    }

    pub fn print(&mut self, job: &V) -> Result<()> {
        let mut bytes = serde_json::to_vec(job)?;
        bytes.push(b'\n');
        let (tx, rx) = mpsc::channel();
        self.send(Request::Print(bytes, tx))?;
        rx.recv().context("打印任务中断")?
    }
}
