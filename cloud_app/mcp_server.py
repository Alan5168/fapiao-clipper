"""Streamable HTTP MCP Server (JSON-RPC 2.0) for AI Agents."""
from __future__ import annotations

import base64
import json
from typing import Any, Callable

from invoice_clipper.cloud_core import (
    audit_invoice_batch,
    build_crossborder_cn_compliance,
    parse_invoice_bytes,
)

from invoice_clipper.case import compile_case
from invoice_clipper.rules import billing_tier

from .billing import CREDIT_COSTS, CREDIT_PACKS, build_402_payload
from .config import CloudSettings

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "parse_invoice",
        "description": (
            "Parse a Chinese e-invoice (PDF/OFD/image) or global receipt (PDF/image) "
            "into structured JSON with risk/compliance warnings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Original filename with extension (.pdf, .ofd, .png, .jpg)"},
                "file_base64": {"type": "string", "description": "Base64-encoded file bytes"},
                "mode": {
                    "type": "string",
                    "enum": ["cn_fapiao", "global_receipt"],
                    "default": "cn_fapiao",
                },
            },
            "required": ["filename", "file_base64"],
        },
    },
    {
        "name": "audit_invoices",
        "description": "Run stateless batch duplicate detection and reimbursable amount calculation on parsed invoices.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoices": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of parsed invoice dicts",
                }
            },
            "required": ["invoices"],
        },
    },
    {
        "name": "cn_crossborder_compliance_check",
        "description": (
            "Generate a China SAT Announcement No. 28 (2018) Article 11 reimbursement compliance pack "
            "(CNY conversion, Chinese translation fields, 5-item evidence checklist) for an overseas receipt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "merchant": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "currency": {"type": "string", "default": "USD"},
                "amount": {"type": "number"},
                "fx_rate_to_cny": {"type": "number", "description": "Optional PBOC middle rate to CNY"},
                "purpose": {"type": "string", "default": "差旅餐饮"},
            },
            "required": ["merchant", "amount"],
        },
    },
    {
        "name": "compile_reimbursement_pack",
        "description": (
            "Group parsed invoices plus supporting documents into expense cases for one reimbursement, "
            "and list exceptions with reason codes: DUP_KEY, ITEM_PURPOSE_MISMATCH, QR_TEXT_MISMATCH, "
            "TITLE_UNKNOWN, MISSING_PROOF. Free and stateless; parse each file with parse_invoice first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoices": {"type": "array", "items": {"type": "object"}, "description": "parse_invoice results"},
                "attachments": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Non-invoice evidence, each {filename, text} (itinerary, hotel folio, payment record)",
                },
                "purpose": {"type": "string", "description": "One-line reason for the expense, e.g. 差旅"},
                "buyer_title": {"type": "string", "description": "Company title invoices must carry; optional"},
            },
            "required": ["invoices"],
        },
    },
    {
        "name": "get_pricing_and_quota",
        "description": "Inspect credit costs, top-up packs, and current anonymous or prepaid Bearer key balance.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def _rpc_ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_err(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": is_error,
    }


def handle_mcp_request(
    body: dict[str, Any],
    settings: CloudSettings,
    authorize_fn: Callable[[str, int], tuple[bool, dict[str, Any]]],
    quota_status_fn: Callable[[], dict[str, Any]],
) -> tuple[int, dict[str, Any] | None]:
    """Process a single JSON-RPC 2.0 MCP message."""
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return 400, _rpc_err(None, -32600, "Invalid JSON-RPC 2.0 request")

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if method == "notifications/initialized":
        return 202, None

    if method == "initialize":
        return 200, _rpc_ok(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fapiao-clipper-mcp", "version": "2.1.0"},
            },
        )

    if method == "tools/list":
        return 200, _rpc_ok(req_id, {"tools": MCP_TOOLS})

    if method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments") or {}

        if tool_name == "get_pricing_and_quota":
            return 200, _rpc_ok(
                req_id,
                _tool_text(
                    {
                        "billing_mode": settings.billing_mode,
                        "credit_costs": CREDIT_COSTS,
                        "packs": list(CREDIT_PACKS.values()),
                        "quota": quota_status_fn(),
                    }
                ),
            )

        if tool_name == "audit_invoices":
            invoices = args.get("invoices")
            if not isinstance(invoices, list):
                return 200, _rpc_ok(req_id, _tool_text({"error": "`invoices` must be a list"}, is_error=True))
            return 200, _rpc_ok(req_id, _tool_text(audit_invoice_batch(invoices)))

        if tool_name == "compile_reimbursement_pack":
            invoices = args.get("invoices")
            attachments = args.get("attachments") or []
            if not isinstance(invoices, list) or not isinstance(attachments, list):
                return 200, _rpc_ok(req_id, _tool_text({"error": "`invoices` and `attachments` must be lists"}, is_error=True))
            pack = compile_case(
                [i for i in invoices if isinstance(i, dict)],
                [a for a in attachments if isinstance(a, dict) and a.get("filename")],
                purpose=str(args.get("purpose") or ""),
                buyer_title=str(args.get("buyer_title") or ""),
            )
            return 200, _rpc_ok(req_id, _tool_text(pack))

        if tool_name == "cn_crossborder_compliance_check":
            receipt = {
                "merchant": args.get("merchant", ""),
                "date": args.get("date", ""),
                "currency": args.get("currency", "USD"),
                "total": args.get("amount", 0.0),
            }
            pack = build_crossborder_cn_compliance(
                receipt,
                fx_rate_to_cny=args.get("fx_rate_to_cny"),
                purpose=args.get("purpose", "差旅餐饮"),
            )
            return 200, _rpc_ok(req_id, _tool_text(pack))

        if tool_name == "parse_invoice":
            filename = str(args.get("filename") or "")
            b64 = str(args.get("file_base64") or "")
            mode = str(args.get("mode") or "cn_fapiao")
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception:
                return 200, _rpc_ok(req_id, _tool_text({"error": "Invalid base64 payload"}, is_error=True))

            # Estimate tier before calling OCR so we enforce quota cleanly
            ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            tier = billing_tier(ext)
            cost = CREDIT_COSTS.get(tier, 1)
            ok_auth, auth_info = authorize_fn(tier, cost)
            if not ok_auth:
                pay_payload = build_402_payload(
                    settings.public_base_url,
                    required_credits=cost,
                    remaining_credits=int(auth_info.get("remaining", 0)),
                    reason=auth_info.get("reason", "Quota exhausted"),
                )
                return 200, _rpc_ok(req_id, _tool_text(pay_payload, is_error=True))

            ocr_cfg = {
                "ocr": {
                    "provider": "openai_compatible",
                    "openai_compatible": {
                        "api_key": settings.ocr_api_key,
                        "base_url": settings.ocr_base_url,
                        "vision_model": settings.ocr_model,
                    },
                }
            }
            try:
                parsed = parse_invoice_bytes(
                    filename=filename,
                    content=raw_bytes,
                    config=ocr_cfg,
                    mode=mode,
                    max_bytes=settings.max_file_bytes,
                )
                parsed["quota"] = auth_info
                return 200, _rpc_ok(req_id, _tool_text(parsed, is_error=not parsed.get("ok", False)))
            except ValueError as exc:
                return 200, _rpc_ok(req_id, _tool_text({"error": str(exc)}, is_error=True))

        return 200, _rpc_err(req_id, -32601, f"Unknown tool: {tool_name}")

    return 200, _rpc_err(req_id, -32601, f"Method not found: {method}")
