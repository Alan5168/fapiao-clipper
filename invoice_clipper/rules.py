"""Business rules that more than one pipeline depends on. One definition each."""
from __future__ import annotations

from typing import Any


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
