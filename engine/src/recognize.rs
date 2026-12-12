use crate::{
    api::Settings,
    checks, emit, import,
    model::{self, uid},
    now,
    preview::Preview,
    rows,
    store::Project,
    string,
};
use anyhow::{ensure, Context, Result};
use regex::Regex;
use serde_json::{json, Value as V};
use std::{
    fs,
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        LazyLock,
    },
};

pub const INVOICE: &str = include_str!("prompt.txt");
pub const FORM: &str = include_str!("reimbursement_prompt.txt");
static CODE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)AQ\s*[0-9]+").unwrap());
static DATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(20[0-9]{2})\s*[年./-]\s*([0-9]{1,2})\s*[月./-]\s*([0-9]{1,2})|(?:^|[^0-9])(20[0-9]{6})(?:$|[^0-9])").unwrap()
});
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new("[0-9]+").unwrap());

pub fn text(v: &V) -> String {
    if v.is_null() {
        String::new()
    } else if let Some(s) = v.as_str() {
        s.trim().into()
    } else {
        v.to_string()
    }
}
fn numeric(v: &V) -> V {
    let s = text(v).replace(',', "");
    if s.is_empty() {
        V::Null
    } else {
        V::String(s)
    }
}
fn date(s: &str) -> Option<String> {
    let c = DATE.captures(s)?;
    let d = if let Some(v) = c.get(4) {
        chrono::NaiveDate::parse_from_str(v.as_str(), "%Y%m%d").ok()?
    } else {
        chrono::NaiveDate::from_ymd_opt(c[1].parse().ok()?, c[2].parse().ok()?, c[3].parse().ok()?)?
    };
    Some(d.to_string())
}
fn code(s: &str) -> Option<String> {
    CODE.find(s).map(|m| {
        m.as_str()
            .split_whitespace()
            .collect::<String>()
            .to_ascii_uppercase()
    })
}
pub fn form_text(s: &str) -> Result<V> {
    let lines: Vec<_> = s.lines().collect();
    let mut numbers = vec![];
    let mut warnings = vec![];
    let mut day = None;
    for (index, line) in lines.iter().enumerate() {
        if ["发票号", "票据号码"].iter().any(|k| line.contains(k)) {
            for row in lines.iter().skip(index).take(3) {
                for value in DIGITS.find_iter(row).map(|v| v.as_str()) {
                    if (18..=24).contains(&value.len()) && !numbers.contains(&value) {
                        numbers.push(value)
                    }
                }
            }
        }
        if day.is_none() && line.contains("日期") && !line.contains("开票日期") {
            day = date(&lines[index..(index + 2).min(lines.len())].join(" "))
        }
    }
    if numbers.is_empty() {
        for value in DIGITS.find_iter(s).map(|v| v.as_str()) {
            if (18..=24).contains(&value.len()) && !numbers.contains(&value) {
                numbers.push(value)
            }
        }
    }
    if day.is_none() {
        day = date(s);
        if day.is_some() {
            warnings.push("日期未能从报销日期标签附近确认，请检查是否误取开票日期")
        }
    }
    let project = code(s);
    if day.is_none() {
        warnings.push("未能从 PDF 文本提取报销日期")
    }
    if project.is_none() {
        warnings.push("未能从 PDF 文本提取 AQ 项目编号")
    }
    if numbers.is_empty() {
        warnings.push("未能从 PDF 文本提取发票号码")
    }
    Ok(
        json!({"date":day.unwrap_or_default(),"project_code":project.unwrap_or_default(),"invoice_numbers":numbers,"warnings":warnings,"extraction_method":"local-text"}),
    )
}

