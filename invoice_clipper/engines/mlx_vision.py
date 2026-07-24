"""
MLX OpenAI-compatible OCR engine (optional local fallback).

Product note (v2.0, 2026-07):
- Default path is **cloud OpenAI-compatible APIs** (see openai_vision.py).
  Local VLMs are still supported for air-gapped / zero-upload preference, but
  they need meaningful machine resources and a running MLX gateway.
- This module stays as a thin specialized wrapper around the same OpenAI
  chat+image protocol used by cloud providers.
"""
from __future__ import annotations

import logging
from typing import Optional

from .openai_vision import OpenAICompatibleVisionEngine

logger = logging.getLogger(__name__)


class MlxVisionEngine(OpenAICompatibleVisionEngine):
    """Local MLX OpenAI-compatible vision/OCR endpoint (optional offline path)."""

    def __init__(
        self,
        base_url: str,
        model_name: str,
        label: str = "nuextract3",
        priority: int = 30,
        api_key: Optional[str] = None,
        timeout: float = 300.0,
    ):
        super().__init__(
            base_url=base_url,
            model_name=model_name,
            api_key=api_key or "",  # local MLX gateways usually need no key
            label=f"mlx:{label}",
            priority=priority,
            timeout=timeout,
            require_api_key=False,
            check_models=True,  # only register if the local server is up
        )
