"""
发票识别器 v3.0 — 云端优先 + 本地可选兜底

默认链路（v2.0 产品定位）:
  第1级   PDF 文本提取     → PyMuPDF / pdfplumber（数字 PDF，零 API）
  第1.5级 OFD 原生 XML     → 直接读 OFD 内部真实文本（零 API，绕过缺字体）
  第2级   云端视觉 OCR     → OpenAI-compatible（火山引擎 Ark / 硅基流动 / 自定义）
  第3级   本地 MLX（可选） → 仅当显式启用且本机服务在线时作为离线兜底

设计理由:
  - 本地跑大视觉模型对机器要求高，运维成本也不低。
  - 云上已有大量免费/低成本额度（例如火山引擎方舟常见每日百万～千万 token 免费档），
    对发票假字识别、字段结构化、整理完全够用。
  - 数字 PDF / OFD 仍走纯本地解析，多数票零费用、零上传。
  - 只有扫描件/图片才打视觉 API。
"""
from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import Optional

from .engines import (
    BaseEngine,
    EngineResult,
    MlxVisionEngine,
    OfdXmlEngine,
    OpenAICompatibleVisionEngine,
    PdfTextEngine,
)
from .engines.openai_vision import resolve_api_key
from .qr import fields_from_qr, read_qr, reconcile

logger = logging.getLogger(__name__)

# A QR-only result carries number/date/amount but no seller or buyer.
QR_ONLY_CONFIDENCE = 0.7

# Provider aliases → canonical cloud block name in config.
_CLOUD_PROVIDERS = {
    "openai_compatible",
    "openai",
    "cloud",
    "volcengine",
    "ark",
    "doubao",
    "siliconflow",
    "sf",
}


