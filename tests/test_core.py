import copy
from decimal import Decimal
from pathlib import Path

import pytest

from core import (
    Invoice, Item, Project, decimal, display_item_name, is_discount_item,
    money, quantity_text,
)
from recognition import apply_pages, endpoint, read_xml
from settings import protect


def sample():
    return Invoice(sources=["sample.pdf"], number="12345678901234567890", seller="供应商",
                   date="2026-11-14", total_net="42.48", total_tax="0.42", total_gross="42.90",
                   items=[Item(name="电子模块", unit="个", quantity="10", net="42.48", tax="0.42")],
                   state="recognized", complete=True, reviewed=True)


def test_user_gross_example():
    invoice = sample()
    assert invoice.items[0].gross == Decimal("42.90")
    assert invoice.items[0].quantity == "10"
    assert invoice.issues() == []
    assert money(invoice.items[0].gross) == "42.90"
    assert quantity_text("10.00000000000000") == "10"
    assert quantity_text("0.12500") == "0.125"


def test_discount_item_inherits_previous_name_and_allows_blank_fields():
    items = [
        Item(name="*办公用品*打印纸", unit="包", quantity="1", net="100", tax="13"),
        Item(name="折扣", unit="", quantity=None, net="-10", tax="-1.30"),
    ]
    assert is_discount_item(items[1])
    assert display_item_name(items, 1) == "*办公用品*打印纸"
    invoice = Invoice(
        sources=["discount.pdf"], number="12345678901234567890", seller="供应商",
        total_net="90", total_tax="11.70", total_gross="101.70",
        items=items, state="recognized", complete=True, reviewed=True,
    )
    assert invoice.issues() == []


@pytest.mark.parametrize("value", [None, "", "NaN", "Infinity", "x"])
def test_invalid_numbers_are_never_zero(value):
    with pytest.raises(ValueError):
        decimal(value)


def test_missing_and_zero_tax_distinct():
    invoice = sample()
    invoice.items[0].tax = None
    assert any("税额缺失" in x for x in invoice.issues())
    invoice.items[0].tax = "0"
    invoice.total_tax = "0"
    invoice.total_gross = "42.48"
    assert not invoice.issues()


def test_missing_row_blocks_even_reviewed():
    invoice = sample()
    invoice.items[0].net = "40.00"
    assert any("不含税合计不一致" in x for x in invoice.issues())
    assert any("价税合计不一致" in x for x in invoice.issues())


def test_tax_error_not_hidden_by_matching_gross():
    invoice = sample()
    invoice.items[0].net, invoice.items[0].tax = "42.49", "0.41"
    assert invoice.items[0].gross == Decimal("42.90")
    assert len(invoice.issues()) == 2


def test_repeated_lines_not_collapsed():
    invoice = sample()
    invoice.items.append(copy.deepcopy(invoice.items[0]))
    invoice.total_net, invoice.total_tax, invoice.total_gross = "84.96", "0.84", "85.80"
    assert not invoice.issues()
    assert len(invoice.items) == 2


def test_review_and_warning_gate():
    invoice = sample()
    invoice.reviewed = False
    invoice.complete = False
    invoice.warnings = ["看不清型号"]
    assert "看不清型号" in invoice.issues()
    assert any("待人工" in x for x in invoice.issues())
    invoice.reviewed = True
    assert not invoice.issues()
    invoice.snapshot("edit")
    assert not invoice.reviewed
    assert len(invoice.history) == 1


def test_file_dedup_and_save_reload(tmp_path):
    project = Project(tmp_path / "project.json")
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    a.write_bytes(b"same pdf")
    b.write_bytes(b"same pdf")
    invoice, created = project.add_file(a)
    assert created
    other, created = project.add_file(b)
    assert not created and other.id == invoice.id
    project.save()
    loaded = Project(project.path)
    assert len(loaded.invoices) == 1
    assert len(loaded.invoices[0].sources) == 2


