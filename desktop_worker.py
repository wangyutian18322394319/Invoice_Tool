"""JSON-lines backend for the Avalonia desktop client. No GUI dependencies."""
import base64
import copy
import hashlib
import io
import json
import os
import queue
import sys
import threading
from tempfile import TemporaryDirectory
from dataclasses import asdict
from pathlib import Path

import settings
from core import Item, Project, decimal, display_item_name, money, now
from exporter import EXPORT_RULE_VERSION, export_group, safe_name
from packet import assemble_packet
from recognition import (apply_pages, Cancelled, extract_reimbursement_pdf_text, read_xml, recognize_pdf,
                         recognize_payment_record, recognize_reimbursement_pdf_image,
                         payment_amount_decimal, render_payment_page, unique_partial_payment_groups)

DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "InvoiceOrganizer"
RESOURCES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent / "data" / "public"))
cancel = threading.Event()


def emit(**data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def progress(message):
    emit(progress=message)


def preview_current(p, group):
    row = p.previews.get(group, {})
    return (row.get("revision") == p.revision and row.get("rule_version") == EXPORT_RULE_VERSION
            and Path(row.get("pdf", "")).is_file())


def item_state(item, index):
    value = asdict(item)
    value["issues"] = item.issues(index)
    try:
        gross = item.gross
        value["gross"] = money(gross)
        quantity = decimal(item.quantity)
        if quantity:
            value["unit_price"] = f"{gross / quantity:.4f}"
    except ValueError:
        pass  # Incomplete recognition must still open in the editor.
    return value


def invoice_comparison(invoice):
    comparisons = []
    for label, field, get_amount in (
        ("价税合计", invoice.total_gross, lambda item: item.gross),
        ("不含税合计", invoice.total_net, lambda item: decimal(item.net)),
        ("税额合计", invoice.total_tax, lambda item: decimal(item.tax)),
    ):
        try:
            face = decimal(field)
        except ValueError:
            face = None
        try:
            total = sum(get_amount(item) for item in invoice.items) if invoice.items else None
        except ValueError:
            total = None
        diff = face - total if face is not None and total is not None else None
        if label == "价税合计" or diff:
            comparisons.append(dict(label=label, face=money(face) if face is not None else None,
                                    items=money(total) if total is not None else None,
                                    difference=money(diff) if diff is not None else None))
    return comparisons


def payment_groups(invoices, payments):
    """Partition the actual invoice/payment links, including links across reimbursement forms."""
    by_invoice = {i["id"]: [] for i in invoices}
    by_payment = {r["id"]: r for r in payments}
    invoice_rows = {i["id"]: i for i in invoices}
    for record in payments:
        for ident in set(record["invoice_ids"]) & by_invoice.keys():
            by_invoice[ident].append(record["id"])
    groups = []
    for invoice in invoices:
        if "payment_group" in invoice or not by_invoice[invoice["id"]]:
            continue
        index = len(groups)
        todo = [invoice["id"]]
        members, records = [], []
        while todo:
            row = invoice_rows[todo.pop()]
            if "payment_group" in row:
                continue
            row["payment_group"] = index
            members.append(row)
            for rid in by_invoice[row["id"]]:
                record = by_payment[rid]
                if "payment_group" in record:
                    continue
                record["payment_group"] = index
                records.append(record)
                todo.extend(i for i in record["invoice_ids"] if i in by_invoice)
        try:
            face = sum(decimal(i["total_gross"]) for i in members)
        except ValueError:
            face = None
        known = [decimal(r["amount"]) for r in records if r["amount"] is not None]
        paid = sum(known)
        missing = len(records) - len(known)
        groups.append(dict(invoices=[i["id"] for i in members], payments=[r["id"] for r in records],
                           face=money(face) if face is not None else None, subtotal=money(paid),
                           missing=missing, difference=money(face - paid) if face is not None and not missing else None))
    return groups


def project_state(p):
    invoices = []
    for i in p.invoices:
        issues = p.issues(i)
        filename = Path(i.sources[0]).name if i.sources else "无来源"
        if i.hashes:
            filename = filename.removeprefix(i.hashes[0][:16] + "_")
        invoices.append(dict(id=i.id, hashes=i.hashes, name=i.seller or filename, filename=filename, number=i.number,
                             seller=i.seller, date=i.date, buyer=i.buyer, state=i.state, issues=issues,
                             note=i.review_note, warnings=i.warnings, complete=i.complete, reviewed=i.reviewed,
                             total_net=i.total_net, total_tax=i.total_tax, total_gross=i.total_gross,
                             pdf=next((s for s in i.sources if s.lower().endswith(".pdf")), ""),
                             status="已核对" if not issues else {"recognized": "待核对", "error": "识别失败"}.get(i.state, "待识别"),
                             comparison=invoice_comparison(i),
                             items=[item_state(item, n) for n, item in enumerate(i.items, 1)]))
    forms = [dict(id=f.id, name=f.display_name, source=f.source, date=f.date, project_code=f.project_code,
                  invoice_numbers=f.invoice_numbers, invoice_ids=f.invoice_ids,
                  preview=p.previews[f.id]["pdf"] if preview_current(p, f.id) else "")
             for f in p.reimbursement_forms]
    payments = [dict(id=r.id, name=r.display_name, source=r.source, invoice_ids=r.invoice_ids)
                for r in p.payment_records]
    for row, record in zip(payments, p.payment_records):
        try:
            row["amount"] = money(payment_amount_decimal((record.recognition or {}).get("amount")))
        except ValueError:
            row["amount"] = None
    groups = payment_groups(invoices, payments)
    return dict(name=p.name, root=str(p.root), step=p.current_step, dirty=p.draft_path.exists(),
                invoices=invoices, forms=forms, payments=payments, payment_groups=groups, exports=p.exports)


class Session:
    def __init__(self):
        self.project = None
        self.config = settings.load(DATA / "settings.json")

    def changed(self, label):
        self.project.revision += 1
        self.project.events.append(dict(time=now(), action=label))
        self.project.autosave()

    def execute(self, q):
        op = q["op"]
        if op == "image":
            image, pages = render_payment_page(Path(q["path"]), q["page"], max_side=2800)
            with image, io.BytesIO() as stream:
                image.save(stream, format="PNG")
                return dict(data=base64.b64encode(stream.getvalue()).decode(), pages=pages)
        if op == "settings":
            if "values" in q:
                values = q["values"]
                if not values["api_key"]:
                    values["api_key"] = self.config["api_key"]
                self.config.update(values)
                settings.save(DATA / "settings.json", self.config)
            return {k: self.config[k] for k in ("base_url", "model", "remember", "json_mode")}
        if op in ("open", "create"):
            path = Path(q["path"]).resolve()
            if op == "create":
                p = Project.create(path, path.name, str(RESOURCES / "验收单.xls"))
            else:
                if not (path / "project.json").is_file():
                    raise ValueError("该文件夹没有 project.json")
                p = Project(path)
                if p.draft_path.exists():
                    p = Project.load_draft(p.draft_path)[0]
            self.project = p
            return project_state(p)
        p = self.project
        if p is None:
            raise ValueError("请先打开项目")
        message = ""
        suggestions = []
        if op == "save":
            p.save()
            p.prune_previews()
        elif op == "step":
            p.current_step = q["step"]
            p.autosave()
            return dict(step=p.current_step, dirty=True)
        elif op == "template":
            p.install_template(Path(q["path"]))
            self.changed("更换验收单模板")
        elif op == "import":
            files = [Path(x) for x in q["paths"]]
            if q.get("folder"):
                files = sorted(x for x in Path(q["folder"]).rglob("*") if x.suffix.lower() in (".pdf", ".xml"))
            added = duplicates = 0
            failures = []
            for n, path in enumerate(files, 1):
                if cancel.is_set():
                    break
                progress(f"正在导入 {n} / {len(files)} · {path.name}")
                try:
                    if q["kind"] == "forms":
                        _, created = p.add_reimbursement_form(path, extract_reimbursement_pdf_text(path))
                    elif q["kind"] == "payments":
                        _, created = p.add_payment_record(path)
                    else:
                        i, created = p.add_file(path, copy_source=True)
                        if created and path.suffix.lower() == ".xml":
                            try:
                                read_xml(i, Path(i.sources[0]))
                                p.merge_identical(i)
                            except Exception as exc:
                                i.state, i.error = "error", str(exc)
                                failures.append(f"{path.name}：{exc}")
                    added += int(created)
                    duplicates += int(not created)
                except Exception as exc:
                    failures.append(f"{path.name}：{exc}")
            p.reconcile_reimbursement_forms()
            if added:
                self.changed("导入来源文件")
            message = f"已导入 {added} 份，跳过重复文件 {duplicates} 份。" + "\n".join(failures)
        elif op == "recognize":
            for ident in q["ids"]:
                if cancel.is_set():
                    break
                original = p.get(ident)
                candidate = copy.deepcopy(original)
                try:
                    candidate.snapshot("识别发票")
                    if q.get("practice_pdf"):
                        pdf = next(Path(s) for s in candidate.sources if s.lower().endswith(".pdf"))
                        samples = json.loads((p.root / "示例识别结果.json").read_text("utf-8"))
                        sample = samples.get(hashlib.sha256(pdf.read_bytes()).hexdigest())
                        if sample is None:
                            raise ValueError("仅配套的两张练习 PDF 可使用示例识别结果")
                        apply_pages(candidate, [sample], "PDF 教学样例（预置识别结果）")
                    elif any(s.lower().endswith(".pdf") for s in candidate.sources):
                        recognize_pdf(candidate, self.config, cancel, progress)
                    else:
                        read_xml(candidate, Path(candidate.sources[0]))
                    p.invoices[p.invoices.index(original)] = candidate
                    p.merge_identical(candidate)
                except Cancelled:
                    break
                except Exception as exc:
                    original.error = str(exc)
                    if original.items:
                        original.snapshot("重新识别失败")
                        original.warnings.append(str(exc))
                    else:
                        original.state = "error"
                    message += f"{original.number or Path(original.sources[0]).name}：{exc}\n"
                p.reconcile_reimbursement_forms()
                self.changed("识别发票")
        elif op in ("form_fields", "form_ocr"):
            form = next(f for f in p.reimbursement_forms if f.id == q["id"])
            values = q.get("values", {})
            if op == "form_ocr":
                values = recognize_reimbursement_pdf_image(Path(form.source), self.config, cancel, progress)
            for k in ("date", "project_code", "invoice_numbers"):
                if k in values:
                    setattr(form, k, values[k])
            form.warnings = values.get("warnings", [])
            form.status = "ready" if form.date and form.project_code and form.invoice_numbers else "needs_review"
            p.reconcile_reimbursement_forms()
            self.changed("更新报销单")
        elif op in ("review", "edit", "item", "delete_item"):
            i = p.get(q["id"])
            if op == "review":
                candidate = copy.deepcopy(i)
                candidate.reviewed = True
                issues = p.conflicts(i) + candidate.issues()
                if issues:
                    raise ValueError("\n".join(issues))
                if (not i.complete or i.warnings) and not q["note"].strip():
                    raise ValueError("请填写核对备注")
                i.reviewed, i.review_note = True, q["note"]
                i.history.append(dict(time=now(), action="人工确认全部页面及明细", note=i.review_note))
            elif op == "edit":
                i.snapshot("编辑票面信息")
                for key in ("number", "seller", "buyer", "date", "total_net", "total_tax", "total_gross"):
                    setattr(i, key, q["values"][key])
                p.reconcile_reimbursement_forms()
            elif op == "delete_item":
                i.snapshot("删除明细")
                i.items = [v for v in i.items if v.id != q["item"]]
            else:
                item = next((v for v in i.items if v.id == q.get("item")), None)
                values = dict(q["values"])
                values["page"] = max(1, int(values["page"]))
                i.snapshot("编辑逐项明细")
                if item is None:
                    item = Item()
                    i.items.append(item)
                for key in ("name", "spec", "unit", "quantity", "net", "tax", "page", "gross_amount", "discount"):
                    if key in values:
                        setattr(item, key, values[key])
            self.changed("更新发票明细")
        elif op == "remove":
            p.remove(q["ids"])
            p.reconcile_reimbursement_forms()
            self.changed("移出项目")
        elif op in ("assign", "unassign", "link", "unlink"):
            for ident in q["ids"]:
                if op == "assign":
                    p.link_invoice_to_form(ident, q["form"])
                elif op == "unassign":
                    p.unlink_invoice_from_form(ident, q["form"])
                else:
                    for rid in q["records"]:
                        action = p.link_payment_to_invoice if op == "link" else p.unlink_payment_from_invoice
                        action(rid, ident)
            self.changed("调整单据关联")
        elif op == "suggest":
            form = next(f for f in p.reimbursement_forms if f.id == q["form"])
            invoices = [p.get(ident) for ident in form.invoice_ids if p.get(ident).state == "recognized"]
            if not invoices:
                raise ValueError("请先把已识别发票加入当前报销单")
            candidates = [dict(number=i.number, total_gross=i.total_gross, item_names=list(dict.fromkeys(
                display_item_name(i.items, n) for n in range(len(i.items))))) for i in invoices]
            results = {}
            for record in p.payment_records:
                if record.id not in q["records"] or cancel.is_set():
                    continue
                try:
                    result = recognize_payment_record(Path(record.source), self.config, candidates, cancel, progress)
                    record.recognition = results[record.id] = result
                    for i in invoices:
                        if i.number in result["matched_invoice_numbers"]:
                            suggestions.append(dict(record=record.id, invoice=i.id, reason=result.get("reasoning", "")))
                except Cancelled:
                    break
                except Exception as exc:
                    message += f"{record.display_name}：{exc}\n"
            for group in unique_partial_payment_groups(results, candidates):
                invoice = next(i for i in invoices if i.number == group["invoice_number"])
                for rid in group["record_ids"]:
                    if not any(s["record"] == rid and s["invoice"] == invoice.id for s in suggestions):
                        suggestions.append(dict(record=rid, invoice=invoice.id,
                                                reason=f"商品名称相符，多笔付款合计 {group['amount']} 元"))
            p.autosave()
        elif op in ("preview", "export"):
            for ident in q["ids"]:
                if cancel.is_set():
                    break
                f = next(f for f in p.reimbursement_forms if f.id == ident)
                invoices = p.export_invoices(ident)
                if op == "export" and not preview_current(p, ident):
                    raise ValueError("该组预览已过期，请重新生成")
                folder = p.root / ("output" if op == "export" else ".autosave/previews")
                progress(f"正在生成 · {f.display_name}")
                info = dict(revision=p.revision, rule_version=EXPORT_RULE_VERSION, created=now())
                if op == "preview":
                    output = export_group(Path(p.template), folder, f.display_name, invoices, f.date, f.project_code)
                    pdf = next(output.glob("*.pdf"))
                    p.session_files.append(str(output))
                    p.previews[ident] = dict(info, pdf=str(pdf), folder=str(output))
                else:
                    folder.mkdir(parents=True, exist_ok=True)
                    with TemporaryDirectory(dir=folder, prefix=".packet-") as staging:
                        staged = export_group(Path(p.template), Path(staging), f.display_name,
                                              invoices, f.date, f.project_code)
                        packet_name = f"{safe_name(f.display_name)}_完整报销册.pdf"
                        assemble_packet(f, next(staged.glob("*.pdf")), invoices, p.payment_records, staged / packet_name)
                        audit = json.loads((staged / "明细追溯.json").read_text("utf8"))
                        output = staged.rename(folder / staged.name)
                    packet = output / packet_name
                    p.exports.append(dict(info, group=ident, display_name=f.display_name, packet_pdf=str(packet),
                                          rows=audit["item_count"], total=audit["gross_total"], path=str(output)))
                p.autosave()
        elif op != "state":
            raise ValueError("未知操作")
        return dict(project_state(p), message="任务已停止" if cancel.is_set() else message, suggestions=suggestions)


def main():
    sys.stdin.reconfigure(encoding="utf8")
    sys.stdout.reconfigure(encoding="utf8")
    requests = queue.Queue()
    def read_requests():
        for line in sys.stdin:
            q = json.loads(line)
            if q["op"] == "cancel":
                cancel.set()
            else:
                requests.put(q)
        requests.put(None)
    threading.Thread(target=read_requests, daemon=True).start()
    session = Session()
    while (q := requests.get()) is not None:
        cancel.clear()
        try:
            emit(result=session.execute(q))
        except Exception as exc:
            emit(error=str(exc) or type(exc).__name__)


if __name__ == "__main__":
    main()

