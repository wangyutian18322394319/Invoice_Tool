"""Build the small embedded practice project using allowlisted line items from two anonymized invoices."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A5
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from core import PaymentRecord, Project, ReimbursementForm

ROOT = Path(__file__).resolve().parent
DATE = "2026-04-15"
FIRST = "99000000000000000001"
SECOND = "99000000000000000002"


def document(path, title, subtitle, rows, total, *, real_invoice=False):
    page = Canvas(str(path), pagesize=A5, invariant=True)
    page.setTitle(title + "（教学样例）")
    width, height = A5
    page.setFillColor(HexColor("#205CBC"))
    page.rect(0, height - 9, width, 9, fill=1, stroke=0)
    page.setFont("TrialChinese", 11)
    page.drawString(32, height - 44, "小车材料采购  /  教学样例")
    page.setFillColor(HexColor("#193255"))
    page.setFont("TrialChinese", 24)
    page.drawString(32, height - 95, title)
    page.setFont("TrialChinese", 12)
    page.drawString(32, height - 124, subtitle)
    for index, (key, value) in enumerate(rows):
        y = height - 180 - index * 38
        page.setFillColor(HexColor("#506582"))
        page.drawString(32, y, key)
        page.setFillColor(HexColor("#193255"))
        page.drawString(148, y, value)
        page.setStrokeColor(HexColor("#D9E3F2"))
        page.line(32, y - 12, width - 32, y - 12)
    page.setFont("TrialChinese", 17)
    page.drawRightString(width - 32, 104, total)
    page.setFont("TrialChinese", 10)
    page.drawString(32, 40, "真实票据脱敏重制 · 抬头、票号和日期均为教学占位。" if real_invoice else "模拟配套单据，仅供软件操作练习。")
    page.save()


def build(folder):
    docs = folder / "练习素材"
    docs.mkdir()
    samples = docs / "待导入发票"
    samples.mkdir()
    results = {}
    project = Project(folder)
    project.name = "试用工程 · 脱敏采购实例"
    for number, seller, name, spec, unit, qty, net, tax, total in (
        (FIRST, "教学供应商甲", "芯片", "FD6288Q", "个", "100", "163.37", "1.63", "165.00"),
        (SECOND, "教学供应商乙", "电线电缆", "18AWG", "米", "100", "108.91", "1.09", "110.00"),
    ):
        file = samples / (name + ".pdf")
        document(file, name + "发票", "发票号码  " + number, [
            ("销售方", seller), ("开票日期", DATE), ("材料及规格", name + "  " + spec),
            ("数量", qty + " " + unit), ("不含税金额", net + " 元"), ("税额", tax + " 元"),
        ], "价税合计  " + total + " 元", real_invoice=True)
        results[digest(file)] = dict(number=number, buyer="教学小车实验室", seller=seller, date=DATE,
                                     total_net=net, total_tax=tax, total_gross=total, complete=True,
                                     items=[dict(name=name, spec=spec, unit=unit, net=net, tax=tax,
                                                 quantity=qty if number==FIRST else None)])
    form_file = docs / "材料采购报销单.pdf"
    document(form_file, "材料采购报销单", "教学小车实验室", [
        ("项目编号", "AQ20260001"), ("报销日期", DATE), ("发票号码", FIRST), ("发票号码", SECOND)
    ], "申请报销  275.00 元")
    form = ReimbursementForm(source=form_file.relative_to(folder).as_posix(), source_hash=digest(form_file),
                             date=DATE, project_code="AQ20260001", invoice_numbers=[FIRST, SECOND])
    project.reimbursement_forms.append(form)
    project.groups.append(form.id)
    project.reconcile_reimbursement_forms()
    proof = docs / "合并付款凭证.pdf"
    document(proof, "合并付款凭证", "教学小车实验室", [
        ("付款日期", DATE), ("芯片", "165.00 元"), ("电线电缆", "110.00 元")
    ], "实付合计  275.00 元")
    payment = PaymentRecord(source=proof.relative_to(folder).as_posix(), source_hash=digest(proof),
                            recognition={"amount": "275.00"})
    project.payment_records.append(payment)
    project.template = "templates/验收单.xls"
    output = ROOT / "desktop" / "Trial.zip"
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project.to_dict(), ensure_ascii=False, indent=2))
        archive.write(ROOT / "data/public/验收单.xls", project.template)
        archive.writestr("示例识别结果.json", json.dumps(results, ensure_ascii=False))
        for path in sorted(docs.rglob("*")):
            if not path.is_file(): continue
            archive.write(path, path.relative_to(folder))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == "__main__":
    pdfmetrics.registerFont(TTFont("TrialChinese", str(Path(os.environ["WINDIR"]) / "Fonts/simhei.ttf")))
    with TemporaryDirectory() as temp:
        build(Path(temp))
