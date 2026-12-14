use crate::{checks, emit, model, now, preview::Pdfium, rows, store::Project, string};
use anyhow::{ensure, Context, Result};
use rust_decimal::Decimal;
use serde_json::{json, Value as V};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
};

pub const RULE: &str = "acceptance-a4-v3";
pub(crate) const HEADERS: [&str; 6] = ["材料名称", "单位", "数量", "单价", "金额", "供应商"];

fn safe_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| {
            if c.is_control() || "<>:\"/\\|?*".contains(c) {
                '_'
            } else {
                c
            }
        })
        .take(70)
        .collect();
    let s = cleaned.trim_matches([' ', '.']);
    if s.is_empty() {
        return "验收单".into();
    }
    let key = s.split('.').next().unwrap().to_ascii_uppercase();
    if ["CON", "PRN", "AUX", "NUL"].contains(&key.as_str())
        || key.starts_with("COM")
        || key.starts_with("LPT")
    {
        format!("_{s}")
    } else {
        s.into()
    }
}

fn ordered<'a>(data: &'a V, form: &V) -> Result<Vec<&'a V>> {
    let all = rows(data, "invoices");
    let mut invoices = vec![];
    for id in rows(form, "invoice_ids") {
        let row = all
            .iter()
            .find(|i| i["id"] == *id)
            .context("报销单关联的部分发票已不存在，请重新匹配")?;
        let issues = checks::check(row).0;
        ensure!(
            issues.is_empty(),
            "{}：{}",
            string(&row["number"]),
            issues.join("；")
        );
        ensure!(!checks::conflict(all, row), "{}", checks::CONFLICT);
        if !invoices.iter().any(|v: &&V| v["id"] == *id) {
            invoices.push(row)
        }
    }
    ensure!(!invoices.is_empty(), "请选择包含发票的分组");
    invoices.sort_by_key(|i| {
        rows(form, "invoice_numbers")
            .iter()
            .position(|n| n == &i["number"])
            .unwrap_or(usize::MAX)
    });
    Ok(invoices)
}

pub fn display_names(i: &V) -> Vec<&str> {
    let mut previous = "";
    rows(i, "items")
        .iter()
        .map(|item| {
            let name = string(&item["name"]);
            if checks::discount(item) && !previous.is_empty() {
                return previous;
            }
            if !checks::discount(item) && !name.trim().is_empty() {
                previous = name
            }
            name
        })
        .collect()
}

fn details(invoices: &[&V]) -> Result<(Vec<V>, String)> {
    let mut lines = vec![];
    let mut total = Decimal::ZERO;
    for i in invoices {
        for (name, item) in display_names(i).into_iter().zip(rows(i, "items")) {
            let qty = checks::number(&item["quantity"]);
            let gross = checks::number(&item["gross_amount"])
                .filter(|_| checks::discount(item))
                .or_else(|| {
                    checks::number(&item["net"])?.checked_add(checks::number(&item["tax"])?)
                })
                .context("明细金额无效")?;
            total = total.checked_add(gross).context("合计金额超出范围")?;
            lines.push(json!([
                name,
                string(&item["unit"]),
                qty.map(|n| n.to_string()),
                qty.is_some_and(|n| !n.is_zero()),
                checks::money(gross),
                string(&i["seller"])
            ]))
        }
    }
    Ok((lines, checks::money(total)))
}

fn packet_files(
    form: &V,
    acceptance: &Path,
    invoices: &[&V],
    payments: &[V],
) -> Result<Vec<PathBuf>> {
    let mut sources = vec![
        PathBuf::from(string(&form["source"])),
        acceptance.to_path_buf(),
    ];
    for (index, i) in invoices.iter().enumerate() {
        let pdf = rows(i, "sources")
            .iter()
            .filter_map(V::as_str)
            .find(|s| s.to_ascii_lowercase().ends_with(".pdf") && Path::new(s).is_file())
            .context("发票没有可装订的原始 PDF")?;
        sources.push(pdf.into());
        let linked = |record: &V, invoice: &V| {
            rows(record, "invoice_ids").contains(&invoice["id"])
                && rows(invoice, "payment_ids").contains(&record["id"])
        };
        let mut matched = false;
        for id in rows(i, "payment_ids") {
            if let Some(r) = payments.iter().find(|r| r["id"] == *id && linked(r, i)) {
                matched = true;
                if !invoices[index + 1..].iter().any(|other| linked(r, other)) {
                    let path = PathBuf::from(string(&r["source"]));
                    ensure!(path.is_file(), "找不到关联的付款凭证");
                    if !sources.contains(&path) {
                        sources.push(path)
                    }
                }
            }
        }
        ensure!(matched, "发票 {} 尚未匹配付款记录", string(&i["number"]));
    }
    Ok(sources)
}

