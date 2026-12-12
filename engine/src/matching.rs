use crate::{
    checks, export, now,
    recognize::{text, Reader},
    rows,
    store::Project,
    string,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value as V};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
};

fn cents(v: &V) -> Option<i64> {
    checks::payment_amount(v)?.replace('.', "").parse().ok()
}

// Retain at most one solution per subtotal and a marker for ambiguity.
// Each iteration only extends solutions from the previous iteration.
fn unique(candidates: Vec<(String, i64)>, target: i64) -> Option<Vec<String>> {
    if target <= 0 {
        return None;
    }
    let mut states = HashMap::from([(0i64, Some(Vec::<usize>::new()))]);
    for (n, (_, amount)) in candidates.iter().enumerate() {
        if *amount <= 0 || *amount > target {
            continue;
        }
        let mut fresh = Vec::new();
        for (subtotal, keys) in &states {
            if *subtotal <= target - amount {
                let next = keys.as_ref().map(|v| {
                    let mut ids = v.clone();
                    ids.push(n);
                    ids
                });
                fresh.push((subtotal + amount, next));
            }
        }
        for (sum, keys) in fresh {
            states.entry(sum).and_modify(|v| *v = None).or_insert(keys);
        }
        if states.len() > 100_000 || states.get(&target).is_some_and(Option::is_none) {
            return None;
        }
    }
    Some(
        states
            .remove(&target)??
            .into_iter()
            .map(|n| candidates[n].0.clone())
            .collect(),
    )
}
fn digits(v: &V) -> String {
    text(v).chars().filter(char::is_ascii_digit).collect()
}

fn analyze(candidates: &[V], pages: &[V], model: &V) -> V {
    let by_number: HashMap<_, _> = candidates
        .iter()
        .map(|c| (string(&c["number"]), c))
        .collect();
    let first = |key: &str| {
        pages
            .iter()
            .map(|p| text(&p[key]))
            .find(|s| !s.is_empty())
            .unwrap_or_default()
    };
    let mut out = json!({"page_count":pages.len(),"recognized_at":now(),"model":model,"visible_invoice_numbers":[]});
    for key in [
        "date",
        "amount",
        "payer",
        "payee",
        "transaction_id",
        "order_description",
    ] {
        out[key] = json!(first(key))
    }
    let allowed = |key: &str| {
        let mut ids = vec![];
        for n in pages.iter().flat_map(|p| rows(p, key)).map(digits) {
            if by_number.contains_key(n.as_str()) && !ids.contains(&n) {
                ids.push(n)
            }
        }
        ids
    };
    out["name_matched_invoice_numbers"] = json!(allowed("name_candidate_invoice_numbers"));
    let declared = allowed("matched_invoice_numbers");
    let target = cents(&out["amount"]);
    let mut eligible = HashMap::new();
    let mut reasons = vec![];
    for page in pages {
        let reason = text(&page["reasoning"]);
        if !reason.is_empty() && !reasons.contains(&reason) {
            reasons.push(reason)
        }
        for item in rows(page, "invoice_matches") {
            let number = digits(&item["invoice_number"]);
            let confidence = text(&item["confidence"]).to_lowercase();
            if !declared.contains(&number) || !matches!(confidence.as_str(), "high" | "medium") {
                continue;
            }
            let evidence = rows(
                item,
                if item.get("evidence_codes").is_some() {
                    "evidence_codes"
                } else {
                    "evidence"
                },
            );
            let amount = cents(&by_number[number.as_str()]["total_gross"]);
            let exact =
                evidence.iter().any(|v| v == "total_exact") && target.is_some() && amount == target;
            let split = evidence.iter().any(|v| v == "split_total_sum");
            if !evidence.iter().any(|v| v == "item_name_match") || !(exact || split) {
                continue;
            }
            let mut codes = vec!["item_name_match"];
            if exact {
                codes.push("total_exact")
            }
            if split {
                codes.push("split_total_sum")
            }
            let result = json!({"invoice_number":number,"confidence":confidence,"evidence":codes,"reasoning":text(&item["reasoning"])});
            if confidence == "high" || !eligible.contains_key(&number) {
                eligible.insert(number, result);
            }
        }
    }
    let amounts = candidates
        .iter()
        .filter_map(|c| {
            let n = string(&c["number"]);
            if !eligible.contains_key(n) {
                return None;
            }
            Some((n.to_string(), cents(&c["total_gross"])?))
        })
        .collect();
    let selected = target.and_then(|t| unique(amounts, t)).unwrap_or_default();
    out["invoice_matches"] = V::Array(selected.iter().map(|n| eligible[n].clone()).collect());
    out["matched_invoice_numbers"] = json!(selected);
    out["reasoning"] = json!(reasons.join("；"));
    out
}

