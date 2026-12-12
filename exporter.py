"""Fill an original XLS template using Excel, preserving native formatting."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from core import Invoice, decimal, display_item_name, is_blank, is_discount_item, money

EXPORT_RULE_VERSION = "acceptance-a4-v2"


def reimbursement_date_cells(value: str) -> tuple[int, str, str]:
    if not value:
        return 0, "年     月", "     日"
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("报销单日期必须为 YYYY-MM-DD") from exc
    return parsed.year, f"年  {parsed.month}月", f" {parsed.day} 日"


def safe_name(name: str) -> str:
    result = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:70]
    if not result:
        result = "验收单"
    if result.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}:
        result = "_" + result
    return result


def acceptance_rows(invoices: list[Invoice]) -> list[tuple]:
    rows = []
    for invoice in invoices:
        for index, item in enumerate(invoice.items):
            gross = item.gross
            quantity = None if is_blank(item.quantity) else decimal(item.quantity)
            if not is_discount_item(item) and (quantity is None or quantity <= 0):
                raise ValueError("普通明细数量必须大于零，才能计算含税单价")
            unit_price = None if quantity is None or quantity == 0 else gross / quantity
            rows.append((display_item_name(invoice.items, index), item.unit or "",
                         None if quantity is None else float(quantity),
                         None if unit_price is None else float(unit_price), float(gross), invoice.seller))
    return rows


def export_group(
    template: Path,
    output_dir: Path,
    group: str,
    invoices: list[Invoice],
    reimbursement_date: str = "",
    project_code: str = "",
) -> Path:
    import pythoncom
    import win32com.client

    if not template.is_file():
        raise ValueError("验收单模板不存在")
    if not invoices:
        raise ValueError("分组没有发票")
    for invoice in invoices:
        problems = invoice.issues()
        if problems:
            raise ValueError("发票尚未通过核对：" + "；".join(problems))
    if len({i.number for i in invoices}) != len(invoices):
        raise ValueError("分组中存在重复发票号码")
    items = [
        (invoice, index, item)
        for invoice in invoices
        for index, item in enumerate(invoice.items)
    ]
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_name(group)
    destination = output_dir / f"{stem}_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"
    # Publish the folder only after both outputs and the reopened workbook pass.
    staging = Path(tempfile.mkdtemp(prefix=".export-", dir=output_dir))
    app = book = None
    pythoncom.CoInitialize()
    try:
        app = win32com.client.DispatchEx("Excel.Application")
        app.Visible = False
        app.DisplayAlerts = False
        app.AutomationSecurity = 3
        app.AskToUpdateLinks = False
        book = app.Workbooks.Open(str(template.resolve()), UpdateLinks=0, ReadOnly=True)
        sheet = book.Worksheets(1)
        actual = [str(sheet.Cells(4, c).Value or "").strip() for c in range(1, 7)]
        if actual != ["材料名称", "单位", "数量", "单价", "金额", "供应商"]:
            raise ValueError("模板第 4 行必须依次为材料名称、单位、数量、单价、金额、供应商")
        total_row = next((r for r in range(5, min(sheet.UsedRange.Rows.Count + 1, 10000))
                          if re.sub(r"\s", "", str(sheet.Cells(r, 1).Value or "")) == "合计"), None)
        if total_row is None:
            raise ValueError("模板中未找到合计行")
        # Retain the first detail row as the style source and keep the footer intact.
        if total_row > 6:
            sheet.Rows(f"6:{total_row - 1}").Delete()
        if len(items) > 1:
            sheet.Rows(f"6:{4 + len(items)}").Insert()
            sheet.Range("A5:F5").Copy(sheet.Range(f"A6:F{4 + len(items)}"))
        last = 4 + len(items)
        sheet.Range(f"A5:F{last}").ClearContents()
        sheet.Range(f"A5:F{last}").RowHeight = sheet.Rows(5).RowHeight
        sheet.Range(f"A5:F{last}").ShrinkToFit = False
        # All names are untrusted text, including formula-looking values.
        sheet.Range(f"A5:B{last}").NumberFormat = "@"
        sheet.Range(f"F5:F{last}").NumberFormat = "@"
        rows = acceptance_rows(invoices)
        export_names = [row[0] for row in rows]
        sheet.Range(f"A5:F{last}").Value = tuple(rows)
        for r, row in enumerate(rows, 5):
            if row[3] is not None:
                # The amount remains the invoice's exact line total; only the
                # derived unit price changes when quantity is edited in Excel.
                sheet.Cells(r, 4).Formula = f"=E{r}/C{r}"
        sheet.Range(f"C5:C{last}").NumberFormat = "0.############"
        for r, (_, _, item) in enumerate(items, 5):
            if is_blank(item.quantity):
                continue
            quantity = decimal(item.quantity)
            if quantity == quantity.to_integral_value():
                sheet.Cells(r, 3).NumberFormat = "0"
        sheet.Range(f"D5:D{last}").NumberFormat = "0.0000"
        sheet.Range(f"E5:E{last}").NumberFormat = "0.00"
        sheet.Range(f"A5:A{last}").WrapText = True
        sheet.Range(f"F5:F{last}").WrapText = True
        sheet.Rows(f"5:{last}").AutoFit()
        for r in range(5, last + 1):
            sheet.Rows(r).RowHeight = max(20.2, sheet.Rows(r).RowHeight + 2)
        total_row = last + 1
        sheet.Cells(total_row, 5).Formula = f"=SUM(E5:E{last})"
        sheet.Cells(total_row, 5).NumberFormat = "0.00"
        sheet.Range("B2:C2").ClearContents()
        year, month_label, day_label = reimbursement_date_cells(reimbursement_date)
        if year:
            sheet.Range("B2").Value = year
        sheet.Range("D2").Value = month_label
        sheet.Range("E2").Value = day_label
        sheet.Range("A3").Value = "单位名称："
        sheet.Range("E3:F3").NumberFormat = "@"
        sheet.Range("E3").Value = project_code or ""
        sheet.Range("E3:F3").Borders(10).LineStyle = 1
        sheet.Range(f"B5:B{last}").HorizontalAlignment = -4108
        sheet.Range(f"C5:E{total_row}").ShrinkToFit = True
        for index in range(book.Worksheets.Count, 1, -1):
            book.Worksheets(index).Delete()
        # XLS templates may restore printer-specific zoom or a break before F.
        for r in (last + 3, last + 4):
            line = sheet.Range(f"A{r}:F{r}")
            if sheet.Cells(r, 1).Value and not any(sheet.Range(f"B{r}:F{r}").Value[0]):
                line.Merge()
                line.WrapText = True
                line.HorizontalAlignment = -4131
                line.RowHeight = 35 if len(str(sheet.Cells(r, 1).Value)) > 35 else 22
        sheet.ResetAllPageBreaks()
        layout = sheet.PageSetup
        layout.PaperSize = 9
        layout.Orientation = 1
        layout.PrintArea = f"$A$1:$F${last + 4}"
        layout.PrintTitleRows = "$1:$4"
        layout.PrintTitleColumns = ""
        layout.CenterHorizontally = True
        layout.Zoom = False
        layout.FitToPagesWide = 1
        layout.FitToPagesTall = False
        breaks = sheet.HPageBreaks
        if breaks.Count and breaks.Item(breaks.Count).Location.Row > last:
            sheet.HPageBreaks.Add(Before=sheet.Rows(max(5, last - 2)))
        app.CutCopyMode = False
        app.CalculateFull()
        xlsx = staging / f"{stem}.xlsx"
        pdf = staging / f"{stem}.pdf"
        book.SaveAs(str(xlsx.resolve()), FileFormat=51)
        sheet.ExportAsFixedFormat(0, str(pdf.resolve()), 0, True, False)
        expected_total = sum(item.gross for _, _, item in items)
        book.Close(False)
        book = app.Workbooks.Open(str(xlsx.resolve()), UpdateLinks=0, ReadOnly=True)
        saved = book.Worksheets(1)
        if abs(decimal(saved.Cells(total_row, 5).Value) - expected_total) > decimal("0.000001"):
            raise ValueError("导出后合计核验失败")
        for r, (invoice, _, item) in enumerate(items, 5):
            if (saved.Cells(r, 1).Value or "") != (export_names[r - 5] or "") or saved.Cells(r, 1).HasFormula:
                raise ValueError(f"第 {r} 行材料名称保存不一致")
            if abs(decimal(saved.Cells(r, 5).Value) - item.gross) > decimal("0.000001"):
                raise ValueError(f"第 {r} 行金额保存不一致")
            expected_price = rows[r - 5][3]
            actual_price = saved.Cells(r, 4).Value
            if expected_price is None:
                if not is_blank(actual_price):
                    raise ValueError(f"第 {r} 行单价应为空")
            elif abs(decimal(actual_price) - decimal(expected_price)) > decimal("0.000001"):
                raise ValueError(f"第 {r} 行含税单价保存不一致")
        if not pdf.is_file() or pdf.stat().st_size == 0:
            raise ValueError("PDF 导出失败")
        from pypdf import PdfReader
        for page in PdfReader(pdf).pages:
            content = re.sub(r"\s+", "", page.extract_text() or "")
            if any(header not in content for header in actual):
                raise ValueError("验收单分页异常，六列表头未在同一页完整显示，请检查模板和打印机设置")
        audit = {"group": group, "created": datetime.now().isoformat(),
                 "reimbursement_date": reimbursement_date, "project_code": project_code,
                 "rule_version": EXPORT_RULE_VERSION,
                 "rule": "金额=该项不含税金额+税额；含税单价=金额/数量（显示4位小数，保留计算精度）；金额保留原票精度，不由显示单价反算。折扣可单独填写含税金额，无数量或数量为零时单价留空。合计仅汇总金额列。",
                 "item_count": len(items), "gross_total": money(expected_total),
                 "invoices": [asdict(i) for i in invoices]}
        (staging / "明细追溯.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        book.Close(False)
        book = None
        staging.rename(destination)
        return destination
    finally:
        if book is not None:
            book.Close(False)
        if app is not None:
            app.Quit()
        pythoncom.CoUninitialize()
        if staging.exists():
            shutil.rmtree(staging)
