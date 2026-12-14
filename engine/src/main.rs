mod acceptance;
mod api;
mod checks;
mod excel;
mod export;
mod import;
mod matching;
mod model;
mod preview;
mod recognize;
mod store;

use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value as V};
use std::sync::{atomic::AtomicBool, Arc};
use std::{
    io::{self, BufRead, Write},
    sync::{atomic::Ordering, mpsc},
    thread,
};
use store::Project;

fn rows<'a>(v: &'a V, key: &str) -> &'a [V] {
    v[key].as_array().map(Vec::as_slice).unwrap_or_default()
}
fn string(v: &V) -> &str {
    v.as_str().unwrap_or_default()
}
fn now() -> String {
    chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string()
}

fn emit(v: &V) -> Result<()> {
    let mut bytes = serde_json::to_vec(v)?;
    bytes.push(b'\n');
    let mut out = io::stdout().lock();
    out.write_all(&bytes)?;
    out.flush()?;
    Ok(())
}
#[derive(Default)]
struct Engine {
    project: Option<Project>,
    settings: api::Settings,
    cancel: Arc<AtomicBool>,
    preview: preview::Preview,
    excel: excel::Excel,
}
impl Engine {
    fn execute(&mut self, q: &V) -> Result<V> {
        let op = q["op"].as_str().context("缺少操作名")?;
        match op {
            "settings" => return self.settings.settings(q.get("values")),
            "image" => return Ok(self.preview.get(q)?.json()),
            "open" | "create" => {
                let path = q["path"].as_str().context("请指定项目路径")?;
                ensure!(!path.is_empty(), "请指定项目路径");
                let root = std::path::absolute(path)?;
                if op == "create" {
                    import::create(&root)?;
                }
                let mut project = Project::open(root)?;
                let mut view = project.view(true);
                if view["step"] == 6 && rows(&view, "forms").iter().any(|f| f["preview"] == "") {
                    project.data["current_step"] = json!(5);
                    view["step"] = json!(5);
                }
                self.excel.prepare(&project.data);
                self.project = Some(project);
                return Ok(view);
            }
            _ => (),
        }
        let p = self.project.as_mut().context("请先打开项目")?;
        match op {
            "state" => Ok(p.view(false)),
            "step" => {
                let result = p.apply(q)?;
                self.excel.prepare(&p.data);
                Ok(result)
            }
            "save" | "item" | "delete_item" | "review" | "assign" | "unassign" | "link"
            | "unlink" | "link_pairs" | "edit" | "form_fields" => p.apply(q),
            "preview" | "export" => {
                export::run(p, q, self.preview.library()?, &mut self.excel, &self.cancel)
            }
            "template" | "import" | "remove" => import::run(p, q, &mut self.preview, &self.cancel),
            "recognize" | "form_ocr" | "suggest" => {
                let mut reader = recognize::Reader {
                    preview: &mut self.preview,
                    settings: &mut self.settings,
                    cancel: &self.cancel,
                };
                if op == "suggest" {
                    matching::run(p, q, &mut reader)
                } else {
                    reader.run(p, q)
                }
            }
            _ => bail!("未知操作"),
        }
    }
}

fn main() {
    let mut engine = Engine::default();
    let control = engine.cancel.clone();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        for line in io::stdin().lock().lines().map_while(Result::ok) {
            let request = serde_json::from_str::<V>(line.trim_start_matches('\u{feff}'));
            if matches!(&request,Ok(q) if q["op"]=="cancel") {
                control.store(true, Ordering::SeqCst);
            } else if tx.send(request).is_err() {
                break;
            }
        }
    });
    for request in rx {
        if let Ok(q) = &request {
            if q["op"] == "image_binary" {
                if preview::send_frame(engine.preview.get(q)).is_err() {
                    break;
                }
                continue;
            }
        }
        let res = request.map_err(Into::into).and_then(|q| engine.execute(&q));
        engine.cancel.store(false, Ordering::SeqCst);
        let mut envelope = json!({});
        match res {
            Ok(v) => envelope["result"] = v,
            Err(e) => envelope["error"] = json!(format!("{e:#}")),
        }
        if emit(&envelope).is_err() {
            break;
        }
    }
}
