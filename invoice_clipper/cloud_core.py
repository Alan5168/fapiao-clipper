"""
Stateless, multi-tenant-safe core facade for cloud web, REST API, and MCP.

Zero disk retention: all uploads are processed inside an ephemeral
TemporaryDirectory and deleted immediately when the call returns.
"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import logging
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Optional

import httpx

from .engines.openai_vision import (
    file_to_image_bytes,
    parse_json_safe,
    resolve_api_key,
)
from .exporter import export_a4_nup_pdf, export_excel, export_merged_pdf
from .file_processor import extract_text_from_pdf, ofd_to_pdf
from .recognizer import InvoiceRecognizer
from .rules import same_invoice
from .schema import normalize_invoice_fields
from .security import ALLOWED_EXTENSIONS, MAX_ZIP_UNCOMPRESSED_BYTES, sanitize_filename, validate_upload_magic
from .verifier import verify_invoice

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 10 * 1024 * 1024

GLOBAL_RECEIPT_PROMPT = """Extract receipt/invoice fields and return strict JSON only:
{
  "merchant": "Merchant / vendor name",
  "country": "Country or 2-letter code if visible",
  "date": "YYYY-MM-DD",
  "currency": "USD|EUR|GBP|JPY|CNY|...",
  "subtotal": 0.0,
  "tax_or_vat": 0.0,
  "tip": 0.0,
  "total": 0.0,
  "payment_method": "Card/Cash/Wire if visible",
  "category_schedule_c": "Meals|Travel|Supplies|Software|Advertising|Legal & Professional|Other",
  "vat_id": "Supplier VAT/Tax ID if visible",
  "description_en": "Short English summary of items",
  "description_zh": "简短中文消费内容翻译"
}
Return JSON only."""


# Sanitization moved to invoice_clipper.security.sanitize_filename / validate_upload_magic


def _risk_level_from_warnings(warnings: list[dict]) -> str:
    if any(w.get("level") == "BLOCK" for w in warnings):
        return "BLOCK"
    if warnings:
        return "WARN"
    return "CLEAN"


def _infer_schedule_c_category(text: str) -> str:
    lower = text.lower()
    if any(k in lower for k in ("restaurant", "cafe", "coffee", "bistro", "dining", "meal", "food", "uber eats", "doordash")):
        return "Meals"
    if any(k in lower for k in ("airline", "flight", "hotel", "marriott", "hilton", "airbnb", "uber", "lyft", "taxi", "rail", "parking")):
        return "Travel"
    if any(k in lower for k in ("aws", "amazon web services", "google cloud", "openai", "anthropic", "github", "figma", "notion", "adobe", "vercel", "railway", "cloudflare", "saas", "subscription")):
        return "Software"
    if any(k in lower for k in ("google ads", "meta ads", "facebook ads", "advertising", "marketing")):
        return "Advertising"
    if any(k in lower for k in ("legal", "attorney", "cpa", "accounting", "consulting")):
        return "Legal & Professional"
    if any(k in lower for k in ("office", "staples", "supplies", "hardware")):
        return "Supplies"
    return "Other"


def _extract_global_receipt_from_text(text: str) -> dict[str, Any]:
    """Deterministic parser for digital global PDF receipts."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    merchant = lines[0][:120] if lines else ""
    for ln in lines[:5]:
        if not re.search(r"^(receipt|invoice|tax invoice|date|bill|order)\b", ln, re.I):
            merchant = ln[:120]
            break

    currency = "USD"
    lower = text.lower()
    if "€" in text or re.search(r"\bEUR\b", text):
        currency = "EUR"
    elif "£" in text or re.search(r"\bGBP\b", text):
        currency = "GBP"
    elif "¥" in text or "￥" in text or re.search(r"\b(JPY|CNY|RMB)\b", text):
        currency = "JPY" if re.search(r"\bJPY\b|円", text) else "CNY"
    elif "$" in text or re.search(r"\bUSD\b", text):
        currency = "USD"

    date_val = ""
    m_iso = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", text)
    if m_iso:
        date_val = f"{m_iso.group(1)}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    else:
        m_us = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b", text)
        if m_us:
            date_val = f"{m_us.group(3)}-{int(m_us.group(1)):02d}-{int(m_us.group(2)):02d}"

    def _find_money(patterns: tuple[str, ...]) -> Optional[float]:
        for pat in patterns:
            m = re.search(pat, text, re.I)
            if m:
                try:
                    return float(m.group(1).replace(",", ""))
                except ValueError:
                    pass
        return None

    total = _find_money((
        r"\b(?:grand\s+total|total\s+paid|amount\s+paid|total)\s*[:：]?\s*(?:USD|EUR|GBP|JPY|CNY|[$€£¥￥])?\s*([0-9,]+\.\d{2})",
        r"(?:USD|EUR|GBP|[$€£])\s*([0-9,]+\.\d{2})\s*\btotal\b",
    ))
    tax_or_vat = _find_money((
        r"\b(?:vat|iva|mwst|gst|sales\s+tax|tax)\s*(?:\([^)]*\))?\s*[:：]?\s*(?:USD|EUR|GBP|JPY|CNY|[$€£¥￥])?\s*([0-9,]+\.\d{2})",
    ))
    subtotal = _find_money((
        r"\b(?:subtotal|sub-total|net\s+amount)\s*[:：]?\s*(?:USD|EUR|GBP|JPY|CNY|[$€£¥￥])?\s*([0-9,]+\.\d{2})",
    ))
    tip = _find_money((
        r"\b(?:tip|gratuity)\s*[:：]?\s*(?:USD|EUR|GBP|JPY|CNY|[$€£¥￥])?\s*([0-9,]+\.\d{2})",
    ))
    if total is None:
        all_nums = [float(x.replace(",", "")) for x in re.findall(r"[$€£]\s*([0-9,]+\.\d{2})", text)]
        if all_nums:
            total = max(all_nums)

    vat_match = re.search(r"\b(?:VAT|Tax\s*ID|EIN|TIN)\s*[:：#]?\s*([A-Z0-9-]{6,20})\b", text, re.I)
    vat_id = vat_match.group(1) if vat_match else ""
    category = _infer_schedule_c_category(text)

    return {
        "merchant": merchant,
        "country": "",
        "date": date_val,
        "currency": currency,
        "subtotal": subtotal,
        "tax_or_vat": tax_or_vat or 0.0,
        "tip": tip or 0.0,
        "total": total,
        "payment_method": "Card" if re.search(r"visa|mastercard|amex|card", lower) else "",
        "category_schedule_c": category,
        "vat_id": vat_id,
        "description_en": " | ".join(lines[:3])[:200],
        "description_zh": f"境外{category}消费凭证（{merchant or '未知商户'}）",
    }


