import threading

import pytest
from PIL import Image

from core import Invoice
from recognition import (
    Cancelled, call_api, recognize_payment_record, recognize_pdf, render_payment_page,
    unique_partial_payment_groups,
)


class Response:
    status_code = 200
    def __init__(self, finish="stop", text='{"items":[]}'):
        self.finish, self.text = finish, text
    def json(self):
        return {"choices": [{"finish_reason": self.finish, "message": {"content": self.text}}]}


CONFIG = {"base_url": "https://example.com/v1", "model": "vision", "api_key": "private-test-key"}


def test_image_request_schema(monkeypatch):
    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr("recognition.requests.post", post)
    data = call_api(CONFIG, Image.new("RGB", (30, 30), "white"))
    assert data == {"items": []}
    url, kwargs = calls[0]
    assert url.endswith("/v1/chat/completions")
    parts = kwargs["json"]["messages"][0]["content"]
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert not kwargs["allow_redirects"]
    assert kwargs["json"]["response_format"]["type"] == "json_object"


def test_truncated_result_not_accepted(monkeypatch):
    monkeypatch.setattr("recognition.requests.post", lambda *a, **kw: Response("length"))
    with pytest.raises(ValueError, match="未完整"):
        call_api(CONFIG, Image.new("RGB", (20, 20)))


def test_gateway_error_does_not_expose_key(monkeypatch):
    response = Response()
    response.status_code = 400
    response.text = "echoed request Authorization private-test-key"
    monkeypatch.setattr("recognition.requests.post", lambda *a, **kw: response)
    with pytest.raises(ValueError) as error:
        call_api(CONFIG, Image.new("RGB", (20, 20)))
    assert "private-test-key" not in str(error.value)


def test_connection_error_not_success(monkeypatch):
    def fail(*args, **kwargs):
        raise ConnectionError("offline")
    monkeypatch.setattr("recognition.requests.post", fail)
    with pytest.raises(ConnectionError):
        call_api(CONFIG, Image.new("RGB", (20, 20)))


def test_pdf_without_xml_processes_every_page(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=200)
    writer.add_blank_page(width=300, height=200)
    source = tmp_path / "two-pages.pdf"
    writer.write(source)
    calls = []
    def api(config, image):
        calls.append(image.size)
        return {"number": "12345678901234567890", "seller": "供应商",
                "total_net": "2", "total_tax": "0", "total_gross": "2",
                "complete": True, "items": [{"name": "商品", "quantity": "1", "unit": "个",
                                             "net": "1", "tax": "0"}]}
    monkeypatch.setattr("recognition.call_api", api)
    invoice = Invoice(sources=[str(source)])
    recognize_pdf(invoice, CONFIG, threading.Event(), lambda msg: None)
    assert len(calls) == 2
    assert len(invoice.items) == 2
    assert [i.page for i in invoice.items] == [1, 2]
    invoice.reviewed = True
    assert not invoice.issues()


def test_cancelled_pdf_does_not_save_partial_rows(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=200)
    source = tmp_path / "one-page.pdf"
    writer.write(source)
    cancel = threading.Event()
    cancel.set()
    invoice = Invoice(sources=[str(source)])
    with pytest.raises(Cancelled):
        recognize_pdf(invoice, CONFIG, cancel, lambda msg: None)
    assert invoice.items == []
    assert invoice.state == "pending"


def test_payment_record_recognition_only_returns_known_invoice_matches(tmp_path, monkeypatch):
    source = tmp_path / "payment.png"
    Image.new("RGB", (200, 100), "white").save(source)
    seen = {}

    def api(settings, image, prompt):
        seen["prompt"] = prompt
        return {
            "date": "2026-11-25",
            "amount": "42.90",
            "order_description": "特定型号传感器 AB-12",
            "invoice_matches": [
                {"invoice_number": "12345678901234567890", "confidence": "high",
                 "evidence_codes": ["item_name_match", "total_exact"],
                 "reasoning": "订单商品名称与发票项目一致且总价相等"},
                {"invoice_number": "99999999999999999999", "confidence": "high",
                 "evidence_codes": ["item_name_match", "total_exact"], "reasoning": "错误候选"},
            ],
            "matched_invoice_numbers": ["12345678901234567890"],
            "reasoning": "商品名称和总价相符",
        }

    monkeypatch.setattr("recognition.call_api", api)
    result = recognize_payment_record(
        source, CONFIG,
        [{"number": "12345678901234567890",
          "total_gross": "42.90", "date": "2026-11-25",
          "item_names": ["特定型号传感器 AB-12"]}],
        threading.Event(), lambda _: None,
    )

    assert result["matched_invoice_numbers"] == ["12345678901234567890"]
    assert result["visible_invoice_numbers"] == []
    assert result["amount"] == "42.90"
    assert result["invoice_matches"][0]["confidence"] == "high"
    assert result["invoice_matches"][0]["evidence"] == ["item_name_match", "total_exact"]
    assert "12345678901234567890" in seen["prompt"]
    assert "特定型号传感器" in seen["prompt"]
    assert "禁止参考或推断数量、单位、单价、规格型号" in seen["prompt"]


