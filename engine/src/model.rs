use crate::{checks, now, rows, string};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value as V};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
};

pub fn uid() -> V {
    json!(uuid::Uuid::new_v4().simple().to_string())
}
fn defaults(v: &mut V, template: &V) -> Result<()> {
    let obj = v.as_object_mut().context("工程记录格式异常")?;
    for (key, val) in template.as_object().unwrap() {
        let field = obj.entry(key).or_insert_with(|| val.clone());
        ensure!(
            !val.is_array() || field.is_array(),
            "工程列表格式异常：{key}"
        );
    }
    Ok(())
}
fn item_template() -> V {
    json!({"name":"","spec":"","unit":"","quantity":null,"net":null,"tax":null,"page":1,"discount":null,"gross_amount":null})
}

pub fn normalize(p: &mut V, root: &Path) -> Result<()> {
    ensure!(
        matches!(p["version"].as_i64(), Some(1..=3)),
        "不支持的项目版本"
    );
    ensure!(p["invoices"].is_array(), "工程缺少发票列表");
    defaults(
        p,
        &json!({"name":root.file_name().unwrap_or_default().to_string_lossy(),"created_at":now(),"current_step":1,
        "revision":0,"active_group":"","active_invoice_id":"","groups":[],"events":[],"exports":[],"previews":{},
        "template":"","reimbursement_forms":[],"payment_records":[]}),
    )?;
    ensure!(
        p["revision"].is_u64() && p["current_step"].is_i64() && p["previews"].is_object(),
        "项目状态异常"
    );
    let item = item_template();
    for (kind, template) in [
        (
            "invoices",
            json!({"sources":[],"hashes":[],"number":"","seller":"","buyer":"","date":"","total_net":null,
            "total_tax":null,"total_gross":null,"items":[],"group":"","state":"pending","error":"","warnings":[],
            "complete":false,"reviewed":false,"review_note":"","raw_responses":[],"history":[],"engine":"","page_count":0,"payment_ids":[]}),
        ),
        (
            "payment_records",
            json!({"source":"","source_hash":"","invoice_ids":[],"recognition":{},"added_at":now()}),
        ),
        (
            "reimbursement_forms",
            json!({"source":"","source_hash":"","invoice_ids":[],"invoice_numbers":[],"auto_invoice_ids":[],
            "manual_invoice_ids":[],"excluded_invoice_ids":[],"date":"","project_code":"","warnings":[],"status":"needs_review","extraction_method":""}),
        ),
    ] {
        let mut seen = HashSet::new();
        for row in p[kind].as_array_mut().unwrap() {
            defaults(row, &template)?;
            if row.get("id").is_none() {
                row["id"] = uid()
            }
            let id = string(&row["id"]);
            ensure!(
                !id.is_empty()
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
                    && seen.insert(id.to_ascii_lowercase()),
                "记录标识重复或无效"
            );
            if kind == "invoices" {
                for entry in row["items"].as_array_mut().unwrap() {
                    defaults(entry, &item)?;
                    if entry.get("id").is_none() {
                        entry["id"] = uid()
                    }
                }
            }
        }
    }
    p["version"] = json!(3);
    Ok(())
}

fn file_label(path: &str, hash: &str, stem: bool) -> String {
    let path = Path::new(path);
    let part = if stem {
        path.file_stem()
    } else {
        path.file_name()
    }
    .and_then(|x| x.to_str())
    .unwrap_or_default();
    if hash.is_empty() {
        return part.into();
    }
    let prefix = format!("{}_", hash.chars().take(16).collect::<String>());
    part.strip_prefix(&prefix).unwrap_or(part).into()
}