fn form_fields(pages: &[V]) -> V {
    let mut numbers = vec![];
    let mut day = String::new();
    let mut project = String::new();
    let mut warnings = vec![];
    for page in pages {
        for raw in rows(page, "invoice_numbers") {
            let number: String = text(raw).chars().filter(char::is_ascii_digit).collect();
            if (8..=30).contains(&number.len()) && !numbers.contains(&number) {
                numbers.push(number)
            }
        }
        for (target, value, label) in [
            (&mut day, date(&text(&page["date"])), "日期"),
            (&mut project, code(&text(&page["project_code"])), "项目编号"),
        ] {
            if let Some(v) = value {
                if !target.is_empty() && *target != v {
                    warnings.push(format!("多页识别出的{label}不一致"))
                } else {
                    *target = v
                }
            }
        }
        warnings.extend(rows(page, "warnings").iter().map(text));
    }
    if numbers.is_empty() {
        warnings.push("图像识别未提取到发票号码".into())
    }
    if day.is_empty() {
        warnings.push("图像识别未提取到报销日期".into())
    }
    if project.is_empty() {
        warnings.push("图像识别未提取到 AQ 项目编号".into())
    }
    json!({"invoice_numbers":numbers,"date":day,"project_code":project,"warnings":warnings})
}

pub fn xml(bytes: &[u8]) -> Result<V> {
    let doc =
        roxmltree::Document::parse(std::str::from_utf8(bytes)?).context("无法读取电子发票 XML")?;
    fn field<'a>(node: roxmltree::Node<'a, '_>, name: &str) -> Option<&'a str> {
        node.children()
            .find(|c| c.tag_name().name() == name)?
            .text()
            .map(str::trim)
    }
    let get = |section: &str, key: &str| {
        doc.descendants()
            .find(|n| n.tag_name().name() == section)
            .and_then(|n| field(n, key))
    };
    let number = get("TaxSupervisionInfo", "InvoiceNumber").or_else(|| get("Header", "EIid"));
    let mut items = vec![];
    for row in doc
        .descendants()
        .filter(|n| n.tag_name().name() == "IssuItemInformation")
    {
        items.push(json!({"name":field(row,"ItemName"),"spec":field(row,"SpecMod"),"unit":field(row,"MeaUnits"),
            "quantity":field(row,"Quantity"),"net":field(row,"Amount"),"tax":field(row,"ComTaxAm")}));
    }
    ensure!(
        number.is_some_and(|v| !v.is_empty()) && !items.is_empty(),
        "XML 不是支持的逐项电子发票结构"
    );
    Ok(
        json!({"number":number,"seller":get("SellerInformation","SellerName"),"buyer":get("BuyerInformation","BuyerName"),
    "date":get("TaxSupervisionInfo","IssueTime"),"total_net":get("BasicInformation","TotalAmWithoutTax"),
    "total_tax":get("BasicInformation","TotalTaxAm"),"total_gross":get("BasicInformation","TotalTax-includedAmount"),
    "items":items,"complete":true,"warnings":[]}),
    )
}

fn snapshot(i: &mut V, action: &str) {
    let mut before = i.clone();
    before.as_object_mut().unwrap().remove("history");
    before.as_object_mut().unwrap().remove("raw_responses");
    i["history"]
        .as_array_mut()
        .unwrap()
        .push(json!({"action":action,"time":now(),"before":before}));
    i["reviewed"] = json!(false);
    i["review_note"] = json!("");
}

pub fn apply(i: &mut V, pages: &[V], engine: &str) -> Result<()> {
    snapshot(
        i,
        if rows(i, "items").is_empty() {
            "首次识别"
        } else {
            "重新识别"
        },
    );
    let mut warnings = vec![];
    let mut items = vec![];
    let keys = [
        "number",
        "seller",
        "buyer",
        "date",
        "total_net",
        "total_tax",
        "total_gross",
    ];
    for key in keys {
        i[key] = if key.starts_with("total_") {
            V::Null
        } else {
            json!("")
        }
    }
    for (n, page) in pages.iter().enumerate() {
        let index = n + 1;
        for key in keys {
            let val = if key.starts_with("total_") {
                numeric(&page[key])
            } else {
                json!(text(&page[key]))
            };
            if val.is_null() || val == "" {
                continue;
            }
            if !i[key].is_null() && i[key] != "" && i[key] != val {
                warnings.push(format!("第 {index} 页 {key} 与其他页不一致"))
            } else {
                i[key] = val
            }
        }
        if page.get("warnings").is_some_and(|v| !v.is_array()) {
            warnings.push(format!("第 {index} 页：模型返回的疑点字段格式异常"))
        }
        warnings.extend(
            rows(page, "warnings")
                .iter()
                .map(|w| format!("第 {index} 页：{}", text(w))),
        );
        for item in page["items"]
            .as_array()
            .with_context(|| format!("第 {index} 页缺少明细数组"))?
        {
            ensure!(item.is_object(), "第 {index} 页明细格式无效");
            items.push(json!({"id":uid(),"name":text(&item["name"]),"spec":text(&item["spec"]),"unit":text(&item["unit"]),
                "quantity":numeric(&item["quantity"]),"net":numeric(&item["net"]),"tax":numeric(&item["tax"]),
                "page":index,"discount":item["discount"].as_bool(),"gross_amount":numeric(&item["gross_amount"])}))
        }
    }
    i["raw_responses"]
        .as_array_mut()
        .unwrap()
        .push(json!({"engine":engine,"pages":pages}));
    i["items"] = V::Array(items);
    i["warnings"] = json!(warnings);
    i["complete"] = json!(!pages.is_empty() && pages.iter().all(|v| v["complete"] == true));
    i["engine"] = json!(engine);
    i["error"] = json!("");
    i["page_count"] = json!(pages.len());
    i["state"] = json!("recognized");
    Ok(())
}

