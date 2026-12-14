"""第1级引擎：PDF 文本提取 (PyMuPDF / pdfplumber)"""
import logging
import re
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from typing import Optional

from .base import BaseEngine, EngineResult

logger = logging.getLogger(__name__)

MONEY = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?(?![0-9.,])"
AMOUNT_LABELS = {
    "amount_with_tax": r"价税合计(?:[（(][ \t]*小写[ \t]*[）)])?|[（(]小写[）)]",
    "amount": r"不含税金额",
    "tax": r"税额",
}

# 发票关键字段正则模式
FIELD_PATTERNS = {
    "invoice_number": [
        r"发票号码[：:]\s*(\d{20})",
        r"\[(\d{20})\]",
        r"\b(\d{20})\b",
    ],
    "invoice_code": [
        r"发票代码[：:]\s*(\d{12})",
        r"\b(\d{12})\b",
    ],
    "date": [
        r"开票日期[：:]\s*(\d{4}[-年]\d{1,2}[-月]\d{1,2}日?)",
    ],
    "seller": [
        r"^[ \t]*(?:销售方|销方)(?:名称)?[ \t]*[：:][ \t]*([^\r\n]+)",
    ],
    "buyer": [
        r"^[ \t]*(?:购买方|购方)(?:名称)?[ \t]*[：:][ \t]*([^\r\n]+)",
    ],
    "invoice_type": [
        r"发票类型[：:]\s*([^\n]+)",
    ],
}

# 关键字段：缺失时触发降级
REQUIRED_FIELDS = ["invoice_number", "date", "seller", "amount_with_tax"]
# 置信度阈值：低于此值触发降级
CONFIDENCE_THRESHOLD = 0.6