pub fn view(p: &V, root: &Path, dirty: bool, opened: bool) -> V {
    let mut counts = HashMap::new();
    for i in rows(p, "invoices") {
        *counts.entry(string(&i["number"])).or_insert(0usize) += 1;
    }
    let mut invoices = vec![];
    for i in rows(p, "invoices") {
        let (mut issues, items, comparison) = checks::check(i);
        let code = string(&i["number"]);
        if !code.is_empty() && counts[code] > 1 {
            issues.push(checks::CONFLICT.into())
        }
        let sources = rows(i, "sources");
        let filename = match sources.first() {
            Some(path) => file_label(string(path), string(&i["hashes"][0]), false),
            None => "无来源".into(),
        };
        let pdf = sources
            .iter()
            .filter_map(V::as_str)
            .find(|s| s.to_ascii_lowercase().ends_with(".pdf"))
            .unwrap_or("");
        let status = if issues.is_empty() {
            "已核对"
        } else {
            match string(&i["state"]) {
                "recognized" => "待核对",
                "error" => "识别失败",
                _ => "待识别",
            }
        };
        let seller = string(&i["seller"]);
        let mut row = json!({"filename":filename,"name":if seller.is_empty(){&filename}else{seller},
            "note":i["review_note"],"issues":issues,"pdf":pdf,"status":status,"comparison":comparison});
        row["items"] = V::Array(items);
        for key in [
            "id",
            "hashes",
            "number",
            "seller",
            "date",
            "buyer",
            "state",
            "warnings",
            "complete",
            "reviewed",
            "total_net",
            "total_tax",
            "total_gross",
        ] {
            row[key] = i[key].clone();
        }
        invoices.push(row);
    }
    let forms:Vec<_>=rows(p,"reimbursement_forms").iter().map(|f|{
        let label=file_label(string(&f["source"]),string(&f["source_hash"]),true);
        let mut name=[string(&f["project_code"]),string(&f["date"]),&label].into_iter().filter(|s|!s.is_empty()).collect::<Vec<_>>().join(" · ");
        if name.is_empty(){name="学校报销单".into()}
        let entry=&p["previews"][string(&f["id"])];
        let pdf=string(&entry["pdf"]);
        let preview=if entry["revision"]==p["revision"] && entry["rule_version"]==crate::export::RULE && Path::new(pdf).is_file(){pdf}else{""};
        json!({"id":f["id"],"name":name,"source":f["source"],"date":f["date"],"project_code":f["project_code"],
            "invoice_numbers":f["invoice_numbers"],"invoice_ids":f["invoice_ids"],"preview":preview})
    }).collect();
    let mut payments:Vec<_>=rows(p,"payment_records").iter().map(|r|{
        let source=string(&r["source"]);
        let name=if source.is_empty(){"付款记录".into()}else{file_label(source,string(&r["source_hash"]),false)};
        json!({"id":r["id"],"name":name,"source":source,"invoice_ids":r["invoice_ids"],"amount":checks::payment_amount(&r["recognition"]["amount"])})
    }).collect();
    let groups = checks::payment_groups(&mut invoices, &mut payments);
    let mut result = json!({"name":p["name"],"root":root,"step":p["current_step"],"dirty":dirty,"exports":p["exports"]});
    result["invoices"] = V::Array(invoices);
    result["forms"] = V::Array(forms);
    result["payments"] = V::Array(payments);
    result["payment_groups"] = V::Array(groups);
    if !opened {
        result["message"] = json!("");
        result["suggestions"] = json!([])
    }
    result
}

pub fn find<'a>(p: &'a mut V, kind: &str, id: &V) -> Result<&'a mut V> {
    p[kind]
        .as_array_mut()
        .unwrap()
        .iter_mut()
        .find(|r| r["id"] == *id)
        .context("未找到指定记录，请重新打开项目")
}
fn toggle(v: &mut V, id: &V, insert: bool) {
    let list = v.as_array_mut().unwrap();
    if !insert {
        list.retain(|x| x != id)
    } else if !list.contains(id) {
        list.push(id.clone())
    }
}
fn associate(p: &mut V, q: &V, op: &str) -> Result<()> {
    for id in q["ids"].as_array().context("缺少发票列表")? {
        find(p, "invoices", id)?;
        if op == "assign" || op == "unassign" {
            let f = find(p, "reimbursement_forms", &q["form"])?;
            let add = op == "assign";
            if !add || !rows(f, "invoice_ids").contains(id) {
                toggle(&mut f["manual_invoice_ids"], id, add);
                toggle(&mut f["invoice_ids"], id, add);
                if add || rows(f, "auto_invoice_ids").contains(id) {
                    toggle(&mut f["excluded_invoice_ids"], id, !add)
                }
            }
            if add {
                toggle(&mut p["groups"], &q["form"], true)
            }
        } else {
            for rid in q["records"].as_array().context("缺少付款记录")? {
                let r = find(p, "payment_records", rid)?;
                toggle(&mut r["invoice_ids"], id, op == "link");
                let i = find(p, "invoices", id)?;
                toggle(&mut i["payment_ids"], rid, op == "link");
            }
        }
    }
    Ok(())
}

pub fn reconcile(p: &mut V) {
    let mut by_number: HashMap<String, Vec<V>> = HashMap::new();
    let mut live = HashSet::new();
    for invoice in rows(p, "invoices") {
        let code = string(&invoice["number"]);
        live.insert(invoice["id"].clone());
        if !code.is_empty() {
            by_number
                .entry(code.into())
                .or_default()
                .push(invoice["id"].clone());
        }
    }
    for form in p["reimbursement_forms"].as_array_mut().unwrap() {
        let mut automatic = json!([]);
        let mut ambiguous = vec![];
        for code in rows(form, "invoice_numbers") {
            if let Some(candidates) = by_number.get(string(code)) {
                if candidates.len() == 1 {
                    toggle(&mut automatic, &candidates[0], true)
                } else {
                    ambiguous.push(string(code).to_string())
                }
            }
        }
        let mut manual = json!([]);
        for id in rows(form, "manual_invoice_ids") {
            if live.contains(id) {
                toggle(&mut manual, id, true)
            }
        }
        let mut linked = manual.clone();
        for id in automatic.as_array().unwrap() {
            if !rows(form, "excluded_invoice_ids").contains(id) {
                toggle(&mut linked, id, true)
            }
        }
        form["manual_invoice_ids"] = manual;
        form["auto_invoice_ids"] = automatic;
        form["invoice_ids"] = linked;
        let warnings = form["warnings"].as_array_mut().unwrap();
        warnings.retain(|w| !string(w).starts_with("发票号码有多个候选"));
        if !ambiguous.is_empty() {
            warnings.push(json!(format!(
                "发票号码有多个候选记录，请在分组步骤中手动选择：{}",
                ambiguous.join("、")
            )));
        }
        let ready = !rows(form, "invoice_numbers").is_empty()
            && !string(&form["date"]).is_empty()
            && !string(&form["project_code"]).is_empty();
        form["status"] = json!(if ready { "ready" } else { "needs_review" });
    }
}

