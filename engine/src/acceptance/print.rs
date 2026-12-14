use super::{
    font::{self, Font},
    Form, HEADERS, TITLE,
};
use anyhow::{ensure, Result};
use pdf_writer::{Content, Finish, Name, Pdf, Rect, Ref, Str};
use std::{fs, path::Path};

pub(super) const HEIGHT: f32 = 841.92;
const WIDTH: f32 = 595.32;

#[derive(Clone, Copy)]
enum Align {
    Left,
    Center,
    Right,
}
use Align::*;

#[derive(Clone, Copy)]
struct Band(f32, f32);

fn text(
    out: &mut Content,
    font: &mut Font,
    span: (f32, f32),
    band: Band,
    size: f32,
    align: Align,
    s: &str,
) -> Result<()> {
    if s.is_empty() {
        return Ok(());
    }
    let (data, advance) = font.encode(s)?;
    let size = size.min((span.1 - span.0 - 4.0) / advance);
    let x = match align {
        Left => span.0 + 2.25,
        Center => (span.0 + span.1 - advance * size) / 2.0,
        Right => span.1 - 2.25 - advance * size,
    };
    let baseline = HEIGHT - band.0 - band.1 / 2.0 - size * 0.365;
    out.begin_text()
        .set_font(font.key, size)
        .next_line(x, baseline)
        .show(Str(&data))
        .end_text();
    Ok(())
}

fn render_page(
    form: &Form,
    index: usize,
    body: &mut Font,
    heading: &mut Font,
    lines: &[[Vec<String>; 6]],
) -> Result<pdf_writer::Buf> {
    let mut out = Content::new();
    let l = &form.layout;
    let x = l.edges;
    let span = |c: usize| (x[c], x[c + 1]);
    let full = (x[0], x[6]);
    let mut y = l.margins[2] as f32 * 72.0 + if l.campus { 0.8 } else { 0.5 };
    let [title, date, unit, head] = l.heights.map(|v| v * l.scale);
    let label = if l.campus { 14.0 } else { 13.68 };
    out.save_state()
        .set_line_width(0.8)
        .begin_text()
        .set_text_rendering_mode(pdf_writer::types::TextRenderingMode::FillStroke)
        .end_text();
    text(
        &mut out,
        heading,
        full,
        Band(y, title),
        label * 1.43,
        Center,
        &l.title,
    )?;
    out.set_line_width(0.48);
    y += title;
    let [year, month, day] = form.date_labels();
    text(
        &mut out,
        body,
        (x[1], x[3]),
        Band(y, date),
        label,
        Right,
        &year,
    )?;
    text(&mut out, body, span(3), Band(y, date), label, Left, &month)?;
    text(&mut out, body, span(4), Band(y, date), label, Left, &day)?;
    out.restore_state();
    y += date;
    let top = y;
    let mut rules = vec![top];
    text(
        &mut out,
        body,
        (x[0], x[4]),
        Band(y, unit),
        label,
        Left,
        TITLE,
    )?;
    text(
        &mut out,
        body,
        (x[4], x[6]),
        Band(y, unit),
        label,
        Left,
        &form.code,
    )?;
    y += unit;
    rules.push(y);
    for (c, value) in HEADERS.iter().enumerate() {
        text(&mut out, body, span(c), Band(y, head), label, Center, value)?;
    }
    y += head;
    rules.push(y);

    let first = form.starts[index];
    let end = form
        .starts
        .get(index + 1)
        .copied()
        .unwrap_or(form.items.len());
    let size = if l.scale < 1.0 { 11.76 } else { 12.0 };
    for (item, row) in form.items[first..end].iter().zip(&lines[first..end]) {
        let height = item.height * l.scale;
        for (c, values) in row.iter().enumerate() {
            let align = match c {
                0 | 5 => Left,
                1 => Center,
                _ => Right,
            };
            let step = 14.25 * l.scale;
            let offset = (height - step * values.len() as f32) / 2.0;
            for (k, value) in values.iter().enumerate() {
                let band = Band(y + offset + step * k as f32, step);
                text(&mut out, body, span(c), band, size, align, value)?;
            }
        }
        y += height;
        rules.push(y);
    }
    let last = end == form.items.len();
    if last {
        text(
            &mut out,
            body,
            span(0),
            Band(y, head),
            label,
            Left,
            "合    计",
        )?;
        text(
            &mut out,
            body,
            span(4),
            Band(y, head),
            size,
            Right,
            &crate::checks::money(form.total),
        )?;
        y += head;
        rules.push(y);
    }
    let grid_bottom = y;
    if last {
        for (i, s) in l.signatures.iter().enumerate() {
            text(
                &mut out,
                body,
                (x[2 * i], x[2 * i + 2]),
                Band(y, head),
                label,
                Left,
                s,
            )?;
        }
        y += head;
        rules.push(y);
        for note in &l.notes {
            let height = 21.95 * l.scale;
            text(&mut out, heading, full, Band(y, height), label, Left, note)?;
            y += height;
        }
    }
    ensure!(
        y <= HEIGHT - l.margins[3] as f32 * 72.0,
        "验收单超出打印区域"
    );
    out.set_line_width(0.92);
    for (c, edge) in x.iter().enumerate() {
        let from = if matches!(c, 0 | 4 | 6) {
            top
        } else {
            top + unit
        };
        let to = if matches!(c, 0 | 6) {
            *rules.last().unwrap()
        } else {
            grid_bottom
        };
        out.move_to(*edge, HEIGHT - from)
            .line_to(*edge, HEIGHT - to);
    }
    for row in rules {
        out.move_to(x[0], HEIGHT - row).line_to(x[6], HEIGHT - row);
    }
    out.stroke();
    Ok(out.finish())
}

