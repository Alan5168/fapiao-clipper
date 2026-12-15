"""L0 reader: the fapiao QR code.

Every Chinese e-invoice and most paper VAT invoices carry a QR code whose
payload is machine-encoded by the issuing system:

    01,<type>,<invoice_code>,<invoice_number>,<amount>,<YYYYMMDD>,<check_code>,<crc>

It is cheaper (sub-millisecond on the embedded image) and harder to get wrong
than the text layer or a vision model, so it is used to cross-check and to
fill the key fields. It never carries seller/buyer, so it cannot replace them.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"}

# Second payload field. Unknown codes are kept as-is.
INVOICE_TYPE_NAMES = {
    "01": "增值税专用发票",
    "04": "增值税普通发票",
    "08": "增值税电子专用发票",
    "10": "增值税电子普通发票",
    "11": "增值税普通发票（卷式）",
    "14": "增值税电子普通发票（通行费）",
    "31": "电子发票（增值税专用发票）",
    "32": "电子发票（普通发票）",
}

# Whether the QR amount is tax-inclusive differs by invoice type and is not
# verified for every type, so comparisons accept either amount field.
AMOUNT_TOLERANCE = 0.01

# Embedded images outside this size range are logos/seals, not the QR code.
_MIN_QR_PX = 40
_MAX_QR_PX = 1200
_RENDER_DPI = 150


@dataclass(frozen=True)
class QrReading:
    type_code: str
    invoice_code: str
    invoice_number: str
    amount: Optional[float]
    date: str
    check_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_payload(text: str) -> Optional[QrReading]:
    parts = [p.strip() for p in (text or "").split(",")]
    if len(parts) < 7 or parts[0] != "01" or not parts[3].isdigit():
        return None
    try:
        amount: Optional[float] = float(parts[4]) if parts[4] else None
    except ValueError:
        amount = None
    raw_date = parts[5]
    date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else ""
    return QrReading(
        type_code=parts[1],
        invoice_code=parts[2],
        invoice_number=parts[3],
        amount=amount,
        date=date,
        check_code=parts[6],
    )


def _decode(gray) -> list[str]:
    import zxingcpp

    return [r.text for r in zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode) if r.text]


def _gray_array(pix):
    import fitz
    import numpy as np

    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)
    if pix.n != 1:
        pix = fitz.Pixmap(fitz.csGRAY, pix)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w)


def _pdf_payloads(path: Path) -> list[str]:
    import fitz
    import numpy as np

    with fitz.open(path) as doc:
        if doc.page_count == 0:
            return []
        page = doc[0]
        for xref, *_ in page.get_images(full=True):
            try:
                pix = fitz.Pixmap(doc, xref)
            except Exception:
                continue
            if pix.colorspace is None or min(pix.w, pix.h) < _MIN_QR_PX or max(pix.w, pix.h) > _MAX_QR_PX:
                continue
            found = _decode(np.pad(_gray_array(pix), 20, constant_values=255))
            if found:
                return found
        # Vector-drawn QR codes: render the page.
        return _decode(_gray_array(page.get_pixmap(dpi=_RENDER_DPI, colorspace=fitz.csGRAY)))


def _image_payloads(path: Path) -> list[str]:
    import fitz

    return _decode(_gray_array(fitz.Pixmap(str(path))))


def read_qr(file_path: str | Path) -> Optional[QrReading]:
    """Return the first fapiao QR payload found on the first page, or None."""
    path = Path(file_path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            payloads = _pdf_payloads(path)
        elif suffix in IMAGE_SUFFIXES:
            payloads = _image_payloads(path)
        else:
            return None
    except ImportError:
        logger.warning("zxing-cpp 未安装，跳过二维码读取")
        return None
    except Exception as exc:
        logger.warning("二维码读取失败 %s: %s", path.name, exc)
        return None
    for text in payloads:
        reading = parse_payload(text)
        if reading:
            return reading
    return None


def _same_amount(a: Any, b: float) -> bool:
    try:
        return abs(float(a) - b) < AMOUNT_TOLERANCE
    except (TypeError, ValueError):
        return False


def reconcile(fields: dict[str, Any], qr: QrReading) -> dict[str, Any]:
    """Fill missing key fields from the QR and record disagreements.

    Disagreements are not resolved here: `qr_mismatch` lists the fields whose
    values differ, and the verifier turns it into a warning for a human.
    """
    out = dict(fields)
    for key, value in (("invoice_number", qr.invoice_number), ("invoice_code", qr.invoice_code), ("date", qr.date)):
        if value and not out.get(key):
            out[key] = value
    if not out.get("invoice_type") and qr.type_code in INVOICE_TYPE_NAMES:
        out["invoice_type"] = INVOICE_TYPE_NAMES[qr.type_code]

    mismatch: list[str] = []
    if str(out.get("invoice_number") or "").strip() != qr.invoice_number:
        mismatch.append("invoice_number")
    if qr.date and out.get("date") and out["date"] != qr.date:
        mismatch.append("date")
    if qr.amount is not None:
        candidates = [out.get("amount_with_tax"), out.get("amount")]
        if all(c is None for c in candidates):
            out["amount_with_tax"] = qr.amount
        elif not any(_same_amount(c, qr.amount) for c in candidates if c is not None):
            mismatch.append("amount")

    out["qr"] = qr.to_dict()
    if mismatch:
        out["qr_mismatch"] = mismatch
    return out


def fields_from_qr(qr: QrReading) -> dict[str, Any]:
    """Key fields only, for when no other engine could read the file."""
    return reconcile({}, qr)
