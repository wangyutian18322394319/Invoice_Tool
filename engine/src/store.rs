use crate::{model, now, rows, string};
use anyhow::{ensure, Context, Result};
use rusqlite::{params, Connection};
use serde_json::{json, Value as V};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::Write,
    path::{Path, PathBuf},
};
use tempfile::NamedTempFile;

#[derive(serde::Serialize)]
struct Session<'a> {
    version: u8,
    saved_at: String,
    project: &'a V,
    created_files: &'a V,
}
fn write_draft(root: &Path, data: &V, files: &V) -> Result<[u8; 32]> {
    let session = Session {
        version: 1,
        saved_at: now(),
        project: data,
        created_files: files,
    };
    let bytes = serde_json::to_vec(&session)?;
    atomic(&root.join(".autosave/session.json"), &bytes, false)?;
    Ok(hash(&bytes))
}

pub struct Project {
    pub root: PathBuf,
    pub data: V,
    pub files: V,
    saved: [u8; 32],
    draft: Option<[u8; 32]>,
    indexed: bool,
}
fn hash(bytes: &[u8]) -> [u8; 32] {
    Sha256::digest(bytes).into()
}
fn read_optional(path: &Path) -> Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(bytes)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}
pub fn atomic(path: &Path, bytes: &[u8], backup: bool) -> Result<()> {
    let mut temp = NamedTempFile::new_in(path.parent().unwrap())?;
    temp.write_all(bytes)?;
    temp.as_file().sync_all()?;
    if backup {
        temp.persist_noclobber(path)?;
    } else {
        temp.persist(path)?;
    }
    Ok(())
}

impl Project {
    pub fn open(root: PathBuf) -> Result<Self> {
        let saved =
            fs::read(root.join("project.json")).context("无法读取该文件夹中的 project.json")?;
        let mut data: V = serde_json::from_slice(&saved).context("项目文件格式错误")?;
        ensure!(
            matches!(data["version"].as_i64(), Some(1..=3)),
            "不支持的项目版本"
        );
        let mut files = json!([]);
        let draft = read_optional(&root.join(".autosave/session.json"))?;
        if let Some(bytes) = &draft {
            let mut session: V =
                serde_json::from_slice(bytes).context("自动保存的草稿损坏，已停止写入")?;
            ensure!(
                session["version"] == 1 && session["project"].is_object(),
                "草稿格式不受支持"
            );
            data = session["project"].take();
            if let Some(list) = session.get_mut("created_files") {
                ensure!(list.is_array(), "草稿文件列表异常");
                files = list.take();
            }
        }
        model::normalize(&mut data, &root)?;
        Ok(Self {
            root,
            data,
            files,
            saved: hash(&saved),
            draft: draft.as_deref().map(hash),
            indexed: false,
        })
    }
    pub fn view(&self, opened: bool) -> V {
        model::view(&self.data, &self.root, self.draft.is_some(), opened)
    }
    // Hold the same guard during long-running OCR and export operations.
    pub fn lock(&self) -> Result<File> {
        let folder = self.root.join(".autosave");
        fs::create_dir_all(&folder)?;
        let guard = File::options()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(folder.join("rust.lock"))?;
        guard
            .try_lock()
            .context("项目正在其他窗口中写入，请稍后重试")?;
        let saved = fs::read(self.root.join("project.json"))?;
        let draft = read_optional(&folder.join("session.json"))?;
        ensure!(
            self.saved == hash(&saved) && self.draft == draft.as_deref().map(hash),
            "项目已在其他窗口修改，请重新打开后再编辑"
        );
        let backup = folder.join("before-rust");
        if !backup.join("project.json").exists() {
            fs::create_dir_all(&backup)?;
            if let Some(session) = draft {
                if !backup.join("session.json").exists() {
                    atomic(&backup.join("session.json"), &session, true)?;
                }
            }
            atomic(&backup.join("project.json"), &saved, true)?;
        }
        Ok(guard)
    }

