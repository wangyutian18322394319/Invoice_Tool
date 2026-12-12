"""Assemble an ordered print-ready reimbursement packet."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from core import PaymentRecord, ReimbursementForm

IMAGE_TYPES = {".jpg", ".jpeg", ".png"}


def _append_pdf(writer: PdfWriter, path: Path):
    path = Path(path)
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise ValueError(f"找不到 PDF 文件：{path.name}")
    reader = PdfReader(path)
    if reader.is_encrypted:
        raise ValueError(f"PDF 已加密，无法合册：{path.name}")
    if not reader.pages:
        raise ValueError(f"PDF 没有可用页面：{path.name}")
    writer.append(reader)


def _image_as_pdf(path: Path) -> Path:
    image = Image.open(path)
    image = ImageOps.exif_transpose(image).convert("RGB")
    page_width, page_height = A4
    margin = 28
    scale = min((page_width - 2 * margin) / image.width, (page_height - 2 * margin) / image.height)
    width, height = image.width * scale, image.height * scale
    temp = tempfile.NamedTemporaryFile(prefix="payment-", suffix=".pdf", delete=False)
    temp.close()
    pdf = canvas.Canvas(temp.name, pagesize=A4)
    pdf.drawImage(ImageReader(image), (page_width - width) / 2, (page_height - height) / 2,
                  width=width, height=height, preserveAspectRatio=True, anchor="c")
    pdf.showPage()
    pdf.save()
    image.close()
    return Path(temp.name)


def assemble_packet(
    form: ReimbursementForm,
    acceptance_pdf: Path,
    invoices: list,
    payment_records: list[PaymentRecord],
    output_pdf: Path,
) -> Path:
    """Append reimbursement form, acceptance sheet, then invoices and matched proofs."""
    invoice_by_id = {invoice.id: invoice for invoice in invoices}
    requested_ids = set(form.invoice_ids)
    invoice_ids = list(dict.fromkeys(
        invoice.id for invoice in invoices if invoice.id in requested_ids
    ))
    missing = [invoice_id for invoice_id in invoice_ids if invoice_id not in invoice_by_id]
    if missing:
        raise ValueError("报销单中有关联发票缺失，请先检查分组匹配。")
    if not invoice_ids:
        raise ValueError("报销单还没有匹配发票。")

    proofs_by_id = {record.id: record for record in payment_records}
    linked_by_invoice: dict[str, list[str]] = {}
    for invoice_id in invoice_ids:
        invoice = invoice_by_id[invoice_id]
        record_ids = [record_id for record_id in invoice.payment_ids
                      if record_id in proofs_by_id and invoice_id in proofs_by_id[record_id].invoice_ids]
        if not record_ids:
            number = invoice.number or Path(invoice.sources[0]).name
            raise ValueError(f"发票 {number} 尚未匹配付款记录。")
        linked_by_invoice[invoice_id] = record_ids

    _append_pdf(PdfWriter(), Path(form.source))  # Validate the source before staging the final packet.
    writer = PdfWriter()
    _append_pdf(writer, Path(form.source))
    _append_pdf(writer, Path(acceptance_pdf))

    last_invoice_position = {}
    for position, invoice_id in enumerate(invoice_ids):
        for record_id in linked_by_invoice[invoice_id]:
            last_invoice_position[record_id] = position

    temporary_images = []
    try:
        for position, invoice_id in enumerate(invoice_ids):
            invoice = invoice_by_id[invoice_id]
            invoice_pdf = next((Path(source) for source in invoice.sources
                                if Path(source).suffix.lower() == ".pdf" and Path(source).is_file()), None)
            if invoice_pdf is None:
                number = invoice.number or "该发票"
                raise ValueError(f"{number} 没有可装订的原始 PDF。")
            _append_pdf(writer, invoice_pdf)

            for record_id in linked_by_invoice[invoice_id]:
                if last_invoice_position[record_id] != position:
                    continue
                record = proofs_by_id[record_id]
                proof_path = Path(record.source)
                if proof_path.suffix.lower() == ".pdf":
                    _append_pdf(writer, proof_path)
                elif proof_path.suffix.lower() in IMAGE_TYPES and proof_path.is_file():
                    proof_pdf = _image_as_pdf(proof_path)
                    temporary_images.append(proof_pdf)
                    _append_pdf(writer, proof_pdf)
                else:
                    raise ValueError(f"付款记录格式不支持或文件缺失：{record.display_name}")

        output_pdf = Path(output_pdf)
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".packet-", suffix=".pdf", dir=output_pdf.parent)
        os.close(fd)
        try:
            with open(temp_name, "wb") as stream:
                writer.write(stream)
                stream.flush()
                os.fsync(stream.fileno())
            PdfReader(temp_name)
            os.replace(temp_name, output_pdf)
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return output_pdf
    finally:
        for path in temporary_images:
            path.unlink(missing_ok=True)