def _call_global_vision_ocr(file_path: Path, cfg: dict) -> Optional[dict]:
    ocr_cfg = (cfg or {}).get("ocr") or {}
    block = dict(ocr_cfg.get("openai_compatible") or {})
    api_key = resolve_api_key(block.get("api_key"))
    base_url = (block.get("base_url") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
    model = block.get("vision_model") or block.get("model") or "doubao-seed-1.6-vision"
    if not api_key:
        return None
    img_bytes = file_to_image_bytes(str(file_path))
    if not img_bytes:
        return None
    b64 = base64.b64encode(img_bytes).decode()
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": GLOBAL_RECEIPT_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
        "temperature": 0,
        "max_tokens": 1024,
    }
    try:
        with httpx.Client(trust_env=False, timeout=float(block.get("timeout", 60))) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json=payload,
            )
        if resp.status_code != 200:
            return None
        content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        return parse_json_safe(content)
    except Exception as exc:
        logger.warning("Global receipt vision OCR failed: %s", exc)
        return None


def parse_invoice_bytes(
    filename: str,
    content: bytes,
    config: dict | None = None,
    mode: str = "cn_fapiao",
    max_bytes: int = MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Parse an invoice or global receipt strictly in memory / ephemeral temp dir."""
    safe_name = validate_upload_magic(filename, content, max_bytes=max_bytes)
    file_sha256 = hashlib.sha256(content).hexdigest()
    cfg = config or {"ocr": {"provider": "openai_compatible"}}

    with tempfile.TemporaryDirectory(prefix="fapiao_req_") as tmp_dir:
        tmp_path = Path(tmp_dir) / safe_name
        tmp_path.write_bytes(content)

        if mode == "global_receipt":
            raw_text = ""
            if tmp_path.suffix.lower() == ".pdf":
                try:
                    raw_text = extract_text_from_pdf(tmp_path)
                except Exception:
                    raw_text = ""
            if raw_text and len(raw_text.strip()) >= 15:
                fields = _extract_global_receipt_from_text(raw_text)
                ok = bool(fields.get("total") is not None or fields.get("merchant"))
                return {
                    "filename": safe_name,
                    "sha256": file_sha256,
                    "mode": mode,
                    "ok": ok,
                    "engine": "global_pdf_text",
                    "tier_used": "digital_local",
                    "confidence": 0.85 if fields.get("total") is not None else 0.5,
                    "fields": fields,
                    "normalized": normalize_invoice_fields(
                        fields,
                        jurisdiction="GLOBAL",
                        currency=str(fields.get("currency") or "USD"),
                        sha256=file_sha256,
                        evidence_status="PDF_MATCHED" if ok else "UNVERIFIED",
                    ),
                    "warnings": [],
                    "risk_level": "CLEAN",
                    "error": None if ok else "Unable to extract receipt fields from PDF text",
                }
            vision_fields = _call_global_vision_ocr(tmp_path, cfg)
            if vision_fields:
                return {
                    "filename": safe_name,
                    "sha256": file_sha256,
                    "mode": mode,
                    "ok": True,
                    "engine": "global_vision_ocr",
                    "tier_used": "vision_ocr",
                    "confidence": 0.9,
                    "fields": vision_fields,
                    "normalized": normalize_invoice_fields(
                        vision_fields,
                        jurisdiction="GLOBAL",
                        currency=str(vision_fields.get("currency") or "USD"),
                        sha256=file_sha256,
                        evidence_status="PDF_MATCHED",
                    ),
                    "warnings": [],
                    "risk_level": "CLEAN",
                    "error": None,
                }
            return {
                "filename": safe_name,
                "sha256": file_sha256,
                "mode": mode,
                "ok": False,
                "engine": "none",
                "tier_used": "vision_ocr",
                "confidence": 0.0,
                "fields": {},
                "normalized": {},
                "warnings": [],
                "risk_level": "WARN",
                "error": "Scanned global receipt requires configured cloud vision API key",
            }

        # Default: cn_fapiao
        recognizer = InvoiceRecognizer(cfg)
        result = recognizer.recognize(str(tmp_path))
        if not result or not result.is_valid or not result.data:
            return {
                "filename": safe_name,
                "sha256": file_sha256,
                "mode": mode,
                "ok": False,
                "engine": result.engine if result else "none",
                "tier_used": "vision_ocr" if tmp_path.suffix.lower() not in (".pdf", ".ofd") else "digital_local",
                "confidence": 0.0,
                "fields": {},
                "normalized": {},
                "warnings": [],
                "risk_level": "WARN",
                "error": (result.error if result else None) or "Recognition failed",
            }

        fields = dict(result.data)
        tier_used = "digital_local" if result.engine in ("pdf_text", "ofd_xml") else "vision_ocr"
        verification = verify_invoice(fields, db_path=None)
        warnings = verification.get("warnings", [])
        return {
            "filename": safe_name,
            "sha256": file_sha256,
            "mode": mode,
            "ok": True,
            "engine": result.engine,
            "tier_used": tier_used,
            "confidence": round(float(result.confidence), 3),
            "fields": fields,
            "normalized": normalize_invoice_fields(
                fields,
                jurisdiction="CN",
                currency="CNY",
                sha256=file_sha256,
                evidence_status="PDF_MATCHED",
            ),
            "warnings": warnings,
            "risk_level": _risk_level_from_warnings(warnings),
            "error": None,
        }


def audit_invoice_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Stateless batch audit: duplicate check + totals + risk counts."""
    seen: list[tuple[int, dict[str, Any], float]] = []  # (index, fields, amount) of first occurrences
    audited: list[dict[str, Any]] = []
    batch_warnings: list[dict[str, Any]] = []

    total_amount = 0.0
    reimbursable_amount = 0.0
    blocked_count = 0
    warn_count = 0
    reimbursable_count = 0

    for idx, raw_item in enumerate(items):
        item = dict(raw_item)
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
        warnings = list(item.get("warnings") or [])
        if not warnings and item.get("fields") is None:
            warnings = verify_invoice(fields, db_path=None).get("warnings", [])

        inv_no = str(fields.get("invoice_number") or "").strip()
        try:
            amt = float(fields.get("amount_with_tax") or fields.get("total") or 0.0)
        except (TypeError, ValueError):
            amt = 0.0
        total_amount += amt

        if inv_no:
            match = next(((j, a) for j, f, a in seen if same_invoice(f, fields)), None)
            if match is not None:
                prior, prior_amt = match
                same_amount = round(prior_amt, 2) == round(amt, 2)
                w = {
                    "level": "BLOCK",
                    "code": "DUPLICATE" if same_amount else "DUPLICATE_NUMBER",
                    "message": (
                        f"与第 {prior + 1} 张发票号码及金额完全重复 ({inv_no})"
                        if same_amount
                        else f"与第 {prior + 1} 张发票号码重复 ({inv_no})"
                    ),
                }
                warnings.append(w)
                batch_warnings.append({"index": idx, **w})
            else:
                seen.append((idx, fields, amt))

        risk_level = _risk_level_from_warnings(warnings)
        if risk_level == "BLOCK":
            blocked_count += 1
        else:
            reimbursable_count += 1
            reimbursable_amount += amt
            if risk_level == "WARN":
                warn_count += 1

        audited.append({
            "index": idx,
            "invoice_number": inv_no,
            "amount_with_tax": round(amt, 2),
            "risk_level": risk_level,
            "reimbursable": risk_level != "BLOCK",
            "warnings": warnings,
            "fields": fields,
        })

    return {
        "count": len(items),
        "reimbursable_count": reimbursable_count,
        "blocked_count": blocked_count,
        "warn_count": warn_count,
        "total_amount": round(total_amount, 2),
        "reimbursable_amount": round(reimbursable_amount, 2),
        "batch_warnings": batch_warnings,
        "items": audited,
    }


def build_crossborder_cn_compliance(
    receipt: dict[str, Any],
    fx_rate_to_cny: float | None = None,
    fx_source: str = "PBOC 中间价",
    purpose: str = "差旅餐饮",
) -> dict[str, Any]:
    """
    Generate China SAT Announcement No. 28 of 2018 Article 11 compliance pack
    for overseas receipts / invoices brought back for Chinese reimbursement.
    """
    merchant = str(receipt.get("merchant") or receipt.get("seller") or "未知境外商户")
    tx_date = str(receipt.get("date") or "")
    currency = str(receipt.get("currency") or "USD").upper()
    try:
        foreign_amount = float(receipt.get("total") or receipt.get("amount_with_tax") or receipt.get("amount") or 0.0)
    except (TypeError, ValueError):
        foreign_amount = 0.0

    cny_amount = round(foreign_amount * fx_rate_to_cny, 2) if fx_rate_to_cny else None
    is_entertainment = any(k in purpose for k in ("招待", "宴请", "客户", "entertainment", "client"))
    tax_category = "业务招待费" if is_entertainment else "差旅费"
    tax_guidance = (
        "按「业务招待费」归集：企业所得税税前按发生额的 60% 扣除，且最高不得超过当年销售（营业）收入的 5‰；"
        "须附招待事由与参与人说明。"
        if is_entertainment
        else "按「差旅费」归集：依据国家税务总局公告2018年第28号第十一条，境外收款凭证/小票可作企业所得税税前扣除凭证，"
        "但须与出差审批单、机票/行程单、住宿订单及付款流水合订备查。"
    )

    translation_fields = {
        "法律依据": "《企业所得税税前扣除凭证管理办法》（国家税务总局公告2018年第28号）第十一条、第七条；《中华人民共和国会计法》",
        "商户名称": merchant,
        "消费日期": tx_date or "待补充",
        "消费币种与原币金额": f"{currency} {foreign_amount:,.2f}",
        "汇率依据": f"{fx_source} ({fx_rate_to_cny})" if fx_rate_to_cny else f"{fx_source}（待填入消费当日汇率）",
        "折合人民币金额": f"CNY ¥{cny_amount:,.2f}" if cny_amount is not None else "待按当日汇率折算",
        "费用归类与事由": f"{tax_category} — {purpose}",
        "增值税进项抵扣": "不可抵扣（境外非中国增值税专用凭证，仅用于企业所得税税前扣除）",
        "译者/报销人签字栏": "________________（日期：____年__月__日）",
    }

    checklist = [
        {"item": "境外发票/小票原件（Receipt / Invoice）", "required": True, "note": "保留清晰原件或原始电子 PDF"},
        {"item": "中文翻译件（附品名、金额、日期、商户及签字）", "required": True, "note": "依据《会计法》原始凭证须附中文翻译"},
        {"item": "汇率折算依据（央行中间价或银行结售汇水单）", "required": True, "note": "按发生当日或当期期初中间价折算 RMB"},
        {"item": "出差审批单与行程/登机牌/酒店订单", "required": True, "note": "28号公告第七条：证明业务真实性、关联性"},
        {"item": "银行卡/信用卡支付流水或结汇凭证", "required": True, "note": "大额或存疑凭证税务机关可要求境外公证或 CPA 确认"},
    ]

    rows_html = "".join(
        f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td></tr>"
        for k, v in translation_fields.items()
    )
    printable_html = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>境外报销凭证中文翻译与合规说明单</title>"
        "<style>body{font-family:sans-serif;max-width:720px;margin:24px auto;color:#111}"
        "table{width:100%;border-collapse:collapse}th,td{border:1px solid #cbd5e1;padding:8px 10px;text-align:left}"
        "th{width:220px;background:#f8fafc}</style></head><body>"
        "<h2>境外费用报销中文翻译及税前扣除备查单</h2>"
        f"<table>{rows_html}</table>"
        f"<p><strong>税务口径提示：</strong>{html.escape(tax_guidance)}</p>"
        "</body></html>"
    )

    return {
        "legal_basis": "国家税务总局公告2018年第28号第十一条 & 第七条",
        "merchant": merchant,
        "date": tx_date,
        "currency": currency,
        "foreign_amount": round(foreign_amount, 2),
        "fx_rate_to_cny": fx_rate_to_cny,
        "cny_amount": cny_amount,
        "vat_input_deductible": False,
        "tax_category": tax_category,
        "tax_guidance": tax_guidance,
        "translation_fields": translation_fields,
        "checklist": checklist,
        "printable_html": printable_html,
    }


