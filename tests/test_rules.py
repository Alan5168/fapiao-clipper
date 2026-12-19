from datetime import datetime, timedelta, timezone
from pathlib import Path

from invoice_clipper import cloud_core
from invoice_clipper.engines import pdf_text
from invoice_clipper.processor import InvoiceProcessor
from invoice_clipper.rules import (
    billing_tier,
    looks_like_invoice_text,
    normalize_date,
    tier_used,
    today_bjt,
)

from test_qr import _invoice_pdf


def test_billing_tier_is_decided_by_suffix():
    assert billing_tier(".PDF") == "digital_local"
    assert billing_tier(".ofd") == "digital_local"
    assert billing_tier(".jpg") == "vision_ocr"


def test_tier_used_is_decided_by_engine():
    for engine in ("pdf_text", "ofd_xml", "qr"):
        assert tier_used(engine) == "digital_local"
    assert tier_used("openai_compatible") == "vision_ocr"


def test_today_is_beijing_date():
    assert today_bjt() == datetime.now(timezone(timedelta(hours=8))).date()


def test_invoice_text_gate():
    assert looks_like_invoice_text("电子发票 发票号码：1")
    assert not looks_like_invoice_text("银行回单 流水号 1")


def test_normalize_date():
    assert normalize_date("2026年5月3日") == "2026-05-03"
    assert normalize_date("2026-12-14") == "2026-12-14"


def _processor(tmp_path, move_originals):
    cfg = {
        "storage": {
            "base_dir": str(tmp_path / "archive"),
            "db_path": str(tmp_path / "invoices.db"),
            "move_originals": move_originals,
        },
        "ocr": {"provider": "none"},
    }
    return InvoiceProcessor(cfg)


def test_processor_reads_text_layer_once_and_can_keep_originals(tmp_path, monkeypatch):
    src = tmp_path / "inbox" / "a.pdf"
    src.parent.mkdir()
    expected_bytes = _invoice_pdf("120.00")
    src.write_bytes(expected_bytes)

    calls = []
    real = pdf_text._extract_text_fitz
    monkeypatch.setattr(pdf_text, "_extract_text_fitz", lambda p: calls.append(p) or real(p))

    record = _processor(tmp_path, move_originals=False).process_file(src)

    assert record and record["invoice_number"]
    assert len(calls) == 1
    assert src.read_bytes() == expected_bytes
    archived = Path(record["stored_path"])
    assert archived.is_relative_to(tmp_path / "archive")
    assert archived != src
    assert archived.is_file()
    assert archived.read_bytes() == expected_bytes
    assert list((tmp_path / "archive").rglob("*.pdf")) == [archived]


def test_processor_moves_originals_by_default(tmp_path):
    src = tmp_path / "inbox" / "a.pdf"
    src.parent.mkdir()
    src.write_bytes(_invoice_pdf("120.00"))
    cfg = {
        "storage": {"base_dir": str(tmp_path / "archive"), "db_path": str(tmp_path / "invoices.db")},
        "ocr": {"provider": "none"},
    }
    assert InvoiceProcessor(cfg).process_file(src)
    assert not src.exists()


def test_global_vision_needs_a_key(tmp_path, monkeypatch):
    for var in ("FAPIAO_VISION_API_KEY", "OPENAI_API_KEY", "ARK_API_KEY", "VOLCENGINE_API_KEY", "SILICONFLOW_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("invoice_clipper.engines.openai_vision.resolve_api_key", lambda explicit=None: "")
    img = tmp_path / "r.pdf"
    img.write_bytes(_invoice_pdf("1.00", payload=None))
    assert cloud_core._call_global_vision_ocr(img, {"ocr": {"openai_compatible": {}}}) is None
