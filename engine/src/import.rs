use crate::{
    emit,
    model::{self, uid},
    now,
    preview::Preview,
    recognize, rows,
    store::{atomic, Project},
    string,
};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value as V};
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
};

pub fn hash(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
fn extension(p: &Path) -> String {
    p.extension()
        .unwrap_or_default()
        .to_string_lossy()
        .to_ascii_lowercase()
}
fn list_mut<'a>(p: &'a mut V, k: &str) -> &'a mut Vec<V> {
    p[k].as_array_mut().unwrap()
}

pub fn create(root: &Path) -> Result<()> {
    let bytes = include_bytes!("../../data/public/验收单.xls");
    let parent = root.parent().context("请选择新项目目录")?;
    fs::create_dir_all(parent)?;
    ensure!(!root.exists(), "同名项目已存在");
    let stage = tempfile::Builder::new()
        .prefix(".new-")
        .tempdir_in(parent)?;
    for dir in [
        "sources/invoices",
        "sources/reimbursement_forms",
        "sources/payments",
        "templates",
        "output",
        ".autosave",
    ] {
        fs::create_dir_all(stage.path().join(dir))?;
    }
    let relative = format!("templates/template-{}.xls", &hash(bytes)[..12]);
    atomic(&stage.path().join(&relative), bytes, true)?;
    let mut data = json!({"version":3,"invoices":[],"template":root.join(relative)});
    model::normalize(&mut data, root)?;
    atomic(
        &stage.path().join("project.json"),
        &serde_json::to_vec(&data)?,
        true,
    )?;
    fs::rename(stage.path(), root)?;
    Ok(())
}

pub fn changed(p: &mut V, action: &str) -> Result<()> {
    p["revision"] = json!(p["revision"]
        .as_u64()
        .and_then(|n| n.checked_add(1))
        .context("修订号无效")?);
    list_mut(p, "events").push(json!({"time":now(),"action":action}));
    Ok(())
}

fn copy(path: &Path, bytes: &[u8], files: &mut V) -> Result<()> {
    if path.exists() {
        ensure!(fs::read(path)? == bytes, "项目内同名文件内容异常");
        return Ok(());
    }
    fs::create_dir_all(path.parent().unwrap())?;
    atomic(path, bytes, true)?;
    files.as_array_mut().unwrap().push(json!(path));
    Ok(())
}

struct Batch<'a> {
    added: usize,
    data: V,
    files: V,
    root: &'a Path,
    preview: &'a mut Preview,
}
impl Batch<'_> {
    fn add(&mut self, path: &Path, kind: &str) -> Result<bool> {
        let bytes = fs::read(path)?;
        let digest = hash(&bytes);
        let ext = extension(path);
        let dst = match kind {
            "invoices" if matches!(ext.as_str(), "pdf" | "xml") => "invoices",
            "forms" if ext == "pdf" => "reimbursement_forms",
            "payments"
                if matches!(
                    ext.as_str(),
                    "pdf" | "jpg" | "jpeg" | "png" | "bmp" | "webp"
                ) =>
            {
                "payments"
            }
            _ => bail!("不支持的来源文件类型"),
        };
        let table = if dst == "payments" {
            "payment_records"
        } else {
            dst
        };
        if rows(&self.data, table)
            .iter()
            .any(|i| i["source_hash"] == digest || rows(i, "hashes").iter().any(|h| *h == digest))
        {
            return Ok(false);
        }
        let name = path
            .file_name()
            .context("请指定来源文件")?
            .to_string_lossy();
        let source = self
            .root
            .join("sources")
            .join(dst)
            .join(format!("{}_{name}", &digest[..16]));
        let id = uid();
        let mut row = json!({"id":id,"source":source,"source_hash":digest});
        if dst == "reimbursement_forms" {
            let pages = self.preview.library()?.text(path)?;
            let fields = recognize::form_text(&pages.join("\n"))?;
            row.as_object_mut()
                .unwrap()
                .extend(fields.as_object().unwrap().clone());
        } else if dst == "invoices" {
            row = json!({"id":id,"sources":[source],"hashes":[digest],"items":[],"history":[],"raw_responses":[],"warnings":[]});
        }
        copy(&source, &bytes, &mut self.files)?;
        if dst == "reimbursement_forms" {
            list_mut(&mut self.data, "groups").push(id.clone());
        }
        list_mut(&mut self.data, table).push(row);
        self.added += 1;
        if ext == "xml" {
            model::normalize(&mut self.data, self.root)?;
            let i = model::find(&mut self.data, "invoices", &id)?;
            match recognize::xml(&bytes)
                .and_then(|page| recognize::apply(i, &[page], "电子发票 XML"))
            {
                Ok(()) => recognize::merge(&mut self.data, &id),
                Err(e) => {
                    i["state"] = json!("error");
                    i["error"] = json!(e.to_string());
                    return Err(e);
                }
            }
        }
        Ok(true)
    }
}