def test_project_folder_autosave_commit_and_discard(tmp_path):
    root = tmp_path / "小车竞速报销"
    template = tmp_path / "template.xls"
    template.write_bytes(b"template")
    project = Project.create(root, "小车竞速报销", str(template))
    assert Path(project.template).is_relative_to(root)
    assert Path(project.template).read_bytes() == b"template"
    for relative in ("project.json", "sources/invoices", "records", "output", ".autosave"):
        assert (root / relative).exists()
    external = tmp_path / "invoice.pdf"
    external.write_bytes(b"invoice source")
    invoice, created = project.add_file(external, copy_source=True)
    assert created
    stored = Path(invoice.sources[0])
    assert stored.is_relative_to(root)
    project.groups.append("材料")
    project.current_step = 4
    project.active_group = "材料"
    project.autosave()
    committed = Project(root)
    assert committed.invoices == []
    assert committed.groups == []
    restored, created_files = Project.load_draft(project.draft_path)
    assert len(restored.invoices) == 1
    assert restored.groups == ["材料"]
    assert restored.current_step == 4
    assert restored.active_group == "材料"
    assert str(stored) in created_files
    restored.discard_draft()
    assert external.is_file()
    assert not stored.exists()
    assert not project.draft_path.exists()


def test_discard_preserves_output_and_formally_saved_preview(tmp_path):
    root = tmp_path / "project"
    project = Project.create(root, "project")
    preview = root / ".autosave" / "previews" / "old"
    preview.mkdir(parents=True)
    (preview / "preview.pdf").write_bytes(b"saved preview")
    output = root / "output" / "formal"
    output.mkdir(parents=True)
    (output / "验收单.pdf").write_bytes(b"formal export")
    project.previews["材料"] = {"folder": str(preview), "pdf": str(preview / "preview.pdf"),
                                "revision": 0}
    project.save()
    newer = root / ".autosave" / "previews" / "new"
    newer.mkdir()
    (newer / "preview.pdf").write_bytes(b"draft preview")
    project.session_files.append(str(newer))
    project.previews["材料"] = {"folder": str(newer), "pdf": str(newer / "preview.pdf"),
                                "revision": 1}
    project.autosave()
    project.discard_draft()
    assert (preview / "preview.pdf").is_file()
    assert (output / "验收单.pdf").is_file()
    assert not newer.exists()


def test_project_commit_keeps_sources_and_writes_invoice_records(tmp_path):
    root = tmp_path / "project"
    project = Project.create(root, "project")
    source = tmp_path / "invoice.xml"
    source.write_text("<invoice />")
    invoice, _ = project.add_file(source, copy_source=True)
    project.autosave()
    project.save()
    reloaded = Project(root)
    assert len(reloaded.invoices) == 1
    assert Path(reloaded.invoices[0].sources[0]).is_file()
    assert (root / "records" / f"{invoice.id}.json").is_file()
    assert not project.draft_path.exists()


def test_same_number_merge_decimal_normalization(tmp_path):
    project = Project(tmp_path / "project.json")
    a, b = sample(), sample()
    b.total_gross = "42.9000"
    b.items[0].quantity = "10.0000000"
    b.items[0].net = "42.480"
    project.invoices = [a, b]
    project.merge_identical(b)
    assert len(project.invoices) == 1
    assert not a.reviewed


def test_same_number_conflict_blocks_export(tmp_path):
    project = Project(tmp_path / "project.json")
    a, b = sample(), sample()
    a.group = b.group = "分组"
    b.items[0].name = "不同商品"
    project.invoices = [a, b]
    project.merge_identical(b)
    assert len(project.invoices) == 2
    assert project.conflicts(a)
    with pytest.raises(ValueError, match="同号码"):
        project.export_invoices("分组")
    project.remove([b.id])
    assert len(project.export_invoices("分组")) == 1


def test_merge_preserves_manual_group(tmp_path):
    project = Project(tmp_path / "project.json")
    a, b = sample(), sample()
    b.group = "手动分组"
    project.invoices = [a, b]
    project.merge_identical(b)
    assert a.group == "手动分组"


def test_same_invoice_in_two_groups_requires_resolution(tmp_path):
    project = Project(tmp_path / "project.json")
    a, b = sample(), sample()
    a.group, b.group = "分组一", "分组二"
    project.invoices = [a, b]
    project.merge_identical(b)
    assert len(project.invoices) == 2
    assert project.conflicts(a)