pub(super) fn render(form: &mut Form, path: &Path) -> Result<()> {
    let regular = font::load(&["simsun.ttc", "msyh.ttc", "NotoSerifSC-VF.ttf"])?;
    let bold = font::load(&[
        "simhei.ttf",
        "msyhbd.ttc",
        "simsun.ttc",
        "NotoSansSC-VF.ttf",
    ])?;
    let mut body = Font::new(&regular, Name(b"F1"), 3)?;
    let mut heading = Font::new(&bold, Name(b"F2"), 9)?;
    let l = &form.layout;
    let mut lines = Vec::with_capacity(form.items.len());
    for (i, item) in form.items.iter_mut().enumerate() {
        let row: [Vec<String>; 6] = std::array::from_fn(|c| {
            if matches!(c, 0 | 1 | 5) {
                body.wrap(
                    &item.text[c],
                    if l.scale < 1.0 { 11.76 } else { 12.0 },
                    l.edges[c + 1] - l.edges[c] - 5.0,
                )
            } else {
                vec![item.text[c].clone()]
            }
        });
        let count = row.iter().map(Vec::len).max().unwrap();
        item.height = (count as f32 * 14.25 + 2.1).max(20.25);
        ensure!(
            item.height <= 409.0,
            "验收单第 {} 行文字超过 Excel 单行高度限制，请缩短明细",
            i + 5
        );
        lines.push(row);
    }
    form.paginate();
    let mut pdf = Pdf::new();
    let root = Ref::new(2);
    pdf.catalog(Ref::new(1)).pages(root);
    let pages: Vec<_> = (0..form.starts.len())
        .map(|i| Ref::new(15 + i as i32 * 2))
        .collect();
    pdf.pages(root)
        .kids(pages.iter().copied())
        .count(pages.len() as i32);
    for (index, id) in pages.into_iter().enumerate() {
        let stream = Ref::new(id.get() + 1);
        let mut page = pdf.page(id);
        page.parent(root)
            .media_box(Rect::new(0.0, 0.0, WIDTH, HEIGHT))
            .contents(stream);
        page.resources()
            .fonts()
            .pair(body.key, body.id)
            .pair(heading.key, heading.id);
        page.finish();
        let bytes = render_page(form, index, &mut body, &mut heading, &lines)?;
        pdf.stream(stream, &bytes);
    }
    body.embed(&mut pdf, Name(b"INVBOD+SimSun"))?;
    heading.embed(&mut pdf, Name(b"INVTTL+SimHei"))?;
    fs::write(path, pdf.finish())?;
    Ok(())
}
