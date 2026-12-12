"""Invoice data, exact monetary checks and persistent projects."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

CENT = Decimal("0.01")


def decimal(value) -> Decimal:
    if value is None or str(value).strip() == "":
        raise ValueError("缺少数值")
    try:
        number = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"无效数值：{value}") from exc
    if not number.is_finite():
        raise ValueError("数值不能为无穷大或 NaN")
    return number


def money(value) -> str:
    return format(decimal(value), ".2f")


def quantity_text(value) -> str:
    try:
        return format(decimal(value).normalize(), "f")
    except ValueError:
        return "" if value is None else str(value)


DISCOUNT_PATTERN = re.compile(r"(折扣|折让|优惠|discount)", re.IGNORECASE)


def is_blank(value) -> bool:
    return value is None or str(value).strip() == ""


def is_discount_item(item: "Item") -> bool:
    if item.discount is not None:
        return item.discount
    if DISCOUNT_PATTERN.search(f"{item.name or ''} {item.spec or ''}"):
        return True
    # Old saved results often repeat the product name on a negative deduction
    # row. Do not require a label which is absent from the original invoice.
    if is_blank(item.quantity):
        try:
            amount = item.net if not is_blank(item.net) else item.gross_amount
            return decimal(amount) < 0
        except ValueError:
            pass
    return False


def display_item_name(items: list["Item"], index: int) -> str:
    item = items[index]
    if not is_discount_item(item):
        return item.name
    for previous in reversed(items[:index]):
        if not is_blank(previous.name) and not is_discount_item(previous):
            return previous.name
    return item.name


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def uid() -> str:
    return uuid.uuid4().hex


@dataclass
class Item:
    name: str = ""
    spec: str = ""
    unit: str = ""
    quantity: Optional[str] = None
    net: Optional[str] = None
    tax: Optional[str] = None
    page: int = 1
    id: str = field(default_factory=uid)
    discount: Optional[bool] = None
    gross_amount: Optional[str] = None

    @property
    def gross(self) -> Decimal:
        if is_discount_item(self) and not is_blank(self.gross_amount):
            return decimal(self.gross_amount)
        return decimal(self.net) + decimal(self.tax)

    def issues(self, index: int) -> list[str]:
        result = []
        discount = is_discount_item(self)
        required_text = (("材料名称", self.name),) if not discount else ()
        for label, value in required_text:
            if is_blank(value):
                result.append(f"第 {index} 项缺少{label}")
        if not discount and is_blank(self.unit):
            result.append(f"第 {index} 项缺少单位")
        numeric_values = (("数量", self.quantity), ("不含税金额", self.net), ("税额", self.tax))
        for label, value in numeric_values:
            if discount and is_blank(value) and (label == "数量" or not is_blank(self.gross_amount)):
                continue
            try:
                number = decimal(value)
                if label == "数量" and not discount and number <= 0:
                    result.append(f"第 {index} 项数量必须大于 0")
                if label != "数量" and number.as_tuple().exponent < -2 and number != number.quantize(CENT):
                    result.append(f"第 {index} 项{label}超过分位，请核对原票")
            except ValueError:
                result.append(f"第 {index} 项{label}缺失或无效")
        if not is_blank(self.gross_amount):
            try:
                gross = decimal(self.gross_amount)
                if gross != gross.quantize(CENT):
                    result.append(f"第 {index} 项含税金额超过分位")
                if not is_blank(self.net) and not is_blank(self.tax):
                    if gross != decimal(self.net) + decimal(self.tax):
                        result.append(f"第 {index} 项含税金额与金额加税额不一致")
            except ValueError:
                result.append(f"第 {index} 项含税金额无效")
        if discount:
            try:
                if self.gross > 0:
                    result.append(f"第 {index} 项折扣金额应为零或负数")
            except ValueError:
                result.append(f"第 {index} 项请填写含税金额，或同时填写不含税金额和税额")
        if not (discount and is_blank(self.page)) and (not isinstance(self.page, int) or self.page < 1):
            result.append(f"第 {index} 项来源页码无效")
        return result


@dataclass
class Invoice:
    id: str = field(default_factory=uid)
    sources: list[str] = field(default_factory=list)
    hashes: list[str] = field(default_factory=list)
    number: str = ""
    seller: str = ""
    buyer: str = ""
    date: str = ""
    total_net: Optional[str] = None
    total_tax: Optional[str] = None
    total_gross: Optional[str] = None
    items: list[Item] = field(default_factory=list)
    group: str = ""
    state: str = "pending"
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    complete: bool = False
    reviewed: bool = False
    review_note: str = ""
    raw_responses: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    engine: str = ""
    page_count: int = 0
    payment_ids: list[str] = field(default_factory=list)

    def snapshot(self, action: str) -> None:
        data = asdict(self)
        data.pop("history")
        data.pop("raw_responses")
        self.history.append({"time": now(), "action": action, "before": data})
        self.reviewed = False
        self.review_note = ""

    def issues(self) -> list[str]:
        result = []
        if self.state != "recognized":
            return [self.error or "尚未完成识别"]
        if not re.fullmatch(r"\d{8,30}", self.number):
            result.append("发票号码缺失或格式异常")
        if not self.seller.strip():
            result.append("缺少供应商")
        if not self.items:
            result.append("未识别到明细")
        for index, item in enumerate(self.items, 1):
            result.extend(item.issues(index))
        totals = {}
        for label, value in (("不含税合计", self.total_net), ("税额合计", self.total_tax), ("价税合计", self.total_gross)):
            try:
                totals[label] = decimal(value)
            except ValueError:
                result.append(f"发票{label}缺失或无效")
        # A gross-only discount has no fabricated tax breakdown. Compare every
        # available component independently and always reconcile the gross sum.
        for label, getter in (
            ("不含税合计", lambda i: decimal(i.net)),
            ("税额合计", lambda i: decimal(i.tax)),
            ("价税合计", lambda i: i.gross),
        ):
            try:
                actual = sum((getter(i) for i in self.items), Decimal(0))
                if label in totals and totals[label] != actual:
                    result.append(f"{label}不一致：明细 {money(actual)}，票面 {money(totals[label])}")
            except ValueError:
                pass
        if len(totals) == 3 and totals["不含税合计"] + totals["税额合计"] != totals["价税合计"]:
            result.append("票面不含税合计加税额不等于价税合计")
        if not self.complete and not self.reviewed:
            result.append("识别结果未确认覆盖全部明细")
        if self.warnings and not self.reviewed:
            result.extend(self.warnings)
        if not self.reviewed:
            result.append("待人工核对全部页面及明细")
        return list(dict.fromkeys(result))

    def signature(self) -> str:
        # Order and repeated item rows are significant.
        def normalized(value):
            try:
                return format(decimal(value).normalize(), "f")
            except ValueError:
                return value
        return json.dumps({
            "number": self.number, "seller": self.seller, "date": self.date,
            "totals": [normalized(v) for v in (self.total_net, self.total_tax, self.total_gross)],
            "items": [{k: normalized(v) if k in ("quantity", "net", "tax", "gross_amount") else v
                       for k, v in asdict(i).items() if k not in ("id", "page")} for i in self.items],
        }, ensure_ascii=False, sort_keys=True)


@dataclass
class ReimbursementForm:
    id: str = field(default_factory=uid)
    source: str = ""
    source_hash: str = ""
    invoice_numbers: list[str] = field(default_factory=list)
    invoice_ids: list[str] = field(default_factory=list)
    auto_invoice_ids: list[str] = field(default_factory=list)
    manual_invoice_ids: list[str] = field(default_factory=list)
    excluded_invoice_ids: list[str] = field(default_factory=list)
    date: str = ""
    project_code: str = ""
    warnings: list[str] = field(default_factory=list)
    status: str = "needs_review"
    extraction_method: str = ""

    @property
    def display_name(self) -> str:
        source_name = Path(self.source).stem
        if self.source_hash:
            source_name = source_name.removeprefix(self.source_hash[:16] + "_")
        parts = [self.project_code, self.date, source_name]
        return " · ".join(part for part in parts if part) or "学校报销单"


@dataclass
class PaymentRecord:
    id: str = field(default_factory=uid)
    source: str = ""
    source_hash: str = ""
    invoice_ids: list[str] = field(default_factory=list)
    recognition: dict = field(default_factory=dict)
    added_at: str = field(default_factory=now)

    @property
    def display_name(self) -> str:
        name = Path(self.source).name if self.source else "付款记录"
        return name.removeprefix(self.source_hash[:16] + "_") if self.source_hash else name


class Project:
    def __init__(self, path: Path):
        path = Path(path)
        self.root = path.parent if path.suffix.lower() == ".json" else path
        self.path = path if path.suffix.lower() == ".json" else self.root / "project.json"
        self.invoices: list[Invoice] = []
        self.reimbursement_forms: list[ReimbursementForm] = []
        self.payment_records: list[PaymentRecord] = []
        self.groups: list[str] = []
        self.events: list[dict] = []
        self.exports: list[dict] = []
        self.previews: dict[str, dict] = {}
        self.template = ""
        self.name = self.root.name
        self.current_step = 1
        self.revision = 0
        self.active_group = ""
        self.active_invoice_id = ""
        self.created_at = now()
        self.session_files: list[str] = []
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") not in (1, 2, 3):
                raise ValueError("不支持的项目版本")
            self.groups = data.get("groups", [])
            self.events = data.get("events", [])
            self.exports = data.get("exports", [])
            self.previews = data.get("previews", {})
            self.template = data.get("template", "")
            self.name = data.get("name", self.name)
            self.current_step = data.get("current_step", 1)
            self.revision = data.get("revision", 0)
            self.active_group = data.get("active_group", "")
            self.active_invoice_id = data.get("active_invoice_id", "")
            self.created_at = data.get("created_at", self.created_at)
            for value in data["invoices"]:
                value["items"] = [Item(**i) for i in value.get("items", [])]
                value.setdefault("payment_ids", [])
                self.invoices.append(Invoice(**value))
            self.reimbursement_forms = [
                ReimbursementForm(**value) for value in data.get("reimbursement_forms", [])
            ]
            self.payment_records = [
                PaymentRecord(**value) for value in data.get("payment_records", [])
            ]

    @classmethod
    def create(cls, root: Path, name: str, template: str = "") -> "Project":
        root = Path(root)
        root.mkdir(parents=True, exist_ok=False)
        for directory in (
            "sources/invoices", "sources/reimbursement_forms", "sources/payments",
            "templates", "records", "output", ".autosave",
        ):
            (root / directory).mkdir(parents=True, exist_ok=True)
        project = cls(root)
        project.name = name.strip() or root.name
        if template:
            project.install_template(Path(template))
        project.current_step = 1
        project.save()
        return project

    def install_template(self, source: Path) -> Path:
        source = Path(source).resolve()
        if not source.is_file():
            raise ValueError("验收单模板不存在")
        try:
            source.relative_to(self.root.resolve())
            target = source
        except ValueError:
            template_dir = self.root / "templates"
            template_dir.mkdir(parents=True, exist_ok=True)
            target = template_dir / f"template-{hashlib.sha256(source.read_bytes()).hexdigest()[:12]}{source.suffix.lower()}"
            if not target.exists():
                shutil.copy2(source, target)
                self.session_files.append(str(target))
        self.template = str(target)
        return target

    @property
    def draft_path(self) -> Path:
        return self.root / ".autosave" / "session.json"

    def to_dict(self) -> dict:
        return {
            "version": 3,
            "name": self.name,
            "created_at": self.created_at,
            "current_step": self.current_step,
            "revision": self.revision,
            "active_group": self.active_group,
            "active_invoice_id": self.active_invoice_id,
            "template": self.template,
            "groups": self.groups,
            "invoices": [asdict(i) for i in self.invoices],
            "reimbursement_forms": [asdict(i) for i in self.reimbursement_forms],
            "payment_records": [asdict(i) for i in self.payment_records],
            "events": self.events,
            "exports": self.exports,
            "previews": self.previews,
        }

    @staticmethod
    def _atomic_json(path: Path, value: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        with temp.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def save(self):
        self._atomic_json(self.path, self.to_dict())
        records = self.root / "records"
        records.mkdir(parents=True, exist_ok=True)
        for invoice in self.invoices:
            self._atomic_json(records / f"{invoice.id}.json", asdict(invoice))
        self.draft_path.unlink(missing_ok=True)
        draft_records = self.root / ".autosave" / "records"
        if draft_records.is_dir():
            shutil.rmtree(draft_records, ignore_errors=True)
        self.session_files.clear()

    def prune_previews(self):
        preview_root = (self.root / ".autosave" / "previews").resolve()
        if not preview_root.is_dir():
            return
        referenced = set()
        for record in self.previews.values():
            folder = record.get("folder")
            if not folder:
                continue
            path = Path(folder).resolve()
            try:
                path.relative_to(preview_root)
            except ValueError:
                continue
            referenced.add(path)
        for path in preview_root.iterdir():
            if path.is_dir() and path.resolve() not in referenced:
                shutil.rmtree(path, ignore_errors=True)

    def autosave(self):
        record_dir = self.root / ".autosave" / "records"
        for invoice in self.invoices:
            self._atomic_json(record_dir / f"{invoice.id}.json", asdict(invoice))
        self._atomic_json(self.draft_path, {
            "version": 1,
            "saved_at": now(),
            "project": self.to_dict(),
            "created_files": self.session_files,
        })

    @classmethod
    def load_draft(cls, draft_path: Path) -> tuple["Project", list[str]]:
        draft_path = Path(draft_path)
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        project = cls(draft_path.parent.parent)
        data = draft["project"]
        project.name = data.get("name", project.name)
        project.created_at = data.get("created_at", project.created_at)
        project.current_step = data.get("current_step", 1)
        project.revision = data.get("revision", 0)
        project.active_group = data.get("active_group", "")
        project.active_invoice_id = data.get("active_invoice_id", "")
        project.template = data.get("template", "")
        project.groups = data.get("groups", [])
        project.events = data.get("events", [])
        project.exports = data.get("exports", [])
        project.previews = data.get("previews", {})
        project.invoices = []
        for value in data["invoices"]:
            value["items"] = [Item(**i) for i in value.get("items", [])]
            value.setdefault("payment_ids", [])
            project.invoices.append(Invoice(**value))
        project.reimbursement_forms = [
            ReimbursementForm(**value) for value in data.get("reimbursement_forms", [])
        ]
        project.payment_records = [
            PaymentRecord(**value) for value in data.get("payment_records", [])
        ]
        project.session_files = list(draft.get("created_files", []))
        return project, project.session_files.copy()

    def discard_draft(self) -> "Project":
        created_files = list(self.session_files)
        if self.draft_path.exists():
            try:
                created_files.extend(json.loads(self.draft_path.read_text(encoding="utf-8")).get("created_files", []))
            except (OSError, ValueError):
                pass
        root = self.root.resolve()
        for raw in set(created_files):
            target = Path(raw)
            try:
                resolved = target.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if resolved == self.path.resolve() or self.draft_path.resolve() in resolved.parents:
                continue
            output_dir = (root / "output").resolve()
            if resolved == output_dir or output_dir in resolved.parents:
                continue
            if resolved.is_dir():
                shutil.rmtree(resolved, ignore_errors=True)
            else:
                resolved.unlink(missing_ok=True)
        self.draft_path.unlink(missing_ok=True)
        draft_records = self.root / ".autosave" / "records"
        if draft_records.is_dir():
            shutil.rmtree(draft_records, ignore_errors=True)
        return Project(self.root)

    def get(self, identifier: str) -> Invoice:
        return next(i for i in self.invoices if i.id == identifier)

    def conflicts(self, invoice: Invoice) -> list[str]:
        if not invoice.number:
            return []
        others = [i for i in self.invoices if i.id != invoice.id and i.number == invoice.number]
        return ["存在同号码记录，请检查冲突并保留正确记录"] if others else []

    def issues(self, invoice: Invoice) -> list[str]:
        return invoice.issues() + self.conflicts(invoice)

    def add_file(self, path: Path, copy_source: bool = False) -> tuple[Invoice, bool]:
        path = Path(path).resolve()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        for invoice in self.invoices:
            if digest in invoice.hashes:
                if not copy_source and str(path) not in invoice.sources:
                    invoice.sources.append(str(path))
                return invoice, False
        stored = path
        if copy_source:
            source_dir = self.root / "sources" / "invoices"
            source_dir.mkdir(parents=True, exist_ok=True)
            stored = source_dir / f"{digest[:16]}_{path.name}"
            if not stored.exists():
                shutil.copy2(path, stored)
                self.session_files.append(str(stored))
        invoice = Invoice(sources=[str(stored)], hashes=[digest])
        self.invoices.append(invoice)
        return invoice, True

    def _copy_source(self, path: Path, directory: str) -> tuple[Path, str]:
        path = Path(path).resolve()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        root = self.root / "sources" / directory
        root.mkdir(parents=True, exist_ok=True)
        stored = root / f"{digest[:16]}_{path.name}"
        if not stored.exists():
            shutil.copy2(path, stored)
            self.session_files.append(str(stored))
        return stored, digest

    def add_reimbursement_form(self, path: Path, extracted: dict | None = None) -> tuple[ReimbursementForm, bool]:
        path = Path(path).resolve()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        existing = next((item for item in self.reimbursement_forms if item.source_hash == digest), None)
        if existing:
            return existing, False
        stored, digest = self._copy_source(path, "reimbursement_forms")
        extracted = extracted or {}
        form = ReimbursementForm(
            source=str(stored),
            source_hash=digest,
            invoice_numbers=list(dict.fromkeys(extracted.get("invoice_numbers", []))),
            date=extracted.get("date", ""),
            project_code=extracted.get("project_code", ""),
            warnings=list(extracted.get("warnings", [])),
            status=extracted.get("status", "needs_review"),
            extraction_method=extracted.get("extraction_method", "local-text"),
        )
        self.reimbursement_forms.append(form)
        if form.id not in self.groups:
            self.groups.append(form.id)
        self.reconcile_reimbursement_forms()
        return form, True

    def add_payment_record(self, path: Path) -> tuple[PaymentRecord, bool]:
        path = Path(path).resolve()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        existing = next((item for item in self.payment_records if item.source_hash == digest), None)
        if existing:
            return existing, False
        stored, digest = self._copy_source(path, "payments")
        record = PaymentRecord(source=str(stored), source_hash=digest)
        self.payment_records.append(record)
        return record, True

    def reconcile_reimbursement_forms(self):
        by_number: dict[str, list[Invoice]] = {}
        for invoice in self.invoices:
            if invoice.number:
                by_number.setdefault(invoice.number, []).append(invoice)
        for form in self.reimbursement_forms:
            matched = []
            ambiguous = []
            for number in form.invoice_numbers:
                candidates = by_number.get(number, [])
                if len(candidates) == 1:
                    matched.append(candidates[0].id)
                elif len(candidates) > 1:
                    ambiguous.append(number)
            form.auto_invoice_ids = list(dict.fromkeys(matched))
            excluded = set(form.excluded_invoice_ids)
            form.manual_invoice_ids = [i for i in dict.fromkeys(form.manual_invoice_ids)
                                       if any(invoice.id == i for invoice in self.invoices)]
            form.invoice_ids = list(dict.fromkeys(
                form.manual_invoice_ids + [i for i in form.auto_invoice_ids if i not in excluded]
            ))
            warnings = [w for w in form.warnings if not w.startswith("发票号码有多个候选")]
            if ambiguous:
                warnings.append("发票号码有多个候选记录，请在分组步骤中手动选择：" + "、".join(ambiguous))
            form.warnings = warnings
            form.status = "ready" if form.invoice_numbers and form.date and form.project_code else "needs_review"

    def ordered_form_invoice_ids(self, form: ReimbursementForm) -> list[str]:
        lookup = {invoice.id: invoice for invoice in self.invoices}
        order = {number: index for index, number in enumerate(form.invoice_numbers)}
        return sorted(
            (identifier for identifier in dict.fromkeys(form.invoice_ids) if identifier in lookup),
            key=lambda identifier: (
                order.get(lookup[identifier].number, len(order)),
                form.invoice_ids.index(identifier),
            ),
        )

    def link_invoice_to_form(self, invoice_id: str, form_id: str):
        form = next(i for i in self.reimbursement_forms if i.id == form_id)
        invoice = self.get(invoice_id)
        if invoice_id not in form.invoice_ids:
            form.manual_invoice_ids.append(invoice_id)
            form.excluded_invoice_ids = [value for value in form.excluded_invoice_ids if value != invoice_id]
            form.invoice_ids.append(invoice_id)
        if form_id not in self.groups:
            self.groups.append(form_id)

    def unlink_invoice_from_form(self, invoice_id: str, form_id: str):
        form = next(i for i in self.reimbursement_forms if i.id == form_id)
        form.invoice_ids = [value for value in form.invoice_ids if value != invoice_id]
        form.manual_invoice_ids = [value for value in form.manual_invoice_ids if value != invoice_id]
        if invoice_id in form.auto_invoice_ids and invoice_id not in form.excluded_invoice_ids:
            form.excluded_invoice_ids.append(invoice_id)

    def link_payment_to_invoice(self, record_id: str, invoice_id: str):
        record = next(i for i in self.payment_records if i.id == record_id)
        invoice = self.get(invoice_id)
        if invoice_id not in record.invoice_ids:
            record.invoice_ids.append(invoice_id)
        if record_id not in invoice.payment_ids:
            invoice.payment_ids.append(record_id)

    def unlink_payment_from_invoice(self, record_id: str, invoice_id: str):
        record = next(i for i in self.payment_records if i.id == record_id)
        invoice = self.get(invoice_id)
        record.invoice_ids = [value for value in record.invoice_ids if value != invoice_id]
        invoice.payment_ids = [value for value in invoice.payment_ids if value != record_id]

    def merge_identical(self, invoice: Invoice) -> Invoice:
        for other in self.invoices:
            if other.id != invoice.id and other.number and other.signature() == invoice.signature():
                if other.group and invoice.group and other.group != invoice.group:
                    return invoice
                other.group = other.group or invoice.group
                other.sources = list(dict.fromkeys(other.sources + invoice.sources))
                other.hashes = list(dict.fromkeys(other.hashes + invoice.hashes))
                other.raw_responses.extend(invoice.raw_responses)
                other.warnings = list(dict.fromkeys(other.warnings + invoice.warnings))
                other.complete = other.complete and invoice.complete
                other.reviewed = False
                other.review_note = ""
                self.events.append({"time": now(), "action": "合并同票相同内容", "removed": asdict(invoice), "kept": other.id})
                self.invoices.remove(invoice)
                return other
        return invoice

    def remove(self, identifiers):
        removed = [i for i in self.invoices if i.id in identifiers]
        self.events.append({"time": now(), "action": "移出项目", "invoices": [asdict(i) for i in removed]})
        self.invoices = [i for i in self.invoices if i.id not in identifiers]
        removed_ids = set(identifiers)
        for form in self.reimbursement_forms:
            form.invoice_ids = [value for value in form.invoice_ids if value not in removed_ids]
            form.auto_invoice_ids = [value for value in form.auto_invoice_ids if value not in removed_ids]
            form.manual_invoice_ids = [value for value in form.manual_invoice_ids if value not in removed_ids]
            form.excluded_invoice_ids = [value for value in form.excluded_invoice_ids if value not in removed_ids]
        for record in self.payment_records:
            record.invoice_ids = [value for value in record.invoice_ids if value not in removed_ids]
        self.reconcile_reimbursement_forms()

    def export_invoices(self, group: str) -> list[Invoice]:
        form = next((item for item in self.reimbursement_forms if item.id == group), None)
        if form:
            lookup = {invoice.id: invoice for invoice in self.invoices}
            missing = [identifier for identifier in form.invoice_ids if identifier not in lookup]
            if missing:
                raise ValueError("报销单关联的部分发票已不存在，请重新匹配")
            selected = [lookup[identifier] for identifier in self.ordered_form_invoice_ids(form)]
        else:
            selected = [i for i in self.invoices if i.group == group]
        if not group or not selected:
            raise ValueError("请选择包含发票的分组")
        problems = [(i.number or Path(i.sources[0]).name, self.issues(i)) for i in selected]
        problems = [(name, issues) for name, issues in problems if issues]
        if problems:
            raise ValueError("\n".join(name + "：" + "；".join(issues) for name, issues in problems))
        return copy.deepcopy(selected)
