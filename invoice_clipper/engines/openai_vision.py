"""
OpenAI-compatible vision / OCR engine (cloud-first path).

v2.0 design notes (2026-07):
- Running large local VLMs (Ollama Qwen3-VL, big MLX models) is still free but
  demanding on RAM/VRAM and ops burden. For most users, **cloud OpenAI-compatible
  APIs should be preferred**.
- Free / generous tiers that are usually enough for invoice OCR + field cleanup:
  - 火山引擎方舟 (Volcengine Ark): often ~5M free tokens/day on eligible models
  - 硅基流动 SiliconFlow: free credits for new users
  - Other OpenAI-compatible gateways (DeepSeek, etc.)
- Local MLX remains an *optional offline fallback*, not the default product path.
  See also engines/mlx_vision.py.

This engine talks OpenAI Chat Completions + image_url, so one implementation
covers Ark / SiliconFlow / custom gateways / local OpenAI-compatible servers.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import httpx

from .base import BaseEngine, EngineResult

logger = logging.getLogger(__name__)

# Shared prompt for all vision backends (cloud + local OpenAI-compatible).
VISION_PROMPT = """请识别这张发票图片，严格以 JSON 格式返回以下字段：
{
  "invoice_number": "发票号码（20位数字）",
  "invoice_code": "发票代码（12位数字）",
  "date": "开票日期，格式 YYYY-MM-DD",
  "amount": "不含税金额（小写数字）",
  "amount_with_tax": "价税合计（最大的金额，等于不含税+税额）",
  "tax": "税额（单独列出的税金）",
  "seller": "销售方名称",
  "seller_tax_id": "销售方纳税人识别号/统一社会信用代码",
  "buyer": "购买方名称",
  "buyer_tax_id": "购买方纳税人识别号/统一社会信用代码",
  "category": "餐饮/交通/住宿/办公/服务/商品/其他",
  "invoice_type": "发票类型（增值税电子普通发票/专用发票等）"
}

【重要金额规则】
- amount_with_tax（价税合计）= 发票上最大的金额
- tax（税额）= 单独列出的税金，比价税合计小很多
- amount（不含税金额）= 价税合计 - 税额

