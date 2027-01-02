"""Regression: image invoices in reimbursement packs + fail-closed local export."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import fitz
import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image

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


def _pdf_bytes(text: str = "电子发票") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _webp_save(img: Image.Image, **kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="WEBP", **kwargs)
    return buf.getvalue()


def _parsed(number: str, amount: float, date: str) -> dict:
    return {
        "ok": True,
        "fields": {"invoice_number": number, "amount_with_tax": amount, "date": date},
        "warnings": [],
        "risk_level": "CLEAN",
    }


def _merged_pages(zip_bytes: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        assert "报销发票合并.pdf" in zf.namelist()
        doc = fitz.open(stream=zf.read("报销发票合并.pdf"), filetype="pdf")
        pages = len(doc)
        doc.close()
        return pages


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDITS_DB_PATH", str(tmp_path / "credits.sqlite3"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example-portal.test")
    monkeypatch.setenv("BILLING_MODE", "sandbox")
    monkeypatch.setenv("FREE_DIGITAL_DAILY_LIMIT", "10")
    monkeypatch.setenv("FREE_VISION_DAILY_LIMIT", "10")
    for k in ("FAPIAO_OCR_API_KEY", "ARK_API_KEY", "VOLCENGINE_API_KEY", "SILICONFLOW_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(app) as tc:
        yield tc


def test_pack_includes_png_and_webp_invoice_pages():
    png, webp = _png_bytes(), _webp_save(Image.new("RGB", (48, 64), (20, 80, 160)))
    files = [("shot.png", png), ("photo.webp", webp), ("paper.pdf", _pdf_bytes())]
    parsed = [_parsed("IMG1", 1, "2026-01-01"), _parsed("WEBP1", 2, "2026-01-02"), _parsed("PDF1", 3, "2026-01-03")]
    assert _merged_pages(build_reimbursement_pack_zip(files, parsed)) == 3


def test_pack_api_upload_image_invoice_page_count(client: TestClient):
    png = _png_bytes()
    pdf = _pdf_bytes("电子发票 发票号码：26112000000009997777 开票日期：2026年12月11日")
    resp = client.post(
        "/api/v1/fapiao/pack",
        files=[("files", ("photo_invoice.png", png, "image/png")), ("files", ("digital.pdf", pdf, "application/pdf"))],
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
        reimbursable = int(json.loads(zf.read("audit_summary.json"))["reimbursable_count"])
        merged = fitz.open(stream=zf.read("报销发票合并.pdf"), filetype="pdf")
        assert "报销发票合并.pdf" in zf.namelist() and len(merged) == reimbursable
        merged.close()


def test_webp_transparency_orientation_and_frames(tmp_path: Path):
    trans = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
    trans.putpixel((10, 10), (0, 0, 0, 255))
    src = tmp_path / "trans.webp"
    src.write_bytes(_webp_save(trans))
    page = fitz.open(str(image_to_pdf(src, output_dir=tmp_path)))[0]
    pix = page.get_pixmap()
    assert pix.pixel(0, 0)[:3] == (255, 255, 255)

    oriented = Image.new("RGB", (40, 20), (10, 20, 200))
    exif = oriented.getexif()
    exif[0x0112] = 6
    src = tmp_path / "orient.webp"
    src.write_bytes(_webp_save(oriented, exif=exif))
    rect = fitz.open(str(image_to_pdf(src, output_dir=tmp_path)))[0].rect
    assert rect.height > rect.width

    a, b = Image.new("RGB", (16, 16), (255, 0, 0)), Image.new("RGB", (16, 16), (0, 255, 0))
    src = tmp_path / "frames.webp"
    src.write_bytes(_webp_save(a, save_all=True, append_images=[b]))
    doc = fitz.open(str(image_to_pdf(src, output_dir=tmp_path)))
    assert len(doc) == 2
    doc.close()


def test_pack_fail_closed_when_image_conversion_fails(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("convert failed")

    monkeypatch.setattr("invoice_clipper.cloud_core.image_to_pdf", _boom)
    with pytest.raises(ValueError, match="Cannot include reimbursable invoice"):
        build_reimbursement_pack_zip([("bad.png", _png_bytes())], [_parsed("X1", 1.0, "2026-01-01")])


def test_export_merged_pdf_reports_missing(tmp_path: Path):
    good = tmp_path / "ok.pdf"
    good.write_bytes(_pdf_bytes())
    result = export_merged_pdf(
        [
            {"date": "2026-01-01", "stored_path": str(good)},
            {"date": "2026-01-02", "stored_path": str(tmp_path / "missing.pdf")},
        ],
        tmp_path / "merged.pdf",
    )
    assert result.written == 1 and len(result.missing) == 1


def test_cli_export_missing_files_exits_nonzero(tmp_path: Path, monkeypatch):
    db = tmp_path / "invoices.db"
    init_db(str(db))
    cols = (
        "invoice_number", "invoice_code", "date", "amount", "amount_with_tax", "tax",
        "seller", "buyer", "category", "invoice_type", "source", "original_filename",
        "stored_path", "created_at", "raw_text", "raw_json",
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
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg_path.write_text(
        yaml.safe_dump({"storage": {"base_dir": str(tmp_path / "base"), "db_path": str(db)}, "watch_dirs": []}),
        encoding="utf-8",
    )
    from invoice_clipper import cli as cli_mod

    monkeypatch.setattr("sys.argv", ["fapiao", "--config", str(cfg_path), "export", "--format", "merged_pdf"])
    with pytest.raises(SystemExit) as excinfo:
        cli_mod.main(cfg_path)
    assert excinfo.value.code == 1
