"""
OFD 原生文本提取引擎。

OFD 本质是 ZIP + XML，发票文字以真实文本（非渲染图像）存放在 XML 的
TextCode / Text 节点中。Mac 上缺中文字体时，easyofd 转出的 PDF 会是豆腐块，
导致 PyMuPDF 文本提取与视觉 OCR 都读不到中文。

因此 OFD 走这条原生路径：直接从内部 XML 读取真实文本（见 file_processor.ofd_extract_text），
100% 可靠，不依赖云端或本机视觉服务。已验证可正确解析发票号、日期、购销方、金额、税额、价税合计。
"""
import logging
from pathlib import Path

from .base import BaseEngine, EngineResult
from .pdf_text import _extract_fields, _calculate_confidence
from ..file_processor import ofd_extract_text

logger = logging.getLogger(__name__)


class OfdXmlEngine(BaseEngine):
    """第1.5级引擎：OFD 原生 XML 文本提取（无需 OCR / 渲染）"""
    name = "ofd_xml"
    priority = 2  # 在 pdf_text(1) 之后、nuextract3(20) 之前

    def is_available(self) -> bool:
        return True  # 纯本地解析，始终可用

    def extract(self, file_path: str, raw_text: str = "") -> EngineResult:
        path = Path(file_path)
        if path.suffix.lower() != ".ofd":
            return EngineResult(data=None, confidence=0, engine=self.name)

        raw = ofd_extract_text(str(path))
        if not raw or len(raw) < 20:
            return EngineResult(data=None, confidence=0, engine=self.name, raw_text=raw)

        fields = _extract_fields(raw)
        if not fields:
            return EngineResult(data=None, confidence=0, engine=self.name, raw_text=raw)

        confidence = _calculate_confidence(fields)
        return EngineResult(data=fields, confidence=confidence, engine=self.name, raw_text=raw)
