use super::{Form, HEADERS, TITLE};
use anyhow::{ensure, Context, Result};
use calamine::{open_workbook, Data, DataType, Reader, Xlsx};
use rust_decimal::{prelude::ToPrimitive, Decimal};
use rust_xlsxwriter::{Format, FormatAlign::*, FormatBorder::Thin, Formula, Workbook};
use std::path::Path;

fn numeric(n: Decimal) -> Result<f64> {
    n.to_f64().context("验收单数值超出范围")
}

pub(super) fn write(form: &Form, path: &Path) -> Result<()> {
    let mut book = Workbook::new();
    let l = &form.layout;
    // Excel derives the printed width of every column from the Normal style's
    // digit width, even for cells with explicit font and size.
    let widths = if l.campus {
        book.set_default_format(
            &Format::new().set_font_name("宋体").set_font_size(11),
            20,
            72,
        )?;
        [261, 48, 49, 92, 81, 277]
    } else {
        book.set_default_format(
            &Format::new().set_font_name("Arial").set_font_size(10),
            20,
            64,
        )?;
        [229, 42, 43, 81, 71, 243]
    };
    let ws = book.add_worksheet();
    let last = 4 + form.items.len() as u32; // zero-based index of the total
    let [left, right, top, bottom, header, footer] = l.margins;
    ws.set_name(&l.sheet)?
        .set_portrait()
        .set_paper_size(9)
        .set_margins(left, right, top, bottom, header, footer)
        .set_print_center_horizontally(true)
        .set_print_fit_to_pages(1, 0)
        .set_print_area(0, 0, last + 3, 5)?
        .set_repeat_rows(0, 3)?;
    if form.starts.len() > 1 {
        ws.set_page_breaks(
            &form.starts[1..]
                .iter()
                .map(|&r| r as u32 + 4)
                .collect::<Vec<_>>(),
        )?;
    }
    for (c, w) in widths.into_iter().enumerate() {
        ws.set_column_width_pixels(c as u16, w)?;
    }
    for (r, h) in l.heights.iter().enumerate() {
        ws.set_row_height(r as u32, *h as f64)?;
    }
    let base = Format::new()
        .set_font_name("宋体")
        .set_font_size(14)
        .set_align(VerticalCenter);
    let title = base
        .clone()
        .set_font_name("黑体")
        .set_font_size(20)
        .set_bold()
        .set_align(Center);
    let date = base.clone().set_bold().set_align(Left);
    let box14 = base.clone().set_border(Thin);
    let heading = box14.clone().set_align(Center);
    ws.merge_range(0, 0, 0, 5, &l.title, &title)?;
    let [_, month, day] = form.date_labels();
    let year_fmt = date.clone().set_align(Right).set_border_bottom(Thin);
    ws.merge_range(1, 1, 1, 2, "", &year_fmt)?;
    if let Some(d) = form.date {
        use chrono::Datelike;
        ws.write_number_with_format(1, 1, d.year(), &year_fmt)?;
    }
    ws.write_string_with_format(1, 3, month, &date)?;
    ws.write_string_with_format(1, 4, day, &date)?;
    ws.merge_range(2, 0, 2, 3, TITLE, &box14)?;
    ws.merge_range(
        2,
        4,
        2,
        5,
        &form.code,
        &box14.clone().set_shrink().set_num_format("@"),
    )?;
    for (c, h) in HEADERS.iter().enumerate() {
        ws.write_string_with_format(3, c as u16, *h, &heading)?;
    }

    let cell = box14.clone().set_font_size(12);
    let text = cell.clone().set_text_wrap().set_num_format("@");
    let unit = text.clone().set_align(Center);
    let number = cell.clone().set_shrink();
    let integer = number.clone().set_num_format("0");
    let fraction = number.clone().set_num_format("0.############");
    let price = number.clone().set_num_format("0.0000");
    let money = number.set_num_format("0.00");
    for (i, item) in form.items.iter().enumerate() {
        let r = 4 + i as u32;
        ws.set_row_height(r, item.height as f64)?;
        // Never let material names, suppliers or units be interpreted as formulas.
        for (c, style) in [(0, &text), (1, &unit), (5, &text)] {
            ws.write_string_with_format(r, c, &item.text[c as usize], style)?;
        }
        if let Some(q) = item.quantity {
            ws.write_number_with_format(
                r,
                2,
                numeric(q)?,
                if q.fract().is_zero() {
                    &integer
                } else {
                    &fraction
                },
            )?;
        } else {
            ws.write_blank(r, 2, &integer)?;
        }
        if let Some(value) = item.price {
            let n = r + 1;
            let formula = Formula::new(format!("=E{n}/C{n}")).set_result(value.to_string());
            ws.write_formula_with_format(r, 3, formula, &price)?;
        } else {
            ws.write_blank(r, 3, &price)?;
        }
        ws.write_number_with_format(r, 4, numeric(item.amount)?, &money)?;
    }
    ws.set_row_height(last, l.heights[3] as f64)?;
    ws.write_string_with_format(last, 0, "合    计", &box14)?;
    for c in [1, 2, 3, 5] {
        ws.write_blank(last, c, &cell)?;
    }
    let sum = Formula::new(format!("=SUM(E5:E{last})")).set_result(form.total.to_string());
    ws.write_formula_with_format(last, 4, sum, &money)?;
    let sig = base.clone().set_border_top(Thin).set_border_bottom(Thin);
    ws.set_row_height(last + 1, l.heights[3] as f64)?;
    for c in 0..6 {
        let fmt = match c {
            0 => sig.clone().set_border_left(Thin),
            5 => sig.clone().set_border_right(Thin),
            _ => sig.clone(),
        };
        if c % 2 == 0 {
            ws.write_string_with_format(last + 1, c, &l.signatures[c as usize / 2], &fmt)?;
        } else {
            ws.write_blank(last + 1, c, &fmt)?;
        }
    }
    let note = base.set_font_name("黑体").set_text_wrap().set_align(Left);
    for (i, text) in l.notes.iter().enumerate() {
        let r = last + 2 + i as u32;
        ws.set_row_height(r, 21.95)?;
        ws.merge_range(r, 0, r, 5, text, &note)?;
    }
    book.save(path)?;
    Ok(())
}

