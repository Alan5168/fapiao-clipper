"""FastAPI Cloud Portal + Agent-Native REST API + MCP Server + Dual Billing."""
from __future__ import annotations

import ipaddress
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from invoice_clipper.cloud_core import (
    audit_invoice_batch,
    build_crossborder_cn_compliance,
    build_reimbursement_pack_zip,
    parse_invoice_bytes,
)
from invoice_clipper.rules import billing_tier
from invoice_clipper.security import validate_upload_magic

from .billing import (
    CREDIT_COSTS,
    CREDIT_PACKS,
    build_402_payload,
    create_stripe_checkout_session,
    verify_cn_webhook_signature,
    verify_stripe_signature,
)
from .config import CloudSettings, load_settings
from .credits import (
    add_credits,
    consume_anon_quota,
    consume_credits,
    create_redeem_code,
    get_anon_usage,
    get_balance,
    init_credits_db,
    mint_api_key,
    record_webhook_once,
    redeem_code,
)
from .mcp_server import handle_mcp_request

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    init_credits_db(settings.credits_db_path)
    app.state.settings = settings
    yield


app = FastAPI(
    title="Fapiao Clipper Cloud & Agent API",
    version="2.1.0",
    description=(
        "Zero-retention Chinese fapiao & global receipt parsing, 8-point audit checks, "
        "China SAT-28 cross-border reimbursement compliance, and MCP Streamable HTTP."
    ),
    lifespan=lifespan,
)


def _get_settings(request: Request) -> CloudSettings:
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        settings = load_settings()
        init_credits_db(settings.credits_db_path)
        request.app.state.settings = settings
    return settings


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _ip_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    # Scoped or non-IP strings must never become attacker-controlled quota keys.
    try:
        ip = ipaddress.ip_address(value.strip())
        if "%" in value:
            return None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        return ip
    except ValueError:
        return None


def _client_ip(request: Request) -> str:
    """Use the transport peer, or the first untrusted hop behind an explicitly trusted proxy.

    Supported ASGI launch commands disable server proxy-header rewriting so scope.client
    is the actual peer. Missing/invalid evidence falls back to a stable quota bucket.
    """
    peer = _ip_address(request.client.host) if request.client else None
    if peer is None:
        return "unknown"
    fallback = str(peer)
    trusted = _get_settings(request).trusted_proxy_networks
    if not any(peer in network for network in trusted):
        return fallback
    # A trusted proxy must emit one ordered field. Ambiguous duplicate fields
    # cannot establish a verified chain.
    values = request.headers.getlist("x-forwarded-for")
    if len(values) != 1:
        return fallback
    for hop in reversed(values[0].split(",")):
        ip = _ip_address(hop)
        if ip is None:
            return fallback
        if not any(ip in network for network in trusted):
            return str(ip)
    return fallback


def _authorize_request(
    settings: CloudSettings,
    client_ip: str,
    bearer_key: Optional[str],
    tier: str,
    cost: int,
) -> tuple[bool, dict[str, Any]]:
    if bearer_key:
        ok, remaining = consume_credits(settings.credits_db_path, bearer_key, cost, reason=f"use:{tier}")
        if remaining is None:
            return False, {"mode": "prepaid_key", "remaining": 0, "reason": "Invalid prepaid API key"}
        if not ok:
            return False, {
                "mode": "prepaid_key",
                "remaining": remaining,
                "reason": f"Insufficient credits (need {cost}, have {remaining})",
            }
        return True, {"mode": "prepaid_key", "charged": cost, "remaining": remaining}

    ok, usage = consume_anon_quota(
        settings.credits_db_path,
        client_ip=client_ip,
        tier=tier,
        digital_limit=settings.free_digital_daily_limit,
        vision_limit=settings.free_vision_daily_limit,
        units=1,
    )
    rem = usage["vision_remaining"] if tier == "vision_ocr" else usage["digital_remaining"]
    if not ok:
        return False, {
            "mode": "anonymous",
            "remaining": rem,
            "reason": f"Daily free {tier} quota reached; pay via Stripe or redeem code for Prepaid Key.",
        }
    return True, {"mode": "anonymous", **usage}


def _ocr_config(settings: CloudSettings) -> dict[str, Any]:
    return {
        "ocr": {
            "provider": "openai_compatible",
            "qr_first": settings.qr_first,
            "openai_compatible": {
                "api_key": settings.ocr_api_key,
                "base_url": settings.ocr_base_url,
                "vision_model": settings.ocr_model,
            },
        }
    }