pub fn run(p: &mut Project, q: &V, preview: &mut Preview, cancel: &AtomicBool) -> Result<V> {
    let _lock = p.lock()?;
    let mut b = Batch {
        added: 0,
        data: p.data.clone(),
        files: p.files.clone(),
        root: &p.root,
        preview,
    };
    let mut message = String::new();
    let action = match string(&q["op"]) {
        "template" => {
            let src = Path::new(string(&q["path"]));
            let ext = extension(src);
            ensure!(matches!(ext.as_str(), "xls" | "xlsx"), "请选择 Excel 模板");
            let bytes = fs::read(src).context("无法读取模板")?;
            let file = p
                .root
                .join("templates")
                .join(format!("template-{}.{ext}", &hash(&bytes)[..12]));
            copy(&file, &bytes, &mut b.files)?;
            message = if crate::acceptance::supported(&bytes) {
                "已选择原生模板，无需安装 Excel"
            } else {
                "已选择自定义模板，生成预览需要 Microsoft Excel"
            }
            .into();
            if b.data["template"] == json!(file) {
                let mut view = p.view(false);
                view["message"] = json!(message);
                return Ok(view);
            }
            b.data["template"] = json!(file);
            "更换验收单模板"
        }
        "remove" => {
            let ids = q["ids"].as_array().context("缺少发票列表")?;
            let mut removed = vec![];
            list_mut(&mut b.data, "invoices").retain(|i| {
                if ids.contains(&i["id"]) {
                    removed.push(i.clone());
                    false
                } else {
                    true
                }
            });
            for f in list_mut(&mut b.data, "reimbursement_forms") {
                for key in [
                    "invoice_ids",
                    "auto_invoice_ids",
                    "manual_invoice_ids",
                    "excluded_invoice_ids",
                ] {
                    list_mut(f, key).retain(|id| !ids.contains(id));
                }
            }
            for r in list_mut(&mut b.data, "payment_records") {
                list_mut(r, "invoice_ids").retain(|id| !ids.contains(id))
            }
            list_mut(&mut b.data, "events")
                .push(json!({"time":now(),"action":"移出项目","invoices":removed}));
            "移出项目"
        }
        _ => {
            let mut paths: Vec<PathBuf> = rows(q, "paths")
                .iter()
                .filter_map(V::as_str)
                .map(PathBuf::from)
                .collect();
            if let Some(folder) = q["folder"].as_str().filter(|s| !s.is_empty()) {
                paths.clear();
                for entry in walkdir::WalkDir::new(folder).sort_by_file_name() {
                    if cancel.load(Ordering::SeqCst) {
                        break;
                    }
                    let entry = entry?;
                    if entry.file_type().is_file()
                        && matches!(extension(entry.path()).as_str(), "pdf" | "xml")
                    {
                        paths.push(entry.into_path())
                    }
                }
            }
            let mut duplicates = 0;
            let mut errors = vec![];
            for (n, path) in paths.iter().enumerate() {
                if cancel.load(Ordering::SeqCst) {
                    break;
                }
                let name = path.file_name().unwrap_or_default().to_string_lossy();
                emit(&json!({"progress":format!("正在导入 {} / {} · {name}",n+1,paths.len())}))?;
                match b.add(path, string(&q["kind"])) {
                    Ok(true) => (),
                    Ok(false) => duplicates += 1,
                    Err(e) => errors.push(format!("{name}：{e}")),
                }
            }
            let added = b.added;
            message = format!("已导入 {added} 份，跳过重复文件 {duplicates} 份。");
            if !errors.is_empty() {
                message.push('\n');
                message.push_str(&errors.join("\n"))
            }
            if cancel.load(Ordering::SeqCst) {
                message = format!("任务已停止。{message}")
            }
            if b.data == p.data {
                let mut view = p.view(false);
                view["message"] = json!(message);
                return Ok(view);
            }
            "导入来源文件"
        }
    };
    model::normalize(&mut b.data, &p.root)?;
    model::reconcile(&mut b.data);
    changed(&mut b.data, action)?;
    p.commit(b.data, b.files, true)?;
    let mut view = p.view(false);
    view["message"] = json!(message);
    Ok(view)
}