def test_payment_match_requires_independent_evidence_and_accepts_split_total(tmp_path, monkeypatch):
    source = tmp_path / "payment.png"
    Image.new("RGB", (200, 100), "white").save(source)
    candidates = [
        {"number": "11111111111111111111",
         "total_gross": "30.00", "item_names": ["特定控制板"]},
        {"number": "22222222222222222222",
         "total_gross": "20.00", "item_names": ["特定控制板"]},
        {"number": "33333333333333333333",
         "total_gross": "19.99", "item_names": ["特定控制板"]},
    ]

    def api(settings, image, prompt):
        return {
            "amount": "50.00",
            "payee": "供应商甲",
            "order_description": "特定控制板 X-1",
            "invoice_matches": [
                {"invoice_number": "11111111111111111111", "confidence": "medium",
                 "evidence_codes": ["item_name_match", "split_total_sum"],
                 "reasoning": "与第二张拆分票合计为 50.00"},
                {"invoice_number": "22222222222222222222", "confidence": "medium",
                 "evidence_codes": ["item_name_match", "split_total_sum"],
                 "reasoning": "与第一张拆分票合计为 50.00"},
                {"invoice_number": "33333333333333333333", "confidence": "high",
                 "evidence_codes": ["item_name_match", "split_total_sum"],
                 "reasoning": "无效的组合成员"},
            ],
            "matched_invoice_numbers": [
                "11111111111111111111", "22222222222222222222",
                "33333333333333333333",
            ],
        }

    monkeypatch.setattr("recognition.call_api", api)
    result = recognize_payment_record(
        source, CONFIG, candidates, threading.Event(), lambda _: None,
    )
    assert result["matched_invoice_numbers"] == [
        "11111111111111111111", "22222222222222222222",
    ]
    assert all("split_total_sum" in match["evidence"] for match in result["invoice_matches"])


def test_payment_match_rejects_low_confidence_and_unlisted_evidence(tmp_path, monkeypatch):
    source = tmp_path / "payment.png"
    Image.new("RGB", (200, 100), "white").save(source)
    monkeypatch.setattr("recognition.call_api", lambda *args: {
        "invoice_matches": [
            {"invoice_number": "12345678901234567890", "confidence": "low",
             "evidence_codes": ["item_name_match", "total_exact"]},
            {"invoice_number": "12345678901234567890", "confidence": "medium",
             "evidence_codes": ["item_name_match"]},
            {"invoice_number": "12345678901234567890", "confidence": "medium",
             "evidence_codes": ["item_name_match", "invented_evidence"]},
        ],
        "matched_invoice_numbers": ["12345678901234567890"],
    })
    result = recognize_payment_record(
        source, CONFIG,
        [{"number": "12345678901234567890", "item_names": ["某具体商品"]}],
        threading.Event(), lambda _: None,
    )
    assert result["matched_invoice_numbers"] == []
    assert result["invoice_matches"] == []


def test_payment_match_verifies_exact_and_split_amount_evidence(tmp_path, monkeypatch):
    source = tmp_path / "payment.png"
    Image.new("RGB", (200, 100), "white").save(source)
    monkeypatch.setattr("recognition.call_api", lambda *args: {
        "amount": "50.00",
        "invoice_matches": [
            {"invoice_number": "11111111111111111111", "confidence": "medium",
             "evidence_codes": ["item_name_match", "total_exact"],
             "reasoning": "模型误报单票总价相等"},
            {"invoice_number": "22222222222222222222", "confidence": "medium",
             "evidence_codes": ["item_name_match", "split_total_sum"],
             "reasoning": "拆分金额组合"},
            {"invoice_number": "33333333333333333333", "confidence": "medium",
             "evidence_codes": ["item_name_match", "split_total_sum"],
             "reasoning": "拆分金额组合"},
        ],
        "matched_invoice_numbers": [
            "11111111111111111111", "22222222222222222222", "33333333333333333333",
        ],
    })
    result = recognize_payment_record(
        source, CONFIG,
        [
            {"number": "11111111111111111111", "item_names": ["传感器"], "total_gross": "49.99"},
            {"number": "22222222222222222222", "item_names": ["传感器"], "total_gross": "30.00"},
            {"number": "33333333333333333333", "item_names": ["传感器"], "total_gross": "19.99"},
        ],
        threading.Event(), lambda _: None,
    )
    assert result["matched_invoice_numbers"] == []
    assert result["invoice_matches"] == []