pub fn change(p: &mut V, q: &V) -> Result<()> {
    let op = string(&q["op"]);
    if op == "step" {
        ensure!(matches!(q["step"].as_i64(), Some(1..=6)), "步骤无效");
        p["current_step"] = q["step"].clone();
        return Ok(());
    }
    let action = if op == "link_pairs" {
        let pairs = q["pairs"].as_array().context("缺少付款关联")?;
        ensure!(!pairs.is_empty(), "未选择任何付款关联");
        for pair in pairs {
            let invoice = find(p, "invoices", &pair["invoice"])?;
            toggle(&mut invoice["payment_ids"], &pair["record"], true);
            let payment = find(p, "payment_records", &pair["record"])?;
            toggle(&mut payment["invoice_ids"], &pair["invoice"], true);
        }
        "调整单据关联"
    } else if op == "form_fields" {
        let f = find(p, "reimbursement_forms", &q["id"])?;
        let values = &q["values"];
        for key in ["date", "project_code", "invoice_numbers"] {
            if let Some(v) = values.get(key) {
                f[key] = v.clone()
            }
        }
        f["warnings"] = values.get("warnings").cloned().unwrap_or_else(|| json!([]));
        ensure!(
            f["warnings"].is_array() && f["invoice_numbers"].is_array(),
            "报销单字段无效"
        );
        reconcile(p);
        "更新报销单"
    } else if matches!(op, "assign" | "unassign" | "link" | "unlink") {
        associate(p, q, op)?;
        "调整单据关联"
    } else {
        let i = find(p, "invoices", &q["id"])?;
        if op == "review" {
            i["reviewed"] = json!(true);
            let mut issues = checks::check(i).0;
            let note = q["note"].as_str().context("备注格式无效")?;
            let needs_note = i["complete"] != true || !rows(i, "warnings").is_empty();
            i["review_note"] = json!(note);
            i["history"]
                .as_array_mut()
                .unwrap()
                .push(json!({"time":now(),"action":"人工确认全部页面及明细","note":note}));
            let invoices = rows(p, "invoices");
            let row = invoices.iter().find(|i| i["id"] == q["id"]).unwrap();
            if checks::conflict(invoices, row) {
                issues.insert(0, checks::CONFLICT.into())
            }
            ensure!(issues.is_empty(), "{}", issues.join("\n"));
            ensure!(!needs_note || !note.trim().is_empty(), "请填写核对备注");
        } else {
            let before: serde_json::Map<_, _> = i
                .as_object()
                .unwrap()
                .iter()
                .filter(|(k, _)| !matches!(k.as_str(), "history" | "raw_responses"))
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            let action = if op == "edit" {
                "编辑票面信息"
            } else if op == "item" {
                "编辑逐项明细"
            } else {
                "删除明细"
            };
            i["history"]
                .as_array_mut()
                .unwrap()
                .push(json!({"time":now(),"action":action,"before":before}));
            i["reviewed"] = json!(false);
            i["review_note"] = json!("");
            let entries = i["items"].as_array_mut().unwrap();
            if op == "edit" {
                for key in [
                    "number",
                    "seller",
                    "buyer",
                    "date",
                    "total_net",
                    "total_tax",
                    "total_gross",
                ] {
                    i[key] = q["values"].get(key).context("票面字段不完整")?.clone();
                }
                reconcile(p);
            } else if op == "delete_item" {
                entries.retain(|item| item["id"] != q["item"]);
            } else {
                let vals = &q["values"];
                let page = vals["page"]
                    .as_i64()
                    .or_else(|| string(&vals["page"]).trim().parse().ok())
                    .context("来源页码无效")?;
                let pos = entries.iter().position(|item| item["id"] == q["item"]);
                let item = if let Some(idx) = pos {
                    &mut entries[idx]
                } else {
                    let mut entry = item_template();
                    entry["id"] = uid();
                    entries.push(entry);
                    entries.last_mut().unwrap()
                };
                item["page"] = json!(page.max(1));
                for key in [
                    "name",
                    "spec",
                    "unit",
                    "quantity",
                    "net",
                    "tax",
                    "gross_amount",
                    "discount",
                ] {
                    if let Some(v) = vals.get(key) {
                        item[key] = v.clone()
                    }
                }
            }
        }
        "更新发票明细"
    };
    p["revision"] = json!(p["revision"]
        .as_u64()
        .and_then(|n| n.checked_add(1))
        .context("修订号无效")?);
    p["events"]
        .as_array_mut()
        .unwrap()
        .push(json!({"time":now(),"action":action}));
    Ok(())
}
