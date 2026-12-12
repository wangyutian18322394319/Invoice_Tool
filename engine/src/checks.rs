use crate::{rows, string};
use rust_decimal::Decimal as D;
use serde_json::{json, Value as V};
use std::collections::{HashMap, HashSet};

fn blank(v: &V) -> bool {
    v.is_null() || v.as_str().is_some_and(|s| s.trim().is_empty())
}
fn parse(s: &str) -> Option<D> {
    let s = s.trim();
    D::from_str_exact(s)
        .ok()
        .or_else(|| D::from_scientific(s).ok())
}
pub fn number(v: &V) -> Option<D> {
    if v.is_number() {
        return parse(&v.to_string());
    }
    let s = v.as_str()?;
    if s.contains(',') {
        parse(&s.replace(',', ""))
    } else {
        parse(s)
    }
}
fn price(d: D, dp: u32) -> String {
    let rounded = d.round_dp(dp);
    let sign = if rounded.is_zero() && d.is_sign_negative() {
        "-"
    } else {
        ""
    };
    format!("{sign}{rounded:.width$}", width = dp as usize)
}
pub fn money(d: D) -> String {
    price(d, 2)
}
fn plus(a: Option<D>, b: Option<D>) -> Option<D> {
    a?.checked_add(b?)
}
fn diff(a: Option<D>, b: Option<D>) -> Option<D> {
    a?.checked_sub(b?)
}
pub fn discount(item: &V) -> bool {
    if let Some(value) = item["discount"].as_bool() {
        return value;
    }
    for key in ["name", "spec"] {
        let text = string(&item[key]).to_ascii_lowercase();
        if ["折扣", "折让", "优惠", "discount"]
            .iter()
            .any(|tag| text.contains(tag))
        {
            return true;
        }
    }
    let amount = if blank(&item["net"]) {
        &item["gross_amount"]
    } else {
        &item["net"]
    };
    blank(&item["quantity"]) && number(amount).is_some_and(|v| v < D::ZERO)
}

fn item_view(item: &V, index: usize) -> (V, [Option<D>; 3], Vec<String>) {
    let mut issues = vec![];
    let mut warn = |s: &str| issues.push(format!("第 {index} 项{s}"));
    let deduction = discount(item);
    if !deduction {
        if blank(&item["name"]) {
            warn("缺少材料名称")
        }
        if blank(&item["unit"]) {
            warn("缺少单位")
        }
    }
    let custom = !blank(&item["gross_amount"]);
    let qty = number(&item["quantity"]);
    let net = number(&item["net"]);
    let tax = number(&item["tax"]);
    for (key, label, value) in [
        ("quantity", "数量", qty),
        ("net", "不含税金额", net),
        ("tax", "税额", tax),
    ] {
        if deduction && blank(&item[key]) && (key == "quantity" || custom) {
            continue;
        }
        match value {
            None => warn(&format!("{label}缺失或无效")),
            Some(v) if key == "quantity" => {
                if !deduction && v <= D::ZERO {
                    warn("数量必须大于 0")
                }
            }
            Some(v) if v != v.round_dp(2) => warn(&format!("{label}超过分位，请核对原票")),
            _ => (),
        }
    }
    let sum = plus(net, tax);
    let supplied = number(&item["gross_amount"]);
    if custom {
        if let Some(d) = supplied {
            if d != d.round_dp(2) {
                warn("含税金额超过分位")
            }
            if !blank(&item["net"]) && !blank(&item["tax"]) {
                match sum {
                    None => warn("含税金额无效"),
                    Some(s) if s != d => warn("含税金额与金额加税额不一致"),
                    _ => (),
                }
            }
        } else {
            warn("含税金额无效")
        }
    }
    let gross = if deduction && custom { supplied } else { sum };
    if deduction {
        match gross {
            Some(v) if v > D::ZERO => warn("折扣金额应为零或负数"),
            None => warn("请填写含税金额，或同时填写不含税金额和税额"),
            _ => (),
        }
    }
    if !(deduction && blank(&item["page"])) && item["page"].as_i64().unwrap_or(0) < 1 {
        warn("来源页码无效")
    }
    let mut view = item.clone();
    view["issues"] = json!(issues);
    if let Some(g) = gross {
        view["gross"] = json!(money(g));
        if let Some(p) = qty.and_then(|q| g.checked_div(q)) {
            view["unit_price"] = json!(price(p, 4))
        }
    }
    (view, [net, tax, gross], issues)
}

pub fn conflict(invoices: &[V], row: &V) -> bool {
    !string(&row["number"]).is_empty()
        && invoices
            .iter()
            .any(|i| i["id"] != row["id"] && i["number"] == row["number"])
}
pub const CONFLICT: &str = "存在同号码记录，请检查冲突并保留正确记录";

