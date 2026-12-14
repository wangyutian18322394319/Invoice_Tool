//! Native rendering for the two known six-column XLS layouts. Never infer a
//! custom template's formatting from its headers or copy old invoice rows.
mod font;
mod print;
mod workbook;

use crate::{checks, export::HEADERS, string};
use anyhow::{ensure, Context, Result};
use calamine::{Reader, Xls};
use chrono::{Datelike, NaiveDate};
use rust_decimal::{Decimal, RoundingStrategy};
use serde_json::Value as V;
use std::{io::Cursor, path::Path};

const CAMPUS: &str = "781054592bf51aad0ebafe1c6faa0158302dc402a66f1e3e935fd6465e83bb60";
const TITLE: &str = "单位名称：";

pub fn supported(bytes: &[u8]) -> bool {
    bytes == include_bytes!("../../../data/public/验收单.xls")
        || crate::import::hash(bytes) == CAMPUS
}

struct Layout {
    campus: bool,
    sheet: String,
    title: String,
    signatures: [String; 3],
    notes: [String; 2],
    margins: [f64; 6],
    // XLSX row heights (points), physical PDF grid edges and vertical scale
    // measured from the two reference printouts.
    heights: [f32; 4],
    edges: [f32; 7],
    scale: f32,
}

impl Layout {
    fn load(bytes: &[u8]) -> Result<Self> {
        let mut book = Xls::new(Cursor::new(bytes))?;
        let sheet = book
            .sheet_names()
            .first()
            .context("模板没有工作表")?
            .clone();
        let rows = book.worksheet_range(&sheet)?;
        let at = |r, c| {
            rows.get_value((r, c))
                .map(ToString::to_string)
                .unwrap_or_default()
        };
        ensure!(
            HEADERS
                .iter()
                .enumerate()
                .all(|(c, h)| at(3, c as u32).trim() == *h),
            "模板表头不一致"
        );
        let total = (5..rows.height() as u32)
            .find(|&r| at(r, 0).split_whitespace().collect::<String>() == "合计")
            .context("模板缺少合计行")?;
        let campus = crate::import::hash(bytes) == CAMPUS;
        let (margins, heights, edges, scale) = if campus {
            (
                [0.25, 0.25, 0.75, 0.75, 0.3, 0.3],
                [40.5, 20.1, 27.6, 20.1],
                [18.35, 198.55, 231.65, 265.50, 329.0, 384.85, 576.1],
                1.0,
            )
        } else {
            (
                [0.3, 0.3, 0.61, 0.37, 0.1, 0.1],
                [25.5, 18.75, 18.75, 18.75],
                [23.15, 200.20, 232.60, 265.85, 328.40, 383.35, 571.20],
                0.948,
            )
        };
        Ok(Self {
            campus,
            sheet,
            title: at(0, 0),
            signatures: [0, 2, 4].map(|c| at(total + 1, c)),
            notes: [at(total + 2, 0), at(total + 3, 0)],
            margins,
            heights,
            edges,
            scale,
        })
    }
}

struct Item {
    text: [String; 6],
    quantity: Option<Decimal>,
    price: Option<Decimal>,
    amount: Decimal,
    height: f32,
}

struct Form {
    layout: Layout,
    date: Option<NaiveDate>,
    code: String,
    items: Vec<Item>,
    total: Decimal,
    // Each entry starts a page at this zero-based detail index.
    starts: Vec<usize>,
}

impl Form {
    fn new(bytes: &[u8], form: &V, lines: &[V], expected: &str) -> Result<Self> {
        ensure!(!lines.is_empty(), "验收单没有明细");
        let layout = Layout::load(bytes)?;
        let date = match string(&form["date"]) {
            "" => None,
            s => Some(NaiveDate::parse_from_str(s, "%Y-%m-%d").context("报销日期无效")?),
        };
        let mut items = Vec::with_capacity(lines.len());
        let mut total = Decimal::ZERO;
        for line in lines {
            let quantity = checks::number(&line[2]);
            let amount = checks::number(&line[4]).context("明细金额无效")?;
            total = total.checked_add(amount).context("合计金额超出范围")?;
            let price = quantity
                .filter(|q| !q.is_zero())
                .map(|q| amount.checked_div(q).context("单价超出范围"))
                .transpose()?;
            let text = [
                string(&line[0]).to_owned(),
                string(&line[1]).to_owned(),
                quantity
                    .map(|q| q.normalize().to_string())
                    .unwrap_or_default(),
                price
                    .map(|p| {
                        format!(
                            "{:.4}",
                            p.round_dp_with_strategy(4, RoundingStrategy::MidpointAwayFromZero)
                        )
                    })
                    .unwrap_or_default(),
                checks::money(amount),
                string(&line[5]).to_owned(),
            ];
            items.push(Item {
                text,
                quantity,
                price,
                amount,
                height: 20.25,
            });
        }
        ensure!(checks::money(total) == expected, "原始明细合计与验收单不符");
        Ok(Self {
            layout,
            date,
            code: string(&form["project_code"]).to_owned(),
            items,
            total,
            starts: vec![0],
        })
    }

