"""Offline protocol/compatibility checks for a release build of invoice-core."""
import base64
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import zipfile

import pytest
from PIL import Image

from core import Project
from desktop_worker import project_state
from recognition import render_payment_page

ROOT = Path(__file__).resolve().parents[1]
EXE = Path(os.environ.get("INVOICE_CORE_EXE", ROOT / "engine/target/release/invoice-core.exe"))
pytestmark = pytest.mark.skipif(not EXE.exists(), reason="Build engine/Cargo.toml --release first")


class Client:
    def __init__(self, tmp):
        self.p = subprocess.Popen([str(EXE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env=dict(os.environ, LOCALAPPDATA=str(tmp), PYTHONUTF8="1"))

    def request(self, op, **kwargs):
        self.p.stdin.write((json.dumps(dict(op=op, **kwargs)) + "\n").encode())
        self.p.stdin.flush()
        if op == "image_binary":
            pages, size = struct.unpack("<II", self.p.stdout.read(8))
            data = self.p.stdout.read(size)
            if pages == 0:
                raise ValueError(data.decode())
            return pages, data
        while line := self.p.stdout.readline():
            message = json.loads(line)
            if "error" in message:
                raise ValueError(message["error"])
            if "result" in message:
                return message["result"]
        raise RuntimeError("engine terminated")

    def close(self):
        self.p.stdin.close()
        assert self.p.wait(timeout=20) == 0


@pytest.fixture
def client(tmp_path):
    engine = Client(tmp_path)
    try:
        yield engine.request
    finally:
        engine.close()


def sample(tmp, version=3):
    item = dict(id="part", name="芯片", quantity="3", unit="个", net="10.00", tax="0.50")
    discount = dict(id="d", name="优惠", gross_amount="-0.50")
    inv = dict(state="recognized", complete=True, seller="示例", total_net="9.50",
               total_tax="0.50", total_gross="10.00", items=[item, discount])
    project = dict(version=version, invoices=[dict(inv, id="a", number="10000001"),
                                             dict(inv, id="b", number="10000002", warnings=["请核对"])],
                   payment_records=[dict(id="p", recognition={"amount": "￥20.00元"}), dict(id="q")],
                   reimbursement_forms=[dict(id="form", invoice_numbers=["10000001"],
                                             auto_invoice_ids=["a"], invoice_ids=["a"])])
    path = tmp / "project.json"
    path.write_text(json.dumps(project), encoding="utf8")
    return path


def compare(tmp, value):
    p = Project(tmp)
    if p.draft_path.exists():
        p = Project.load_draft(p.draft_path)[0]
    expected = project_state(p)
    assert {k: v for k, v in value.items() if k not in ("message", "suggestions")} == expected


@pytest.mark.parametrize("version", [1, 2, 3])
def test_draft_and_save(client, tmp_path, version):
    path = sample(tmp_path, version)
    original = path.read_bytes()
    compare(tmp_path, client("open", path=str(tmp_path)))
    client("step", step=3)
    assert path.read_bytes() == original
    assert (tmp_path / ".autosave/before-rust/project.json").read_bytes() == original
    compare(tmp_path, client("review", id="a", note=""))
    before = client("state")
    with pytest.raises(ValueError, match="填写核对备注"):
        client("review", id="b", note="")
    assert before == client("state")
    compare(tmp_path, client("review", id="b", note="核对过原件"))
    for op, records in [("link", ["p"]), ("link", ["q"]), ("unlink", ["q"])]:
        view = client(op, ids=["a", "b"], records=records)
        compare(tmp_path, view)
        assert view["payment_groups"][0]["difference"] == (None if records == ["q"] and op == "link" else "0.00")
    compare(tmp_path, client("unassign", ids=["a"], form="form"))
    compare(tmp_path, client("assign", ids=["a", "b"], form="form"))
    compare(tmp_path, client("item", id="a", item="part", values=dict(quantity="7", page="1")))
    compare(tmp_path, client("open", path=str(tmp_path)))
    compare(tmp_path, client("save"))
    assert not (tmp_path / ".autosave/session.json").exists()
    second = tmp_path / "records/b.json"
    stamp = second.stat().st_mtime_ns
    compare(tmp_path, client("delete_item", id="a", item="d"))
    compare(tmp_path, client("save"))
    assert stamp == second.stat().st_mtime_ns
    assert (tmp_path / ".autosave/before-rust/project.json").read_bytes() == original
    with sqlite3.connect(tmp_path / ".autosave/invoice-v1.sqlite3") as db:
        assert db.execute("pragma integrity_check").fetchone() == ("ok",)
        assert db.execute("select count(*) from document").fetchone() == (5,)


def test_reconcile_after_edit(client, tmp_path):
    sample(tmp_path)
    client("open", path=str(tmp_path))
    fields = dict(number="10000001", seller="教学", buyer="", date="", total_net="9.50",
                  total_tax="0.50", total_gross="10")
    result = client("edit", id="b", values=fields)
    assert result["forms"][0]["invoice_ids"] == []
    assert Project.load_draft(tmp_path / ".autosave/session.json")[0].reimbursement_forms[0].warnings
    fields["number"] = "10000002"
    client("edit", id="b", values=fields)
    result = client("form_fields", id="form", values={"invoice_numbers": ["10000002", "10000001"]})
    assert result["forms"][0]["invoice_ids"] == ["b", "a"]
    compare(tmp_path, result)


def test_conflict_and_recovery(client, tmp_path):
    path = sample(tmp_path)
    client("open", path=str(tmp_path))
    client("step", step=4)
    draft = tmp_path / ".autosave/session.json"
    original = draft.read_bytes()
    draft.write_bytes(b"{")
    with pytest.raises(ValueError, match="其他窗口"):
        client("save")
    with pytest.raises(ValueError, match="草稿损坏"):
        client("open", path=str(tmp_path))
    assert draft.read_bytes() == b"{"
    draft.write_bytes(original)
    assert client("open", path=str(tmp_path))["step"] == 4
    path.write_text('{"version": 99, "invoices":[]}')
    with pytest.raises(ValueError, match="版本"):
        client("open", path=str(tmp_path))


def test_invalid_amounts_and_discount(client, tmp_path):
    path = sample(tmp_path)
    p = json.loads(path.read_bytes())
    p["invoices"][1]["number"] = p["invoices"][0]["number"]
    for n, amount in enumerate(["-1.51", "0.005", "0.015", "1,234.00", "1e-2", "0", "", None, "NaN", "abc"]):
        p["invoices"][0]["items"].append(dict(id=str(n), quantity="2", net=amount, tax="0", name="A"))
    path.write_text(json.dumps(p))
    compare(tmp_path, client("open", path=str(tmp_path)))
    with pytest.raises(ValueError, match="同号码"):
        client("review", id="b", note="已核对")


def test_crash_and_concurrent_window(client, tmp_path):
    sample(tmp_path)
    client("open", path=str(tmp_path))
    other = Client(tmp_path)
    try:
        other.request("open", path=str(tmp_path))
        other.request("item", id="a", item="part", values={"page": 1, "quantity": "99"})
    finally:
        other.p.kill()
        other.p.wait(timeout=10)
        other.p.stdin.close()
    with pytest.raises(ValueError, match="其他窗口"):
        client("step", step=2)
    recovered = client("open", path=str(tmp_path))
    assert recovered["invoices"][0]["items"][0]["quantity"] == "99"
    compare(tmp_path, recovered)


def test_pdf_pixels_and_framing(client, tmp_path):
    with zipfile.ZipFile(ROOT / "desktop/Trial.zip") as samples:
        for filename in samples.namelist():
            if not filename.endswith(".pdf"):
                continue
            path = tmp_path / Path(filename).name
            path.write_bytes(samples.read(filename))
            with pytest.raises(ValueError):
                client("image_binary", path=str(path), page=999)
            pages, data = client("image_binary", path=str(path), page=0)
            reference, count = render_payment_page(path, 0, max_side=2800)
            with Image.open(io.BytesIO(data)) as actual, reference:
                assert pages == count
                assert actual.size == reference.size
                assert actual.convert("RGB").tobytes() == reference.tobytes()
            result = client("image", path=str(path), page=0)
            assert data == base64.b64decode(result["data"])


def test_native_create_and_import(client, tmp_path):
    root = tmp_path / "新建项目"
    client("create", path=str(root))
    client("step", step=2)
    with zipfile.ZipFile(ROOT / "desktop/Trial.zip") as samples:
        path = tmp_path / "示例.pdf"
        path.write_bytes(samples.read("练习素材/待导入发票/芯片.pdf"))
    result = client("import", kind="invoices", paths=[str(path)])
    assert result["step"] == 2 and len(result["invoices"]) == 1
    compare(root, client("state"))
    compare(root, client("save"))


def test_import_reconcile_and_reimport(client, tmp_path):
    project = tmp_path / "项目"
    client("create", path=str(project))
    with zipfile.ZipFile(ROOT / "desktop/Trial.zip") as z:
        z.extractall(tmp_path)
    form = str(tmp_path / "练习素材/材料采购报销单.pdf")
    result = client("import", kind="forms", paths=[form, form])
    assert len(result["forms"]) == 1
    assert result["forms"][0]["project_code"] == "AQ20260001"
    assert result["forms"][0]["date"] == "2026-04-15"
    assert result["forms"][0]["invoice_numbers"] == ["99000000000000000001", "99000000000000000002"]
    folder = str(tmp_path / "练习素材/待导入发票")
    result = client("import", kind="invoices", paths=[], folder=folder)
    assert len(result["invoices"]) == 2
    client("remove", ids=[r["id"] for r in result["invoices"]])
    result = client("import", kind="invoices", paths=[], folder=folder)
    assert result["message"].startswith("已导入 2 份")
    compare(project, result)


def test_xml_namespaces_and_broken_input(client, tmp_path):
    root = tmp_path / "工程"
    client("create", path=str(root))
    data = """<Invoice xmlns="urn:test"><Header><EIid>12345678</EIid></Header>
    <SellerInformation><SellerName>商家</SellerName></SellerInformation>
    <BasicInformation><TotalAmWithoutTax>1</TotalAmWithoutTax><TotalTaxAm>0</TotalTaxAm>
    <TotalTax-includedAmount>1</TotalTax-includedAmount></BasicInformation>
    <IssuItemInformation><ItemName>电缆</ItemName><MeaUnits>米</MeaUnits><Quantity>2</Quantity>
    <Amount>1</Amount><ComTaxAm>0</ComTaxAm></IssuItemInformation></Invoice>"""
    path = tmp_path / "invoice.xml"
    path.write_text(data, encoding="utf8")
    bad = tmp_path / "broken.xml"
    bad.write_text("<unclosed>")
    result = client("import", kind="invoices", paths=[str(path), str(bad)])
    valid, invalid = result["invoices"]
    assert valid["items"][0]["unit_price"] == "0.5000"
    assert invalid["state"] == "error"
    compare(root, result)
    client("review", id=valid["id"], note="")
    compare(root, client("save"))


def test_stale_split_preview(client, tmp_path):
    path = sample(tmp_path)
    p = json.loads(path.read_bytes())
    preview = tmp_path / "old.pdf"
    preview.write_bytes(b"stale preview")
    p["current_step"] = 6
    p["previews"] = {"form": dict(pdf=str(preview), revision=0,
                                  rule_version="complete-reimbursement-packet-v1")}
    path.write_text(json.dumps(p))
    result = client("open", path=str(tmp_path))
    assert result["forms"][0]["preview"] == "" and result["step"] == 5
    with pytest.raises(ValueError, match="过期"):
        client("export", ids=["form"])
    assert preview.read_bytes() == b"stale preview"


def test_settings_and_offline_api(client, tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import settings

    requests = []
    responses = []
    secret = "temporary-test-key"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), data))
            code, output = responses.pop(0)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"finish_reason": "stop", "message":
                              {"content": json.dumps(output)}}]}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        uri = f"http://127.0.0.1:{server.server_port}/v1"
        cfg = client("settings", values=dict(base_url=uri, api_key=secret, model="offline", remember=True))
        disk = tmp_path / "InvoiceOrganizer/settings.json"
        assert secret not in disk.read_text("utf8") and "api_key" not in cfg
        assert settings.load(disk)["api_key"] == secret
        with pytest.raises(ValueError, match="重新填写"):
            client("settings", values=dict(base_url="https://example.org", api_key=""))
        with pytest.raises(ValueError, match="HTTPS"):
            client("settings", values=dict(base_url="http://example.org", api_key="a"))
        root = tmp_path / "mock"
        client("create", path=str(root))
        with zipfile.ZipFile(ROOT / "desktop/Trial.zip") as z:
            z.extractall(tmp_path)
        folder = tmp_path / "练习素材"
        form = client("import", kind="forms", paths=[str(folder / "材料采购报销单.pdf")])["forms"][0]["id"]
        result = client("import", kind="invoices", paths=[str(folder / "待导入发票/芯片.pdf")])
        ident = result["invoices"][0]["id"]
        record = client("import", kind="payments", paths=[str(folder / "合并付款凭证.pdf")])["payments"][0]["id"]
        invoice = next(iter(json.loads((tmp_path / "示例识别结果.json").read_bytes()).values()))
        number = invoice["number"]
        responses.append((200, invoice))
        recognized = client("recognize", ids=[ident])
        assert recognized["invoices"][0]["number"] == number
        responses.append((200, dict(date="2026年12月12日", project_code="AQ 123456",
                                    invoice_numbers=[number])))
        edited = client("form_ocr", id=form)
        assert edited["forms"][0]["date"] == "2026-12-12"
        assert edited["forms"][0]["invoice_ids"] == [ident]
        responses.append((200, dict(amount=invoice["total_gross"], matched_invoice_numbers=[number],
                                    invoice_matches=[dict(invoice_number=number, confidence="high",
                                    evidence_codes=["item_name_match", "total_exact"])])))
        result = client("suggest", form=form, records=[record])
        assert result["suggestions"][0]["invoice"] == ident
        assert not result["payments"][0]["invoice_ids"]
        assert all(path == "/v1/chat/completions" and auth == "Bearer " + secret and
                   body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
                   for path, auth, body in requests)
        responses.append((401, {"error": secret}))
        failed = client("recognize", ids=[ident])
        assert secret not in json.dumps(failed)
        assert "API 密钥无效" in failed["message"]
        assert failed["invoices"][0]["items"] == recognized["invoices"][0]["items"]
        client("settings", values=dict(remember=False, api_key=""))
        assert "protected_key" not in json.loads(disk.read_bytes())
    finally:
        server.shutdown()
        server.server_close()


