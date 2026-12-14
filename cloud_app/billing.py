"""Dual-rail billing helpers: Stripe Checkout + CN lightweight redeem/webhook."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import httpx

from .config import CloudSettings

CREDIT_PACKS: dict[str, dict[str, Any]] = {
    "pack_100": {
        "sku": "pack_100",
        "name": "100 Credits Top-Up",
        "name_zh": "100 点加油包（永不过期）",
        "credits": 100,
        "usd_cents": 199,
        "usd_display": "$1.99",
        "cny_fen": 990,
        "cny_display": "¥9.9",
        "billing_type": "one_time",
    },
    "pack_500": {
        "sku": "pack_500",
        "name": "500 Credits Top-Up",
        "name_zh": "500 点超值包（永不过期）",
        "credits": 500,
        "usd_cents": 499,
        "usd_display": "$4.99",
        "cny_fen": 2900,
        "cny_display": "¥29",
        "billing_type": "one_time",
    },
    "pro_monthly": {
        "sku": "pro_monthly",
        "name": "Pro Monthly (1,500 Credits/mo)",
        "name_zh": "Pro 月卡（每月 1,500 点）",
        "credits": 1500,
        "usd_cents": 500,
        "usd_display": "$5.00/mo",
        "cny_fen": 2900,
        "cny_display": "¥29/月",
        "billing_type": "subscription",
    },
}

CREDIT_COSTS: dict[str, int] = {
    "digital_local": 1,
    "vision_ocr": 5,
    "reimbursement_pack": 5,
    "crossborder_pack": 2,
}


def verify_stripe_signature(
    payload: bytes,
    sig_header: str,
    secret: str,
    tolerance_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify Stripe-Signature header (`t=...,v1=...`) using HMAC-SHA256."""
    if not sig_header or not secret:
        return False

    timestamp: int | None = None
    signatures: list[str] = []
    for part in sig_header.split(","):
        if "=" not in part:
            continue
        k, v = part.strip().split("=", 1)
        if k == "t":
            try:
                timestamp = int(v)
            except ValueError:
                return False
        elif k == "v1":
            signatures.append(v)

    if timestamp is None or not signatures:
        return False

    current = int(now_ts if now_ts is not None else time.time())
    if abs(current - timestamp) > tolerance_seconds:
        return False

    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


def verify_cn_webhook_signature(payload: bytes, sig_header: str, secret: str) -> bool:
    """Verify HMAC-SHA256 hex signature for lightweight CN payment callbacks."""
    if not sig_header or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    cleaned = sig_header.strip()
    if cleaned.startswith("sha256="):
        cleaned = cleaned[7:]
    return hmac.compare_digest(expected, cleaned)


def build_402_payload(
    base_url: str,
    required_credits: int,
    remaining_credits: int,
    reason: str,
) -> dict[str, Any]:
    """Structured HTTP 402 Payment Required response for humans and AI agents."""
    return {
        "error": "payment_required",
        "status_code": 402,
        "message": reason,
        "required_credits": required_credits,
        "remaining_credits": remaining_credits,
        "checkout_endpoint": f"{base_url}/api/v1/billing/checkout",
        "redeem_endpoint": f"{base_url}/api/v1/billing/redeem",
        "packs_endpoint": f"{base_url}/api/v1/billing/packs",
        "price_table": list(CREDIT_PACKS.values()),
        "how_to_pay": (
            "Create a Stripe Checkout session via POST /api/v1/billing/checkout, "
            "or redeem a prepaid CN code via POST /api/v1/billing/redeem, "
            "then pass `Authorization: Bearer fp_live_...`."
        ),
    }


def create_stripe_checkout_session(
    settings: CloudSettings,
    sku: str,
    success_url: str | None = None,
    cancel_url: str | None = None,
) -> dict[str, Any]:
    """Create a Stripe Checkout session (live) or a clearly labeled sandbox preview."""
    pack = CREDIT_PACKS.get(sku)
    if not pack:
        raise ValueError(f"Unknown SKU: {sku}")

    if settings.billing_mode != "live" or not settings.stripe_secret_key:
        return {
            "mode": "sandbox_preview",
            "sku": sku,
            "credits": pack["credits"],
            "usd_display": pack["usd_display"],
            "cny_display": pack["cny_display"],
            "checkout_url": None,
            "note": (
                "Billing is currently in SANDBOX mode (no live charge). "
                "Use sandbox Stripe webhook tests or POST /api/v1/billing/redeem with a sandbox code."
            ),
        }

    s_url = success_url or f"{settings.public_base_url}/fapiao?checkout=success"
    c_url = cancel_url or f"{settings.public_base_url}/fapiao?checkout=cancelled"
    form_data: list[tuple[str, str]] = [
        ("mode", "subscription" if pack["billing_type"] == "subscription" else "payment"),
        ("success_url", s_url),
        ("cancel_url", c_url),
        ("line_items[0][quantity]", "1"),
        ("line_items[0][price_data][currency]", "usd"),
        ("line_items[0][price_data][unit_amount]", str(pack["usd_cents"])),
        ("line_items[0][price_data][product_data][name]", f"Fapiao Clipper — {pack['name']}"),
        ("metadata[sku]", sku),
        ("metadata[credits]", str(pack["credits"])),
        ("payment_method_types[0]", "card"),
    ]
    if pack["billing_type"] == "subscription":
        form_data.append(("line_items[0][price_data][recurring][interval]", "month"))
    elif settings.stripe_enable_cn_methods:
        form_data.append(("payment_method_types[1]", "alipay"))
        form_data.append(("payment_method_types[2]", "wechat_pay"))

    with httpx.Client(trust_env=False, timeout=20.0) as client:
        resp = client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(settings.stripe_secret_key, ""),
            data=form_data,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Stripe Checkout error ({resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    return {
        "mode": "live",
        "sku": sku,
        "credits": pack["credits"],
        "session_id": data.get("id"),
        "checkout_url": data.get("url"),
    }