def build_reimbursement_pack_zip(
    files: list[tuple[str, bytes]],
    parsed_items: list[dict[str, Any]],
    layout: str = "merged",
) -> bytes:
    """Create an in-memory ZIP containing Excel details, merged/A4-nup PDF, and audit JSON."""
    audit = audit_invoice_batch(parsed_items)
    with tempfile.TemporaryDirectory(prefix="fapiao_pack_") as tmp_dir:
        tmp = Path(tmp_dir)
        export_records: list[dict[str, Any]] = []

        for idx, ((orig_name, content), audited_item) in enumerate(zip(files, audit["items"])):
            safe_name = validate_upload_magic(orig_name, content)
            in_path = tmp / f"{idx:03d}_{safe_name}"
            in_path.write_bytes(content)

            pdf_for_merge: Optional[Path] = None
            if in_path.suffix.lower() == ".pdf":
                pdf_for_merge = in_path
            elif in_path.suffix.lower() == ".ofd":
                try:
                    pdf_for_merge = ofd_to_pdf(in_path, output_dir=tmp)
                except Exception as exc:
                    logger.warning("OFD rasterization skipped for %s: %s", safe_name, exc)

            fields = dict(audited_item.get("fields") or {})
            fields["stored_path"] = str(pdf_for_merge) if pdf_for_merge else ""
            if audited_item.get("reimbursable", True):
                export_records.append(fields)

        excel_path = tmp / "报销明细.xlsx"
        export_excel(export_records, excel_path)

        if layout in ("a4_2up", "a4_4up"):
            per_page = 2 if layout == "a4_2up" else 4
            pdf_out_path = tmp / "报销发票_A4拼版.pdf"
            pdf_created = export_a4_nup_pdf(export_records, pdf_out_path, per_page=per_page)
            pdf_arcname = "报销发票_A4拼版.pdf"
        else:
            pdf_out_path = tmp / "报销发票合并.pdf"
            pdf_created = export_merged_pdf(export_records, pdf_out_path)
            pdf_arcname = "报销发票合并.pdf"

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(excel_path, arcname="报销明细.xlsx")
            if pdf_created and pdf_out_path.exists():
                zf.write(pdf_out_path, arcname=pdf_arcname)
            zf.writestr(
                "audit_summary.json",
                json.dumps(audit, ensure_ascii=False, indent=2),
            )
        return buf.getvalue()