def test_pending_in_group_blocks_export(tmp_path):
    project = Project(tmp_path / "project.json")
    project.invoices = [sample(), Invoice(group="分组", sources=["unread.pdf"])]
    project.invoices[0].group = "分组"
    with pytest.raises(ValueError, match="尚未完成"):
        project.export_invoices("分组")


def test_reimbursement_form_auto_match_manual_override_and_number_order(tmp_path):
    project = Project(tmp_path / "project.json")
    source = tmp_path / "form.pdf"
    source.write_bytes(b"form")
    form, _ = project.add_reimbursement_form(source, {
        "invoice_numbers": ["22222222222222222222", "11111111111111111111"],
        "date": "2026-11-25", "project_code": "AQ12345",
    })
    second = sample()
    second.number = "22222222222222222222"
    first = sample()
    first.number = "11111111111111111111"
    project.invoices = [second, first]
    project.reconcile_reimbursement_forms()
    assert form.invoice_ids == [second.id, first.id]
    assert [i.id for i in project.export_invoices(form.id)] == [second.id, first.id]
    project.unlink_invoice_from_form(second.id, form.id)
    assert second.id in form.excluded_invoice_ids
    project.link_invoice_to_form(first.id, form.id)
    assert form.invoice_ids == [first.id]


def test_reimbursement_and_payment_records_persist_and_reconcile(tmp_path):
    project = Project(tmp_path / "project.json")
    invoice = sample()
    project.invoices = [invoice]
    form_source, payment_source = tmp_path / "form.pdf", tmp_path / "payment.png"
    form_source.write_bytes(b"form")
    payment_source.write_bytes(b"payment")
    form, _ = project.add_reimbursement_form(form_source, {
        "invoice_numbers": [invoice.number], "date": "2026-11-25", "project_code": "AQ123",
    })
    record, _ = project.add_payment_record(payment_source)
    record.recognition = {"amount": "42.90", "matched_invoice_numbers": [invoice.number]}
    project.link_payment_to_invoice(record.id, invoice.id)
    project.save()
    loaded = Project(project.path)
    assert loaded.reimbursement_forms[0].invoice_ids == [invoice.id]
    assert loaded.payment_records[0].invoice_ids == [invoice.id]
    assert loaded.payment_records[0].recognition["amount"] == "42.90"
    assert loaded.get(invoice.id).payment_ids == [record.id]


def test_multiple_pages_preserve_all_rows():
    invoice = Invoice()
    pages = [{"number": "12345678901234567890", "seller": "供应商", "total_net": "2", "total_tax": "0",
              "total_gross": "2", "complete": True, "warnings": [],
              "items": [{"name": "相同商品", "quantity": "1", "unit": "个", "net": "1", "tax": "0"}]},
             {"complete": True, "warnings": [], "items": [
                 {"name": "相同商品", "quantity": "1", "unit": "个", "net": "1", "tax": "0"}]}]
    apply_pages(invoice, pages, "mock")
    assert len(invoice.items) == 2
    assert [i.page for i in invoice.items] == [1, 2]
    assert invoice.total_gross == "2"


@pytest.mark.parametrize("address", ["http://evil.example", "https://a:b@example.com", "https://example.com?key=x"])
def test_endpoint_rejects_unsafe_address(address):
    with pytest.raises(ValueError):
        endpoint(address)


def test_endpoint_normalizes():
    assert endpoint("https://api.deepseek.com/") == "https://api.deepseek.com/chat/completions"
    assert endpoint("https://example.com/v1/chat/completions") == "https://example.com/v1/chat/completions"


def test_xml_entity_expansion_rejected(tmp_path):
    source = tmp_path / "bad.xml"
    source.write_text('<!DOCTYPE x [<!ENTITY secret SYSTEM "file:///C:/secret">]><x>&secret;</x>')
    with pytest.raises(Exception):
        read_xml(Invoice(), source)


def test_dpapi_round_trip():
    original = b"test-key-not-a-real-api-key"
    encrypted = protect(original)
    assert encrypted != original
    assert protect(encrypted, True) == original
