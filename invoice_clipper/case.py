"""Reimbursement pack compiler: a batch of files plus one line of purpose in,
expense cases plus an exception list out.

`compile_case` is pure: it takes parsed invoices and supporting documents and
never touches disk or network. `compile_files` is the IO shell that parses a
folder of files and hands the results to `compile_case`. Every rule it applies
is in rules.py and RULES.md.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Optional

from .rules import (
    PROOF_REQUIRED,
    expense_class,
    looks_like_invoice_text,
    purpose_classes,
    same_invoice,
    same_title,
)

BLOCK, WARN = "BLOCK", "WARN"


def _fields(item: dict[str, Any]) -> dict[str, Any]:
    return item["fields"] if isinstance(item.get("fields"), dict) else item


def _amount(fields: dict[str, Any]) -> float:
    try:
        return float(fields.get("amount_with_tax") or fields.get("amount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def compile_case(
    invoices: Iterable[dict[str, Any]],
    attachments: Iterable[dict[str, Any]] = (),
    purpose: str = "",
    buyer_title: str = "",
    allowed_classes: Optional[Iterable[str]] = None,
    proof_required: Optional[dict[str, tuple[str, ...]]] = None,
) -> dict[str, Any]:
    """Group a reimbursement batch into expense cases and list what needs a human.

    invoices:     parse_invoice_bytes results, or bare field dicts.
    attachments:  non-invoice evidence, each {"filename": str, "text": str}.
    purpose:      the one-line reason for the expense ("差旅", "布置展厅").
    buyer_title:  the company title invoices must carry; skipped when empty.
    allowed_classes / proof_required: override rules.PURPOSE_CLASSES / PROOF_REQUIRED.

    Each invoice becomes one case. A case passes when it has no exception.
    """
    allowed = frozenset(allowed_classes) if allowed_classes is not None else purpose_classes(purpose)
    proofs = PROOF_REQUIRED if proof_required is None else proof_required
    attachments = [dict(a) for a in attachments]
    used_attachments: set[int] = set()

    cases: list[dict[str, Any]] = []
    exceptions: list[dict[str, Any]] = []
    seen: list[tuple[int, dict[str, Any]]] = []

    def flag(case: dict[str, Any], level: str, code: str, message: str) -> None:
        exc = {"case": case["index"], "filename": case["filename"], "level": level, "code": code, "message": message}
        case["exceptions"].append(exc)
        exceptions.append(exc)

    for index, item in enumerate(invoices):
        fields = _fields(item)
        cls = expense_class(f"{fields.get('category') or ''} {fields.get('invoice_type') or ''}")
        case = {
            "index": index,
            "filename": item.get("filename") or fields.get("filename") or f"#{index + 1}",
            "invoice_number": fields.get("invoice_number") or "",
            "date": fields.get("date") or "",
            "seller": fields.get("seller") or "",
            "buyer": fields.get("buyer") or "",
            "items": fields.get("category") or "",
            "expense_class": cls,
            "amount": _amount(fields),
            "attachments": [],
            "exceptions": [],
        }

        # Checks the single-invoice verifier already ran keep their own codes.
        for w in item.get("warnings") or []:
            if w.get("code") in ("DUPLICATE", "DUPLICATE_NUMBER"):
                continue  # batch duplicates are judged below, as DUP_KEY
            flag(case, w.get("level") or WARN, w.get("code") or "WARN", w.get("message") or "")

        prior = next((j for j, f in seen if same_invoice(f, fields)), None)
        if prior is not None:
            flag(case, BLOCK, "DUP_KEY", f"与第 {prior + 1} 张是同一张发票（{case['invoice_number']}）")
        elif case["invoice_number"]:
            seen.append((index, fields))

        if fields.get("qr_mismatch") and not any(e["code"] == "QR_TEXT_MISMATCH" for e in case["exceptions"]):
            flag(case, WARN, "QR_TEXT_MISMATCH", f"二维码与票面识别不一致（{', '.join(fields['qr_mismatch'])}）")

        if buyer_title and not same_title(case["buyer"], buyer_title):
            flag(case, WARN, "TITLE_UNKNOWN", f"购买方「{case['buyer'] or '空'}」不是「{buyer_title}」")

        if allowed and cls and cls not in allowed:
            flag(case, WARN, "ITEM_PURPOSE_MISMATCH", f"品名属于「{cls}」，与事由「{purpose}」允许的 {sorted(allowed)} 不符")

        words = proofs.get(cls) if cls else None
        if words:
            found = [
                i for i, a in enumerate(attachments)
                if any(w in f"{a.get('filename') or ''} {a.get('text') or ''}" for w in words)
            ]
            if found:
                case["attachments"] = [attachments[i]["filename"] for i in found]
                used_attachments.update(found)
            else:
                flag(case, WARN, "MISSING_PROOF", f"「{cls}」发票需要附{words[0]}，本批未找到")

        cases.append(case)

    n = len(cases)
    flagged = sum(1 for c in cases if c["exceptions"])
    return {
        "purpose": purpose,
        "allowed_classes": sorted(allowed),
        "cases": cases,
        "exceptions": exceptions,
        "unassigned_attachments": [a["filename"] for i, a in enumerate(attachments) if i not in used_attachments],
        "summary": {
            "invoices": n,
            "attachments": len(attachments),
            "total_amount": round(sum(c["amount"] for c in cases), 2),
            "passed": n - flagged,
            "flagged": flagged,
            "exception_rate": round(flagged / n, 4) if n else 0.0,
        },
    }


CASE_SUFFIXES = (".pdf", ".ofd", ".png", ".jpg", ".jpeg")


def compile_files(
    paths: Iterable[Path],
    purpose: str = "",
    buyer_title: str = "",
    config: Optional[dict] = None,
) -> dict[str, Any]:
    """Parse files and compile them. Nothing is moved, stored or deleted.

    A file is an attachment, not an invoice, when it has a text layer without
    invoice wording, or when no engine can read invoice fields from it.
    """
    from .cloud_core import parse_invoice_bytes
    from .engines.pdf_text import read_pdf_text

    cfg = dict(config or {"ocr": {"provider": "none"}})
    cfg["ocr"] = {**(cfg.get("ocr") or {}), "qr_first": True}

    invoices: list[dict[str, Any]] = []
    attachments: list[dict[str, Any]] = []
    for path in sorted(Path(p) for p in paths):
        if path.suffix.lower() not in CASE_SUFFIXES:
            continue
        text = ""
        if path.suffix.lower() == ".pdf":
            try:
                text = read_pdf_text(path)
            except Exception:
                text = ""
        if text.strip() and not looks_like_invoice_text(text):
            attachments.append({"filename": path.name, "text": text[:2000]})
            continue
        try:
            parsed = parse_invoice_bytes(path.name, path.read_bytes(), config=cfg)
        except ValueError as exc:  # unsupported content or over the size limit
            parsed = {"ok": False, "error": str(exc)}
        if parsed.get("ok"):
            invoices.append(parsed)
        else:
            attachments.append({"filename": path.name, "text": text[:2000]})
    return compile_case(invoices, attachments, purpose=purpose, buyer_title=buyer_title)
