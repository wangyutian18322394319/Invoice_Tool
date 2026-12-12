import copy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from legacy_ui import App
from core import Invoice, Item, Project
from exporter import EXPORT_RULE_VERSION, acceptance_rows, reimbursement_date_cells


@pytest.mark.parametrize("quantity,net,tax,unit_price,gross", [
    ("10", "42.48", "0.42", 4.29, 42.90),
    ("20", "3.81", "0.50", 0.2155, 4.31),
    ("3", "1.00", "0.00", 1 / 3, 1.00),
    ("1", "42.48", "0.42", 42.90, 42.90),
    ("0.5", "10.00", "1.30", 22.60, 11.30),
    ("10000", "0.02", "0.01", 0.000003, 0.03),
])
def test_unit_price_uses_line_gross_divided_by_quantity(quantity, net, tax, unit_price, gross):
    item = Item(name="商品", unit="个", quantity=quantity, net=net, tax=tax)
    invoice = Invoice(seller="供应商", items=[item])
    before = copy.deepcopy(invoice)
    row = acceptance_rows([invoice])[0]
    assert row[2] == float(quantity)
    assert row[3] == pytest.approx(unit_price)
    assert row[4] == gross
    assert invoice == before


def test_display_rounding_does_not_change_source_line_amount():
    invoice = Invoice(items=[Item(name="商品", quantity="300", net="1.00", tax="0.00")])
    row = acceptance_rows([invoice])[0]
    assert Decimal(f"{row[3]:.4f}") * 300 != Decimal("1.00")
    assert row[4] == 1.00


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-25", (2026, "年  11月", " 25 日")),
        ("2026-01-03", (2026, "年  1月", " 3 日")),
        ("", (0, "年     月", "     日")),
    ],
)
def test_reimbursement_date_matches_template_cells(value, expected):
    assert reimbursement_date_cells(value) == expected


@pytest.mark.parametrize("quantity", [None, "", "0", "-1"])
def test_invalid_regular_quantity_is_not_silently_divided(quantity):
    invoice = Invoice(items=[Item(name="商品", discount=False, quantity=quantity, net="1", tax="0")])
    with pytest.raises(ValueError, match="数量"):
        acceptance_rows([invoice])


@pytest.mark.parametrize("quantity,price", [(None, None), ("", None), ("0", None), ("2", -0.095)])
def test_discount_amount_remains_negative_and_blank_quantity_supported(quantity, price):
    item = Item(discount=True, quantity=quantity, gross_amount="-0.19")
    row = acceptance_rows([Invoice(items=[item])])[0]
    assert row[3] == price
    assert row[4] == -0.19


def test_old_projects_load_without_reidentifying_but_old_artifacts_are_stale(tmp_path):
    project = Project.create(tmp_path / "project", "既有项目")
    item = Item(name="商品", unit="个", quantity="10", net="42.48", tax="0.42")
    invoice = Invoice(number="12345678901234567890", seller="供应商", state="recognized",
                      complete=True, reviewed=True, total_net="42.48", total_tax="0.42",
                      total_gross="42.90", items=[item])
    project.invoices = [invoice]
    pdf = project.root / "old.pdf"
    pdf.write_bytes(b"old-preview")
    output = project.root / "output"
    packet_pdf = output / "complete.pdf"
    packet_pdf.write_bytes(b"complete packet")
    project.previews["分组"] = {"revision": 0, "pdf": str(pdf)}
    project.exports = [{"revision": 0, "group": "分组", "path": str(output),
                        "packet_pdf": str(packet_pdf)}]
    project.save()
    restored = Project(project.root)
    ui = SimpleNamespace(project=restored)
    assert not App.preview_is_current(ui, "分组")
    assert not App.export_is_current(ui, "分组")
    assert restored.invoices[0].reviewed
    assert not restored.invoices[0].issues()
    assert acceptance_rows(restored.invoices)[0][3] == 4.29
    restored.previews["分组"]["rule_version"] = EXPORT_RULE_VERSION
    restored.exports[0]["rule_version"] = EXPORT_RULE_VERSION
    assert App.preview_is_current(ui, "分组")
    assert App.export_is_current(ui, "分组")
    restored.revision += 1
    assert not App.preview_is_current(ui, "分组")
    assert not App.export_is_current(ui, "分组")
    assert pdf.read_bytes() == b"old-preview"