def test_batch_pairing_is_atomic(client, tmp_path):
    sample(tmp_path)
    client("open", path=str(tmp_path))
    good = dict(invoice="a", record="p")
    with pytest.raises(ValueError, match="未找到"):
        client("link_pairs", pairs=[good, dict(invoice="b", record="missing")])
    assert client("state")["payment_groups"] == []
    updated = client("link_pairs", pairs=[good, dict(invoice="b", record="q"), good])
    assert [p["invoice_ids"] for p in updated["payments"]] == [["a"], ["b"]]
    assert len(updated["payment_groups"]) == 2
    compare(tmp_path, updated)
    assert Project.load_draft(tmp_path / ".autosave/session.json")[0].revision == 1


@pytest.fixture
def native_client(tmp_path, monkeypatch):
    # The native path must work even when the COM helper is unavailable.
    monkeypatch.setenv("INVOICE_DISABLE_EXCEL", "1")
    engine = Client(tmp_path)
    try:
        yield engine.request
    finally:
        engine.close()


@pytest.mark.parametrize("length", [2, 72])
def test_excel_output_and_packet(native_client, tmp_path, length):
    """Exercise both native outputs with anonymized material and synthetic rows."""
    client = native_client
    from PIL import Image
    from pypdf import PdfReader
    from zipfile import ZipFile
    from xml.etree import ElementTree

    root = tmp_path / "test"
    with ZipFile(ROOT / "desktop/Trial.zip") as archive:
        archive.extractall(root)
    data = json.loads((root / "project.json").read_bytes())
    data["template"] = str(root / data["template"])
    form = data["reimbursement_forms"][0]
    record = data["payment_records"][0]
    record["invoice_ids"] = ["a", "b"]
    record["source"] = str(root / record["source"])
    form["source"] = str(root / form["source"])
    form["invoice_ids"] = ["b", "a"]
    photo = root / "proof.png"
    Image.new("RGB", (100, 240), (32, 80, 170)).save(photo)
    data["payment_records"].append(dict(id="proof", source=str(photo), invoice_ids=["b"]))
    for k, name in enumerate(["芯片", "电线电缆"]):
        count = length // 2
        items = [dict(name=f"材料{n+1}" + ("长型号电线电缆"*4 if n % 6 == 3 else ""),
                      quantity="3", unit="个", net="1", tax="0", id=f"line{n}") for n in range(count)]
        data["invoices"].append(dict(id="ab"[k], seller="教学示例", number=form["invoice_numbers"][k],
                                     items=items, total_gross=str(count), total_net=str(count), total_tax="0",
                                     sources=[str(root / "练习素材" / "待导入发票" / f"{name}.pdf")],
                                     payment_ids=[record["id"]] + (["proof"] if k else []),
                                     state="recognized", complete=True, reviewed=True))
    (root / "project.json").write_text(json.dumps(data), encoding="utf8")
    client("open", path=str(root))
    if length == 2:
        custom = tmp_path / "custom.xls"
        custom.write_bytes(Path(data["template"]).read_bytes() + b"custom")
        assert "自定义模板" in client("template", path=str(custom))["message"]
        with pytest.raises(ValueError, match="已禁用 Excel"):
            client("preview", ids=[form["id"]])
        assert "原生模板" in client("template", path=data["template"])["message"]
    client("step", step=4)
    client("step", step=5)
    preview = client("preview", ids=[form["id"]])
    pdf = Path(preview["forms"][0]["preview"])
    xlsx = pdf.with_suffix(".xlsx")
    repeated = client("preview", ids=[form["id"]])
    assert Path(repeated["forms"][0]["preview"]) == pdf
    assert "复用 1 组" in repeated["message"]
    assert len(list(pdf.parent.parent.iterdir())) == 1
    with ZipFile(xlsx) as workbook:
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        assert sheet.find(".//{*}pageSetup").get("paperSize") == "9"
        assert float(sheet.find(".//{*}c[@r='D5']/{*}v").text) == pytest.approx(1 / 3)
        assert float(sheet.find(f".//{{*}}c[@r='E{5+length}']/{{*}}v").text) == length
        assert "$1:$4" in workbook.read("xl/workbook.xml").decode()
        assert sheet.find(".//{*}pageSetUpPr").get("fitToPage") == "1"
        assert sheet.find(".//{*}pageSetup").get("fitToWidth", "1") == "1"
        assert sheet.find(".//{*}pageSetup").get("fitToHeight") == "0"
        assert sheet.find(".//{*}c[@r='D5']/{*}f").text == "E5/C5"
        assert sheet.find(f".//{{*}}c[@r='E{5+length}']/{{*}}f").text == f"SUM(E5:E{4+length})"
    pages = ["".join(page.extract_text().split()) for page in PdfReader(pdf).pages]
    assert len(pages) == (1 if length == 2 else 3)
    assert all("0.3333" in page and "教学示例" in page for page in pages)
    assert sum(page.count("教学示例") for page in pages) == length
    assert all("经办人" not in page for page in pages[:-1])
    assert all(all(label in page for label in ("材料名称", "单位", "数量", "单价", "金额", "供应商", form["project_code"]))
               and "###" not in page for page in pages)
    assert all(word in pages[-1] for word in ("合计", "经办人", "验收人", "负责人", "备查"))
    result = client("export", ids=[form["id"]])["exports"][-1]
    packet = PdfReader(result["packet_pdf"])
    assert len(packet.pages) == len(pages) + 5
    assert "芯片" in packet.pages[len(pages)+1].extract_text()
    assert "电线电缆" in packet.pages[len(pages)+2].extract_text()
    assert len(packet.pages[-1].images) == 1
    for asset in (pdf, xlsx):
        assert asset.read_bytes() == (Path(result["path"]) / asset.name).read_bytes()
    xlsx.write_bytes(b"changed")
    with pytest.raises(ValueError, match="重新生成预览"):
        client("export", ids=[form["id"]])
    assert len(list((root / "output").iterdir())) == 1

    if length == 2:
        # Repair a corrupted workbook, then change only the payment metadata.
        repaired = client("preview", ids=[form["id"]])
        master = Path(repaired["forms"][0]["preview"])
        assert master != pdf and "生成 1 组" in repaired["message"]
        assert master.with_suffix(".xlsx").read_bytes().startswith(b"PK")
        client("unlink", ids=["b"], records=["proof"])
        refreshed = client("preview", ids=[form["id"]])
        current = Path(refreshed["forms"][0]["preview"])
        assert current != master and "复用 1 组" in refreshed["message"]
        assert current.read_bytes() == master.read_bytes()
        audit = json.loads((current.parent / "明细追溯.json").read_bytes())
        assert all("proof" not in row["payment_ids"] for row in audit["invoices"])
        client("form_fields", id=form["id"], values={"project_code": "QA20261213"})
        changed = client("preview", ids=[form["id"]])
        assert "生成 1 组" in changed["message"]
        assert "QA20261213" in PdfReader(changed["forms"][0]["preview"]).pages[0].extract_text()
