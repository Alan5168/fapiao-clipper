"""Regression: image invoices in reimbursement packs + fail-closed local export."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import fitz
import pytest
import yaml
from fastapi.testclient import TestClient

from cloud_app.main import app
from invoice_clipper.cloud_core import build_reimbursement_pack_zip
from invoice_clipper.database import init_db, insert_invoice
from invoice_clipper.exporter import export_merged_pdf
from invoice_clipper.file_processor import image_to_pdf


def _png_bytes(color=(0.1, 0.4, 0.8)) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=200, height=280)
    page.draw_rect(page.rect, color=color, fill=color)
    data = page.get_pixmap().tobytes("png")
    doc.close()
    return data


def _webp_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (48, 64), (20, 80, 160)).save(buf, format="WEBP")
    return buf.getvalue()


def _pdf_bytes(text: str = "电子发票") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDITS_DB_PATH", str(tmp_path / "credits.sqlite3"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example-portal.test")
    monkeypatch.setenv("BILLING_MODE", "sandbox")
    monkeypatch.setenv("FAPIAO_TRUSTED_PROXIES", "")
    monkeypatch.setenv("FREE_DIGITAL_DAILY_LIMIT", "10")
    monkeypatch.setenv("FREE_VISION_DAILY_LIMIT", "10")
    for k in (
        "FAPIAO_OCR_API_KEY",
        "ARK_API_KEY",
        "VOLCENGINE_API_KEY",
        "SILICONFLOW_API_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    with TestClient(app) as tc:
        yield tc


def test_image_to_pdf_writes_single_page(tmp_path: Path):
    src = tmp_path / "invoice.png"
    src.write_bytes(_png_bytes())
    out = image_to_pdf(src, output_dir=tmp_path)
    assert out.exists()
    doc = fitz.open(str(out))
    assert len(doc) == 1
    doc.close()


def test_webp_image_to_pdf_and_pack(tmp_path: Path):
    webp = _webp_bytes()
    src = tmp_path / "invoice.webp"
    src.write_bytes(webp)
    out = image_to_pdf(src, output_dir=tmp_path)
    converted = fitz.open(str(out))
    assert len(converted) == 1
    converted.close()

    files = [("photo.webp", webp), ("paper.pdf", _pdf_bytes("发票 B"))]
    parsed = [
        {
            "ok": False,
            "fields": {"invoice_number": "WEBP001", "amount_with_tax": 8.0, "date": "2026-01-03"},
            "warnings": [],
            "risk_level": "CLEAN",
        },
        {
            "ok": True,
            "fields": {"invoice_number": "PDF002", "amount_with_tax": 9.0, "date": "2026-01-04"},
            "warnings": [],
            "risk_level": "CLEAN",
        },
    ]
    zip_bytes = build_reimbursement_pack_zip(files, parsed, layout="merged")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        merged = fitz.open(stream=zf.read("报销发票合并.pdf"), filetype="pdf")
        assert len(merged) == 2
        merged.close()


def test_build_pack_zip_includes_image_invoice_pages():
    png = _png_bytes()
    pdf = _pdf_bytes("发票 A")
    files = [
        ("shot.png", png),
        ("paper.pdf", pdf),
    ]
    parsed = [
        {
            "ok": False,
            "fields": {"invoice_number": "IMG001", "amount_with_tax": 12.0, "date": "2026-01-01"},
            "warnings": [],
            "risk_level": "CLEAN",
        },
        {
            "ok": True,
            "fields": {"invoice_number": "PDF001", "amount_with_tax": 34.0, "date": "2026-01-02"},
            "warnings": [],
            "risk_level": "CLEAN",
        },
    ]
    zip_bytes = build_reimbursement_pack_zip(files, parsed, layout="merged")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        assert "报销发票合并.pdf" in zf.namelist()
        merged = fitz.open(stream=zf.read("报销发票合并.pdf"), filetype="pdf")
        assert len(merged) == 2
        merged.close()


def test_pack_api_upload_image_invoice_page_count(client: TestClient):
    png = _png_bytes()
    pdf = _pdf_bytes(
        "电子发票（普通发票） 发票号码：26112000000009997777 "
        "开票日期：2026年12月11日 购买方名称：星河科技有限公司 "
        "销售方名称：云岭服务有限公司 价税合计（小写）：￥50.00"
    )
    resp = client.post(
        "/api/v1/fapiao/pack",
        files=[
            ("files", ("photo_invoice.png", png, "image/png")),
            ("files", ("digital.pdf", pdf, "application/pdf")),
        ],
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
        assert "报销发票合并.pdf" in zf.namelist()
        audit = zf.read("audit_summary.json").decode("utf-8")
        import json

        summary = json.loads(audit)
        reimbursable = int(summary["reimbursable_count"])
        assert reimbursable >= 1
        merged = fitz.open(stream=zf.read("报销发票合并.pdf"), filetype="pdf")
        assert len(merged) == reimbursable
        merged.close()


def test_pack_fail_closed_when_image_conversion_fails(monkeypatch):
    png = _png_bytes()
    files = [("bad.png", png)]
    parsed = [
        {
            "ok": True,
            "fields": {"invoice_number": "X1", "amount_with_tax": 1.0, "date": "2026-01-01"},
            "warnings": [],
            "risk_level": "CLEAN",
        }
    ]

    def _boom(*_a, **_k):
        raise RuntimeError("convert failed")

    monkeypatch.setattr("invoice_clipper.cloud_core.image_to_pdf", _boom)
    with pytest.raises(ValueError, match="Cannot include reimbursable invoice"):
        build_reimbursement_pack_zip(files, parsed, layout="merged")


def test_export_merged_pdf_reports_missing(tmp_path: Path):
    good = tmp_path / "ok.pdf"
    good.write_bytes(_pdf_bytes())
    invoices = [
        {"date": "2026-01-01", "stored_path": str(good), "original_filename": "ok.pdf"},
        {
            "date": "2026-01-02",
            "stored_path": str(tmp_path / "missing.pdf"),
            "original_filename": "missing.pdf",
        },
    ]
    out = tmp_path / "merged.pdf"
    result = export_merged_pdf(invoices, out)
    assert result.written == 1
    assert result.path == out
    assert len(result.missing) == 1
    assert "missing.pdf" in result.missing[0]


def test_cli_export_missing_files_exits_nonzero(tmp_path: Path, monkeypatch):
    db = tmp_path / "invoices.db"
    init_db(str(db))
    cols = (
        "invoice_number",
        "invoice_code",
        "date",
        "amount",
        "amount_with_tax",
        "tax",
        "seller",
        "buyer",
        "category",
        "invoice_type",
        "source",
        "original_filename",
        "stored_path",
        "created_at",
        "raw_text",
        "raw_json",
    )
    insert_invoice(
        str(db),
        {
            **dict.fromkeys(cols),
            "invoice_number": "CLI001",
            "date": "2026-01-01",
            "amount_with_tax": 10.0,
            "seller": "A",
            "buyer": "B",
            "original_filename": "gone.pdf",
            "stored_path": str(tmp_path / "does-not-exist.pdf"),
            "created_at": "2026-01-01T00:00:00",
        },
    )

    cfg_path = tmp_path / "config.yaml"
    export_home = tmp_path / "home"
    export_home.mkdir()
    monkeypatch.setenv("HOME", str(export_home))
    cfg = {
        "storage": {
            "base_dir": str(tmp_path / "base"),
            "db_path": str(db),
            "move_originals": False,
        },
        "watch_dirs": [],
        "ocr": {"provider": "openai_compatible"},
    }
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    from invoice_clipper import cli as cli_mod

    monkeypatch.setattr(
        "sys.argv",
        ["fapiao", "--config", str(cfg_path), "export", "--format", "merged_pdf"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_mod.main(cfg_path)
    assert excinfo.value.code == 1