def _normalize_date(text: str) -> str:
    """统一日期格式为 YYYY-MM-DD"""
    m = re.search(r'(\d{4})[-年](\d{1,2})[-月](\d{1,2})', text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def _parse_amounts(text: str) -> list[Decimal]:
    """提取所有金额并排序"""
    amounts = re.findall(rf"[¥￥]\s*({MONEY})", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        if line in {"¥", "￥"}:
            nearby_lines = list(reversed(lines[max(0, idx - 6):idx])) + lines[idx + 1:idx + 7]
            for nearby in nearby_lines:
                # 只匹配合理金额（最多9位整数+2位小数），排除发票号（20位纯数字）
                if re.fullmatch(r"\d{1,3}(?:,\d{3})*\.\d{1,2}|\d{1,9}\.\d{1,2}", nearby):
                    amounts.append(nearby)
                    break
    return sorted({Decimal(amount.replace(",", "")) for amount in amounts})


def _extract_amount_fields(text: str) -> dict:
    labeled = {}
    for field, label in AMOUNT_LABELS.items():
        match = re.search(
            rf"^[ \t]*(?:{label})[ \t]*[：:]?[ \t]*(?:[¥￥][ \t]*)?({MONEY})",
            text, re.MULTILINE,
        )
        if match:
            labeled[field] = Decimal(match[1].replace(",", ""))
    if "amount" in labeled and "tax" in labeled:
        labeled.setdefault("amount_with_tax", labeled["amount"] + labeled["tax"])
    elif "amount_with_tax" in labeled and "tax" in labeled:
        labeled["amount"] = labeled["amount_with_tax"] - labeled["tax"]
    elif "amount_with_tax" in labeled and "amount" in labeled:
        labeled["tax"] = labeled["amount_with_tax"] - labeled["amount"]
    if len(labeled) == 3:
        return {field: float(value) for field, value in labeled.items()}

    amounts = _parse_amounts(text)
    candidates = set(amounts)
    reconciled = []
    for first, second in combinations(amounts, 2):
        total = first + second
        if total not in candidates or first * second < 0:
            continue
        tax, net = sorted((first, second), key=abs)
        fields = {"amount": net, "tax": tax, "amount_with_tax": total}
        if all(fields[field] == value for field, value in labeled.items()):
            reconciled.append(fields)

    if len(reconciled) == 1:
        return {field: float(value) for field, value in reconciled[0].items()}
    if labeled:
        return {field: float(value) for field, value in labeled.items()}
    if not amounts:
        return {}

    result = {"amount_with_tax": float(amounts[-1])}
    if len(amounts) >= 2 and amounts[0] < amounts[-1] * Decimal("0.3"):
        result["tax"] = float(amounts[0])
    if len(amounts) >= 3:
        result["amount"] = float(amounts[1])
    return result


def _looks_like_company_name(value: str) -> bool:
    return bool(re.search(r"(公司|分公司|集团|店|中心|商行|个体工商户|经营部)", value))


def _extract_tabular_einvoice_fields(text: str) -> dict:
    """Handle e-invoice PDFs where labels and values are emitted in separate columns."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result = {}

    if "invoice_number" not in result:
        for line in lines:
            m = re.fullmatch(r"\d{20}", line)
            if m:
                result["invoice_number"] = m.group(0)
                break

    date_idx = None
    for idx, line in enumerate(lines):
        m = re.fullmatch(r"\d{4}年\d{1,2}月\d{1,2}日", line)
        if m:
            result["date"] = _normalize_date(line)
            date_idx = idx
            break

    if date_idx is not None:
        company_lines = [
            line for line in lines[date_idx + 1:]
            if _looks_like_company_name(line) and not re.fullmatch(r"[0-9A-Z]{15,20}", line)
        ]
        if len(company_lines) >= 1:
            result["buyer"] = company_lines[0]
        if len(company_lines) >= 2:
            result["seller"] = company_lines[1]

    return result


def _extract_seller_buyer(text: str) -> tuple:
    """
    提取销售方和购买方名称，支持跨行匹配。

    策略（多层降级）：
    1. 先找"名称："字段，提取紧随其后的公司名
    2. 如果"名称："后没有公司名（标签值分离），用公司名特征（XX公司/集团/店）从全文搜索
    3. 用购买方/销售方标签位置 + 公司名出现顺序做匹配

    返回: (seller, buyer)
    """
    seller = None
    buyer = None

    cleaned = re.sub(r'\s+', '', text)

    # === 第一步：尝试从"名称："字段直接提取 ===
    name_pattern = r'名称[：:]\s*([^\n]{4,80}?)(?:统一社会信用代码|纳税人识别号|项目名称|发票号码|开票日期)'
    name_matches = list(re.finditer(name_pattern, cleaned))

    # 过滤掉匹配结果是标签本身的情况（如"统一社会信用代码/"）
    valid_names = []
    for m in name_matches:
        name = m.group(1).strip()
        # 排除明显不是公司名的匹配
        if not re.search(r'(统一社会信用代码|纳税人识别号|^/)', name):
            valid_names.append(name)

    if len(valid_names) >= 2:
        buyer = valid_names[0]
        seller = valid_names[1]
        return seller, buyer

    # === 第二步：标签值分离，用公司名特征从全文搜索 ===
    # 找所有公司名（XX公司/集团/店/中心/商行/个体工商户/经营部）
    # 排除日期尾部粘连：如果公司名第一个字是"日"且前面是数字，去掉"日"
    company_pattern = r'(?<!\d)([一-鿿（）\(\)]{2,40}(?:公司|分公司|集团|店|中心|商行|个体工商户|经营部|事务所|研究院))'
    companies = []
    for m in re.finditer(company_pattern, cleaned):
        name = m.group(1)
        # 去掉可能的日期粘连字符（日/月/年 开头）
        name = re.sub(r'^[日月年]+', '', name)
        if len(name) >= 4:
            companies.append(name)

    # 找购买方/销售方标签位置
    buyer_m = re.search(r'购买方|购方', cleaned)
    seller_m = re.search(r'销售方|销方', cleaned)

    if len(companies) == 1 and buyer_m and seller_m:
        joined = re.sub(r"^(?:(?:购买方|销售方|购方|销方)(?:名称)?[：:]?)+", "", companies[0])
        company = r"[一-鿿（）()]{2,40}?(?:股份有限公司|有限责任公司|有限公司)"
        names = re.fullmatch(rf"({company})({company})", joined)
        if names:
            first, second = names.groups()
            if seller_m.start() < buyer_m.start():
                return first, second
            return second, first

    # 用标签位置 + 纳税人识别号顺序辅助判断
    # 纳税人识别号通常紧跟在公司名后面
    tax_id_pattern = r'(91\d{15,18}|92\d{15,18}|91[A-Z0-9]{15,20})'
    tax_ids = list(re.finditer(tax_id_pattern, cleaned))

    if buyer_m and seller_m and len(companies) >= 2:
        buyer_pos = buyer_m.start()
        seller_pos = seller_m.start()

        # 公司名在标签之后出现的顺序
        # 在 #29 类发票中：购买方公司先出现，销售方公司后出现
        # 在 #18 类发票中：购买方公司后出现，销售方公司先出现
        # 用纳税人识别号的位置辅助：购买方识别号在前 → 购买方公司在前
        if len(tax_ids) >= 2:
            # 第一个识别号对应购买方（通常在发票上购买方在前）
            first_tax_pos = tax_ids[0].start()
            # 找离第一个识别号最近的公司名
            buyer_candidates = []
            seller_candidates = []
            for c in companies:
                c_pos = cleaned.find(c)
                if c_pos < first_tax_pos:
                    buyer_candidates.append(c)
                else:
                    seller_candidates.append(c)

            if buyer_candidates and seller_candidates:
                buyer = buyer_candidates[-1]  # 最靠近识别号的
                seller = seller_candidates[0]
            elif len(companies) >= 2:
                # fallback：按位置顺序
                buyer = companies[0]
                seller = companies[1]
        elif len(companies) >= 2:
            # 没有识别号，按位置顺序
            buyer = companies[0]
            seller = companies[1]

    elif len(companies) >= 2:
        buyer = companies[0]
        seller = companies[1]
    elif buyer_m and companies:
        buyer = companies[0]
    elif seller_m and companies:
        seller = companies[0]

    return seller, buyer


def _extract_fields(text: str) -> Optional[dict]:
    """从文本中提取发票字段"""
    if not text or len(text) < 10:
        return None

    result = {}

    # 发票号码
    for pat in FIELD_PATTERNS["invoice_number"]:
        m = re.search(pat, text)
        if m:
            result["invoice_number"] = m.group(1).strip()
            break

    # 开票日期
    for pat in FIELD_PATTERNS["date"]:
        m = re.search(pat, text)
        if m:
            result["date"] = _normalize_date(m.group(1))
            break

    result.update(_extract_amount_fields(text))

    seller, buyer = _extract_seller_buyer(text)
    for field, value in (("seller", seller), ("buyer", buyer)):
        direct = re.search(FIELD_PATTERNS[field][0], text, re.MULTILINE)
        name = direct[1].strip() if direct else value
        if name:
            result[field] = name

    # 发票类型
    type_m = re.search(r'发票类型[：:]\s*([^\n]+)', text)
    if type_m:
        result["invoice_type"] = type_m.group(1).strip()

    # 新版数电票的文本层经常把标签和值分列输出，常规正则会漏掉日期和购销方。
    for key, value in _extract_tabular_einvoice_fields(text).items():
        result.setdefault(key, value)

    # 提取购销方纳税人识别号 / 统一社会信用代码（15-20位）
    cleaned_tax = re.sub(r"\s+", "", text)
    tax_ids = re.findall(r"(?:统一社会信用代码/纳税人识别号|纳税人识别号|统一社会信用代码)[：:]?([0-9A-Z]{15,20})", cleaned_tax)
    if not tax_ids:
        tax_ids = re.findall(r"\b(9[12][0-9A-Z]{16})\b", cleaned_tax)
    if len(tax_ids) >= 1 and "buyer_tax_id" not in result:
        result["buyer_tax_id"] = tax_ids[0]
    if len(tax_ids) >= 2 and "seller_tax_id" not in result:
        result["seller_tax_id"] = tax_ids[1]

    return result if result else None


def _is_searchable_pdf(pdf_path: str) -> bool:
    """判断 PDF 是否为可搜索（文本型）"""
    try:
        import fitz
        doc = fitz.open(pdf_path)
        for page in doc:
            if page.get_text("text").strip():
                doc.close()
                return True
        doc.close()
        return False
    except Exception:
        return False


def _extract_text_fitz(pdf_path: str) -> Optional[str]:
    """用 PyMuPDF 提取文本"""
    try:
        import fitz
        doc = fitz.open(pdf_path)
        texts = []
        for page in doc:
            t = page.get_text("text").strip()
            if t:
                texts.append(t)
        doc.close()
        return "\n".join(texts) if texts else None
    except Exception as e:
        logger.warning(f"PyMuPDF 提取失败: {e}")
        return None


def _extract_text_pdfplumber(pdf_path: str) -> Optional[str]:
    """用 pdfplumber 提取文本（含表格）"""
    try:
        import pdfplumber
        with pdfplumber.open(pdf_path) as pdf:
            texts = []
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    texts.append(t)
                # 同时尝试提取表格
                tables = page.extract_tables()
                for table in tables:
                    for row in table:
                        if row:
                            texts.append(" | ".join(str(c) or "" for c in row))
        return "\n".join(texts) if texts else None
    except Exception as e:
        logger.warning(f"pdfplumber 提取失败: {e}")
        return None


def _calculate_confidence(fields: dict) -> float:
    """
    计算置信度，关键字段缺失时降低置信度触发降级

    规则：
    1. 基础置信度 = 关键字段命中数 / 关键字段总数（非关键字段不加分）
    2. 每缺失一个关键字段，置信度 *= 0.5
    3. 关键字段全部缺失 → 置信度 = 0
    """
    # 基础置信度：只看关键字段命中率
    hits = sum(1 for f in REQUIRED_FIELDS if f in fields and fields[f])
    base_confidence = hits / len(REQUIRED_FIELDS) if REQUIRED_FIELDS else 0.0

    missing_required = [f for f in REQUIRED_FIELDS if f not in fields or not fields[f]]

    if len(missing_required) == len(REQUIRED_FIELDS):
        return 0.0

    # 每缺失一个关键字段，置信度 *= 0.5
    penalty = 0.5 ** len(missing_required)
    confidence = base_confidence * penalty

    return confidence


class PdfTextEngine(BaseEngine):
    """第1级引擎：PDF 文本提取"""
    name = "pdf_text"
    priority = 1

    def is_available(self) -> bool:
        return True  # 始终可用，失败就降级

    def extract(self, file_path: str) -> EngineResult:
        path = Path(file_path)
        suffix = path.suffix.lower()

        # 只处理 PDF
        if suffix == ".pdf":
            raw = self._extract_pdf_text(file_path)
        elif suffix in (".ofd", ".png", ".jpg", ".jpeg"):
            # 图片/OFD 走 OCR
            return EngineResult(data=None, confidence=0, engine=self.name)
        else:
            return EngineResult(data=None, confidence=0, engine=self.name)

        if not raw or len(raw) < 20:
            return EngineResult(data=None, confidence=0, engine=self.name, raw_text=raw or "")

        # 提取字段
        fields = _extract_fields(raw)
        if not fields:
            return EngineResult(data=None, confidence=0, engine=self.name, raw_text=raw)

        # 关键字段置信度计算
        confidence = _calculate_confidence(fields)
        
        # 检查缺失的关键字段
        missing_required = [f for f in REQUIRED_FIELDS if f not in fields or not fields[f]]
        
        if confidence < CONFIDENCE_THRESHOLD:
            logger.warning(
                f"⚠️ 第1级 PDF 文本提取置信度过低 ({confidence:.2f} < {CONFIDENCE_THRESHOLD})，"
                f"缺失关键字段: {missing_required}，将触发降级到视觉模型"
            )
            # 返回低置信度结果，触发降级
            return EngineResult(data=fields, confidence=confidence, engine=self.name, raw_text=raw)
        
        logger.info(f"✅ 第1级 PDF 文本提取成功，置信度={confidence:.2f}，字段={list(fields.keys())}")

        return EngineResult(data=fields, confidence=confidence, engine=self.name, raw_text=raw)

    def _extract_pdf_text(self, pdf_path: str) -> Optional[str]:
        # 先尝试 PyMuPDF（更快）
        text = _extract_text_fitz(pdf_path)
        if text and len(text) > 50:
            return text
        # 再试 pdfplumber（支持表格）
        text2 = _extract_text_pdfplumber(pdf_path)
        if text2 and len(text2) > 50:
            return text2
        return text  # 返回任一结果