只返回 JSON，不要任何解释文字。"""

# Env vars checked when config api_key is empty / placeholder.
_API_KEY_ENV_CANDIDATES = (
    "FAPIAO_OCR_API_KEY",
    "ARK_API_KEY",
    "VOLCENGINE_API_KEY",
    "SILICONFLOW_API_KEY",
    "OPENAI_API_KEY",
)


def resolve_api_key(explicit: Optional[str] = None) -> str:
    """Resolve API key from config value or well-known environment variables."""
    if explicit:
        key = str(explicit).strip()
        if key and not key.upper().startswith("YOUR_") and key not in {
            "YOUR_API_KEY",
            "YOUR_SILICONFLOW_API_KEY",
            "YOUR_ARK_API_KEY",
        }:
            return key
    for name in _API_KEY_ENV_CANDIDATES:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return ""


def parse_json_safe(text: str) -> Optional[dict]:
    text = (text or "").strip()
    for part in text.split("```"):
        part = part.strip().lstrip("json").strip()
        try:
            return json.loads(part)
        except Exception:
            pass
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group())
        except Exception:
            pass
    return None


def normalize_date(text: str) -> str:
    m = re.search(r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def normalize_amount(val) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("¥", "").replace("￥", "").strip()
    try:
        return float(s)
    except Exception:
        return None


def post_process_invoice_fields(data: dict) -> dict:
    if "date" in data and data["date"]:
        data["date"] = normalize_date(str(data["date"]))
    for key in ("amount", "amount_with_tax", "tax"):
        if key in data:
            data[key] = normalize_amount(data[key])
    return data


def file_to_images_bytes(file_path: str, max_pages: int = 3) -> list[bytes]:
    path = Path(file_path)
    suffix = path.suffix.lower()

    if suffix == ".pdf":
        return pdf_to_images_bytes(file_path, max_pages=max_pages)
    if suffix in (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tiff"):
        try:
            return [path.read_bytes()]
        except Exception:
            return []
    # OFD: prefer OfdXmlEngine upstream; vision path needs rasterization elsewhere.
    return []


def file_to_image_bytes(file_path: str) -> Optional[bytes]:
    images = file_to_images_bytes(file_path, max_pages=1)
    return images[0] if images else None


def pdf_to_images_bytes(pdf_path: str, dpi: int = 220, max_pages: int = 3) -> list[bytes]:
    try:
        import fitz

        images: list[bytes] = []
        with fitz.open(pdf_path) as doc:
            for idx, page in enumerate(doc):
                if idx >= max_pages:
                    break
                pix = page.get_pixmap(dpi=dpi)
                images.append(pix.tobytes("png"))
        return images
    except Exception as e:
        logger.error(f"PDF 转图片失败: {e}")
        return []


def pdf_to_image_bytes(pdf_path: str, dpi: int = 300) -> Optional[bytes]:
    images = pdf_to_images_bytes(pdf_path, dpi=dpi, max_pages=1)
    return images[0] if images else None


class OpenAICompatibleVisionEngine(BaseEngine):
    """
    Generic OpenAI-compatible multimodal chat engine.

    Cloud examples:
      - Volcengine Ark: base_url=https://ark.cn-beijing.volces.com/api/v3
      - SiliconFlow:    base_url=https://api.siliconflow.cn/v1
    Local examples:
      - MLX gateway:    base_url=http://127.0.0.1:8083/v1  (api_key optional)
    """

    def __init__(
        self,
        base_url: str,
        model_name: str,
        api_key: Optional[str] = None,
        label: str = "openai",
        priority: int = 20,
        timeout: float = 120.0,
        require_api_key: bool = True,
        check_models: bool = False,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.model_name = model_name
        self.api_key = resolve_api_key(api_key)
        self.label = label
        self.priority = priority
        self.timeout = timeout
        # Cloud providers need a key; local OpenAI-compatible servers often do not.
        self.require_api_key = require_api_key
        # Hitting /models is useful for local MLX; some cloud gateways disable it.
        self.check_models = check_models
        self.trust_env = os.environ.get("FAPIAO_HTTP_TRUST_ENV", "true").lower() in ("1", "true", "yes")

    @property
    def name(self) -> str:
        return f"{self.label}:{self.model_name}"

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def is_available(self) -> bool:
        if not self.base_url or not self.model_name:
            return False
        if self.require_api_key and not self.api_key:
            logger.warning(
                f"{self.label} 未配置 API Key（可用环境变量: "
                f"{', '.join(_API_KEY_ENV_CANDIDATES)}）"
            )
            return False
        if not self.check_models:
            # Config is enough for cloud; avoid extra network on every startup.
            logger.info(f"云端/兼容视觉引擎已配置: {self.name} @ {self.base_url}")
            return True
        try:
            with httpx.Client(trust_env=self.trust_env, timeout=5.0) as client:
                resp = client.get(f"{self.base_url}/models", headers=self._headers())
            if resp.status_code != 200:
                return False
            models = resp.json().get("data", [])
            available = [m.get("id", "") for m in models]
            ok = (not available) or (self.model_name in available)
            if ok:
                logger.info(f"视觉引擎可用: {self.name}")
            return ok
        except Exception as e:
            logger.warning(f"视觉端点 {self.base_url} 不可用: {e}")
            return False

    def extract(self, file_path: str) -> EngineResult:
        images = file_to_images_bytes(file_path, max_pages=3)
        if not images:
            return EngineResult(
                data=None, confidence=0, engine=self.name, error="图片转换失败"
            )

        content_parts: list[dict] = [{"type": "text", "text": VISION_PROMPT}]
        for img_bytes in images:
            b64 = base64.b64encode(img_bytes).decode()
            content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})

        payload = {
            "model": self.model_name,
            "messages": [
                {
                    "role": "user",
                    "content": content_parts,
                }
            ],
            "temperature": 0,
            "max_tokens": 2048,
        }

        last_err = ""
        for attempt in range(3):
            try:
                with httpx.Client(trust_env=self.trust_env, timeout=self.timeout) as client:
                    resp = client.post(
                        f"{self.base_url}/chat/completions",
                        headers=self._headers(),
                        json=payload,
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(0.6 * (2 ** attempt))
                    continue
                if resp.status_code != 200:
                    return EngineResult(
                        data=None,
                        confidence=0,
                        engine=self.name,
                        error=f"HTTP {resp.status_code}: {resp.text[:200]}",
                    )

                resp_json = resp.json()
                content = (
                    resp_json
                    .get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                usage = resp_json.get("usage")
                data = parse_json_safe(content)
                if not data:
                    return EngineResult(
                        data=None,
                        confidence=0,
                        engine=self.name,
                        raw_text=content,
                        error="JSON 解析失败",
                        usage=usage,
                    )

                data = post_process_invoice_fields(data)
                required = ["invoice_number", "amount_with_tax"]
                missing = [k for k in required if not data.get(k)]
                confidence = 0.9 if not missing else 0.4
                return EngineResult(
                    data=data, confidence=confidence, engine=self.name, raw_text=content, usage=usage
                )
            except httpx.TransportError as e:
                last_err = str(e)
                if attempt < 2:
                    time.sleep(0.6 * (2 ** attempt))
                    continue
            except Exception as e:
                return EngineResult(data=None, confidence=0, engine=self.name, error=str(e))
        return EngineResult(data=None, confidence=0, engine=self.name, error=last_err or "请求失败")
