import fitz
import numpy as np
import pytest
import zxingcpp

from invoice_clipper.cloud_core import audit_invoice_batch, parse_invoice_bytes
from invoice_clipper.database import count_same_invoice, init_db, insert_invoice
from invoice_clipper.qr import parse_payload, read_qr
from invoice_clipper.rules import same_invoice

NUMBER = "26112000000009998888"
PAYLOAD = f"01,32,,{NUMBER},120.00,20261211,12345678901234567890,ABCD"
QR_ON = {"ocr": {"provider": "none", "qr_first": True}}
QR_OFF = {"ocr": {"provider": "none"}}


def _qr_png(payload: str) -> bytes:
    arr = np.ascontiguousarray(np.asarray(zxingcpp.create_barcode(payload, zxingcpp.BarcodeFormat.QRCode).to_image(scale=4)))
    return fitz.Pixmap(fitz.csGRAY, arr.shape[1], arr.shape[0], arr.tobytes(), 0).tobytes("png")


def _invoice_pdf(amount_text: str, payload: str | None = PAYLOAD) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    lines = [
        "电子发票（普通发票）",
        f"发票号码：{NUMBER}",
        "开票日期：2026年12月11日",
        "购买方名称：星河科技有限公司",
        "销售方名称：云岭服务有限公司",
        f"价税合计（小写）：￥{amount_text}",
    ]
    for i, line in enumerate(lines):
        page.insert_text((72, 72 + 20 * i), line, fontname="china-s")
    if payload:
        page.insert_image(fitz.Rect(400, 40, 500, 140), stream=_qr_png(payload))
    data = doc.tobytes()
    doc.close()
    return data


def test_parse_payload():
    qr = parse_payload(PAYLOAD)
    assert qr.type_code == "32" and qr.invoice_code == "" and qr.invoice_number == NUMBER
    assert qr.amount == 120.0 and qr.date == "2026-12-11"
    assert parse_payload("https://example.com") is None
    assert parse_payload("02,32,,123,1,20261211,x,y") is None


def test_read_qr_from_pdf_and_image(tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(_invoice_pdf("120.00"))
    assert read_qr(pdf).invoice_number == NUMBER
    png = tmp_path / "a.png"
    png.write_bytes(_qr_png(PAYLOAD))
    assert read_qr(png).amount == 120.0
    no_qr = tmp_path / "b.pdf"
    no_qr.write_bytes(_invoice_pdf("120.00", payload=None))
    assert read_qr(no_qr) is None


def test_flag_off_keeps_previous_output():
    res = parse_invoice_bytes("a.pdf", _invoice_pdf("120.00"), config=QR_OFF)
    assert res["ok"] and "qr" not in res["fields"]


def test_matching_qr_is_recorded_without_warning():
    res = parse_invoice_bytes("a.pdf", _invoice_pdf("120.00"), config=QR_ON)
    assert res["fields"]["qr"]["invoice_number"] == NUMBER
    assert "qr_mismatch" not in res["fields"]
    assert not [w for w in res["warnings"] if w["code"] == "QR_TEXT_MISMATCH"]


def test_text_amount_disagreeing_with_qr_is_flagged():
    res = parse_invoice_bytes("a.pdf", _invoice_pdf("210.00"), config=QR_ON)
    assert res["fields"]["qr_mismatch"] == ["amount"]
    assert any(w["code"] == "QR_TEXT_MISMATCH" for w in res["warnings"])


def test_image_without_vision_falls_back_to_qr():
    png = _qr_png(PAYLOAD)
    assert not parse_invoice_bytes("a.png", png, config=QR_OFF)["ok"]
    res = parse_invoice_bytes("a.png", png, config=QR_ON)
    assert res["ok"] and res["engine"] == "qr"
    assert res["fields"]["invoice_number"] == NUMBER
    assert res["fields"]["amount_with_tax"] == 120.0
    assert res["normalized"]["gross_minor"] == 12000


@pytest.mark.parametrize(
    "a,b,expected",
    [
        ({"invoice_number": "1"}, {"invoice_number": "1"}, True),
        ({"invoice_number": "1", "invoice_code": "A"}, {"invoice_number": "1", "invoice_code": "B"}, False),
        ({"invoice_number": "1", "invoice_code": "A"}, {"invoice_number": "1"}, True),
        ({"invoice_number": "1"}, {"invoice_number": "2"}, False),
        ({"invoice_number": ""}, {"invoice_number": ""}, False),
    ],
)
def test_same_invoice(a, b, expected):
    assert same_invoice(a, b) is expected


def test_audit_uses_invoice_code():
    items = [
        {"invoice_number": "12345678", "invoice_code": "044001900111", "amount_with_tax": 10},
        {"invoice_number": "12345678", "invoice_code": "044001900222", "amount_with_tax": 10},
        {"invoice_number": "12345678", "invoice_code": "044001900111", "amount_with_tax": 10},
        {"invoice_number": "12345678", "invoice_code": "", "amount_with_tax": 99},
    ]
    codes = [[w["code"] for w in it["warnings"] if w["code"].startswith("DUPLICATE")] for it in audit_invoice_batch(items)["items"]]
    assert codes == [[], [], ["DUPLICATE"], ["DUPLICATE_NUMBER"]]


def test_count_same_invoice(tmp_path):
    db = str(tmp_path / "inv.db")
    init_db(db)
    cols = ("invoice_number", "invoice_code", "date", "amount", "amount_with_tax", "tax", "seller", "buyer",
            "category", "invoice_type", "source", "original_filename", "stored_path", "created_at", "raw_text", "raw_json")
    insert_invoice(db, {**dict.fromkeys(cols), "invoice_number": "12345678", "invoice_code": "044001900111"})
    assert count_same_invoice(db, {"invoice_number": "12345678", "invoice_code": "044001900111"}) == 1
    assert count_same_invoice(db, {"invoice_number": "12345678", "invoice_code": "044001900222"}) == 0
    assert count_same_invoice(db, {"invoice_number": "12345678"}) == 1
    assert count_same_invoice(db, {"invoice_number": ""}) == 0