# ---------------------------------------------------------------------------
# Web Portal & SEO Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home_page():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/fapiao", response_class=HTMLResponse)
def fapiao_workspace():
    return (STATIC_DIR / "fapiao.html").read_text(encoding="utf-8")


def _render_seo_page(base_url: str, path: str, title: str, desc: str, body_html: str) -> HTMLResponse:
    ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": title,
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
            "url": f"{base_url}{path}",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        },
        ensure_ascii=False,
    )
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><meta name="description" content="{desc}">
<script type="application/ld+json">{ld}</script>
<style>body{{font-family:-apple-system,sans-serif;max-width:780px;margin:32px auto;padding:0 18px;background:#0b1120;color:#f1f5f9;line-height:1.7}}
a.btn{{display:inline-block;padding:10px 18px;background:#38bdf8;color:#0b1120;border-radius:8px;font-weight:600;text-decoration:none}}
a{{color:#38bdf8}}</style></head>
<body><p><a href="/">← 返回门户</a> · <a href="/fapiao">进入工作台</a></p>
<h1>{title}</h1><p>{desc}</p>{body_html}
<p style="margin-top:24px;"><a class="btn" href="/fapiao">免登录立即使用 →</a></p></body></html>"""
    return HTMLResponse(doc)


@app.get("/fapiao/ofd-to-excel", response_class=HTMLResponse)
def seo_ofd_to_excel(request: Request):
    s = _get_settings(request)
    return _render_seo_page(
        s.public_base_url,
        "/fapiao/ofd-to-excel",
        "OFD 发票转 Excel 明细表（免登录 · 原生 XML 零乱码）",
        "直接解析中国数电票 OFD 内部 XML 与左右列坐标，解决 Mac/Windows 缺字体豆腐块问题，一键导出财务报销 Excel。",
        "<ul><li>不依赖高内存本地大模型，毫秒级提取发票号码、日期、购销方与价税合计</li><li>自动执行重复报销与内控禁止项检查</li></ul>",
    )


@app.get("/fapiao/pdf-merge", response_class=HTMLResponse)
def seo_pdf_merge(request: Request):
    s = _get_settings(request)
    return _render_seo_page(
        s.public_base_url,
        "/fapiao/pdf-merge",
        "电子发票合并 PDF 报销包 + Excel 明细生成器",
        "多张 PDF/OFD 发票一键按开票日期排序合并为单一 PDF，同时生成带合计行的标准报销 Excel。",
        "<ul><li>零留存临时内存处理，打包下载后自动销毁</li><li>支持 API 与 MCP 批量调用</li></ul>",
    )


@app.get("/fapiao/crossborder-receipt", response_class=HTMLResponse)
def seo_crossborder(request: Request):
    s = _get_settings(request)
    return _render_seo_page(
        s.public_base_url,
        "/fapiao/crossborder-receipt",
        "海外餐饮/差旅小票回国报销合规包（国家税务总局2018年第28号公告）",
        "把国外 Invoice / Receipt 自动整理为符合中国企业所得税税前扣除要求的中文翻译单、央行中间价折算与 5 项证据链清单。",
        "<ul><li>明确区分差旅费与业务招待费（60% 扣除 &amp; 5‰ 上限）</li><li>提示不可抵扣中国增值税进项，仅用于企业所得税税前扣除</li></ul>",
    )


@app.get("/fapiao/a4-layout", response_class=HTMLResponse)
def seo_a4_layout(request: Request):
    s = _get_settings(request)
    return _render_seo_page(
        s.public_base_url,
        "/fapiao/a4-layout",
        "电子发票 A4 二合一 / 四合一拼版打印工具（免登录 · 零留存）",
        "多张电子发票一键按 A4 竖版二合一或横版四合一拼版并绘制虚线裁切线，同时导出标准报销 Excel 明细。",
        "<ul><li>支持魔数头校验与零留存临时内存处理，用完即焚</li><li>支持 <code>POST /api/v1/fapiao/pack</code> 传 <code>layout=a4_2up</code> 或 <code>a4_4up</code></li></ul>",
    )


# ---------------------------------------------------------------------------
# Agent-Native Discovery Endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
def health(request: Request):
    s = _get_settings(request)
    return {"status": "ok", "version": "2.1.0", "billing_mode": s.billing_mode}


@app.get("/llms.txt", response_class=PlainTextResponse)
def portal_llms_txt(request: Request):
    base = _get_settings(request).public_base_url
    return (
        "# Laoli AI Tools\n\n"
        "> No-login productivity utilities & Agent-Native APIs/MCP.\n\n"
        "## Products\n"
        f"- [Fapiao Clipper Cloud]({base}/fapiao): Chinese PDF/OFD invoice & global receipt parsing, 8-point audit, cross-border SAT-28 pack.\n"
        f"- [Fapiao Agent Spec]({base}/fapiao/llms.txt): Full API, MCP tools, pricing, and HTTP 402 flow.\n"
        f"- [OpenAPI 3.1]({base}/openapi.json): Machine-readable REST schema.\n"
        f"- [MCP Endpoint]({base}/mcp): Streamable HTTP JSON-RPC 2.0.\n"
    )


@app.get("/fapiao/llms.txt", response_class=PlainTextResponse)
def fapiao_llms_txt(request: Request):
    s = _get_settings(request)
    base = s.public_base_url
    return (
        "# Fapiao Clipper Cloud — Agent-Native Spec\n\n"
        f"Base URL: {base}\n"
        f"Billing Mode: {s.billing_mode}\n\n"
        "## Capabilities\n"
        f"- `POST {base}/api/v1/fapiao/parse` — Multipart upload (`file`, `mode=cn_fapiao|global_receipt`).\n"
        f"- `POST {base}/api/v1/fapiao/audit` — JSON batch duplicate & risk audit.\n"
        f"- `POST {base}/api/v1/fapiao/pack` — Multipart `files` + optional `layout=merged|a4_2up|a4_4up` -> Excel + merged/A4-nup PDF ZIP.\n"
        f"- `POST {base}/api/v1/fapiao/crossborder-pack` — Foreign receipt -> China SAT-28 (2018) Art.11 compliance pack.\n"
        f"- `POST {base}/mcp` — Streamable HTTP MCP (`parse_invoice`, `audit_invoices`, `compile_reimbursement_pack`, `cn_crossborder_compliance_check`, `get_pricing_and_quota`).\n\n"
        "## Free Quota & HTTP 402 Payment Flow\n"
        f"- Anonymous daily free quota: {s.free_digital_daily_limit} digital parses + {s.free_vision_daily_limit} vision OCR calls.\n"
        "- Credit costs: digital_local=1, vision_ocr=5, reimbursement_pack=5, crossborder_pack=2.\n"
        "- Over quota returns HTTP 402 with `checkout_endpoint` (Stripe) and `redeem_endpoint` (CN prepaid code).\n"
        "- Pass `Authorization: Bearer fp_live_...` on subsequent requests.\n"
    )


# ---------------------------------------------------------------------------
# Core Fapiao & Cross-Border REST APIs
# ---------------------------------------------------------------------------

class AuditRequest(BaseModel):
    invoices: list[dict[str, Any]] = Field(default_factory=list)


class CrossborderRequest(BaseModel):
    merchant: str = "Overseas Merchant"
    date: str = ""
    currency: str = "USD"
    amount: float = 0.0
    fx_rate_to_cny: Optional[float] = None
    fx_source: str = "PBOC 中间价"
    purpose: str = "差旅餐饮"


@app.post("/api/v1/fapiao/parse")
async def api_parse_invoice(
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form("cn_fapiao"),
    authorization: Optional[str] = Header(None),
):
    s = _get_settings(request)
    raw = await file.read()
    filename = file.filename or ""
    try:
        safe_name = validate_upload_magic(filename, raw, max_bytes=s.max_file_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ext = "." + safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
    tier = billing_tier(ext)
    cost = CREDIT_COSTS.get(tier, 1)

    ok_auth, auth_info = _authorize_request(s, _client_ip(request), _extract_bearer(authorization), tier, cost)
    if not ok_auth:
        return JSONResponse(
            status_code=402,
            content=build_402_payload(
                s.public_base_url,
                required_credits=cost,
                remaining_credits=int(auth_info.get("remaining", 0)),
                reason=auth_info.get("reason", "Payment required"),
            ),
        )

    try:
        result = parse_invoice_bytes(
            filename=safe_name,
            content=raw,
            config=_ocr_config(s),
            mode=mode,
            max_bytes=s.max_file_bytes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    result["quota"] = auth_info
    return result


@app.post("/api/v1/fapiao/audit")
def api_audit_invoices(payload: AuditRequest):
    return audit_invoice_batch(payload.invoices)


@app.post("/api/v1/fapiao/pack")
async def api_pack_invoices(
    request: Request,
    files: list[UploadFile] = File(...),
    layout: str = Form("merged"),
    authorization: Optional[str] = Header(None),
):
    if layout not in ("merged", "a4_2up", "a4_4up"):
        raise HTTPException(status_code=400, detail="Invalid layout: must be merged, a4_2up, or a4_4up")
    s = _get_settings(request)
    raw_files: list[tuple[str, bytes]] = []
    for up in files:
        raw = await up.read()
        fname = up.filename or "invoice.pdf"
        try:
            safe_name = validate_upload_magic(fname, raw, max_bytes=s.max_file_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raw_files.append((safe_name, raw))

    cost = CREDIT_COSTS["reimbursement_pack"]
    ok_auth, auth_info = _authorize_request(
        s, _client_ip(request), _extract_bearer(authorization), "digital_local", cost
    )
    if not ok_auth:
        return JSONResponse(
            status_code=402,
            content=build_402_payload(
                s.public_base_url,
                required_credits=cost,
                remaining_credits=int(auth_info.get("remaining", 0)),
                reason=auth_info.get("reason", "Payment required"),
            ),
        )

    parsed_items: list[dict[str, Any]] = []
    for safe_name, raw in raw_files:
        try:
            parsed = parse_invoice_bytes(
                filename=safe_name,
                content=raw,
                config=_ocr_config(s),
                mode="cn_fapiao",
                max_bytes=s.max_file_bytes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        parsed_items.append(parsed)

    try:
        zip_bytes = build_reimbursement_pack_zip(raw_files, parsed_items, layout=layout)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="fapiao_reimbursement_pack.zip"'},
    )


@app.post("/api/v1/fapiao/crossborder-pack")
def api_crossborder_pack(payload: CrossborderRequest):
    return build_crossborder_cn_compliance(
        receipt={
            "merchant": payload.merchant,
            "date": payload.date,
            "currency": payload.currency,
            "total": payload.amount,
        },
        fx_rate_to_cny=payload.fx_rate_to_cny,
        fx_source=payload.fx_source,
        purpose=payload.purpose,
    )


# ---------------------------------------------------------------------------
# MCP Streamable HTTP Endpoint
# ---------------------------------------------------------------------------

@app.post("/mcp")
async def mcp_endpoint(request: Request, authorization: Optional[str] = Header(None)):
    s = _get_settings(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    bearer = _extract_bearer(authorization)
    ip = _client_ip(request)

    def _auth(tier: str, cost: int) -> tuple[bool, dict[str, Any]]:
        return _authorize_request(s, ip, bearer, tier, cost)

    def _quota() -> dict[str, Any]:
        if bearer:
            bal = get_balance(s.credits_db_path, bearer)
            return {"mode": "prepaid_key", **(bal or {"error": "invalid_key"})}
        return {"mode": "anonymous", **get_anon_usage(s.credits_db_path, ip)}

    status_code, resp_body = handle_mcp_request(body, s, _auth, _quota)
    if resp_body is None:
        return Response(status_code=status_code)
    return JSONResponse(status_code=status_code, content=resp_body)


# ---------------------------------------------------------------------------
# Dual-Rail Billing Endpoints (Stripe + CN Redeem / Webhook)
# ---------------------------------------------------------------------------

class CheckoutRequest(BaseModel):
    sku: str = "pack_100"
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


class RedeemRequest(BaseModel):
    code: str


class MintRedeemRequest(BaseModel):
    sku: str = "pack_100"
    count: int = 1


@app.get("/api/v1/billing/packs")
def api_billing_packs(request: Request):
    s = _get_settings(request)
    return {
        "billing_mode": s.billing_mode,
        "credit_costs": CREDIT_COSTS,
        "packs": list(CREDIT_PACKS.values()),
    }


@app.post("/api/v1/billing/checkout")
def api_billing_checkout(request: Request, payload: CheckoutRequest):
    s = _get_settings(request)
    try:
        return create_stripe_checkout_session(
            s, sku=payload.sku, success_url=payload.success_url, cancel_url=payload.cancel_url
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/v1/billing/stripe/webhook")
async def api_stripe_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(None, alias="Stripe-Signature"),
):
    s = _get_settings(request)
    raw = await request.body()
    if not s.stripe_webhook_secret:
        raise HTTPException(status_code=503, detail="Stripe webhook secret not configured")
    if not verify_stripe_signature(raw, stripe_signature or "", s.stripe_webhook_secret):
        raise HTTPException(status_code=400, detail="Invalid Stripe signature")

    event = json.loads(raw.decode("utf-8"))
    event_id = str(event.get("id") or "")
    if not event_id:
        raise HTTPException(status_code=400, detail="Missing event id")

    if not record_webhook_once(s.credits_db_path, "stripe", event_id):
        return {"received": True, "duplicate": True}

    if event.get("type") == "checkout.session.completed":
        obj = (event.get("data") or {}).get("object") or {}
        meta = obj.get("metadata") or {}
        sku = str(meta.get("sku") or "pack_100")
        credits = int(meta.get("credits") or CREDIT_PACKS.get(sku, {}).get("credits") or 100)
        target_key = meta.get("api_key")
        if target_key:
            new_bal = add_credits(s.credits_db_path, target_key, credits, reason=f"stripe:{sku}", ref_id=event_id)
            return {"received": True, "action": "topped_up", "credits": new_bal}
        minted = mint_api_key(s.credits_db_path, credits=credits, label=f"stripe:{sku}", ref_id=event_id)
        return {"received": True, "action": "minted", **minted}

    return {"received": True, "ignored": event.get("type")}


@app.post("/api/v1/billing/redeem")
def api_billing_redeem(
    request: Request,
    payload: RedeemRequest,
    authorization: Optional[str] = Header(None),
):
    s = _get_settings(request)
    ok, res = redeem_code(s.credits_db_path, payload.code, existing_api_key=_extract_bearer(authorization))
    if not ok:
        raise HTTPException(status_code=400, detail=res.get("error", "Redeem failed"))
    return res


@app.post("/api/v1/billing/admin/mint-redeem")
def api_admin_mint_redeem(
    request: Request,
    payload: MintRedeemRequest,
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
):
    s = _get_settings(request)
    if not s.admin_mint_secret or x_admin_secret != s.admin_mint_secret:
        raise HTTPException(status_code=403, detail="Forbidden")
    pack = CREDIT_PACKS.get(payload.sku)
    if not pack:
        raise HTTPException(status_code=400, detail="Unknown SKU")
    codes = [
        create_redeem_code(s.credits_db_path, credits=int(pack["credits"]), sku=payload.sku)
        for _ in range(max(1, min(payload.count, 50)))
    ]
    return {"sku": payload.sku, "credits_each": pack["credits"], "codes": codes}


@app.post("/api/v1/billing/cn-webhook")
async def api_cn_webhook(
    request: Request,
    x_cn_signature: Optional[str] = Header(None, alias="X-CN-Signature"),
):
    s = _get_settings(request)
    raw = await request.body()
    if not s.cn_pay_webhook_secret:
        raise HTTPException(status_code=503, detail="CN webhook secret not configured")
    if not verify_cn_webhook_signature(raw, x_cn_signature or "", s.cn_pay_webhook_secret):
        raise HTTPException(status_code=400, detail="Invalid CN signature")

    event = json.loads(raw.decode("utf-8"))
    order_id = str(event.get("order_id") or "")
    if not order_id:
        raise HTTPException(status_code=400, detail="Missing order_id")
    if not record_webhook_once(s.credits_db_path, "cn_pay", order_id):
        return {"received": True, "duplicate": True}

    sku = str(event.get("sku") or "pack_100")
    credits = int(event.get("credits") or CREDIT_PACKS.get(sku, {}).get("credits") or 100)
    code = create_redeem_code(s.credits_db_path, credits=credits, sku=sku)
    return {"received": True, "order_id": order_id, "redeem_code": code, "credits": credits}


@app.get("/api/v1/billing/balance")
def api_billing_balance(request: Request, authorization: Optional[str] = Header(None)):
    s = _get_settings(request)
    bearer = _extract_bearer(authorization)
    if bearer:
        bal = get_balance(s.credits_db_path, bearer)
        if not bal:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return {"mode": "prepaid_key", **bal}

    usage = get_anon_usage(s.credits_db_path, _client_ip(request))
    return {
        "mode": "anonymous",
        "digital_used": usage["digital_used"],
        "digital_remaining": max(0, s.free_digital_daily_limit - usage["digital_used"]),
        "vision_used": usage["vision_used"],
        "vision_remaining": max(0, s.free_vision_daily_limit - usage["vision_used"]),
    }