// Read and authenticate both files before copying either. During preview a
// cache miss can be repaired, but export must reject any changed print master.
fn checked_file(root: &Path, source: &Path, digest: &V) -> Result<Vec<u8>> {
    let source = source
        .canonicalize()
        .context("预览文件缺失，请重新生成预览")?;
    ensure!(source.starts_with(root), "预览路径已变更，请重新生成预览");
    let bytes = fs::read(source)?;
    ensure!(
        *digest == crate::import::hash(&bytes),
        "预览文件已更改，请重新生成预览"
    );
    Ok(bytes)
}

fn checked_preview(root: &Path, prior: &V, input_hash: &str) -> Result<(Vec<u8>, Vec<u8>)> {
    ensure!(
        prior["rule_version"] == RULE && prior["input_hash"] == input_hash,
        "验收单模板或数据已更改，请重新生成预览"
    );
    let pdf = Path::new(string(&prior["pdf"]));
    let dir = root.canonicalize()?;
    Ok((
        checked_file(&dir, pdf, &prior["pdf_hash"])?,
        checked_file(&dir, &pdf.with_extension("xlsx"), &prior["xlsx_hash"])?,
    ))
}

pub fn run(
    p: &mut Project,
    q: &V,
    pdf: &Pdfium,
    excel: &mut crate::excel::Excel,
    cancel: &AtomicBool,
) -> Result<V> {
    let _guard = p.lock()?;
    let publish = q["op"] == "export";
    let state = p.view(false);
    let mut reused = 0;
    let mut printed = 0;
    let preview_dir = p.root.join(".autosave/previews");
    for id in q["ids"].as_array().context("缺少报销单")? {
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        let key = string(id);
        let form = rows(&p.data, "reimbursement_forms")
            .iter()
            .find(|f| f["id"] == *id)
            .context("未找到报销单")?;
        let shown = rows(&state, "forms")
            .iter()
            .find(|f| f["id"] == *id)
            .context("报销单不可用")?;
        ensure!(
            !publish || !string(&shown["preview"]).is_empty(),
            "该组预览已过期，请重新生成"
        );
        let invoices = ordered(&p.data, form)?;
        let (lines, total) = details(&invoices)?;
        let name = string(&shown["name"]);
        emit(&json!({"progress":format!("正在生成 · {name}")}))?;
        let template = Path::new(string(&p.data["template"]));
        ensure!(template.is_file(), "验收单模板不存在");
        // A checked preview is the print master. Reusing it avoids a second
        // Excel launch and printer-dependent differences between the two PDFs.
        let template_bytes = fs::read(template)?;
        let input_hash = crate::import::hash(&serde_json::to_vec(&json!([
            RULE,
            crate::import::hash(&template_bytes),
            lines,
            form["date"],
            form["project_code"]
        ]))?);
        let prior = &p.data["previews"][key];
        let cached = checked_preview(&preview_dir, prior, &input_hash);
        let cached = if publish && prior.get("input_hash").is_some() {
            Some(cached?)
        } else {
            cached.ok()
        };
        if !publish && cached.is_some() {
            reused += 1;
            // No new draft or preview directory for an identical request.
            // A changed project revision still needs a fresh audit trail.
            if prior["revision"] == p.data["revision"] {
                let audit = Path::new(string(&prior["pdf"])).with_file_name("明细追溯.json");
                if checked_file(&preview_dir.canonicalize()?, &audit, &prior["audit_hash"]).is_ok()
                {
                    continue;
                }
            }
        }
        let target = p.root.join(if publish {
            "output"
        } else {
            ".autosave/previews"
        });
        fs::create_dir_all(&target)?;
        let stem = safe_name(name);
        let destination = target.join(format!(
            "{}_{}_{}",
            stem,
            chrono::Local::now().format("%Y%m%d_%H%M%S"),
            &string(&model::uid())[..6]
        ));
        let staging = tempfile::Builder::new()
            .prefix(".export-")
            .tempdir_in(&target)?;
        let file = format!("{stem}.pdf");
        let output = staging.path().join(&file);
        let packet = format!("{stem}_完整报销册.pdf");
        let sources = if publish {
            packet_files(form, &output, &invoices, rows(&p.data, "payment_records"))?
        } else {
            vec![]
        };
        let workbook = staging.path().join(format!("{stem}.xlsx"));
        if let Some((pdf_bytes, xlsx_bytes)) = cached {
            fs::write(&output, pdf_bytes)?;
            fs::write(&workbook, xlsx_bytes)?;
        } else {
            if crate::acceptance::supported(&template_bytes) {
                emit(&json!({"progress":format!("正在生成 XLSX 和 PDF · {name}")}))?;
                crate::acceptance::generate(
                    &template_bytes,
                    form,
                    &lines,
                    &total,
                    &workbook,
                    &output,
                )?;
            } else {
                emit(&json!({"progress":format!("自定义模板，正在调用 Excel · {name}")}))?;
                let job = json!({"Template":template,"Workbook":workbook,"Pdf":output,"Date":form["date"],"Code":form["project_code"],"Headers":HEADERS,"Rows":lines,"Total":total.parse::<serde_json::Number>()?});
                excel.print(&job)?;
            }
            printed += 1;
        }
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        for page in pdf.text(&output)? {
            let text = page.split_whitespace().collect::<String>();
            ensure!(
                HEADERS.iter().all(|h| text.contains(h)) && !text.contains("###"),
                "验收单表头或数字未完整显示，请检查打印设置"
            );
        }
        let audit = json!({"group":name,"created":now(),"reimbursement_date":form["date"],"project_code":form["project_code"],"rule_version":RULE,
            "rule":"金额取自原票，含税单价为金额除以数量，显示四位小数。折扣可单独填写含税金额，无数量或数量为零时单价留空。合计仅汇总金额列。",
            "item_count":lines.len(),"gross_total":total,"invoices":invoices});
        let audit = serde_json::to_vec_pretty(&audit)?;
        fs::write(staging.path().join("明细追溯.json"), &audit)?;
        if publish {
            pdf.assemble(&sources, &staging.path().join(&packet))?
        }
        let mut next = p.data.clone();
        let mut files = p.files.clone();
        let mut info = json!({"revision":p.data["revision"],"created":now(),"rule_version":RULE});
        if publish {
            info["group"] = id.clone();
            info["display_name"] = json!(name);
            info["path"] = json!(destination);
            info["packet_pdf"] = json!(destination.join(packet));
            info["rows"] = json!(lines.len());
            info["total"] = json!(total);
            next["exports"].as_array_mut().unwrap().push(info);
        } else {
            info["audit_hash"] = json!(crate::import::hash(&audit));
            info["input_hash"] = json!(input_hash);
            info["pdf_hash"] = json!(crate::import::hash(&fs::read(&output)?));
            info["xlsx_hash"] = json!(crate::import::hash(&fs::read(&workbook)?));
            info["pdf"] = json!(destination.join(file));
            info["folder"] = json!(destination);
            next["previews"][key] = info;
            files.as_array_mut().unwrap().push(json!(destination));
        }
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        fs::rename(staging.path(), &destination)?;
        if let Err(e) = p.commit(next, files, false) {
            fs::rename(&destination, staging.path()).context("项目记录写入失败，请检查输出目录")?;
            return Err(e);
        }
    }
    let mut result = p.view(false);
    if cancel.load(Ordering::SeqCst) {
        result["message"] = json!("任务已停止")
    } else if !publish {
        result["message"] = json!(format!(
            "预览完成，生成 {printed} 组，校验后复用 {reused} 组"
        ))
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preview_requires_matching_input_and_both_files_inside_cache() -> Result<()> {
        let project = tempfile::tempdir()?;
        let dir = project.path().join("previews");
        fs::create_dir(&dir)?;
        let pdf = dir.join("test.pdf");
        let xlsx = pdf.with_extension("xlsx");
        fs::write(&pdf, b"pdf")?;
        fs::write(&xlsx, b"xlsx")?;
        let mut entry = json!({
            "pdf": pdf, "rule_version": RULE, "input_hash": "current",
            "pdf_hash": crate::import::hash(b"pdf"), "xlsx_hash": crate::import::hash(b"xlsx")
        });
        assert!(checked_preview(&dir, &entry, "current").is_ok());
        assert!(checked_preview(&dir, &entry, "changed").is_err());
        fs::write(&pdf, b"corrupt")?;
        assert!(checked_preview(&dir, &entry, "current").is_err());
        fs::write(&pdf, b"pdf")?;
        fs::remove_file(&xlsx)?;
        assert!(checked_preview(&dir, &entry, "current").is_err());
        let outside = project.path().join("other.pdf");
        fs::write(&outside, b"pdf")?;
        fs::write(outside.with_extension("xlsx"), b"xlsx")?;
        entry["pdf"] = json!(outside);
        assert!(checked_preview(&dir, &entry, "current").is_err());
        Ok(())
    }
}
