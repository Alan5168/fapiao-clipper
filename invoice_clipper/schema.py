"""Normalized invoice schema with integer minor-unit currency amounts."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


def to_minor_units(amount: float | int | str | None) -> int:
    """Convert a decimal currency amount to integer minor units (cents/fen)."""
    if amount is None or amount == "":
        return 0
    try:
        dec = Decimal(str(amount).replace(",", "").strip())
        return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return 0


@dataclass
class NormalizedInvoice:
    invoice_number: str = ""
    invoice_code: str = ""
    date: str = ""
    currency: str = "CNY"
    jurisdiction: str = "CN"
    amount_minor: int = 0
    tax_minor: int = 0
    gross_minor: int = 0
    seller: str = ""
    seller_tax_id: str = ""
    buyer: str = ""
    buyer_tax_id: str = ""
    category: str = ""
    invoice_type: str = ""
    evidence_status: str = "UNVERIFIED"
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_invoice_fields(
    fields: dict[str, Any],
    jurisdiction: str = "CN",
    currency: str = "CNY",
    sha256: str = "",
    evidence_status: str = "UNVERIFIED",
) -> dict[str, Any]:
    """Normalize extracted fields (CN fapiao or global receipt) into NormalizedInvoice dict."""
    amt = fields.get("amount") if fields.get("amount") is not None else fields.get("subtotal")
    tax = fields.get("tax") if fields.get("tax") is not None else fields.get("tax_or_vat")
    gross = fields.get("amount_with_tax") if fields.get("amount_with_tax") is not None else fields.get("total")

    norm = NormalizedInvoice(
        invoice_number=str(fields.get("invoice_number") or ""),
        invoice_code=str(fields.get("invoice_code") or ""),
        date=str(fields.get("date") or ""),
        currency=str(fields.get("currency") or currency).upper(),
        jurisdiction=jurisdiction,
        amount_minor=to_minor_units(amt),
        tax_minor=to_minor_units(tax),
        gross_minor=to_minor_units(gross),
        seller=str(fields.get("seller") or fields.get("merchant") or ""),
        seller_tax_id=str(fields.get("seller_tax_id") or fields.get("vat_id") or ""),
        buyer=str(fields.get("buyer") or ""),
        buyer_tax_id=str(fields.get("buyer_tax_id") or ""),
        category=str(fields.get("category") or fields.get("category_schedule_c") or ""),
        invoice_type=str(fields.get("invoice_type") or ""),
        evidence_status=evidence_status,
        sha256=sha256,
    )
    return norm.to_dict()
