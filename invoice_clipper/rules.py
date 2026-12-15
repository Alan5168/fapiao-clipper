"""Business rules that more than one pipeline depends on. One definition each."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

# All business dates (cross-year, future date, quotas) are Beijing dates,
# whatever timezone the server runs in.
BJT = timezone(timedelta(hours=8))


def today_bjt() -> date:
    return datetime.now(BJT).date()


# An engine result below this confidence is treated as failed and the next
# engine in the chain is tried.
CONFIDENCE_THRESHOLD = 0.6

# Only the first N characters of the text layer are stored with a local record.
RAW_TEXT_LIMIT = 2000


def normalize_date(text: str) -> str:
    """'2026年5月3日' / '2026-5-3' -> '2026-05-03'; anything else unchanged."""
    m = re.search(r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def looks_like_invoice_text(raw_text: str) -> bool:
    """A file with a text layer is an invoice only if it says 发票 and 发票号码.

    Files without a text layer (scans, photos) are not judged here.
    """
    return "发票号码" in raw_text and "发票" in raw_text


# Billing. The charge is decided before parsing, from the file type only:
# PDF/OFD are billed as digital even when they turn out to be scans.
DIGITAL_SUFFIXES = (".pdf", ".ofd")
# Engines that never call a paid API. `tier_used` in results comes from this.
LOCAL_ENGINES = frozenset({"pdf_text", "ofd_xml", "qr"})


def billing_tier(suffix: str) -> str:
    return "digital_local" if suffix.lower() in DIGITAL_SUFFIXES else "vision_ocr"


def tier_used(engine: str) -> str:
    return "digital_local" if engine in LOCAL_ENGINES else "vision_ocr"


def _norm(value: Any) -> str:
    return str(value or "").strip()


def same_invoice(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Two records describe the same invoice.

    An invoice is identified by (invoice_code, invoice_number). Digital
    invoices have no code, and text extraction sometimes misses the code on
    old paper invoices, so a missing code on either side matches any code.
    """
    number = _norm(a.get("invoice_number"))
    if not number or number != _norm(b.get("invoice_number")):
        return False
    code_a, code_b = _norm(a.get("invoice_code")), _norm(b.get("invoice_code"))
    return not code_a or not code_b or code_a == code_b


# SQL form of same_invoice() for the local database. Parameters: number, code, code.
SAME_INVOICE_SQL = (
    "invoice_number = ? AND (COALESCE(invoice_code, '') = '' OR ? = '' OR invoice_code = ?)"
)


def same_invoice_params(fields: dict[str, Any]) -> tuple[str, str, str]:
    code = _norm(fields.get("invoice_code"))
    return _norm(fields.get("invoice_number")), code, code
