"""Regression cases from the reported 90.12-yuan invoice; no live API."""
import copy
import json
from decimal import Decimal
from pathlib import Path

import pytest

from core import Invoice, Item, Project, display_item_name, is_discount_item
from exporter import acceptance_rows
from recognition import apply_pages

FIXTURE = Path(__file__).parent / "fixtures" / "lcsc_discount.json"


def actual_invoice():
    invoice = Invoice(sources=["discount-example.pdf"])
    apply_pages(invoice, [json.loads(FIXTURE.read_text(encoding="utf-8"))], "原票转录测试样本")
    invoice.reviewed = True
    return invoice


def test_reported_invoice_with_no_discount_keyword():
    invoice = actual_invoice()
    assert len(invoice.items) == 30
    assert [n for n, item in enumerate(invoice.items) if is_discount_item(item)] == [12, 14, 16, 19]
    assert invoice.issues() == []
    rows = acceptance_rows([invoice])
    assert sum(item.gross for item in invoice.items) == Decimal("90.12")
    for index, expected in [(12, "-0.19"), (14, "-0.18"), (16, "-0.17"), (19, "-0.31")]:
        assert rows[index][0] == rows[index - 1][0]
        assert rows[index][1:4] == ("", None, None)
        assert rows[index][4] == float(expected)


def test_gross_only_discount_and_no_fabricated_tax():
    invoice = actual_invoice()
    item = invoice.items[12]
    item.discount = True
    item.gross_amount = "-0.19"
    item.name, item.spec = "", "1N5819WS"
    item.net = item.tax = None
    assert item.issues(13) == []
    assert invoice.issues() == []
    assert acceptance_rows([invoice])[12][4] == -0.19
    assert item.tax is None and item.net is None
    item.gross_amount = "-0.20"
    assert any("价税合计不一致" in issue for issue in invoice.issues())


@pytest.mark.parametrize("field", ["quantity", "net", "tax", "gross_amount"])
def test_supplied_invalid_discount_values_still_fail(field):
    item = Item(discount=True, spec="型号", gross_amount="-0.19")
    setattr(item, field, "not-a-number")
    assert item.issues(1)


def test_conflicting_gross_and_components_fail():
    item = Item(discount=True, net="-0.17", tax="-0.02", gross_amount="-0.17")
    assert any("不一致" in problem for problem in item.issues(1))


def test_missing_tax_is_not_zero():
    item = Item(discount=True, net="-0.17")
    assert item.issues(1)
    with pytest.raises(ValueError):
        _ = item.gross


def test_positive_discount_rejected():
    assert Item(discount=True, gross_amount="0.19").issues(1)


def test_positive_product_and_negative_quantity_not_inferred_as_discount():
    assert not is_discount_item(Item(name="电子元件", net="0.17"))
    assert not is_discount_item(Item(name="退货", quantity="-1", net="-0.17", tax="-0.02"))
    assert not is_discount_item(Item(discount=False, net="-0.17"))
    assert Item(name="电子元件", net="0.17", tax="0.02").issues(1)


def test_empty_discount_no_name_no_page_can_export():
    item = Item(discount=True, spec="型号", gross_amount="-0.19", page=None)
    assert item.issues(1) == []
    assert acceptance_rows([Invoice(items=[item])])[0][:5] == ("", "", None, None, -0.19)


def test_name_does_not_cross_invoice_boundary():
    a = Invoice(items=[Item(name="另一张发票", unit="个", quantity="1", net="1", tax="0")])
    b = Invoice(items=[Item(discount=True, spec="型号", gross_amount="-0.19")])
    assert acceptance_rows([a, b])[1][0] == ""


def test_legacy_results_reopen_without_reidentification(tmp_path):
    invoice = actual_invoice()
    project = Project(tmp_path / "project.json")
    project.invoices = [invoice]
    project.save()
    saved = json.loads(project.path.read_text(encoding="utf-8"))
    for item in saved["invoices"][0]["items"]:
        item.pop("discount")
        item.pop("gross_amount")
    project.path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
    restored = Project(project.path).invoices[0]
    assert restored.issues() == []
    assert is_discount_item(restored.items[12])


def test_new_recognition_retains_explicit_kind_and_gross():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["items"][12] = {"discount": True, "spec": "1N5819WS", "gross_amount": "-0.19"}
    invoice = Invoice()
    apply_pages(invoice, [data], "模拟识别")
    invoice.reviewed = True
    assert invoice.issues() == []
    assert invoice.items[12].discount is True
    assert invoice.items[12].tax is None


def test_blank_discount_data_survives_save_and_recovery(tmp_path):
    project = Project.create(tmp_path / "project", "折扣")
    invoice = actual_invoice()
    invoice.items[12] = Item(discount=True, spec="1N5819WS", gross_amount="-0.19")
    project.invoices = [invoice]
    project.autosave()
    restored, _ = Project.load_draft(project.draft_path)
    assert restored.invoices[0].issues() == []
    restored.save()
    assert Project(project.path).invoices[0].items[12].gross == Decimal("-0.19")