// Reopen the actual ZIP/XML output, including formula results used by viewers
// which do not recalculate spreadsheets.
pub(super) fn verify(form: &Form, path: &Path) -> Result<()> {
    let mut book: Xlsx<_> = open_workbook(path)?;
    let cells = book.worksheet_range(&form.layout.sheet)?;
    let formulas = book.worksheet_formula(&form.layout.sheet)?;
    let check = |r, c, expected: Option<Decimal>| -> Result<()> {
        let v = cells.get_value((r, c));
        let ok = match expected {
            Some(n) => v
                .and_then(DataType::as_f64)
                .is_some_and(|x| (x - n.to_f64().unwrap_or(f64::NAN)).abs() < 1e-6),
            None => matches!(v, None | Some(Data::Empty)),
        };
        ensure!(ok, "重新读取验收单时第 {} 行第 {} 列数值不符", r + 1, c + 1);
        Ok(())
    };
    for (i, row) in form.items.iter().enumerate() {
        let r = i as u32 + 4;
        for c in [0, 1, 5] {
            let value = cells
                .get_value((r, c))
                .and_then(DataType::get_string)
                .unwrap_or_default();
            ensure!(
                value == row.text[c as usize],
                "验收单第 {} 行文本不一致",
                r + 1
            );
        }
        check(r, 2, row.quantity)?;
        check(r, 3, row.price)?;
        check(r, 4, Some(row.amount))?;
        let n = r + 1;
        let formula = formulas
            .get_value((r, 3))
            .map(String::as_str)
            .unwrap_or_default();
        ensure!(
            if row.price.is_some() {
                formula == format!("E{n}/C{n}")
            } else {
                formula.is_empty()
            },
            "第 {n} 行单价公式错误"
        );
    }
    let last = form.items.len() as u32 + 4;
    ensure!(
        formulas.get_value((last, 4)) == Some(&format!("SUM(E5:E{last})")),
        "验收单合计公式错误"
    );
    check(last, 4, Some(form.total))
}