pub fn run(p: &mut Project, q: &V, reader: &mut Reader) -> Result<V> {
    let _guard = p.lock()?;
    let mut next = p.data.clone();
    let form = rows(&p.data, "reimbursement_forms")
        .iter()
        .find(|f| f["id"] == q["form"])
        .context("请先选择报销单")?;
    let invoices: Vec<_> = rows(form, "invoice_ids")
        .iter()
        .filter_map(|id| {
            rows(&p.data, "invoices").iter().find(|i| {
                i["id"] == *id
                    && i["state"] == "recognized"
                    && i["number"] != ""
                    && !checks::conflict(rows(&p.data, "invoices"), i)
            })
        })
        .collect();
    ensure!(
        !invoices.is_empty(),
        "请先把无票号冲突的已识别发票加入当前报销单"
    );
    let candidates: Vec<_> = invoices
        .iter()
        .map(|i| {
            let mut seen = HashSet::new();
            let names: Vec<_> = export::display_names(i)
                .into_iter()
                .filter(|s| !s.is_empty() && seen.insert(*s))
                .collect();
            json!({"number":i["number"],"total_gross":i["total_gross"],"item_names":names})
        })
        .collect();
    let prompt = format!(
        "{}{}",
        include_str!("payment_prompt.txt"),
        serde_json::to_string(&candidates)?
    );
    let config = reader.settings.settings(None)?;
    let mut results = vec![];
    let mut suggestions = vec![];
    let mut message = String::new();
    for row in next["payment_records"].as_array_mut().unwrap() {
        if reader.stopped() {
            break;
        }
        if !rows(q, "records").contains(&row["id"]) {
            continue;
        }
        let path = Path::new(string(&row["source"]));
        match reader.pages(path, &prompt, 2200) {
            Ok(pages) => {
                if reader.stopped() {
                    break;
                }
                let result = analyze(&candidates, &pages, &config["model"]);
                for invoice in &invoices {
                    if rows(&result, "matched_invoice_numbers").contains(&invoice["number"]) {
                        suggestions.push(json!({"record":row["id"],"invoice":invoice["id"],"reason":result["reasoning"]}))
                    }
                }
                results.push((text(&row["id"]), result.clone()));
                row["recognition"] = result;
            }
            Err(e) => message.push_str(&format!(
                "{}：{e}\n",
                path.file_name().unwrap_or_default().to_string_lossy()
            )),
        }
    }
    for invoice in &invoices {
        let Some(target) = cents(&invoice["total_gross"]) else {
            continue;
        };
        let amounts = results
            .iter()
            .filter(|(_, r)| {
                rows(r, "name_matched_invoice_numbers").contains(&invoice["number"])
                    && rows(r, "matched_invoice_numbers").is_empty()
            })
            .filter_map(|(id, r)| Some((id.clone(), cents(&r["amount"])?)))
            .collect();
        if let Some(group) = unique(amounts, target).filter(|g| g.len() > 1) {
            for id in group {
                suggestions.push(json!({"record":id,"invoice":invoice["id"],"reason":format!("商品名称相符，多笔付款合计 {} 元",text(&invoice["total_gross"]))}))
            }
        }
    }
    if !results.is_empty() {
        p.commit(next, p.files.clone(), true)?
    }
    let mut result = p.view(false);
    result["suggestions"] = V::Array(suggestions);
    result["message"] = if reader.stopped() {
        json!("任务已停止")
    } else {
        json!(message)
    };
    Ok(result)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn unique_or_ambiguous() {
        let make = |nums: &[i64]| {
            nums.iter()
                .enumerate()
                .map(|(n, v)| (n.to_string(), *v))
                .collect()
        };
        assert_eq!(unique(make(&[100, 200, 800]), 300).unwrap(), ["0", "1"]);
        for v in [&[100, 100, 200][..], &[100, 200, 300], &[100, 201], &[150]] {
            assert!(unique(make(v), 300).is_none())
        }
    }
    #[test]
    fn requires_both_name_and_amount() {
        let candidates = [json!({"number":"12345678","total_gross":"1.20"})];
        let page = json!({"matched_invoice_numbers":["12345678"],"invoice_matches":[{"invoice_number":"12345678","confidence":"high","evidence":["item_name_match","total_exact"]}],"amount":"￥1.20"});
        for (amount, valid) in [("￥1.20", true), ("1.30", false), ("", false)] {
            let mut updated = page.clone();
            updated["amount"] = json!(amount);
            assert_eq!(
                rows(
                    &analyze(&candidates, &[updated], &V::Null),
                    "matched_invoice_numbers"
                )
                .len(),
                usize::from(valid)
            );
        }
        let mut bad = page;
        bad["invoice_matches"][0]["evidence"] = json!(["total_exact"]);
        assert!(rows(
            &analyze(&candidates, &[bad], &V::Null),
            "matched_invoice_numbers"
        )
        .is_empty());
    }
}