def test_payment_match_uses_model_name_judgment_without_local_synonym_table(tmp_path, monkeypatch):
    source = tmp_path / "payment.png"
    Image.new("RGB", (200, 100), "white").save(source)
    monkeypatch.setattr("recognition.call_api", lambda *args: {
        "amount": "20.00",
        "order_description": "USB 摄像头",
        "invoice_matches": [{
            "invoice_number": "12345678901234567890",
            "confidence": "high",
            "evidence_codes": ["item_name_match", "total_exact"],
            "reasoning": "模型误判名称相同",
        }],
        "matched_invoice_numbers": ["12345678901234567890"],
    })
    result = recognize_payment_record(
        source, CONFIG,
        [{"number": "12345678901234567890", "total_gross": "20.00",
          "item_names": ["电源模块"]}],
        threading.Event(), lambda _: None,
    )
    assert result["matched_invoice_numbers"] == ["12345678901234567890"]


def test_partial_payment_group_matches_one_invoice_by_name_and_sum():
    candidates = [{
        "number": "12345678901234567890",
        "total_gross": "43.80",
        "item_names": ["直流电机"],
    }]
    records = {
        "receipt-a": {"amount": "10.50", "name_matched_invoice_numbers": ["12345678901234567890"]},
        "receipt-b": {"amount": "33.30", "name_matched_invoice_numbers": ["12345678901234567890"]},
    }
    assert unique_partial_payment_groups(records, candidates) == [{
        "invoice_number": "12345678901234567890",
        "record_ids": ["receipt-a", "receipt-b"],
        "amount": "43.80",
    }]


def test_model_name_candidates_allow_motor_alias_partial_payment_sum(tmp_path, monkeypatch):
    receipt_a = tmp_path / "receipt-310.png"
    receipt_b = tmp_path / "receipt-33.80.png"
    Image.new("RGB", (200, 100), "white").save(receipt_a)
    Image.new("RGB", (200, 100), "white").save(receipt_b)
    candidates = [{
        "number": "99000000000000000003",
        "total_gross": "343.80",
        "item_names": ["*电动机*电机"],
    }]

    amounts = iter(("310.00", "33.80"))
    prompts = []

    def api(settings, image, prompt):
        prompts.append(prompt)
        return {
            "amount": next(amounts),
            "order_description": "132高速暴力马达45000转航模",
            "name_candidate_invoice_numbers": ["99000000000000000003"],
            "invoice_matches": [],
            "matched_invoice_numbers": [],
            "reasoning": "模型依据商品/订单名称识别为候选票，单笔为部分付款",
        }

    monkeypatch.setattr("recognition.call_api", api)
    results = {}
    for record_id, path in (("receipt-310", receipt_a), ("receipt-33-80", receipt_b)):
        results[record_id] = recognize_payment_record(
            path, CONFIG, candidates, threading.Event(), lambda _: None,
        )

    records = {
        record_id: {
            "amount": result["amount"],
            "name_matched_invoice_numbers": result["name_matched_invoice_numbers"],
        }
        for record_id, result in results.items()
    }
    assert unique_partial_payment_groups(records, candidates) == [{
        "invoice_number": "99000000000000000003",
        "record_ids": ["receipt-310", "receipt-33-80"],
        "amount": "343.80",
    }]
    assert len(prompts) == 2
    assert all("马达" not in prompt.split("候选发票数据", 1)[1] for prompt in prompts)


def test_partial_payment_group_rejects_ambiguous_or_wrong_name_sums():
    candidates = [{
        "number": "12345678901234567890",
        "total_gross": "20.00",
        "item_names": ["风扇"],
    }]
    ambiguous = {
        "a": {"amount": "5.00", "name_matched_invoice_numbers": ["12345678901234567890"]},
        "b": {"amount": "15.00", "name_matched_invoice_numbers": ["12345678901234567890"]},
        "c": {"amount": "8.00", "name_matched_invoice_numbers": ["12345678901234567890"]},
        "d": {"amount": "12.00", "name_matched_invoice_numbers": ["12345678901234567890"]},
    }
    assert unique_partial_payment_groups(ambiguous, candidates) == []

    wrong_name = {
        "a": {"amount": "8.00", "name_matched_invoice_numbers": []},
        "b": {"amount": "12.00", "name_matched_invoice_numbers": ["other-invoice"]},
    }
    assert unique_partial_payment_groups(wrong_name, candidates) == []


def test_payment_preview_supports_image_orientation_and_pdf_pages(tmp_path):
    from pypdf import PdfWriter

    image_path = tmp_path / "payment.png"
    Image.new("RGB", (500, 300), "white").save(image_path)
    image, pages = render_payment_page(image_path)
    assert image.size == (500, 300)
    assert pages == 1
    image.close()

    writer = PdfWriter()
    writer.add_blank_page(width=300, height=200)
    writer.add_blank_page(width=300, height=200)
    pdf_path = tmp_path / "payment.pdf"
    writer.write(pdf_path)
    image, pages = render_payment_page(pdf_path, 1)
    assert pages == 2
    assert image.width > image.height
    image.close()
