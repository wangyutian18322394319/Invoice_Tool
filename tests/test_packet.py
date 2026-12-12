from pathlib import Path

from pypdf import PdfReader
from reportlab.pdfgen import canvas

from core import Invoice, PaymentRecord, ReimbursementForm
from packet import assemble_packet


def make_pdf(path: Path, label: str):
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, label)
    pdf.save()


def page_labels(path: Path):
    return [(page.extract_text() or "").strip() for page in PdfReader(path).pages]


def test_packet_order_and_shared_payment_appended_once(tmp_path):
    form_pdf = tmp_path / "form.pdf"
    acceptance_pdf = tmp_path / "acceptance.pdf"
    invoice_a_pdf = tmp_path / "invoice-a.pdf"
    invoice_b_pdf = tmp_path / "invoice-b.pdf"
    payment_pdf = tmp_path / "payment.pdf"
    for path, label in (
        (form_pdf, "SCHOOL FORM"),
        (acceptance_pdf, "ACCEPTANCE"),
        (invoice_a_pdf, "INVOICE A"),
        (invoice_b_pdf, "INVOICE B"),
        (payment_pdf, "PAYMENT RECORD"),
    ):
        make_pdf(path, label)

    invoice_a = Invoice(id="a", sources=[str(invoice_a_pdf)], number="1", payment_ids=["p"])
    invoice_b = Invoice(id="b", sources=[str(invoice_b_pdf)], number="2", payment_ids=["p"])
    form = ReimbursementForm(
        id="form", source=str(form_pdf), invoice_ids=["b", "a"],
    )
    payment = PaymentRecord(id="p", source=str(payment_pdf), invoice_ids=["a", "b"])
    output = tmp_path / "packet.pdf"

    assemble_packet(form, acceptance_pdf, [invoice_a, invoice_b], [payment], output)

    labels = page_labels(output)
    assert labels == ["SCHOOL FORM", "ACCEPTANCE", "INVOICE A", "INVOICE B", "PAYMENT RECORD"]
    assert labels.count("PAYMENT RECORD") == 1


def test_packet_converts_payment_image_to_single_page(tmp_path):
    from PIL import Image

    form_pdf = tmp_path / "form.pdf"
    acceptance_pdf = tmp_path / "acceptance.pdf"
    invoice_pdf = tmp_path / "invoice.pdf"
    payment_image = tmp_path / "payment.png"
    make_pdf(form_pdf, "FORM")
    make_pdf(acceptance_pdf, "ACCEPTANCE")
    make_pdf(invoice_pdf, "INVOICE")
    Image.new("RGB", (200, 100), "white").save(payment_image)
    invoice = Invoice(id="i", sources=[str(invoice_pdf)], number="1", payment_ids=["p"])
    form = ReimbursementForm(id="f", source=str(form_pdf), invoice_ids=["i"])
    payment = PaymentRecord(id="p", source=str(payment_image), invoice_ids=["i"])

    output = tmp_path / "packet.pdf"
    assemble_packet(form, acceptance_pdf, [invoice], [payment], output)

    assert len(PdfReader(output).pages) == 4