fn signature(i: &V) -> V {
    let norm = |val: &V| {
        checks::number(val)
            .map(|d| json!(d.normalize().to_string()))
            .unwrap_or_else(|| val.clone())
    };
    let items: Vec<_> = rows(i, "items")
        .iter()
        .map(|entry| {
            let mut row = entry.clone();
            row.as_object_mut().unwrap().remove("page");
            row.as_object_mut().unwrap().remove("id");
            for key in ["quantity", "net", "tax", "gross_amount"] {
                row[key] = norm(&entry[key])
            }
            row
        })
        .collect();
    json!([
        i["number"],
        i["seller"],
        i["date"],
        norm(&i["total_net"]),
        norm(&i["total_tax"]),
        norm(&i["total_gross"]),
        items
    ])
}
pub fn merge(p: &mut V, id: &V) {
    let list = p["invoices"].as_array_mut().unwrap();
    let Some(from) = list.iter().position(|i| i["id"] == *id) else {
        return;
    };
    let source = &list[from];
    if string(&source["number"]).is_empty() {
        return;
    }
    let sig = signature(source);
    let Some(to) = list.iter().position(|i| {
        i["id"] != *id
            && i["number"] == source["number"]
            && (i["group"] == "" || source["group"] == "" || i["group"] == source["group"])
            && signature(i) == sig
    }) else {
        return;
    };
    let source = source.clone();
    let dest = &mut list[to];
    for k in [
        "sources",
        "hashes",
        "warnings",
        "payment_ids",
        "raw_responses",
    ] {
        let values = dest[k].as_array_mut().unwrap();
        for val in rows(&source, k) {
            if k == "raw_responses" || !values.contains(val) {
                values.push(val.clone())
            }
        }
    }
    if dest["group"] == "" {
        dest["group"] = source["group"].clone()
    }
    dest["reviewed"] = json!(false);
    dest["review_note"] = json!("");
    dest["complete"] = json!(dest["complete"] == true && source["complete"] == true);
    let kept = dest["id"].clone();
    list.remove(from);
    for table in ["payment_records", "reimbursement_forms"] {
        for row in p[table].as_array_mut().unwrap() {
            for k in ["invoice_ids", "manual_invoice_ids", "excluded_invoice_ids"] {
                if let Some(values) = row[k].as_array_mut() {
                    if values.contains(id) {
                        values.retain(|v| v != id);
                        if !values.contains(&kept) {
                            values.push(kept.clone())
                        }
                    }
                }
            }
        }
    }
    p["events"]
        .as_array_mut()
        .unwrap()
        .push(json!({"action":"合并同票相同内容","removed":source,"kept":kept,"time":now()}))
}