    fn date_labels(&self) -> [String; 3] {
        match self.date {
            Some(d) => [
                d.year().to_string(),
                format!("年  {}月", d.month()),
                format!(" {} 日", d.day()),
            ],
            None => [String::new(), "年     月".into(), "     日".into()],
        }
    }

    fn paginate(&mut self) {
        let l = &self.layout;
        // Excel rounds row heights to pixels and applies printer margins
        // before manual breaks. Leave room for that accumulated rounding.
        let available = (print::HEIGHT - 72.0 * (l.margins[2] + l.margins[3]) as f32 - 12.0)
            / l.scale
            - l.heights.iter().sum::<f32>();
        let footer = 2.0 * l.heights[3] + 2.0 * 21.95;
        let mut used = 0.0;
        for (n, row) in self.items.iter().enumerate() {
            if used + row.height > available {
                self.starts.push(n);
                used = 0.0;
            }
            used += row.height;
        }
        // Do not put the total and signatures on a page without details.
        if used + footer > available {
            let first = *self.starts.last().unwrap();
            let mut rest = footer;
            let mut pos = self.items.len();
            while pos > first + 1
                && self.items.len() - pos < 3
                && rest + self.items[pos - 1].height <= available
            {
                pos -= 1;
                rest += self.items[pos].height;
            }
            self.starts.push(pos);
        }
    }
}

pub fn generate(
    bytes: &[u8],
    form: &V,
    lines: &[V],
    total: &str,
    xlsx: &Path,
    pdf: &Path,
) -> Result<()> {
    let mut data = Form::new(bytes, form, lines, total)?;
    print::render(&mut data, pdf)?;
    workbook::write(&data, xlsx)?;
    workbook::verify(&data, xlsx)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    const STANDARD: &[u8] = include_bytes!("../../../data/public/验收单.xls");

    #[test]
    fn discounts_keep_blank_prices_and_text_never_becomes_a_formula() -> Result<()> {
        let data = Form::new(
            STANDARD,
            &json!({"date":"2026-10-01","project_code":"00123"}),
            &[
                json!(["=1+2", "套", "0.5", true, "10.01", "示例"]),
                json!(["=1+2", "", null, false, "-1.25", "示例"]),
                json!(["=1+2", "", "0", false, "-0.25", "示例"]),
                json!(["长型号", "件", "32", true, "1.00", "示例"]),
            ],
            "9.51",
        )?;
        assert_eq!(data.items[0].text[3], "20.0200");
        assert_eq!(data.items[3].text[3], "0.0313");
        assert!(data.items[1].price.is_none() && data.items[2].price.is_none());
        let tmp = tempfile::tempdir()?;
        let file = tmp.path().join("test.xlsx");
        workbook::write(&data, &file)?;
        workbook::verify(&data, &file)
    }

    #[test]
    fn page_breaks_always_leave_space_for_signatures() -> Result<()> {
        let line = json!(["材料", "件", "2", true, "1.00", "供应商"]);
        for count in [1, 28, 32, 34, 35, 36, 37, 38, 39, 72, 95, 200] {
            let mut form = Form::new(
                STANDARD,
                &V::Null,
                &vec![line.clone(); count],
                &format!("{count}.00"),
            )?;
            for row in form.items.iter_mut().step_by(6) {
                row.height = 45.0;
            }
            form.paginate();
            for (i, &start) in form.starts.iter().enumerate() {
                let end = form.starts.get(i + 1).copied().unwrap_or(count);
                assert!(start < end);
                let rows: f32 = form.items[start..end].iter().map(|r| r.height).sum();
                let height = rows
                    + form.layout.heights.iter().sum::<f32>()
                    + if end == count { 81.4 } else { 0.0 };
                assert!(height * form.layout.scale + 72.0 * (0.61 + 0.37) < print::HEIGHT);
            }
        }
        Ok(())
    }
}