pub fn check(i: &V) -> (Vec<String>, Vec<V>, Vec<V>) {
    let mut issues: Vec<String> = vec![];
    let code = string(&i["number"]);
    if !(8..=30).contains(&code.len()) || !code.bytes().all(|b| b.is_ascii_digit()) {
        issues.push("发票号码缺失或格式异常".into())
    }
    if string(&i["seller"]).trim().is_empty() {
        issues.push("缺少供应商".into())
    }
    let mut items = vec![];
    let mut totals = [Some(D::ZERO); 3];
    if rows(i, "items").is_empty() {
        issues.push("未识别到明细".into())
    }
    for (idx, item) in rows(i, "items").iter().enumerate() {
        let (view, amounts, warnings) = item_view(item, idx + 1);
        for k in 0..3 {
            if totals[k].is_some() && amounts[k].is_some() && plus(totals[k], amounts[k]).is_none()
            {
                issues.push("明细合计超出数值范围".into())
            }
            totals[k] = plus(totals[k], amounts[k]);
        }
        issues.extend(warnings);
        items.push(view)
    }
    let labels = ["不含税合计", "税额合计", "价税合计"];
    let faces = ["total_net", "total_tax", "total_gross"].map(|key| number(&i[key]));
    for k in 0..3 {
        if faces[k].is_none() {
            issues.push(format!("发票{}缺失或无效", labels[k]))
        }
    }
    for k in 0..3 {
        if let (Some(face), Some(actual)) = (faces[k], totals[k]) {
            if face != actual {
                issues.push(format!(
                    "{}不一致：明细 {}，票面 {}",
                    labels[k],
                    money(actual),
                    money(face)
                ))
            }
        }
    }
    if faces.iter().all(Option::is_some) && plus(faces[0], faces[1]) != faces[2] {
        issues.push("票面不含税合计加税额不等于价税合计".into())
    }
    if i["reviewed"] != true {
        if i["complete"] != true {
            issues.push("识别结果未确认覆盖全部明细".into())
        }
        issues.extend(
            rows(i, "warnings")
                .iter()
                .filter_map(V::as_str)
                .map(str::to_string),
        );
        issues.push("待人工核对全部页面及明细".into());
    }
    let mut unique = HashSet::new();
    issues.retain(|w| unique.insert(w.clone()));
    if i["state"] != "recognized" {
        let e = string(&i["error"]);
        issues = vec![if e.is_empty() {
            "尚未完成识别".into()
        } else {
            e.into()
        }];
    }
    let mut comparison = vec![];
    for k in [2, 0, 1] {
        let actual = if items.is_empty() { None } else { totals[k] };
        let difference = diff(faces[k], actual);
        if k == 2 || difference.is_some_and(|d| !d.is_zero()) {
            comparison.push(json!({"label":labels[k],"face":faces[k].map(money),"items":actual.map(money),"difference":difference.map(money)}))
        }
    }
    (issues, items, comparison)
}

pub fn payment_amount(value: &V) -> Option<String> {
    let Some(text) = value.as_str() else {
        return number(value).map(money);
    };
    let stripped = text.replace([',', '，', '￥', '¥', '元'], "");
    let s = stripped.trim();
    if let Some(n) = s.strip_prefix('(').and_then(|s| s.strip_suffix(')')) {
        return parse(&format!("-{n}")).map(money);
    }
    parse(s).map(money)
}

// Connected components span reimbursement forms. Count each payment only once.
pub fn payment_groups(invoices: &mut [V], payments: &mut [V]) -> Vec<V> {
    let index: HashMap<String, usize> = invoices
        .iter()
        .enumerate()
        .map(|(n, i)| (string(&i["id"]).into(), n))
        .collect();
    let mut links = vec![vec![]; invoices.len()];
    for (n, r) in payments.iter().enumerate() {
        for id in rows(r, "invoice_ids") {
            if let Some(&k) = index.get(string(id)) {
                links[k].push(n)
            }
        }
    }
    let mut groups = vec![];
    for (start, linked) in links.iter().enumerate() {
        if linked.is_empty() || !invoices[start]["payment_group"].is_null() {
            continue;
        }
        let mut todo = vec![start];
        let mut members = vec![];
        let mut records = vec![];
        let mut face = Some(D::ZERO);
        let mut paid = Some(D::ZERO);
        let mut missing = 0;
        while let Some(k) = todo.pop() {
            let i = &mut invoices[k];
            if !i["payment_group"].is_null() {
                continue;
            }
            i["payment_group"] = json!(groups.len());
            members.push(i["id"].clone());
            face = plus(face, number(&i["total_gross"]));
            for &n in &links[k] {
                let r = &mut payments[n];
                if !r["payment_group"].is_null() {
                    continue;
                }
                r["payment_group"] = json!(groups.len());
                records.push(r["id"].clone());
                if let Some(amount) = number(&r["amount"]) {
                    paid = plus(paid, Some(amount))
                } else {
                    missing += 1
                }
                todo.extend(
                    rows(r, "invoice_ids")
                        .iter()
                        .filter_map(|id| index.get(string(id)).copied()),
                );
            }
        }
        let difference = if missing == 0 {
            diff(face, paid).map(money)
        } else {
            None
        };
        groups.push(json!({"invoices":members,"payments":records,"face":face.map(money),"subtotal":paid.map(money),"missing":missing,"difference":difference}));
    }
    groups
}