    // JSON remains the interoperable commit point. The index is rebuildable and
    // also tracks which derived records have been flushed to records/*.json.
    fn index(&self, p: &V, save: bool) -> Result<()> {
        // Publish a new records directory in one rename. Existing projects keep
        // their directory and only replace the affected record files.
        let records_dir = self.root.join("records");
        let stage = if save && !records_dir.try_exists()? && !rows(p, "invoices").is_empty() {
            Some(
                tempfile::Builder::new()
                    .prefix(".records-")
                    .tempdir_in(&self.root)?,
            )
        } else {
            None
        };
        let dir = stage.as_ref().map(|s| s.path()).unwrap_or(&records_dir);
        let path = self.root.join(".autosave/invoice-v1.sqlite3");
        let incremental = self.indexed && !save && path.is_file();
        let mut db = Connection::open(&path)?;
        db.pragma_update(None, "trusted_schema", false)?;
        let tx = db.transaction()?;
        tx.execute_batch(
            "CREATE TABLE IF NOT EXISTS document(
            kind TEXT, id TEXT, position INTEGER NOT NULL, body BLOB NOT NULL, persisted BLOB,
            PRIMARY KEY(kind,id));
            CREATE TEMP TABLE live(kind TEXT,id TEXT,PRIMARY KEY(kind,id));",
        )?;
        {
            let mut update = tx.prepare(
                "INSERT INTO document(kind,id,position,body) VALUES(?1,?2,?3,?4)
                ON CONFLICT(kind,id) DO UPDATE SET position=excluded.position,body=excluded.body
                WHERE document.body<>excluded.body OR document.position<>excluded.position",
            )?;
            let mut live = tx.prepare("INSERT INTO live VALUES(?1,?2)")?;
            for kind in ["invoices", "payment_records", "reimbursement_forms"] {
                for (pos, row) in rows(p, kind).iter().enumerate() {
                    let id = string(&row["id"]);
                    live.execute((kind, id))?;
                    if incremental && rows(&self.data, kind).get(pos) == Some(row) {
                        continue;
                    }
                    update.execute(params![kind, id, pos, serde_json::to_vec(row)?])?;
                }
            }
        }
        tx.execute("DELETE FROM document WHERE NOT EXISTS(SELECT 1 FROM live l WHERE l.kind=document.kind AND l.id=document.id)",[])?;
        if save {
            let mut query =
                tx.prepare("SELECT id,body,persisted FROM document WHERE kind='invoices'")?;
            let mut records = query.query([])?;
            let mut pending = Vec::new();
            while let Some(r) = records.next()? {
                let id: String = r.get(0)?;
                let path = dir.join(format!("{id}.json"));
                let bytes: Vec<u8> = r.get(1)?;
                let digest = hash(&bytes);
                let prior: Option<Vec<u8>> = r.get(2)?;
                if stage.is_some() || prior.as_deref() != Some(&digest) || !path.is_file() {
                    pending.push((id, path, bytes, digest));
                }
            }
            drop(records);
            // Flush independent derived records concurrently, but never announce
            // a successful save before all writes have completed.
            let write_batch = |batch: &[(String, PathBuf, Vec<u8>, [u8; 32])]| -> Result<()> {
                for (_, path, bytes, _) in batch {
                    if stage.is_some() {
                        let mut file = File::create_new(path)?;
                        file.write_all(bytes)?;
                        file.sync_all()?;
                    } else if read_optional(path)?.as_deref() != Some(bytes.as_slice()) {
                        atomic(path, bytes, false)?;
                    }
                }
                Ok(())
            };
            if pending.len() < 8 {
                write_batch(&pending)?;
            } else {
                let parallelism = std::thread::available_parallelism().map_or(4, usize::from);
                let workers = parallelism.min(if stage.is_some() { 16 } else { 8 });
                std::thread::scope(|scope| -> Result<()> {
                    let jobs: Vec<_> = pending
                        .chunks(pending.len().div_ceil(workers))
                        .map(|batch| {
                            std::thread::Builder::new()
                                .spawn_scoped(scope, move || write_batch(batch))
                        })
                        .collect::<std::io::Result<_>>()?;
                    for job in jobs {
                        job.join()
                            .map_err(|_| anyhow::anyhow!("写入发票记录失败"))??;
                    }
                    Ok(())
                })?;
            }
            if let Some(stage) = stage {
                fs::rename(stage.path(), &records_dir)?;
            }
            let mut mark =
                tx.prepare("UPDATE document SET persisted=?1 WHERE kind='invoices' AND id=?2")?;
            for (id, _, _, digest) in pending {
                mark.execute(params![digest, id])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    pub fn apply(&mut self, q: &V) -> Result<V> {
        let _guard = self.lock()?;
        if q["op"] == "step" {
            // A navigation request needs no clone of invoice history or images.
            let old = self.data["current_step"].clone();
            model::change(&mut self.data, q)?;
            match write_draft(&self.root, &self.data, &self.files) {
                Ok(digest) => self.draft = Some(digest),
                Err(e) => {
                    self.data["current_step"] = old;
                    return Err(e);
                }
            }
            return Ok(json!({"step":self.data["current_step"],"dirty":true}));
        }
        let draft_path = self.root.join(".autosave/session.json");
        if q["op"] == "save" {
            self.index(&self.data, true)?;
            self.indexed = true;
            let bytes = serde_json::to_vec(&self.data)?;
            if hash(&bytes) != self.saved {
                atomic(&self.root.join("project.json"), &bytes, false)?;
                self.saved = hash(&bytes);
            }
            if self.draft.is_some() {
                fs::remove_file(draft_path)?;
            }
            self.draft = None;
            self.files = json!([]);
            return Ok(self.view(false));
        }
        // Validate against a candidate. A failed edit never changes live state.
        let mut next = self.data.clone();
        model::change(&mut next, q)?;
        self.commit(next, self.files.clone(), true)?;
        Ok(self.view(false))
    }

    pub fn commit(&mut self, next: V, files: V, reindex: bool) -> Result<()> {
        if reindex {
            self.index(&next, false)?;
            self.indexed = false;
        }
        self.draft = Some(write_draft(&self.root, &next, &files)?);
        self.indexed |= reindex;
        self.data = next;
        self.files = files;
        Ok(())
    }
}