pub struct Reader<'a> {
    pub preview: &'a mut Preview,
    pub settings: &'a mut Settings,
    pub cancel: &'a AtomicBool,
}
impl Reader<'_> {
    pub fn stopped(&self) -> bool {
        self.cancel.load(Ordering::SeqCst)
    }
    pub fn pages(&mut self, path: &Path, prompt: &str, limit: u32) -> Result<Vec<V>> {
        self.settings.settings(None)?;
        let mut pages = vec![];
        loop {
            ensure!(!self.stopped(), "任务已停止");
            let n = pages.len() as u32;
            let img = if path
                .extension()
                .is_some_and(|s| s.eq_ignore_ascii_case("pdf"))
            {
                self.preview.library()?.render(path, n, limit as f64)?
            } else {
                Preview::raster(path, limit)?
            };
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            emit(&json!({"progress":format!("{name} · 第 {}/{} 页",n+1,img.pages)}))?;
            pages.push(self.settings.call(&img, prompt, self.cancel)?);
            if n + 1 >= img.pages {
                break;
            }
        }
        Ok(pages)
    }
    fn invoice(&mut self, i: &mut V, practice: bool, root: &Path) -> Result<()> {
        let pdf = rows(i, "sources")
            .iter()
            .filter_map(V::as_str)
            .find(|s| s.to_ascii_lowercase().ends_with(".pdf") && Path::new(s).is_file());
        if let Some(path) = pdf {
            if practice {
                let samples: V =
                    serde_json::from_slice(&fs::read(root.join("示例识别结果.json"))?)?;
                let hash = import::hash(&fs::read(path)?);
                let sample = samples
                    .get(&hash)
                    .context("仅配套的两张练习 PDF 可使用示例识别结果")?;
                return apply(
                    i,
                    std::slice::from_ref(sample),
                    "PDF 教学样例（预置识别结果）",
                );
            }
            let pages = self.pages(Path::new(path), INVOICE, 2400)?;
            let cfg = self.settings.settings(None)?;
            return apply(i, &pages, string(&cfg["model"]));
        }
        let path = rows(i, "sources")
            .iter()
            .filter_map(V::as_str)
            .find(|s| s.to_ascii_lowercase().ends_with(".xml"))
            .context("没有可读取的 PDF 来源文件")?;
        apply(i, &[xml(&fs::read(path)?)?], "电子发票 XML")
    }
    pub fn run(&mut self, p: &mut Project, q: &V) -> Result<V> {
        let _guard = p.lock()?;
        let mut message = String::new();
        if q["op"] == "form_ocr" {
            let form = model::find(&mut p.data, "reimbursement_forms", &q["id"])?;
            let pages = self.pages(Path::new(string(&form["source"])), FORM, 2400)?;
            if !self.stopped() {
                let mut next = p.data.clone();
                model::change(
                    &mut next,
                    &json!({"op":"form_fields","id":q["id"],"values":form_fields(&pages)}),
                )?;
                p.commit(next, p.files.clone(), true)?;
            }
        } else {
            for id in rows(q, "ids") {
                if self.stopped() {
                    break;
                }
                let mut next = p.data.clone();
                let Ok(original) = model::find(&mut next, "invoices", id) else {
                    continue;
                };
                let mut candidate = original.clone();
                let result = self.invoice(&mut candidate, q["practice_pdf"] == true, &p.root);
                if self.stopped() {
                    break;
                }
                match result {
                    Ok(()) => {
                        *original = candidate;
                        merge(&mut next, id)
                    }
                    Err(e) => {
                        let msg = e.to_string();
                        original["error"] = json!(msg);
                        if rows(original, "items").is_empty() {
                            original["state"] = json!("error")
                        } else {
                            snapshot(original, "重新识别失败");
                            original["warnings"]
                                .as_array_mut()
                                .unwrap()
                                .push(json!(msg))
                        }
                        let label = if original["number"] == "" {
                            Path::new(string(&original["sources"][0]))
                                .file_name()
                                .unwrap_or_default()
                                .to_string_lossy()
                                .to_string()
                        } else {
                            text(&original["number"])
                        };
                        message.push_str(&format!("{label}：{msg}\n"));
                    }
                }
                model::reconcile(&mut next);
                import::changed(&mut next, "识别发票")?;
                p.commit(next, p.files.clone(), true)?;
            }
        }
        let mut state = p.view(false);
        state["message"] = if self.stopped() {
            json!("任务已停止")
        } else {
            json!(message)
        };
        Ok(state)
    }
}