class InvoiceRecognizer:
    """发票识别器：文本层优先，视觉层默认云端。"""

    def __init__(self, config: dict):
        self.cfg = config or {}
        self.qr_first = bool((self.cfg.get("ocr") or {}).get("qr_first", False))
        self.engines: list[BaseEngine] = []
        self._build_chain()

    def _build_chain(self):
        ocr_cfg = self.cfg.get("ocr", {}) or {}
        provider = str(ocr_cfg.get("provider", "openai_compatible")).lower().strip()

        # === 第1级：PDF 文本提取（始终）===
        self.engines.append(PdfTextEngine())
        logger.info("注册第1级引擎: pdf_text")

        # === 第1.5级：OFD 原生 XML（始终）===
        self.engines.append(OfdXmlEngine())
        logger.info("注册第1.5级引擎: ofd_xml")

        # === 视觉层：按 provider 注册 ===
        if provider in _CLOUD_PROVIDERS or provider in ("auto",):
            cloud = self._build_cloud_engine(ocr_cfg, provider)
            if cloud and cloud.is_available():
                self.engines.append(cloud)
                logger.info(f"注册云端视觉引擎: {cloud.name}")
            else:
                logger.warning(
                    "云端视觉引擎不可用（缺 API Key / 配置）。"
                    "扫描件将依赖本地 fallback（若已启用）。"
                )
        elif provider == "mlx":
            mlx = self._build_mlx_engine(ocr_cfg, priority=20)
            if mlx and mlx.is_available():
                self.engines.append(mlx)
                logger.info(f"注册本地 MLX 引擎: {mlx.name}")
            else:
                logger.warning("provider=mlx 但本机 MLX 服务不可用")
        elif provider in ("ollama", "local_llm"):
            logger.warning(
                "provider=%s 已在 v2.0 退役（本地大模型对机器要求高）。"
                "请改用 provider=openai_compatible（火山引擎/硅基流动等）"
                "或 provider=mlx（可选离线兜底）。",
                provider,
            )
        else:
            logger.warning("未知 ocr.provider=%s，仅保留 PDF/OFD 文本引擎", provider)

        # Optional extra local fallback even when cloud is primary.
        # Config: ocr.fallbacks: [mlx]
        fallbacks = ocr_cfg.get("fallbacks") or []
        if isinstance(fallbacks, str):
            fallbacks = [fallbacks]
        if "mlx" in [str(x).lower() for x in fallbacks] and provider != "mlx":
            mlx_fb = self._build_mlx_engine(ocr_cfg, priority=30)
            if mlx_fb and mlx_fb.is_available():
                self.engines.append(mlx_fb)
                logger.info(f"注册本地 MLX fallback: {mlx_fb.name}")

        self.engines.sort(key=lambda e: e.priority)
        logger.info(f"引擎链构建完成: {[e.name for e in self.engines]}")

    def _build_cloud_engine(
        self, ocr_cfg: dict, provider: str
    ) -> Optional[OpenAICompatibleVisionEngine]:
        """
        Build cloud vision engine from unified openai_compatible block,
        with backward-compatible siliconflow / volcengine / ark sections.
        """
        # Prefer unified block.
        block = dict(ocr_cfg.get("openai_compatible") or {})

        # Legacy / shorthand sections merge in if unified block incomplete.
        if provider in ("siliconflow", "sf") or ocr_cfg.get("siliconflow"):
            sf = ocr_cfg.get("siliconflow") or {}
            block.setdefault("api_key", sf.get("api_key"))
            block.setdefault("base_url", sf.get("base_url", "https://api.siliconflow.cn/v1"))
            block.setdefault(
                "vision_model",
                sf.get("vision_model", "Pro/PaddleOCR-VL-1.5"),
            )
            label = "siliconflow"
        elif provider in ("volcengine", "ark", "doubao") or ocr_cfg.get("volcengine") or ocr_cfg.get("ark"):
            vc = ocr_cfg.get("volcengine") or ocr_cfg.get("ark") or {}
            block.setdefault("api_key", vc.get("api_key"))
            block.setdefault(
                "base_url",
                vc.get("base_url", "https://ark.cn-beijing.volces.com/api/v3"),
            )
            # Endpoint ID or model name on Ark — user must fill their own.
            block.setdefault(
                "vision_model",
                vc.get("vision_model") or vc.get("model") or "doubao-seed-1.6-vision",
            )
            label = "volcengine-ark"
        else:
            label = block.get("label") or "openai_compatible"
            block.setdefault("base_url", "https://ark.cn-beijing.volces.com/api/v3")
            block.setdefault("vision_model", "doubao-seed-1.6-vision")

        base_url = block.get("base_url") or ""
        model = block.get("vision_model") or block.get("model") or ""
        api_key = resolve_api_key(block.get("api_key"))
        timeout = float(block.get("timeout", 120))

        if not base_url or not model:
            return None

        return OpenAICompatibleVisionEngine(
            base_url=base_url,
            model_name=model,
            api_key=api_key,
            label=label,
            priority=20,
            timeout=timeout,
            require_api_key=True,
            check_models=bool(block.get("check_models", False)),
        )

    def _build_mlx_engine(
        self, ocr_cfg: dict, priority: int = 30
    ) -> Optional[MlxVisionEngine]:
        mlx_cfg = ocr_cfg.get("mlx") or {}
        base_url = mlx_cfg.get("ocr_base_url", "http://127.0.0.1:8083/v1")
        model = mlx_cfg.get("ocr_model", "numind/NuExtract3-mlx-mxfp8")
        return MlxVisionEngine(
            base_url=base_url,
            model_name=model,
            label="nuextract3",
            priority=priority,
            api_key=mlx_cfg.get("api_key"),
            timeout=float(mlx_cfg.get("timeout", 300)),
        )

    def recognize(self, file_path: str, raw_text: str = "") -> EngineResult:
        """
        对文件执行识别，按引擎链降级。
        PDF/OFD 文本层置信度不足时，自动降级到云端（或本地）视觉 OCR。
        """
        path = Path(file_path)
        logger.info(f"开始识别: {path.name}")
        result = self._run_chain(path)
        if self.qr_first:
            result = self._apply_qr(path, result)
        return result

    def _apply_qr(self, path: Path, result: EngineResult) -> EngineResult:
        """L0: cross-check key fields against the QR code, or fall back to it."""
        qr = read_qr(path)
        if qr is None:
            return result
        if result.is_valid and result.data:
            return replace(result, data=reconcile(result.data, qr))
        logger.info(f"识别链未通过，改用二维码关键字段: {path.name}")
        return EngineResult(
            data=fields_from_qr(qr), confidence=QR_ONLY_CONFIDENCE, engine="qr", raw_text=result.raw_text
        )

    def _run_chain(self, path: Path) -> EngineResult:
        for i, engine in enumerate(self.engines):
            logger.info(f"尝试第{i + 1}级引擎: {engine.name}")
            result = engine.extract(str(path))

            if result.is_valid:
                logger.info(
                    f"第{i + 1}级 {engine.name} 识别成功，置信度={result.confidence:.2f}"
                )
                self._log_result(result)
                return result

            logger.warning(
                f"第{i + 1}级 {engine.name} 未通过（{result.error or '无效结果'}）"
            )

        logger.error("所有引擎均失败")
        return EngineResult(
            data=None, confidence=0, engine="none", error="所有引擎均失败"
        )

    def _log_result(self, result: EngineResult):
        if result.data:
            fields = list(result.data.keys())
            logger.debug(f"识别字段: {fields}")
