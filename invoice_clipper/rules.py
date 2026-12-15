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


# ── Expense cases ────────────────────────────────────────────────────────
# Goods lines on Chinese e-invoices read "*税收分类*品名", e.g. "*服装*袜子".
_ITEM_RE = re.compile(r"\*([^*\n\s]{2,20})\*([^\s*]{0,12})")


def extract_items(text: str, limit: int = 5) -> list[str]:
    """Distinct '*分类*品名' entries from an invoice text layer, in order."""
    seen: list[str] = []
    for m in _ITEM_RE.finditer(text or ""):
        item = f"*{m.group(1)}*{m.group(2)}"
        if item not in seen:
            seen.append(item)
        if len(seen) >= limit:
            break
    return seen


# Expense class of an invoice, from its items / category text. First match wins.
EXPENSE_CLASS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "住宿": ("住宿", "房费", "酒店"),
    "餐饮": ("餐饮", "餐费", "餐"),
    "交通": ("运输服务", "客运", "机票", "航空", "铁路", "火车", "出租", "打车", "通行费", "停车", "汽油", "燃油", "交通"),
    "服装": ("服装", "鞋", "纺织", "针织"),
    "花卉绿植": ("花卉", "园艺", "鲜花", "盆栽", "绿植"),
    "娱乐": ("电影", "娱乐", "门票", "游艺"),
    "办公": ("办公", "文具", "纸制品", "计算机", "打印", "印刷", "耗材"),
}

# Expense classes a stated purpose allows. A purpose that names a class keyword
# directly (e.g. "买鲜花布置展厅") also allows that class.
PURPOSE_CLASSES: dict[str, frozenset[str]] = {
    "差旅": frozenset({"交通", "住宿", "餐饮"}),
    "出差": frozenset({"交通", "住宿", "餐饮"}),
    "会议": frozenset({"交通", "住宿", "餐饮"}),
    "招待": frozenset({"餐饮"}),
    "宴请": frozenset({"餐饮"}),
    "团建": frozenset({"餐饮", "娱乐", "交通", "住宿"}),
    "办公": frozenset({"办公"}),
    "绿化": frozenset({"花卉绿植"}),
    "布置": frozenset({"花卉绿植"}),
    "工作服": frozenset({"服装"}),
    "劳保": frozenset({"服装"}),
}

# A class listed here needs a supporting document in the same pack; the tuple
# holds the words that identify that document by filename or text.
PROOF_REQUIRED: dict[str, tuple[str, ...]] = {
    "交通": ("行程单", "行程"),
    "住宿": ("水单", "住宿清单", "入住"),
}


def expense_class(text: str) -> str:
    """'' when no class keyword matches."""
    for cls, words in EXPENSE_CLASS_KEYWORDS.items():
        if any(w in (text or "") for w in words):
            return cls
    return ""


def purpose_classes(purpose: str) -> frozenset[str]:
    """Classes the purpose allows; empty means the purpose does not decide."""
    allowed: set[str] = set()
    for word, classes in PURPOSE_CLASSES.items():
        if word in (purpose or ""):
            allowed |= classes
    cls = expense_class(purpose)
    if cls:
        allowed.add(cls)
    return frozenset(allowed)


def same_title(a: str, b: str) -> bool:
    """Buyer titles compare equal ignoring spaces and full/half-width brackets."""
    def norm(s: str) -> str:
        return re.sub(r"\s+", "", s or "").replace("（", "(").replace("）", ")")
    return bool(norm(a)) and norm(a) == norm(b)
