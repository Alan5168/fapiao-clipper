"""Configuration for the cloud web portal, REST API, MCP server, and billing."""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class CloudSettings:
    public_base_url: str
    billing_mode: str
    credits_db_path: str
    free_digital_daily_limit: int
    free_vision_daily_limit: int
    max_file_bytes: int
    stripe_secret_key: str
    stripe_webhook_secret: str
    stripe_enable_cn_methods: bool
    cn_pay_webhook_secret: str
    admin_mint_secret: str
    ocr_api_key: str
    ocr_base_url: str
    ocr_model: str
    qr_first: bool = False
    trusted_proxy_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()


def _trusted_proxy_networks(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Explicit IPs/CIDRs only; never trust every possible peer."""
    if not raw.strip():
        return ()
    networks = []
    for item in raw.split(","):
        value = item.strip()
        try:
            network = ipaddress.ip_network(value)
            if "%" in value or network.prefixlen == 0:
                raise ValueError
            if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
                network = ipaddress.IPv4Network((network.network_address.ipv4_mapped, network.prefixlen - 96))
                if network.prefixlen == 0:
                    raise ValueError
        except ValueError:
            raise ValueError("FAPIAO_TRUSTED_PROXIES must contain explicit IP addresses or narrow CIDRs") from None
        networks.append(network)
    return tuple(networks)


def load_settings() -> CloudSettings:
    base_url = (os.environ.get("PUBLIC_BASE_URL") or "http://127.0.0.1:8000").strip().rstrip("/")
    billing_mode = (os.environ.get("BILLING_MODE") or "sandbox").strip().lower()
    if billing_mode not in ("sandbox", "live"):
        billing_mode = "sandbox"

    return CloudSettings(
        public_base_url=base_url,
        billing_mode=billing_mode,
        credits_db_path=os.environ.get("CREDITS_DB_PATH") or "./data/cloud_credits.sqlite3",
        free_digital_daily_limit=int(os.environ.get("FREE_DIGITAL_DAILY_LIMIT", "10")),
        free_vision_daily_limit=int(os.environ.get("FREE_VISION_DAILY_LIMIT", "3")),
        max_file_bytes=int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 * 1024))),
        stripe_secret_key=os.environ.get("STRIPE_SECRET_KEY", "").strip(),
        stripe_webhook_secret=os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip(),
        stripe_enable_cn_methods=os.environ.get("STRIPE_ENABLE_CN_METHODS", "").lower() in ("1", "true", "yes"),
        cn_pay_webhook_secret=os.environ.get("CN_PAY_WEBHOOK_SECRET", "").strip(),
        admin_mint_secret=os.environ.get("ADMIN_MINT_SECRET", "").strip(),
        ocr_api_key=(
            os.environ.get("FAPIAO_OCR_API_KEY")
            or os.environ.get("ARK_API_KEY")
            or os.environ.get("SILICONFLOW_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip(),
        ocr_base_url=(
            os.environ.get("FAPIAO_OCR_BASE_URL")
            or "https://ark.cn-beijing.volces.com/api/v3"
        ).strip(),
        ocr_model=(
            os.environ.get("FAPIAO_OCR_MODEL")
            or "doubao-seed-1.6-vision"
        ).strip(),
        qr_first=os.environ.get("FAPIAO_QR_FIRST", "").lower() in ("1", "true", "yes"),
        trusted_proxy_networks=_trusted_proxy_networks(os.environ.get("FAPIAO_TRUSTED_PROXIES", "")),
    )
